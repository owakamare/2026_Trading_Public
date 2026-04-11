from __future__ import annotations

import argparse
import asyncio
import contextlib
import grpc
import json
import logging
import math
import os
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from case1_action_engine import (  # noqa: E402
    ActionType,
    SingleSymbolTakerExecutor,
    StrategyAction,
    TakerExecutionConfig,
    aggregate_executor_pnl,
)
from case1_live_tools import NotebookXChangeClient, load_env_file  # noqa: E402
from case1_logging import configure_strategy_logging, write_run_metadata  # noqa: E402


LOG = logging.getLogger("rate_3_leg")


@dataclass
class BotConfig:
    order_size: int = 1
    max_units: int = 4
    max_gross_units: int = 8
    force_market_orders: bool = False

    signal_window_seconds: float = 2.0
    min_signal_replace_seconds: float = 0.15

    cpi_min_surprise: float = 0.0002
    cpi_strength_scale: float = 10000.0
    cpi_confidence_at_full: float = 12.0

    fedspeak_min_abs_score: float = 20.0
    fedspeak_confidence_at_full: float = 80.0
    fedspeak_use_template_scores: bool = True
    fedspeak_score_map_path: str = "research/artifacts/fedspeak_template_score_map.json"

    neutral_hold_prob: float = 0.60
    strong_direction_prob: float = 0.75
    strong_hold_prob: float = 0.20

    entry_size_intercept: int = 1
    entry_edge_ticks: float = 16.0
    exit_edge_ticks: float = 6.0
    edge_per_extra_unit: float = 10.0

    min_hold_seconds: float = 0.40
    base_hold_seconds: float = 1.00
    hold_seconds_per_entry_edge: float = 0.12
    hold_edge_cap: float = 30.0
    max_hold_seconds: float = 3.50
    adverse_move_ticks: float = 10.0
    take_profit_ticks: float = 16.0

    max_hike_spread: int = 14
    max_hold_spread: int = 14
    max_cut_spread: int = 14
    max_component_age_seconds: float = 1.00

    stale_order_seconds: float = 0.75
    min_trade_cooldown_seconds: float = 0.50

    resolution_flatten: bool = True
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


