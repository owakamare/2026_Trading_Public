from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import signal
import time
from dataclasses import dataclass
from pathlib import Path
import sys
from typing import Optional

CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from case1_action_engine import (
    ActionType,
    SingleSymbolTakerExecutor,
    StrategyAction,
    TakerExecutionConfig,
    aggregate_executor_pnl,
)
from case1_logging import configure_strategy_logging, write_run_metadata
from case1_live_tools import NotebookXChangeClient, load_env_file
from case1_risk import clamp_requested_limit, find_repo_risk_file, load_risk_limits


LOG = logging.getLogger("rates_news_micro")


@dataclass
class BotConfig:
    order_size: int = 1
    max_units: int = 1
    force_market_orders: bool = False

    signal_window_seconds: float = 2.0
    signal_strength_per_extra_unit: float = 2.0
    min_signal_replace_seconds: float = 0.15

    cpi_min_surprise: float = 0.0002
    cpi_strength_scale: float = 3000.0

    fedspeak_min_abs_score: float = 1.0
    fedspeak_score_at_max_units: float = 80.0
    fedspeak_use_template_scores: bool = True
    fedspeak_proportional_sizing: bool = True
    fedspeak_score_map_path: str = "research/artifacts/fedspeak_template_score_map.json"

    min_hold_seconds: float = 0.40
    base_hold_seconds: float = 0.90
    hold_seconds_per_entry_strength: float = 0.25
    hold_strength_cap: float = 6.0
    max_hold_seconds: float = 2.50
    adverse_move_ticks: float = 8.0
    take_profit_ticks: float = 14.0

    max_hike_spread: int = 14
    max_cut_spread: int = 14
    max_component_age_seconds: float = 1.00

    stale_order_seconds: float = 0.75
    min_trade_cooldown_seconds: float = 0.50

    resolution_cooldown_seconds: float = 60.0

    refresh_interval_seconds: float = 0.20
    status_interval_seconds: float = 5.0

    def execution_config(self) -> TakerExecutionConfig:
        return TakerExecutionConfig(
            order_size=self.order_size,
            max_position=self.max_units,
            stale_order_seconds=self.stale_order_seconds,
            min_trade_cooldown_seconds=self.min_trade_cooldown_seconds,
            flatten_full_exit=False,
            force_market_orders=self.force_market_orders,
        )


class RatesNewsMicroBot(NotebookXChangeClient):
    SYMBOL_HIKE = "R_HIKE"
    SYMBOL_CUT = "R_CUT"
    SYMBOL_HOLD = "R_HOLD"

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        log_dir: Path,
        config: BotConfig,
        dry_run: bool = False,
    ) -> None:
        super().__init__(host, username, password, log_dir)
        self.config = config
        self.dry_run = dry_run
        self.shutting_down = False

        self.leg_symbols = (self.SYMBOL_HIKE, self.SYMBOL_CUT)
        self.latest_mids: dict[str, Optional[float]] = {
            self.SYMBOL_HIKE: None,
            self.SYMBOL_CUT: None,
            self.SYMBOL_HOLD: None,
        }
        self.mid_update_time: dict[str, float] = {s: float("-inf") for s in self.latest_mids}

        exec_cfg = config.execution_config()
        self.executors: dict[str, SingleSymbolTakerExecutor] = {
            s: SingleSymbolTakerExecutor(self, s, exec_cfg, LOG, dry_run=dry_run) for s in self.leg_symbols
        }

        self.signal_set_at: float = float("-inf")
        self.signal_direction: int = 0
        self.signal_strength: float = 0.0
        self.signal_source: str = ""
        self.signal_metadata: dict[str, float | str] = {}

        self.suspend_until: float = float("-inf")
        self.market_resolved_at: float = float("-inf")
        self.fedspeak_template_scores: dict[str, float] = self._load_fedspeak_template_scores()

        self.pair_opened_at: Optional[float] = None
        self.pair_entry_tilt: Optional[float] = None
        self.pair_entry_strength: Optional[float] = None
        self.pair_entry_source: Optional[str] = None

    def _best_prices(self, symbol: str) -> tuple[Optional[int], Optional[int], Optional[float]]:
        tob = self._top_of_book(symbol)
        return tob["best_bid_px"], tob["best_ask_px"], tob["mid_px"]

    def _pair_state(self, now: float) -> Optional[dict[str, float]]:
        hike_bid, hike_ask, hike_mid = self._best_prices(self.SYMBOL_HIKE)
        cut_bid, cut_ask, cut_mid = self._best_prices(self.SYMBOL_CUT)
        if None in (hike_bid, hike_ask, hike_mid, cut_bid, cut_ask, cut_mid):
            return None
        if hike_ask <= hike_bid or cut_ask <= cut_bid:
            return None
        if now - self.mid_update_time[self.SYMBOL_HIKE] > self.config.max_component_age_seconds:
            return None
        if now - self.mid_update_time[self.SYMBOL_CUT] > self.config.max_component_age_seconds:
            return None
        return {
            "hike_mid": float(hike_mid),
            "cut_mid": float(cut_mid),
            "tilt_mid": float(hike_mid) - float(cut_mid),
            "hike_spread": float(hike_ask - hike_bid),
            "cut_spread": float(cut_ask - cut_bid),
        }

    def _quotes_ok_for_entry(self, state: dict[str, float]) -> bool:
        return (
            state["hike_spread"] <= self.config.max_hike_spread
            and state["cut_spread"] <= self.config.max_cut_spread
        )

    def _current_units_estimate(self) -> int:
        pos_hike = int(self.positions.get(self.SYMBOL_HIKE, 0))
        pos_cut = int(self.positions.get(self.SYMBOL_CUT, 0))
        u_hike = pos_hike
        u_cut = -pos_cut
        if u_hike == u_cut:
            return int(u_hike)
        return int(round((u_hike + u_cut) / 2.0))

    def _has_inventory(self) -> bool:
        return any(int(self.positions.get(s, 0)) != 0 for s in self.leg_symbols)

    def _leg_targets_from_units(self, units: int) -> dict[str, int]:
        return {
            self.SYMBOL_HIKE: units,
            self.SYMBOL_CUT: -units,
        }

    def _fedspeak_score(self, text: str) -> float:
        s = text.lower()
        hawkish = (
            "sticky prices",
            "strong demand",
            "inflation",
            "higher for longer",
            "overheating",
            "pressure on the fed",
            "restrictive for longer",
            "wage growth",
        )
        dovish = (
            "balanced risks",
            "slowdown",
            "softer demand",
            "disinflation",
            "downside risks",
            "easing",
            "cooling labor",
            "moving back to target",
        )
        score = 0.0
        for token in hawkish:
            if token in s:
                score += 1.0
        for token in dovish:
            if token in s:
                score -= 1.0
        return score

    def _load_fedspeak_template_scores(self) -> dict[str, float]:
        if not self.config.fedspeak_use_template_scores:
            return {}
        path = Path(self.config.fedspeak_score_map_path)
        if not path.is_absolute():
            path = CASE1_DIR / path
        if not path.exists():
            LOG.warning("FedSpeak score map not found at %s; using keyword fallback.", path)
            return {}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # pragma: no cover - defensive logging path
            LOG.warning("Failed to read FedSpeak score map %s: %s; using keyword fallback.", path, exc)
            return {}
        scores_raw = payload.get("scores", {})
        if not isinstance(scores_raw, dict):
            LOG.warning("FedSpeak score map %s missing 'scores' dict; using keyword fallback.", path)
            return {}
        scores: dict[str, float] = {}
        for template, value in scores_raw.items():
            if isinstance(template, str) and isinstance(value, (int, float)):
                scores[template] = float(value)
        LOG.info(
            "Loaded FedSpeak template score map from %s templates=%d n_samples=%s",
            path,
            len(scores),
            payload.get("n_samples"),
        )
        return scores

    def _set_signal(
        self,
        *,
        direction: int,
        strength: float,
        source: str,
        now: float,
        metadata: dict[str, float | str],
    ) -> None:
        if direction == 0 or strength <= 0.0:
            return
        if now - self.signal_set_at < self.config.min_signal_replace_seconds and direction == self.signal_direction:
            return
        self.signal_set_at = now
        self.signal_direction = 1 if direction > 0 else -1
        self.signal_strength = float(strength)
        self.signal_source = source
        self.signal_metadata = dict(metadata)
        LOG.info(
            "new_signal source=%s direction=%s strength=%.3f metadata=%s",
            source,
            self.signal_direction,
            self.signal_strength,
            metadata,
        )

    def _active_signal(self, now: float) -> Optional[dict[str, float | int | str]]:
        if now >= self.suspend_until:
            age = now - self.signal_set_at
            if self.signal_direction != 0 and age <= self.config.signal_window_seconds:
                return {
                    "direction": self.signal_direction,
                    "strength": self.signal_strength,
                    "source": self.signal_source,
                    "age_seconds": age,
                    **self.signal_metadata,
                }
        return None

    def _target_units_from_signal(self, signal: dict[str, float | int | str]) -> int:
        direction = int(signal["direction"])
        strength = abs(float(signal["strength"]))
        source = str(signal.get("source", ""))

        if (
            source in {"fedspeak_template", "fedspeak_keyword"}
            and self.config.fedspeak_proportional_sizing
            and self.config.max_units > 1
        ):
            score_min = max(0.0, float(self.config.fedspeak_min_abs_score))
            if strength < score_min:
                return 0
            score_at_max = float(self.config.fedspeak_score_at_max_units)
            if score_at_max <= score_min + 1e-9:
                score_at_max = score_min + 1.0
            x = (strength - score_min) / (score_at_max - score_min)
            x = max(0.0, min(1.0, x))
            units = int(round(1.0 + (self.config.max_units - 1) * x))
            units = max(1, min(self.config.max_units, units))
            return units if direction > 0 else -units

        units = 1
        if self.config.max_units > 1 and self.config.signal_strength_per_extra_unit > 0.0:
            units += int(max(0.0, strength - 1.0) // self.config.signal_strength_per_extra_unit)
        units = min(self.config.max_units, units)
        return units if direction > 0 else -units

    def _position_hold_limit(self) -> float:
        if self.pair_entry_strength is None:
            return self.config.max_hold_seconds
        s = min(abs(self.pair_entry_strength), self.config.hold_strength_cap)
        hold_limit = self.config.base_hold_seconds + self.config.hold_seconds_per_entry_strength * s
        return max(self.config.min_hold_seconds, min(self.config.max_hold_seconds, hold_limit))

    def _pair_move_proxy(self, current_tilt: float, units: int) -> Optional[float]:
        if units == 0 or self.pair_entry_tilt is None:
            return None
        sign = 1.0 if units > 0 else -1.0
        return sign * (current_tilt - self.pair_entry_tilt)

    def _sync_pair_entry_state(self, now: float, state: Optional[dict[str, float]], active_signal: Optional[dict[str, float | int | str]]) -> None:
        units = self._current_units_estimate()
        if units != 0:
            if self.pair_opened_at is None:
                self.pair_opened_at = now
                if state is not None:
                    self.pair_entry_tilt = float(state["tilt_mid"])
                if active_signal is not None:
                    self.pair_entry_strength = abs(float(active_signal["strength"]))
                    self.pair_entry_source = str(active_signal["source"])
            elif self.pair_entry_tilt is None and state is not None:
                self.pair_entry_tilt = float(state["tilt_mid"])
        else:
            self.pair_opened_at = None
            self.pair_entry_tilt = None
            self.pair_entry_strength = None
            self.pair_entry_source = None

    def _base_metadata(
        self,
        state: Optional[dict[str, float]],
        units: int,
        signal: Optional[dict[str, float | int | str]],
        signal_units: int,
    ) -> dict[str, float | int | str]:
        meta: dict[str, float | int | str] = {
            "units": units,
            "signal_units": signal_units,
        }
        if state is not None:
            meta.update(
                {
                    "tilt_mid": float(state["tilt_mid"]),
                    "hike_mid": float(state["hike_mid"]),
                    "cut_mid": float(state["cut_mid"]),
                    "hike_spread": float(state["hike_spread"]),
                    "cut_spread": float(state["cut_spread"]),
                }
            )
        if signal is not None:
            meta.update(
                {
                    "signal_direction": int(signal["direction"]),
                    "signal_strength": float(signal["strength"]),
                    "signal_source": str(signal["source"]),
                    "signal_age_seconds": float(signal["age_seconds"]),
                }
            )
            for k, v in signal.items():
                if k in {"direction", "strength", "source", "age_seconds"}:
                    continue
                if isinstance(v, (int, float, str)):
                    meta[str(k)] = v
        if self.pair_entry_strength is not None:
            meta["entry_strength"] = float(self.pair_entry_strength)
        if self.pair_entry_source is not None:
            meta["entry_source"] = self.pair_entry_source
        if self.pair_entry_tilt is not None:
            meta["entry_tilt"] = float(self.pair_entry_tilt)
        return meta

    def _action_to_target(
        self,
        symbol: str,
        current: int,
        target: int,
        *,
        reason: str,
        metadata: dict[str, float | int | str],
    ) -> Optional[StrategyAction]:
        if current == target:
            return None
        if target == 0:
            return StrategyAction(kind=ActionType.EXIT, symbol=symbol, reason=reason, metadata=dict(metadata))
        if current == 0:
            return StrategyAction(
                kind=ActionType.ENTER_LONG if target > 0 else ActionType.ENTER_SHORT,
                symbol=symbol,
                reason=reason,
                qty=abs(target),
                metadata=dict(metadata),
            )
        if current * target > 0:
            if abs(target) > abs(current):
                return StrategyAction(
                    kind=ActionType.ENTER_LONG if target > 0 else ActionType.ENTER_SHORT,
                    symbol=symbol,
                    reason=f"{reason}_scale_in",
                    qty=abs(target) - abs(current),
                    metadata=dict(metadata),
                )
            return StrategyAction(
                kind=ActionType.EXIT,
                symbol=symbol,
                reason=f"{reason}_reduce",
                qty=abs(current) - abs(target),
                metadata=dict(metadata),
            )
        return StrategyAction(
            kind=ActionType.EXIT,
            symbol=symbol,
            reason=f"{reason}_flip",
            metadata=dict(metadata),
        )

    def _plan_target_units(
        self,
        now: float,
        state: Optional[dict[str, float]],
        signal: Optional[dict[str, float | int | str]],
    ) -> tuple[int, str, dict[str, float | int | str]]:
        units = self._current_units_estimate()
        hold_time = None if self.pair_opened_at is None else now - self.pair_opened_at
        hold_limit = self._position_hold_limit()

        signal_units = 0
        if signal is not None and state is not None and self._quotes_ok_for_entry(state):
            signal_units = self._target_units_from_signal(signal)

        if self._has_inventory():
            target_units = units
            reason = "hold"

            if signal is not None and signal_units != 0 and signal_units * units < 0:
                target_units = 0
                reason = "signal_flip"
            elif signal is not None and signal_units != 0 and signal_units * units > 0 and abs(signal_units) > abs(units):
                target_units = signal_units
                reason = "signal_scale_in"

            move = None if state is None else self._pair_move_proxy(float(state["tilt_mid"]), units)
            if (
                target_units != 0
                and hold_time is not None
                and hold_time >= self.config.min_hold_seconds
                and move is not None
                and move <= -self.config.adverse_move_ticks
            ):
                target_units = 0
                reason = f"adverse_stop move={move:.2f}"
            elif (
                target_units != 0
                and hold_time is not None
                and hold_time >= self.config.min_hold_seconds
                and move is not None
                and move >= self.config.take_profit_ticks
            ):
                target_units = 0
                reason = f"take_profit move={move:.2f}"
            elif target_units != 0 and hold_time is not None and hold_time >= hold_limit:
                target_units = 0
                reason = f"time_stop hold={hold_time:.2f} limit={hold_limit:.2f}"

            metadata = self._base_metadata(state, units, signal, signal_units)
            metadata["hold_limit"] = hold_limit
            metadata["has_inventory"] = 1
            if hold_time is not None:
                metadata["hold_time"] = hold_time
            if move is not None:
                metadata["move_ticks"] = move
            return target_units, reason, metadata

        if signal_units == 0:
            metadata = self._base_metadata(state, units, signal, signal_units)
            metadata["has_inventory"] = 0
            return 0, "flat_wait", metadata

        metadata = self._base_metadata(state, units, signal, signal_units)
        metadata["has_inventory"] = 0
        return signal_units, "news_tilt", metadata

    async def _step(self, now: Optional[float] = None) -> None:
        if self.shutting_down:
            return
        now = time.monotonic() if now is None else now
        state = self._pair_state(now)
        signal = self._active_signal(now)
        self._sync_pair_entry_state(now, state, signal)
        target_units, reason, metadata = self._plan_target_units(now, state, signal)
        leg_targets = self._leg_targets_from_units(target_units)
        actions: dict[str, Optional[StrategyAction]] = {}

        for symbol in self.leg_symbols:
            current = int(self.positions.get(symbol, 0))
            actions[symbol] = self._action_to_target(
                symbol,
                current,
                leg_targets[symbol],
                reason=reason,
                metadata={**metadata, "target_units": target_units, "target_pos": leg_targets[symbol]},
            )

        for symbol in self.leg_symbols:
            await self.executors[symbol].step(actions[symbol], now=now)

        # Re-sync after potential order placement/fills to keep pair timers aligned.
        self._sync_pair_entry_state(now, state, signal)

    def _find_executor_for_order(self, order_id: str) -> Optional[SingleSymbolTakerExecutor]:
        for symbol in self.leg_symbols:
            ex = self.executors[symbol]
            if ex.active_order_id == order_id:
                return ex
            if order_id in ex._known_orders:  # noqa: SLF001 - routing aid
                return ex
        return None

    async def bot_handle_book_update(self, symbol: str) -> None:
        await super().bot_handle_book_update(symbol)
        if symbol in self.latest_mids:
            mid = self._top_of_book(symbol).get("mid_px")
            if mid is not None:
                self.latest_mids[symbol] = float(mid)
                self.mid_update_time[symbol] = time.monotonic()
        if symbol in {self.SYMBOL_HIKE, self.SYMBOL_CUT, self.SYMBOL_HOLD}:
            await self._step()

    async def bot_handle_news(self, news_release: dict):
        await super().bot_handle_news(news_release)
        now = time.monotonic()
        kind = str(news_release.get("kind", ""))
        new_data = news_release.get("new_data", {}) or {}

        if kind == "structured":
            subtype = str(new_data.get("structured_subtype", ""))
            if subtype == "cpi_print":
                actual = new_data.get("actual")
                forecast = new_data.get("forecast")
                if isinstance(actual, (int, float)) and isinstance(forecast, (int, float)):
                    surprise = float(actual) - float(forecast)
                    if abs(surprise) >= self.config.cpi_min_surprise:
                        direction = 1 if surprise > 0 else -1
                        strength = abs(surprise) * self.config.cpi_strength_scale
                        self._set_signal(
                            direction=direction,
                            strength=strength,
                            source="cpi_surprise",
                            now=now,
                            metadata={
                                "cpi_surprise": surprise,
                                "cpi_actual": float(actual),
                                "cpi_forecast": float(forecast),
                            },
                        )
            elif subtype == "earnings":
                # Avoid opening rates-event trades exactly on earnings releases.
                self.suspend_until = max(self.suspend_until, now + 1.0)
        elif kind == "unstructured":
            news_type = str(new_data.get("type", ""))
            content = str(new_data.get("content", ""))
            if news_type == "FedSpeak":
                source = "fedspeak_keyword"
                raw_score = self.fedspeak_template_scores.get(content)
                if raw_score is None:
                    raw_score = self._fedspeak_score(content)
                else:
                    source = "fedspeak_template"
                if abs(raw_score) >= self.config.fedspeak_min_abs_score:
                    direction = 1 if raw_score > 0 else -1
                    self._set_signal(
                        direction=direction,
                        strength=abs(raw_score),
                        source=source,
                        now=now,
                        metadata={
                            "fedspeak_score": float(raw_score),
                            "fedspeak_template_hit": int(source == "fedspeak_template"),
                            "headline": content[:160],
                        },
                    )

        await self._step()

    async def bot_handle_market_resolved(self, market_id: str, winning_symbol: str, tick: int):
        await super().bot_handle_market_resolved(market_id, winning_symbol, tick)
        now = time.monotonic()
        self.market_resolved_at = now
        self.suspend_until = max(self.suspend_until, now + self.config.resolution_cooldown_seconds)
        LOG.warning(
            "market_resolved market_id=%s winner=%s tick=%s; suspending entries for %.1fs",
            market_id,
            winning_symbol,
            tick,
            self.config.resolution_cooldown_seconds,
        )
        await self._step()

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int):
        prev = {s: int(self.positions.get(s, 0)) for s in self.leg_symbols}
        await super().bot_handle_order_fill(order_id, qty, price)

        changed = [s for s in self.leg_symbols if int(self.positions.get(s, 0)) != prev[s]]
        if len(changed) == 1:
            self.executors[changed[0]].on_fill(order_id, qty, price)
        else:
            ex = self._find_executor_for_order(order_id)
            if ex is not None:
                ex.on_fill(order_id, qty, price)
            else:
                LOG.warning("fill routing fallback failed for order_id=%s qty=%s px=%s", order_id, qty, price)
        await self._step()

    async def bot_handle_cancel_response(self, order_id: str, success: bool, error: Optional[str]) -> None:
        await super().bot_handle_cancel_response(order_id, success, error)
        ex = self._find_executor_for_order(order_id)
        if ex is not None:
            ex.on_cancel_response(order_id, success, error)
        else:
            LOG.info("cancel_response order_id=%s success=%s error=%s (unrouted)", order_id, success, error)

    async def bot_handle_order_rejected(self, order_id: str, reason: str) -> None:
        await super().bot_handle_order_rejected(order_id, reason)
        ex = self._find_executor_for_order(order_id)
        if ex is not None:
            ex.on_order_rejected(order_id, reason)
        else:
            LOG.warning("order_rejected order_id=%s reason=%s (unrouted)", order_id, reason)

    async def status_loop(self) -> None:
        while True:
            now = time.monotonic()
            state = self._pair_state(now)
            signal = self._active_signal(now)
            units = self._current_units_estimate()
            move = None
            if state is not None:
                move = self._pair_move_proxy(float(state["tilt_mid"]), units)
            hold_time = None if self.pair_opened_at is None else now - self.pair_opened_at
            snap = self.snapshot()
            pnl = aggregate_executor_pnl(
                self.executors,
                {
                    self.SYMBOL_HIKE: None if state is None else float(state["hike_mid"]),
                    self.SYMBOL_CUT: None if state is None else float(state["cut_mid"]),
                },
            )
            LOG.info(
                "status pnl=%.2f bot_pnl=%.2f bot_realized=%.2f cash=%s units=%s hike_pos=%s cut_pos=%s tilt=%s signal=%s hold=%s move=%s open_orders=%d",
                snap["estimated_pnl"],
                pnl["marked_pnl_ticks"],
                pnl["realized_pnl_ticks"],
                snap["cash"],
                units,
                int(self.positions.get(self.SYMBOL_HIKE, 0)),
                int(self.positions.get(self.SYMBOL_CUT, 0)),
                None if state is None else round(state["tilt_mid"], 2),
                None
                if signal is None
                else {
                    "source": signal["source"],
                    "dir": signal["direction"],
                    "strength": round(float(signal["strength"]), 3),
                    "age": round(float(signal["age_seconds"]), 3),
                },
                None if hold_time is None else round(hold_time, 3),
                None if move is None else round(move, 3),
                len(snap["open_orders"]),
            )
            await asyncio.sleep(self.config.status_interval_seconds)

    async def refresh_loop(self) -> None:
        while True:
            await self._step()
            await asyncio.sleep(self.config.refresh_interval_seconds)

    async def shutdown(self) -> None:
        self.shutting_down = True
        for symbol in self.leg_symbols:
            with contextlib.suppress(Exception):
                await self.executors[symbol].cancel_all()
        await asyncio.sleep(0.25)
        for symbol in self.leg_symbols:
            with contextlib.suppress(Exception):
                await self.executors[symbol].cancel_all()