class Rate3LegBot(NotebookXChangeClient):
    SYMBOL_HIKE = "R_HIKE"
    SYMBOL_HOLD = "R_HOLD"
    SYMBOL_CUT = "R_CUT"
    SYMBOLS = (SYMBOL_CUT, SYMBOL_HOLD, SYMBOL_HIKE)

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

        self.latest_mids: dict[str, Optional[float]] = {symbol: None for symbol in self.SYMBOLS}
        self.mid_update_time: dict[str, float] = {symbol: float("-inf") for symbol in self.SYMBOLS}

        exec_cfg = config.execution_config()
        self.executors: dict[str, SingleSymbolTakerExecutor] = {
            symbol: SingleSymbolTakerExecutor(self, symbol, exec_cfg, LOG, dry_run=dry_run)
            for symbol in self.SYMBOLS
        }

        self.signal_set_at: float = float("-inf")
        self.signal_direction: int = 0
        self.signal_strength: float = 0.0
        self.signal_confidence: float = 0.0
        self.signal_source: str = ""
        self.signal_metadata: dict[str, float | int | str] = {}
        self.signal_target_probs: dict[str, float] = {}

        self.market_resolved_at: float = float("-inf")
        self.suspend_until: float = float("-inf")
        self.fedspeak_template_scores: dict[str, float] = self._load_fedspeak_template_scores()

    async def process_message(self, msg) -> None:
        if msg == grpc.aio.EOF:
            self._write_event("stream_eof")
            self.connected_event.set()
            raise EOFError("Exchange stream closed.")
        await super().process_message(msg)

    def _best_prices(self, symbol: str) -> tuple[Optional[int], Optional[int], Optional[float]]:
        tob = self._top_of_book(symbol)
        return tob.get("best_bid_px"), tob.get("best_ask_px"), tob.get("mid_px")

    def _symbol_spread_limit(self, symbol: str) -> int:
        if symbol == self.SYMBOL_CUT:
            return self.config.max_cut_spread
        if symbol == self.SYMBOL_HOLD:
            return self.config.max_hold_spread
        return self.config.max_hike_spread

    def _quotes_ok_for_entry(self, symbol: str, state: dict[str, object]) -> bool:
        spreads = state["spreads"]
        assert isinstance(spreads, dict)
        spread = spreads.get(symbol)
        if not isinstance(spread, (int, float)):
            return False
        return float(spread) <= float(self._symbol_spread_limit(symbol))

    def _market_state(self, now: float) -> Optional[dict[str, object]]:
        mids: dict[str, float] = {}
        spreads: dict[str, float] = {}
        bids: dict[str, float] = {}
        asks: dict[str, float] = {}

        for symbol in self.SYMBOLS:
            bid, ask, mid = self._best_prices(symbol)
            if None in (bid, ask, mid):
                return None
            if ask <= bid:
                return None
            if now - self.mid_update_time[symbol] > self.config.max_component_age_seconds:
                return None
            bids[symbol] = float(bid)
            asks[symbol] = float(ask)
            mids[symbol] = float(mid)
            spreads[symbol] = float(ask - bid)

        sum_mid = sum(mids.values())
        if sum_mid <= 0.0:
            return None

        q_raw = {symbol: mids[symbol] / 1000.0 for symbol in self.SYMBOLS}
        q_norm = {symbol: mids[symbol] / sum_mid for symbol in self.SYMBOLS}
        return {
            "mids": mids,
            "spreads": spreads,
            "bids": bids,
            "asks": asks,
            "sum_mid": sum_mid,
            "basket_mispricing_ticks": 1000.0 - sum_mid,
            "market_prob_raw": q_raw,
            "market_prob_norm": q_norm,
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
        except Exception as exc:  # pragma: no cover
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

    def _has_inventory(self) -> bool:
        return any(int(self.positions.get(symbol, 0)) != 0 for symbol in self.SYMBOLS)

    def _scaled_confidence(self, strength: float, *, min_strength: float, full_strength: float) -> float:
        if full_strength <= min_strength + 1e-9:
            return 1.0 if strength >= min_strength else 0.0
        return max(0.0, min(1.0, (strength - min_strength) / (full_strength - min_strength)))

    def _normalize_probs(self, probs: dict[str, float]) -> dict[str, float]:
        clipped = {symbol: max(1e-6, float(value)) for symbol, value in probs.items()}
        total = sum(clipped.values())
        return {symbol: value / total for symbol, value in clipped.items()}

    def _neutral_probs(self) -> dict[str, float]:
        hold = max(0.0, min(1.0, self.config.neutral_hold_prob))
        tail = max(0.0, (1.0 - hold) / 2.0)
        return self._normalize_probs(
            {
                self.SYMBOL_CUT: tail,
                self.SYMBOL_HOLD: hold,
                self.SYMBOL_HIKE: tail,
            }
        )

    def _directional_probs(self, direction: int) -> dict[str, float]:
        direction_prob = max(0.0, min(1.0, self.config.strong_direction_prob))
        hold_prob = max(0.0, min(1.0, self.config.strong_hold_prob))
        opposite_prob = max(0.0, 1.0 - direction_prob - hold_prob)
        if direction > 0:
            raw = {
                self.SYMBOL_CUT: opposite_prob,
                self.SYMBOL_HOLD: hold_prob,
                self.SYMBOL_HIKE: direction_prob,
            }
        else:
            raw = {
                self.SYMBOL_CUT: direction_prob,
                self.SYMBOL_HOLD: hold_prob,
                self.SYMBOL_HIKE: opposite_prob,
            }
        return self._normalize_probs(raw)

    def _signal_target_probs(self, *, direction: int, confidence: float) -> dict[str, float]:
        neutral = self._neutral_probs()
        directional = self._directional_probs(direction)
        conf = max(0.0, min(1.0, confidence))
        return self._normalize_probs(
            {
                symbol: (1.0 - conf) * neutral[symbol] + conf * directional[symbol]
                for symbol in self.SYMBOLS
            }
        )

    def _set_signal(
        self,
        *,
        direction: int,
        strength: float,
        confidence: float,
        source: str,
        now: float,
        metadata: dict[str, float | int | str],
    ) -> None:
        if direction == 0 or strength <= 0.0 or confidence <= 0.0:
            return
        if (
            now - self.signal_set_at < self.config.min_signal_replace_seconds
            and direction == self.signal_direction
            and confidence <= self.signal_confidence
        ):
            return
        self.signal_set_at = now
        self.signal_direction = 1 if direction > 0 else -1
        self.signal_strength = float(strength)
        self.signal_confidence = float(confidence)
        self.signal_source = source
        self.signal_metadata = dict(metadata)
        self.signal_target_probs = self._signal_target_probs(direction=self.signal_direction, confidence=confidence)
        LOG.info(
            "new_signal source=%s direction=%s strength=%.3f confidence=%.3f target_probs=%s metadata=%s",
            source,
            self.signal_direction,
            self.signal_strength,
            self.signal_confidence,
            {k: round(v, 3) for k, v in self.signal_target_probs.items()},
            metadata,
        )

    def _active_signal(self, now: float) -> Optional[dict[str, float | int | str | dict[str, float]]]:
        age = now - self.signal_set_at
        if self.signal_direction != 0 and age <= self.config.signal_window_seconds:
            return {
                "direction": self.signal_direction,
                "strength": self.signal_strength,
                "confidence": self.signal_confidence,
                "source": self.signal_source,
                "age_seconds": age,
                "active": 1,
                "target_probs": dict(self.signal_target_probs),
                **self.signal_metadata,
            }
        return None

    def _working_signal(self, now: float) -> Optional[dict[str, float | int | str | dict[str, float]]]:
        active = self._active_signal(now)
        if active is not None:
            return active
        if self._has_inventory() and self.signal_direction != 0 and self.signal_target_probs:
            age = now - self.signal_set_at
            return {
                "direction": self.signal_direction,
                "strength": self.signal_strength,
                "confidence": self.signal_confidence,
                "source": self.signal_source,
                "age_seconds": age,
                "active": 0,
                "target_probs": dict(self.signal_target_probs),
                **self.signal_metadata,
            }
        return None

    def _state(self, now: float) -> Optional[dict[str, object]]:
        market = self._market_state(now)
        if market is None:
            return None
        signal = self._working_signal(now)
        market_prob_norm = market["market_prob_norm"]
        assert isinstance(market_prob_norm, dict)
        if signal is None:
            target_probs = {symbol: float(market_prob_norm[symbol]) for symbol in self.SYMBOLS}
        else:
            signal_target_probs = signal["target_probs"]
            assert isinstance(signal_target_probs, dict)
            target_probs = {symbol: float(signal_target_probs[symbol]) for symbol in self.SYMBOLS}
        fair_prices = {symbol: 1000.0 * target_probs[symbol] for symbol in self.SYMBOLS}
        edge_ticks = {
            symbol: 1000.0 * (target_probs[symbol] - float(market_prob_norm[symbol]))
            for symbol in self.SYMBOLS
        }
        max_abs_edge = max(abs(float(edge_ticks[symbol])) for symbol in self.SYMBOLS)
        return {
            **market,
            "signal": signal,
            "target_probs": target_probs,
            "fair_prices": fair_prices,
            "edge_ticks": edge_ticks,
            "max_abs_edge": max_abs_edge,
            "is_suspended": now < self.suspend_until,
        }

    def _apply_gross_cap(self, targets: dict[str, int], edge_ticks: dict[str, float]) -> dict[str, int]:
        capped = dict(targets)
        gross = sum(abs(value) for value in capped.values())
        if self.config.max_gross_units <= 0 or gross <= self.config.max_gross_units:
            return capped
        while gross > self.config.max_gross_units:
            active = [symbol for symbol, value in capped.items() if value != 0]
            if not active:
                break
            weakest = min(active, key=lambda symbol: (abs(edge_ticks[symbol]), abs(capped[symbol]), symbol))
            capped[weakest] += -1 if capped[weakest] > 0 else 1
            gross = sum(abs(value) for value in capped.values())
        return capped

    def _scale_units(self, max_abs_edge: float) -> int:
        if max_abs_edge < self.config.entry_edge_ticks:
            return 0
        units = max(1, int(self.config.entry_size_intercept))
        if self.config.edge_per_extra_unit > 0.0:
            units += int(max(0.0, max_abs_edge - self.config.entry_edge_ticks) // self.config.edge_per_extra_unit)
        return min(self.config.max_units, units)

    def _vector_targets(self, edge_ticks: dict[str, float], scale_units: int) -> dict[str, int]:
        if scale_units <= 0:
            return {symbol: 0 for symbol in self.SYMBOLS}
        max_abs_edge = max(abs(edge) for edge in edge_ticks.values())
        if max_abs_edge <= 0.0:
            return {symbol: 0 for symbol in self.SYMBOLS}

        targets = {
            symbol: int(round(scale_units * edge_ticks[symbol] / max_abs_edge))
            for symbol in self.SYMBOLS
        }

        strongest = max(self.SYMBOLS, key=lambda symbol: abs(edge_ticks[symbol]))
        if targets[strongest] == 0:
            targets[strongest] = scale_units if edge_ticks[strongest] > 0.0 else -scale_units

        pos_symbols = [symbol for symbol in self.SYMBOLS if edge_ticks[symbol] > 0.0]
        neg_symbols = [symbol for symbol in self.SYMBOLS if edge_ticks[symbol] < 0.0]
        if pos_symbols and not any(value > 0 for value in targets.values()):
            strongest_pos = max(pos_symbols, key=lambda symbol: edge_ticks[symbol])
            targets[strongest_pos] = 1
        if neg_symbols and not any(value < 0 for value in targets.values()):
            strongest_neg = min(neg_symbols, key=lambda symbol: edge_ticks[symbol])
            targets[strongest_neg] = -1

        for symbol in self.SYMBOLS:
            targets[symbol] = max(-self.config.max_units, min(self.config.max_units, targets[symbol]))
        return self._apply_gross_cap(targets, edge_ticks)

    def _position_hold_limit(self, symbol: str) -> float:
        entry_edge = self.executors[symbol].entry_lag
        if entry_edge is None:
            return self.config.max_hold_seconds
        edge_for_hold = min(abs(entry_edge), self.config.hold_edge_cap)
        hold_limit = self.config.base_hold_seconds + self.config.hold_seconds_per_entry_edge * edge_for_hold
        return max(self.config.min_hold_seconds, min(self.config.max_hold_seconds, hold_limit))

    def _base_metadata(
        self,
        state: dict[str, object],
        *,
        symbol: str,
        target_pos: int,
    ) -> dict[str, float | int | str]:
        mids = state["mids"]
        spreads = state["spreads"]
        market_prob_raw = state["market_prob_raw"]
        market_prob_norm = state["market_prob_norm"]
        target_probs = state["target_probs"]
        fair_prices = state["fair_prices"]
        edge_ticks = state["edge_ticks"]
        signal = state["signal"]

        assert isinstance(mids, dict)
        assert isinstance(spreads, dict)
        assert isinstance(market_prob_raw, dict)
        assert isinstance(market_prob_norm, dict)
        assert isinstance(target_probs, dict)
        assert isinstance(fair_prices, dict)
        assert isinstance(edge_ticks, dict)

        meta: dict[str, float | int | str] = {
            "target_pos": target_pos,
            "mid": float(mids[symbol]),
            "spread": float(spreads[symbol]),
            "market_prob_raw": float(market_prob_raw[symbol]),
            "market_prob_norm": float(market_prob_norm[symbol]),
            "target_prob": float(target_probs[symbol]),
            "fair_price": float(fair_prices[symbol]),
            "edge_ticks": float(edge_ticks[symbol]),
            "lag": abs(float(edge_ticks[symbol])),
            "max_abs_edge": float(state["max_abs_edge"]),
            "basket_mispricing_ticks": float(state["basket_mispricing_ticks"]),
            "sum_mid": float(state["sum_mid"]),
            "suspended": int(bool(state["is_suspended"])),
        }
        if signal is not None:
            assert isinstance(signal, dict)
            meta.update(
                {
                    "signal_direction": int(signal["direction"]),
                    "signal_strength": float(signal["strength"]),
                    "signal_confidence": float(signal["confidence"]),
                    "signal_source": str(signal["source"]),
                    "signal_age_seconds": float(signal["age_seconds"]),
                    "signal_active": int(signal["active"]),
                }
            )
            for key, value in signal.items():
                if key in {"direction", "strength", "confidence", "source", "age_seconds", "active", "target_probs"}:
                    continue
                if isinstance(value, (int, float, str)):
                    meta[str(key)] = value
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

    def _planned_targets(self, now: float, state: dict[str, object]) -> tuple[dict[str, int], dict[str, str]]:
        signal = state["signal"]
        edge_ticks = state["edge_ticks"]
        assert isinstance(edge_ticks, dict)

        current_pos = {symbol: self.executors[symbol].current_position for symbol in self.SYMBOLS}
        has_inventory = any(pos != 0 for pos in current_pos.values())
        reasons: dict[str, str] = {}

        if signal is None:
            targets = {symbol: 0 for symbol in self.SYMBOLS}
            for symbol in self.SYMBOLS:
                reasons[symbol] = "flat_wait"
        else:
            signal_is_active = bool(signal.get("active"))
            max_abs_edge = float(state["max_abs_edge"])
            scale_units = self._scale_units(max_abs_edge) if (signal_is_active or has_inventory) else 0
            targets = self._vector_targets({k: float(v) for k, v in edge_ticks.items()}, scale_units)
            if not signal_is_active:
                for symbol in self.SYMBOLS:
                    current = current_pos[symbol]
                    target = targets[symbol]
                    if abs(target) > abs(current) and target * current >= 0:
                        targets[symbol] = current
            for symbol in self.SYMBOLS:
                reasons[symbol] = "signal_entry" if targets[symbol] != 0 else "signal_weak"

        for symbol in self.SYMBOLS:
            current = current_pos[symbol]
            target = targets[symbol]
            adds_risk = abs(target) > abs(current) and target * current >= 0
            if adds_risk and not self._quotes_ok_for_entry(symbol, state):
                targets[symbol] = current
                reasons[symbol] = "spread_block"

        for symbol in self.SYMBOLS:
            current = current_pos[symbol]
            target = targets[symbol]
            edge = float(edge_ticks[symbol])

            if bool(state["is_suspended"]) and current == 0:
                targets[symbol] = 0
                reasons[symbol] = "resolution_cooldown"
                continue
            if bool(state["is_suspended"]) and current != 0 and self.config.resolution_flatten:
                targets[symbol] = 0
                reasons[symbol] = "market_resolved"
                continue

            if current == 0:
                if targets[symbol] == 0 and reasons[symbol] not in {"spread_block", "resolution_cooldown"}:
                    reasons[symbol] = reasons.get(symbol, "flat_wait")
                continue

            hold_time = self.executors[symbol].hold_time(now)
            mids = state["mids"]
            assert isinstance(mids, dict)
            move = self.executors[symbol].post_entry_move_ticks(float(mids[symbol]))
            hold_limit = self._position_hold_limit(symbol)

            if abs(float(state["max_abs_edge"])) < self.config.exit_edge_ticks:
                targets[symbol] = 0
                reasons[symbol] = f"edge_closed max_edge={float(state['max_abs_edge']):.2f}"
                continue
            if (
                targets[symbol] != 0
                and hold_time is not None
                and hold_time >= self.config.min_hold_seconds
                and move is not None
                and move <= -self.config.adverse_move_ticks
            ):
                targets[symbol] = 0
                reasons[symbol] = f"adverse_stop move={move:.2f}"
                continue
            if (
                targets[symbol] != 0
                and hold_time is not None
                and hold_time >= self.config.min_hold_seconds
                and move is not None
                and move >= self.config.take_profit_ticks
            ):
                targets[symbol] = 0
                reasons[symbol] = f"take_profit move={move:.2f}"
                continue
            if hold_time is not None and hold_time >= hold_limit:
                targets[symbol] = 0
                reasons[symbol] = f"time_stop hold={hold_time:.2f} limit={hold_limit:.2f}"
                continue

            if targets[symbol] == 0:
                reasons[symbol] = f"leg_closed edge={edge:.2f}"
            elif reasons[symbol] not in {"spread_block"}:
                reasons[symbol] = f"signal_hold edge={edge:.2f}"

        return targets, reasons

    async def _step(self, now: Optional[float] = None) -> None:
        if self.shutting_down:
            return
        now = time.monotonic() if now is None else now
        state = self._state(now)
        if state is None:
            for symbol in self.SYMBOLS:
                await self.executors[symbol].step(None, now=now)
            return

        targets, reasons = self._planned_targets(now, state)
        for symbol in self.SYMBOLS:
            current = self.executors[symbol].current_position
            metadata = self._base_metadata(state, symbol=symbol, target_pos=targets[symbol])
            action = self._action_to_target(
                symbol,
                current,
                targets[symbol],
                reason=reasons[symbol],
                metadata=metadata,
            )
            await self.executors[symbol].step(action, now=now)

    def _find_executor_for_order(self, order_id: str) -> Optional[SingleSymbolTakerExecutor]:
        for symbol in self.SYMBOLS:
            ex = self.executors[symbol]
            if ex.active_order_id == order_id:
                return ex
            if order_id in ex._known_orders:  # noqa: SLF001
                return ex
        return None

    async def bot_handle_book_update(self, symbol: str) -> None:
        await super().bot_handle_book_update(symbol)
        if symbol not in self.SYMBOLS:
            return
        mid = self._top_of_book(symbol).get("mid_px")
        if mid is not None:
            self.latest_mids[symbol] = float(mid)
            self.mid_update_time[symbol] = time.monotonic()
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
                        strength = abs(surprise) * self.config.cpi_strength_scale
                        confidence = self._scaled_confidence(
                            strength,
                            min_strength=self.config.cpi_min_surprise * self.config.cpi_strength_scale,
                            full_strength=self.config.cpi_confidence_at_full,
                        )
                        self._set_signal(
                            direction=1 if surprise > 0 else -1,
                            strength=strength,
                            confidence=confidence,
                            source="cpi_surprise",
                            now=now,
                            metadata={
                                "cpi_surprise": surprise,
                                "cpi_actual": float(actual),
                                "cpi_forecast": float(forecast),
                            },
                        )
            await self._step(now)
            return

        if kind != "unstructured":
            await self._step(now)
            return

        news_type = str(new_data.get("type", ""))
        if news_type != "FedSpeak":
            await self._step(now)
            return

        content = str(new_data.get("content", "")).strip()
        if not content:
            await self._step(now)
            return

        raw_score = self.fedspeak_template_scores.get(content)
        source = "fedspeak_template"
        if raw_score is None:
            raw_score = self._fedspeak_score(content)
            source = "fedspeak_keyword"

        if abs(raw_score) >= self.config.fedspeak_min_abs_score:
            confidence = self._scaled_confidence(
                abs(raw_score),
                min_strength=self.config.fedspeak_min_abs_score,
                full_strength=self.config.fedspeak_confidence_at_full,
            )
            self._set_signal(
                direction=1 if raw_score > 0 else -1,
                strength=abs(raw_score),
                confidence=confidence,
                source=source,
                now=now,
                metadata={
                    "headline": content[:160],
                    "raw_score": float(raw_score),
                },
            )
        else:
            LOG.info(
                "skip_signal source=%s reason=low_abs_score score=%.2f min=%.2f headline=%s",
                source,
                raw_score,
                self.config.fedspeak_min_abs_score,
                content[:160],
            )
        await self._step(now)

    async def bot_handle_market_resolved(self, market_id: str, winning_symbol: str, tick: int):
        await super().bot_handle_market_resolved(market_id, winning_symbol, tick)
        now = time.monotonic()
        self.market_resolved_at = now
        self.suspend_until = max(self.suspend_until, now + self.config.resolution_cooldown_seconds)
        self.signal_direction = 0
        self.signal_strength = 0.0
        self.signal_confidence = 0.0
        self.signal_source = ""
        self.signal_metadata = {}
        self.signal_target_probs = {}
        LOG.warning(
            "market_resolved market_id=%s winner=%s tick=%s; clearing active signal and suspending entries for %.1fs",
            market_id,
            winning_symbol,
            tick,
            self.config.resolution_cooldown_seconds,
        )
        await self._step(now)

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int):
        await super().bot_handle_order_fill(order_id, qty, price)
        ex = self._find_executor_for_order(order_id)
        if ex is not None:
            ex.on_fill(order_id, qty, price)
        else:
            LOG.warning("fill routing failed for order_id=%s qty=%s px=%s", order_id, qty, price)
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
        while not self.shutting_down:
            now = time.monotonic()
            state = self._state(now)
            snap = self.snapshot()
            pnl = aggregate_executor_pnl(self.executors, {symbol: self.latest_mids[symbol] for symbol in self.SYMBOLS})

            if state is None:
                LOG.info(
                    "status pnl=%.2f bot_pnl=%.2f bot_realized=%.2f cash=%s state=unavailable open_orders=%d",
                    snap["estimated_pnl"],
                    pnl["marked_pnl_ticks"],
                    pnl["realized_pnl_ticks"],
                    snap["cash"],
                    len(snap["open_orders"]),
                )
                await asyncio.sleep(self.config.status_interval_seconds)
                continue

            mids = state["mids"]
            edge_ticks = state["edge_ticks"]
            target_probs = state["target_probs"]
            signal = state["signal"]
            assert isinstance(mids, dict)
            assert isinstance(edge_ticks, dict)
            assert isinstance(target_probs, dict)

            LOG.info(
                "status pnl=%.2f bot_pnl=%.2f bot_realized=%.2f cash=%s signal=%s conf=%s age=%s max_edge=%.2f q=%s p=%s edge=%s pos=%s suspended=%s open_orders=%d",
                snap["estimated_pnl"],
                pnl["marked_pnl_ticks"],
                pnl["realized_pnl_ticks"],
                snap["cash"],
                None if signal is None else signal.get("source"),
                None if signal is None else round(float(signal["confidence"]), 3),
                None if signal is None else round(float(signal["age_seconds"]), 3),
                float(state["max_abs_edge"]),
                {symbol: round(float(mids[symbol]), 1) for symbol in self.SYMBOLS},
                {symbol: round(1000.0 * float(target_probs[symbol]), 1) for symbol in self.SYMBOLS},
                {symbol: round(float(edge_ticks[symbol]), 1) for symbol in self.SYMBOLS},
                {symbol: int(self.positions.get(symbol, 0)) for symbol in self.SYMBOLS},
                int(bool(state["is_suspended"])),
                len(snap["open_orders"]),
            )
            await asyncio.sleep(self.config.status_interval_seconds)

    async def refresh_loop(self) -> None:
        while not self.shutting_down:
            await self._step()
            await asyncio.sleep(self.config.refresh_interval_seconds)

    async def shutdown(self) -> None:
        self.shutting_down = True
        for symbol in self.SYMBOLS:
            with contextlib.suppress(Exception):
                await self.executors[symbol].cancel_all()
        await asyncio.sleep(0.25)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Three-leg rates news bot (R_HIKE / R_HOLD / R_CUT)")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--host", default=None)
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--log-dir", default="logs/rate-3-leg")
    parser.add_argument("--duration", type=float, default=0.0)
    parser.add_argument("--dry-run", action="store_true")

    parser.add_argument("--order-size", type=int, default=1)
    parser.add_argument("--max-units", type=int, default=4)
    parser.add_argument("--max-gross-units", type=int, default=8)
    parser.add_argument("--force-market-orders", action="store_true")

    parser.add_argument("--signal-window-seconds", type=float, default=2.0)
    parser.add_argument("--min-signal-replace-seconds", type=float, default=0.15)

    parser.add_argument("--cpi-min-surprise", type=float, default=0.0002)
    parser.add_argument("--cpi-strength-scale", type=float, default=10000.0)
    parser.add_argument("--cpi-confidence-at-full", type=float, default=12.0)

    parser.add_argument("--fedspeak-min-abs-score", type=float, default=20.0)
    parser.add_argument("--fedspeak-confidence-at-full", type=float, default=80.0)
    parser.add_argument("--fedspeak-use-template-scores", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--fedspeak-score-map-path", type=str, default="research/artifacts/fedspeak_template_score_map.json")

    parser.add_argument("--neutral-hold-prob", type=float, default=0.60)
    parser.add_argument("--strong-direction-prob", type=float, default=0.75)
    parser.add_argument("--strong-hold-prob", type=float, default=0.20)

    parser.add_argument("--entry-size-intercept", type=int, default=1)
    parser.add_argument("--entry-edge-ticks", type=float, default=16.0)
    parser.add_argument("--exit-edge-ticks", type=float, default=6.0)
    parser.add_argument("--edge-per-extra-unit", type=float, default=10.0)

    parser.add_argument("--min-hold-seconds", type=float, default=0.40)
    parser.add_argument("--base-hold-seconds", type=float, default=1.00)
    parser.add_argument("--hold-seconds-per-entry-edge", type=float, default=0.12)
    parser.add_argument("--hold-edge-cap", type=float, default=30.0)
    parser.add_argument("--max-hold-seconds", type=float, default=3.50)
    parser.add_argument("--adverse-move-ticks", type=float, default=10.0)
    parser.add_argument("--take-profit-ticks", type=float, default=16.0)

    parser.add_argument("--max-hike-spread", type=int, default=14)
    parser.add_argument("--max-hold-spread", type=int, default=14)
    parser.add_argument("--max-cut-spread", type=int, default=14)
    parser.add_argument("--max-component-age-seconds", type=float, default=1.00)

    parser.add_argument("--stale-order-seconds", type=float, default=0.75)
    parser.add_argument("--min-trade-cooldown-seconds", type=float, default=0.50)

    parser.add_argument("--resolution-flatten", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--resolution-cooldown-seconds", type=float, default=60.0)

    parser.add_argument("--refresh-interval-seconds", type=float, default=0.20)
    parser.add_argument("--status-interval-seconds", type=float, default=5.0)
    return parser.parse_args()


def _coalesce_arg(value: Optional[str], env_key: str) -> Optional[str]:
    if value:
        return value
    return os.environ.get(env_key)


async def run_bot(args: argparse.Namespace) -> None:
    load_env_file(args.env_file)
    host = _coalesce_arg(args.host, "UTC_HOST")
    username = _coalesce_arg(args.username, "UTC_USERNAME")
    password = _coalesce_arg(args.password, "UTC_PASSWORD")
    if not (host and username and password):
        raise SystemExit("Missing host/username/password. Use .env or CLI flags.")

    config = BotConfig(
        order_size=args.order_size,
        max_units=args.max_units,
        max_gross_units=args.max_gross_units,
        force_market_orders=args.force_market_orders,
        signal_window_seconds=args.signal_window_seconds,
        min_signal_replace_seconds=args.min_signal_replace_seconds,
        cpi_min_surprise=args.cpi_min_surprise,
        cpi_strength_scale=args.cpi_strength_scale,
        cpi_confidence_at_full=args.cpi_confidence_at_full,
        fedspeak_min_abs_score=args.fedspeak_min_abs_score,
        fedspeak_confidence_at_full=args.fedspeak_confidence_at_full,
        fedspeak_use_template_scores=args.fedspeak_use_template_scores,
        fedspeak_score_map_path=args.fedspeak_score_map_path,
        neutral_hold_prob=args.neutral_hold_prob,
        strong_direction_prob=args.strong_direction_prob,
        strong_hold_prob=args.strong_hold_prob,
        entry_size_intercept=args.entry_size_intercept,
        entry_edge_ticks=args.entry_edge_ticks,
        exit_edge_ticks=args.exit_edge_ticks,
        edge_per_extra_unit=args.edge_per_extra_unit,
        min_hold_seconds=args.min_hold_seconds,
        base_hold_seconds=args.base_hold_seconds,
        hold_seconds_per_entry_edge=args.hold_seconds_per_entry_edge,
        hold_edge_cap=args.hold_edge_cap,
        max_hold_seconds=args.max_hold_seconds,
        adverse_move_ticks=args.adverse_move_ticks,
        take_profit_ticks=args.take_profit_ticks,
        max_hike_spread=args.max_hike_spread,
        max_hold_spread=args.max_hold_spread,
        max_cut_spread=args.max_cut_spread,
        max_component_age_seconds=args.max_component_age_seconds,
        stale_order_seconds=args.stale_order_seconds,
        min_trade_cooldown_seconds=args.min_trade_cooldown_seconds,
        resolution_flatten=args.resolution_flatten,
        resolution_cooldown_seconds=args.resolution_cooldown_seconds,
        refresh_interval_seconds=args.refresh_interval_seconds,
        status_interval_seconds=args.status_interval_seconds,
    )

    bot = Rate3LegBot(
        host=host,
        username=username,
        password=password,
        log_dir=Path(args.log_dir),
        config=config,
        dry_run=args.dry_run,
    )

    stop_event = asyncio.Event()
    connect_task = asyncio.create_task(bot.connect())
    refresh_task: Optional[asyncio.Task] = None
    status_task: Optional[asyncio.Task] = None
    deadline = time.monotonic() + args.duration if args.duration > 0 else None
    stream_closed = False

    def _request_stop(*_args) -> None:
        stop_event.set()

    def _consume_connect_task() -> None:
        nonlocal stream_closed
        try:
            connect_task.result()
        except EOFError:
            if not stream_closed:
                LOG.info("Exchange stream closed; stopping bot cleanly.")
            stream_closed = True
            stop_event.set()
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 0 if exc.code is None else exc.code
            if code == 0:
                if not stream_closed:
                    LOG.info("Exchange client requested clean shutdown; stopping bot cleanly.")
                stream_closed = True
                stop_event.set()
            else:
                raise

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _request_stop)

    try:
        while not bot.connected and not stop_event.is_set():
            if connect_task.done():
                _consume_connect_task()
            if deadline and time.monotonic() >= deadline:
                stop_event.set()
                break
            await asyncio.sleep(0.1)

        if not bot.connected:
            if stream_closed:
                return
            raise SystemExit("Bot failed to authenticate.")

        now = time.monotonic()
        for symbol in bot.SYMBOLS:
            bot.executors[symbol].note_existing_position(now)

        inherited_orders = [
            order_id
            for order_id, order_info in bot.open_orders.items()
            if order_info[0].symbol in bot.SYMBOLS
        ]
        if inherited_orders:
            LOG.warning("Starting with inherited open orders=%s", inherited_orders)

        LOG.info(
            "Connected. dry_run=%s max_units=%s max_gross=%s neutral_hold=%.2f strong_dir=%.2f strong_hold=%.2f",
            args.dry_run,
            config.max_units,
            config.max_gross_units,
            config.neutral_hold_prob,
            config.strong_direction_prob,
            config.strong_hold_prob,
        )

        refresh_task = asyncio.create_task(bot.refresh_loop())
        status_task = asyncio.create_task(bot.status_loop())

        while not stop_event.is_set():
            if connect_task.done():
                _consume_connect_task()
            if deadline and time.monotonic() >= deadline:
                stop_event.set()
                break
            await asyncio.sleep(0.25)
    finally:
        bot.shutting_down = True
        if refresh_task:
            refresh_task.cancel()
        if status_task:
            status_task.cancel()
        await bot.shutdown()
        if not connect_task.done():
            connect_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, EOFError, SystemExit):
                await connect_task


if __name__ == "__main__":
    args = parse_args()
    configure_strategy_logging(args.log_dir, logger=LOG)
    write_run_metadata(args.log_dir, args=vars(args), logger=LOG)
    asyncio.run(run_bot(args))