async def run_bot(args: argparse.Namespace) -> None:
    load_env_file(args.env_file)
    if not (args.host and args.username and args.password):
        raise SystemExit("Missing host/username/password. Use .env or CLI flags.")

    config = BotConfig(
        order_size=args.order_size,
        max_units=args.max_units,
        force_market_orders=args.force_market_orders,
        signal_window_seconds=args.signal_window_seconds,
        signal_strength_per_extra_unit=args.signal_strength_per_extra_unit,
        min_signal_replace_seconds=args.min_signal_replace_seconds,
        cpi_min_surprise=args.cpi_min_surprise,
        cpi_strength_scale=args.cpi_strength_scale,
        fedspeak_min_abs_score=args.fedspeak_min_abs_score,
        fedspeak_score_at_max_units=args.fedspeak_score_at_max_units,
        fedspeak_use_template_scores=args.fedspeak_use_template_scores,
        fedspeak_proportional_sizing=args.fedspeak_proportional_sizing,
        fedspeak_score_map_path=args.fedspeak_score_map_path,
        min_hold_seconds=args.min_hold_seconds,
        base_hold_seconds=args.base_hold_seconds,
        hold_seconds_per_entry_strength=args.hold_seconds_per_entry_strength,
        hold_strength_cap=args.hold_strength_cap,
        max_hold_seconds=args.max_hold_seconds,
        adverse_move_ticks=args.adverse_move_ticks,
        take_profit_ticks=args.take_profit_ticks,
        max_hike_spread=args.max_hike_spread,
        max_cut_spread=args.max_cut_spread,
        max_component_age_seconds=args.max_component_age_seconds,
        stale_order_seconds=args.stale_order_seconds,
        min_trade_cooldown_seconds=args.min_trade_cooldown_seconds,
        resolution_cooldown_seconds=args.resolution_cooldown_seconds,
        refresh_interval_seconds=args.refresh_interval_seconds,
        status_interval_seconds=args.status_interval_seconds,
    )

    bot = RatesNewsMicroBot(
        host=args.host,
        username=args.username,
        password=args.password,
        log_dir=Path(args.log_dir),
        config=config,
        dry_run=args.dry_run,
    )

    stop_event = asyncio.Event()

    def _request_stop(*_args) -> None:
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _request_stop)

    connect_task = asyncio.create_task(bot.connect())
    deadline = time.monotonic() + args.duration if args.duration else None

    while not bot.connected and not stop_event.is_set():
        if connect_task.done():
            connect_task.result()
        if deadline and time.monotonic() >= deadline:
            stop_event.set()
            break
        await asyncio.sleep(0.1)

    if not bot.connected:
        raise SystemExit("Bot failed to authenticate.")

    for symbol in bot.leg_symbols:
        bot.executors[symbol].note_existing_position(time.monotonic())

    inherited_orders = [
        order_id
        for order_id, order_info in bot.open_orders.items()
        if order_info[0].symbol in bot.leg_symbols
    ]
    if inherited_orders:
        LOG.warning("Starting with inherited open orders=%s", inherited_orders)

    LOG.info("Connected. dry_run=%s", args.dry_run)
    refresh_task = asyncio.create_task(bot.refresh_loop())
    status_task = asyncio.create_task(bot.status_loop())

    try:
        while not stop_event.is_set():
            if connect_task.done():
                connect_task.result()
            if deadline and time.monotonic() >= deadline:
                stop_event.set()
                break
            await asyncio.sleep(0.25)
    finally:
        refresh_task.cancel()
        status_task.cancel()
        with contextlib.suppress(Exception):
            await bot.shutdown()
        for task in (refresh_task, status_task, connect_task):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Rates news micro bot (CPI/FedSpeak -> R_HIKE vs R_CUT)")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--host", default=None)
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--log-dir", default="logs/rates-news-micro")
    parser.add_argument("--duration", type=float, default=0.0, help="0 means run until Ctrl+C")
    parser.add_argument("--dry-run", action="store_true")

    parser.add_argument(
        "--order-size",
        type=int,
        default=None,
        help="Per-order execution clip; if omitted, auto-derived from risk.yaml and clamped to hard limits.",
    )
    parser.add_argument(
        "--max-units",
        type=int,
        default=None,
        help="Max paired units; if omitted, auto-derived from risk.yaml and clamped to hard limits.",
    )
    parser.add_argument(
        "--risk-path",
        default=None,
        help="Optional risk.yaml path for hard-limit-aware sizing defaults (auto-discovered when omitted).",
    )
    parser.add_argument("--force-market-orders", action="store_true")

    parser.add_argument("--signal-window-seconds", type=float, default=2.0)
    parser.add_argument("--signal-strength-per-extra-unit", type=float, default=2.0)
    parser.add_argument("--min-signal-replace-seconds", type=float, default=0.15)

    parser.add_argument("--cpi-min-surprise", type=float, default=0.0002)
    parser.add_argument("--cpi-strength-scale", type=float, default=3000.0)
    parser.add_argument("--fedspeak-min-abs-score", type=float, default=1.0)
    parser.add_argument("--fedspeak-score-at-max-units", type=float, default=80.0)
    parser.add_argument(
        "--fedspeak-score-map-path",
        default="research/artifacts/fedspeak_template_score_map.json",
        help="Path to learned template score map JSON.",
    )
    parser.add_argument("--fedspeak-use-template-scores", dest="fedspeak_use_template_scores", action="store_true")
    parser.add_argument("--no-fedspeak-use-template-scores", dest="fedspeak_use_template_scores", action="store_false")
    parser.set_defaults(fedspeak_use_template_scores=True)
    parser.add_argument("--fedspeak-proportional-sizing", dest="fedspeak_proportional_sizing", action="store_true")
    parser.add_argument("--no-fedspeak-proportional-sizing", dest="fedspeak_proportional_sizing", action="store_false")
    parser.set_defaults(fedspeak_proportional_sizing=True)

    parser.add_argument("--min-hold-seconds", type=float, default=0.40)
    parser.add_argument("--base-hold-seconds", type=float, default=0.90)
    parser.add_argument("--hold-seconds-per-entry-strength", type=float, default=0.25)
    parser.add_argument("--hold-strength-cap", type=float, default=6.0)
    parser.add_argument("--max-hold-seconds", type=float, default=2.5)
    parser.add_argument("--adverse-move-ticks", type=float, default=8.0)
    parser.add_argument("--take-profit-ticks", type=float, default=14.0)

    parser.add_argument("--max-hike-spread", type=int, default=14)
    parser.add_argument("--max-cut-spread", type=int, default=14)
    parser.add_argument("--max-component-age-seconds", type=float, default=1.0)
    parser.add_argument("--stale-order-seconds", type=float, default=0.75)
    parser.add_argument("--min-trade-cooldown-seconds", type=float, default=0.5)

    parser.add_argument(
        "--resolution-flatten",
        dest="resolution_flatten",
        action="store_true",
        help="Deprecated no-op (kept for backwards compatibility).",
    )
    parser.add_argument(
        "--no-resolution-flatten",
        dest="resolution_flatten",
        action="store_false",
        help="Deprecated no-op (kept for backwards compatibility).",
    )
    parser.set_defaults(resolution_flatten=False)
    parser.add_argument("--resolution-cooldown-seconds", type=float, default=60.0)
    parser.add_argument("--refresh-interval-seconds", type=float, default=0.20)
    parser.add_argument("--status-interval-seconds", type=float, default=5.0)
    return parser.parse_args()


def _coalesce_arg(value: Optional[str], env_key: str) -> Optional[str]:
    return value if value is not None else __import__("os").environ.get(env_key)


def _coalesce_default_float(value: float, default_value: float, env_key: str) -> float:
    if value != default_value:
        return value
    raw = __import__("os").environ.get(env_key)
    if raw is None:
        return value
    try:
        return float(raw)
    except ValueError:
        LOG.warning("Ignoring invalid %s=%r; expected float.", env_key, raw)
        return value


def _resolve_order_and_unit_limits(args: argparse.Namespace) -> tuple[int, int, Optional[str], str]:
    requested_order_size = args.order_size
    requested_max_units = args.max_units

    fallback_order_size = max(1, int(requested_order_size if requested_order_size is not None else 1))
    fallback_max_units = max(1, int(requested_max_units if requested_max_units is not None else 1))

    try:
        risk_path = Path(args.risk_path).expanduser().resolve() if args.risk_path else find_repo_risk_file()
        risk_limits = load_risk_limits(risk_path)
    except Exception as exc:
        LOG.warning(
            "Unable to load risk limits (%s); falling back to order_size=%s max_units=%s",
            exc,
            fallback_order_size,
            fallback_max_units,
        )
        return fallback_order_size, fallback_max_units, None, "fallback_no_risk"

    required_symbols = (RatesNewsMicroBot.SYMBOL_HIKE, RatesNewsMicroBot.SYMBOL_CUT)
    missing = [s for s in required_symbols if s not in risk_limits]
    if missing:
        LOG.warning(
            "risk file %s missing symbols=%s; falling back to order_size=%s max_units=%s",
            risk_path,
            missing,
            fallback_order_size,
            fallback_max_units,
        )
        return fallback_order_size, fallback_max_units, str(risk_path), "fallback_missing_symbols"

    hard_order_size = min(risk_limits[s].max_order_size for s in required_symbols)
    hard_max_units = min(risk_limits[s].max_absolute_position for s in required_symbols)

    if hard_order_size <= 0 or hard_max_units <= 0:
        LOG.warning(
            "Non-positive hard limits from %s (order=%s units=%s); falling back to order_size=%s max_units=%s",
            risk_path,
            hard_order_size,
            hard_max_units,
            fallback_order_size,
            fallback_max_units,
        )
        return fallback_order_size, fallback_max_units, str(risk_path), "fallback_invalid_hard_limits"

    requested_order_size = int(requested_order_size) if requested_order_size is not None else min(10, hard_order_size)
    requested_max_units = int(requested_max_units) if requested_max_units is not None else min(40, hard_max_units)

    resolved_order_size = max(1, clamp_requested_limit(requested_order_size, hard_order_size))
    resolved_max_units = max(1, clamp_requested_limit(requested_max_units, hard_max_units))

    LOG.info(
        "Resolved sizing via risk file=%s requested(order=%s,units=%s) hard(order=%s,units=%s) -> resolved(order=%s,units=%s)",
        risk_path,
        requested_order_size,
        requested_max_units,
        hard_order_size,
        hard_max_units,
        resolved_order_size,
        resolved_max_units,
    )
    return resolved_order_size, resolved_max_units, str(risk_path), "risk_clamped"


def main() -> None:
    args = parse_args()
    load_env_file(args.env_file)
    args.host = _coalesce_arg(args.host, "UTC_HOST")
    args.username = _coalesce_arg(args.username, "UTC_USERNAME")
    args.password = _coalesce_arg(args.password, "UTC_PASSWORD")
    args.fedspeak_score_at_max_units = _coalesce_default_float(
        args.fedspeak_score_at_max_units,
        80.0,
        "RATES_NEWS_FEDSPEAK_SCORE_AT_MAX_UNITS",
    )
    if args.resolution_flatten:
        LOG.warning(
            "--resolution-flatten is deprecated and has no effect; market resolution no longer forces flatten/cancel behavior."
        )
    args.order_size_requested = args.order_size
    args.max_units_requested = args.max_units
    resolved_order_size, resolved_max_units, resolved_risk_path, risk_source = _resolve_order_and_unit_limits(args)
    args.order_size = resolved_order_size
    args.max_units = resolved_max_units
    args.risk_path_resolved = resolved_risk_path
    args.risk_limits_source = risk_source
    configure_strategy_logging(Path(args.log_dir), logger=LOG)
    write_run_metadata(Path(args.log_dir), args=vars(args), logger=LOG)
    asyncio.run(run_bot(args))


if __name__ == "__main__":
    main()
