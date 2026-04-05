from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import math
import signal
import sys
import time
from collections import deque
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


LOG = logging.getLogger("rates_resolution_value")


@dataclass
class BotConfig:
    order_size: int = 1
    max_units: int = 3
    max_gross_units: int = 6
    force_market_orders: bool = False
    invert_trade_direction: bool = False

    cpi_min_surprise: float = 0.0002
    cpi_weight: float = 0.1
    cpi_decay_seconds: float = 240.0

    fedspeak_min_abs_score: float = 20.0
    fed_weight: float = 1.0
    fed_decay_seconds: float = 180.0
    fedspeak_use_template_scores: bool = True
    fedspeak_score_map_path: str = "research/artifacts/fedspeak_template_score_map.json"

    event_history_horizon_seconds: float = 1800.0

    base_prob_cut: float = 7.0 / 26.0
    base_prob_hold: float = 8.0 / 26.0
    base_prob_hike: float = 11.0 / 26.0
    pressure_scale: float = 0.35
    hold_abs_pressure_weight: float = 1.25
    pressure_clip: float = 12.0

    base_model_weight: float = 0.0
    max_model_weight: float = 0.85
    signal_strength_at_max_model_weight: float = 12.0

    entry_edge_ticks: float = 18.0
    exit_edge_ticks: float = 8.0
    edge_per_extra_unit: float = 12.0

    min_hold_seconds: float = 3.0
    base_hold_seconds: float = 25.0
    hold_seconds_per_entry_edge: float = 0.60
    hold_edge_cap: float = 40.0
    max_hold_seconds: float = 120.0
    adverse_move_ticks: float = 35.0
    take_profit_ticks: float = 45.0

    max_cut_spread: int = 14
    max_hold_spread: int = 14
    max_hike_spread: int = 14
    max_component_age_seconds: float = 1.0

    stale_order_seconds: float = 0.75
    min_trade_cooldown_seconds: float = 1.0

    resolution_flatten: bool = True
    resolution_cooldown_seconds: float = 60.0

    refresh_interval_seconds: float = 0.25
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


class RatesResolutionValueBot(NotebookXChangeClient):
    SYMBOL_CUT = "R_CUT"
    SYMBOL_HOLD = "R_HOLD"
    SYMBOL_HIKE = "R_HIKE"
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

        self.fed_events: deque[dict[str, float | str]] = deque()
        self.cpi_events: deque[dict[str, float | str]] = deque()
        self.market_resolved_at: float = float("-inf")
        self.suspend_until: float = float("-inf")
        self.fedspeak_template_scores: dict[str, float] = self._load_fedspeak_template_scores()

    def _best_prices(self, symbol: str) -> tuple[Optional[int], Optional[int], Optional[float]]:
        tob = self._top_of_book(symbol)
        return tob["best_bid_px"], tob["best_ask_px"], tob["mid_px"]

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

    def _prune_event_history(self, now: float) -> None:
        cutoff = now - self.config.event_history_horizon_seconds
        while self.fed_events and float(self.fed_events[0]["ts"]) < cutoff:
            self.fed_events.popleft()
        while self.cpi_events and float(self.cpi_events[0]["ts"]) < cutoff:
            self.cpi_events.popleft()

    def _decayed_sum(self, events: deque[dict[str, float | str]], *, key: str, decay_seconds: float, now: float) -> float:
        if decay_seconds <= 0.0:
            return sum(float(event[key]) for event in events)
        total = 0.0
        for event in events:
            age = max(0.0, now - float(event["ts"]))
            total += float(event[key]) * math.exp(-age / decay_seconds)
        return total

    def _macro_state(self, now: float) -> dict[str, float | None]:
        self._prune_event_history(now)
        fed_state = self._decayed_sum(self.fed_events, key="score", decay_seconds=self.config.fed_decay_seconds, now=now)
        cpi_state_bps = self._decayed_sum(
            self.cpi_events,
            key="surprise_bps",
            decay_seconds=self.config.cpi_decay_seconds,
            now=now,
        )

        last_macro_event_at = float("-inf")
        if self.fed_events:
            last_macro_event_at = max(last_macro_event_at, float(self.fed_events[-1]["ts"]))
        if self.cpi_events:
            last_macro_event_at = max(last_macro_event_at, float(self.cpi_events[-1]["ts"]))
        last_macro_age = None if last_macro_event_at == float("-inf") else max(0.0, now - last_macro_event_at)

        weighted_fed = self.config.fed_weight * fed_state
        weighted_cpi = self.config.cpi_weight * cpi_state_bps
        pressure_raw = weighted_fed + weighted_cpi
        pressure = max(-self.config.pressure_clip, min(self.config.pressure_clip, pressure_raw))
        shock_strength = abs(weighted_fed) + abs(weighted_cpi)

        return {
            "fed_state": fed_state,
            "cpi_state_bps": cpi_state_bps,
            "weighted_fed": weighted_fed,
            "weighted_cpi": weighted_cpi,
            "pressure_raw": pressure_raw,
            "pressure": pressure,
            "shock_strength": shock_strength,
            "last_macro_age_seconds": last_macro_age,
            "fed_event_count": float(len(self.fed_events)),
            "cpi_event_count": float(len(self.cpi_events)),
        }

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

    def _softmax(self, logits: dict[str, float]) -> dict[str, float]:
        max_logit = max(logits.values())
        exps = {symbol: math.exp(logit - max_logit) for symbol, logit in logits.items()}
        total = sum(exps.values())
        return {symbol: value / total for symbol, value in exps.items()}

    def _model_probabilities(self, pressure: float) -> dict[str, float]:
        eps = 1e-6
        base_cut = max(self.config.base_prob_cut, eps)
        base_hold = max(self.config.base_prob_hold, eps)
        base_hike = max(self.config.base_prob_hike, eps)
        total = base_cut + base_hold + base_hike
        base_cut /= total
        base_hold /= total
        base_hike /= total

        logits = {
            self.SYMBOL_CUT: math.log(base_cut) - self.config.pressure_scale * pressure,
            self.SYMBOL_HOLD: math.log(base_hold) - self.config.hold_abs_pressure_weight * abs(pressure),
            self.SYMBOL_HIKE: math.log(base_hike) + self.config.pressure_scale * pressure,
        }
        return self._softmax(logits)

    def _model_weight(self, shock_strength: float) -> float:
        base_weight = max(0.0, min(1.0, self.config.base_model_weight))
        max_weight = max(base_weight, min(1.0, self.config.max_model_weight))
        if self.config.signal_strength_at_max_model_weight <= 0.0:
            return max_weight
        x = max(0.0, min(1.0, shock_strength / self.config.signal_strength_at_max_model_weight))
        return base_weight + (max_weight - base_weight) * x

    def _state(self, now: float) -> Optional[dict[str, object]]:
        market = self._market_state(now)
        if market is None:
            return None

        macro = self._macro_state(now)
        pressure = float(macro["pressure"])
        model_probs = self._model_probabilities(pressure)
        model_weight = self._model_weight(float(macro["shock_strength"]))
        market_prob_norm = market["market_prob_norm"]
        assert isinstance(market_prob_norm, dict)

        target_probs = {
            symbol: model_weight * model_probs[symbol] + (1.0 - model_weight) * float(market_prob_norm[symbol])
            for symbol in self.SYMBOLS
        }
        mids = market["mids"]
        assert isinstance(mids, dict)
        fair_prices = {symbol: 1000.0 * target_probs[symbol] for symbol in self.SYMBOLS}
        model_fair_prices = {symbol: 1000.0 * model_probs[symbol] for symbol in self.SYMBOLS}
        edge_ticks = {symbol: fair_prices[symbol] - float(mids[symbol]) for symbol in self.SYMBOLS}
        model_edge_ticks = {symbol: model_fair_prices[symbol] - float(mids[symbol]) for symbol in self.SYMBOLS}

        return {
            **market,
            **macro,
            "model_weight": model_weight,
            "model_probs": model_probs,
            "target_probs": target_probs,
            "fair_prices": fair_prices,
            "model_fair_prices": model_fair_prices,
            "edge_ticks": edge_ticks,
            "model_edge_ticks": model_edge_ticks,
            "is_suspended": now < self.suspend_until,
        }

    def _target_units_from_edge(self, edge_ticks: float, current_pos: int) -> int:
        if edge_ticks == 0.0:
            return 0
        direction = 1 if edge_ticks > 0.0 else -1
        if self.config.invert_trade_direction:
            direction *= -1
        abs_edge = abs(edge_ticks)
        same_direction = current_pos != 0 and current_pos * direction > 0

        if same_direction and abs_edge < self.config.exit_edge_ticks:
            return 0
        if not same_direction and abs_edge < self.config.entry_edge_ticks:
            return 0

        if same_direction and abs_edge < self.config.entry_edge_ticks:
            units = 1
        else:
            units = 1
            if self.config.edge_per_extra_unit > 0.0:
                units += int(max(0.0, abs_edge - self.config.entry_edge_ticks) // self.config.edge_per_extra_unit)

        units = min(self.config.max_units, max(1, units))
        return direction * units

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
        model_probs = state["model_probs"]
        target_probs = state["target_probs"]
        fair_prices = state["fair_prices"]
        edge_ticks = state["edge_ticks"]

        assert isinstance(mids, dict)
        assert isinstance(spreads, dict)
        assert isinstance(market_prob_raw, dict)
        assert isinstance(market_prob_norm, dict)
        assert isinstance(model_probs, dict)
        assert isinstance(target_probs, dict)
        assert isinstance(fair_prices, dict)
        assert isinstance(edge_ticks, dict)

        meta: dict[str, float | int | str] = {
            "target_pos": target_pos,
            "mid": float(mids[symbol]),
            "spread": float(spreads[symbol]),
            "market_prob_raw": float(market_prob_raw[symbol]),
            "market_prob_norm": float(market_prob_norm[symbol]),
            "model_prob": float(model_probs[symbol]),
            "target_prob": float(target_probs[symbol]),
            "fair_price": float(fair_prices[symbol]),
            "edge_ticks": float(edge_ticks[symbol]),
            "lag": abs(float(edge_ticks[symbol])),
            "pressure": float(state["pressure"]),
            "weighted_fed": float(state["weighted_fed"]),
            "weighted_cpi": float(state["weighted_cpi"]),
            "fed_state": float(state["fed_state"]),
            "cpi_state_bps": float(state["cpi_state_bps"]),
            "shock_strength": float(state["shock_strength"]),
            "model_weight": float(state["model_weight"]),
            "sum_mid": float(state["sum_mid"]),
            "basket_mispricing_ticks": float(state["basket_mispricing_ticks"]),
            "suspended": int(bool(state["is_suspended"])),
            "invert_trade_direction": int(self.config.invert_trade_direction),
        }
        entry_edge = self.executors[symbol].entry_lag
        if entry_edge is not None:
            meta["entry_edge_ticks"] = float(entry_edge)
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
                metadata=dict(metadata),
            )
        return StrategyAction(
            kind=ActionType.EXIT,
            symbol=symbol,
            reason=f"{reason}_flip",
            metadata=dict(metadata),
        )

    def _planned_targets(self, now: float, state: dict[str, object]) -> tuple[dict[str, int], dict[str, str]]:
        edge_ticks = state["edge_ticks"]
        assert isinstance(edge_ticks, dict)

        raw_targets: dict[str, int] = {}
        reasons: dict[str, str] = {}
        for symbol in self.SYMBOLS:
            current = self.executors[symbol].current_position
            raw_targets[symbol] = self._target_units_from_edge(float(edge_ticks[symbol]), current)

        gated_targets = dict(raw_targets)
        for symbol in self.SYMBOLS:
            current = self.executors[symbol].current_position
            target = gated_targets[symbol]
            adds_risk = abs(target) > abs(current) and target * current >= 0
            if adds_risk and not self._quotes_ok_for_entry(symbol, state):
                gated_targets[symbol] = current
                reasons[symbol] = "spread_block"

        capped_targets = self._apply_gross_cap(gated_targets, {k: float(v) for k, v in edge_ticks.items()})

        for symbol in self.SYMBOLS:
            current = self.executors[symbol].current_position
            target = capped_targets[symbol]
            edge = float(edge_ticks[symbol])

            if reasons.get(symbol) == "spread_block":
                continue
            if bool(state["is_suspended"]) and current == 0:
                capped_targets[symbol] = 0
                reasons[symbol] = "resolution_cooldown"
                continue
            if bool(state["is_suspended"]) and current != 0 and self.config.resolution_flatten:
                capped_targets[symbol] = 0
                reasons[symbol] = "market_resolved"
                continue

            if current != 0:
                hold_time = self.executors[symbol].hold_time(now)
                mids = state["mids"]
                assert isinstance(mids, dict)
                move = self.executors[symbol].post_entry_move_ticks(float(mids[symbol]))
                hold_limit = self._position_hold_limit(symbol)
                if (
                    target != 0
                    and hold_time is not None
                    and hold_time >= self.config.min_hold_seconds
                    and self.config.adverse_move_ticks > 0.0
                    and move is not None
                    and move <= -self.config.adverse_move_ticks
                ):
                    capped_targets[symbol] = 0
                    reasons[symbol] = f"adverse_stop move={move:.2f}"
                    continue
                if (
                    target != 0
                    and hold_time is not None
                    and hold_time >= self.config.min_hold_seconds
                    and self.config.take_profit_ticks > 0.0
                    and move is not None
                    and move >= self.config.take_profit_ticks
                ):
                    capped_targets[symbol] = 0
                    reasons[symbol] = f"take_profit move={move:.2f}"
                    continue
                if (
                    target != 0
                    and hold_time is not None
                    and hold_time >= hold_limit
                    and abs(edge) < self.config.entry_edge_ticks
                ):
                    capped_targets[symbol] = 0
                    reasons[symbol] = f"time_stop hold={hold_time:.2f} edge={edge:.2f}"
                    continue
                if target == 0:
                    reasons[symbol] = f"edge_closed edge={edge:.2f}"
                else:
                    reasons[symbol] = f"value_hold edge={edge:.2f}"
            else:
                reasons[symbol] = f"value_entry edge={edge:.2f}" if target != 0 else "flat_wait"

        return capped_targets, reasons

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
            if order_id in ex._known_orders:  # noqa: SLF001 - routing aid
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
                        surprise_bps = surprise * 10000.0
                        self.cpi_events.append(
                            {
                                "ts": now,
                                "surprise_bps": surprise_bps,
                                "actual": float(actual),
                                "forecast": float(forecast),
                            }
                        )
                        LOG.info(
                            "macro_event source=cpi_surprise surprise=%.6f surprise_bps=%.2f actual=%s forecast=%s",
                            surprise,
                            surprise_bps,
                            actual,
                            forecast,
                        )
            await self._step()
            return

        if kind != "unstructured":
            await self._step()
            return

        news_type = str(new_data.get("type", ""))
        if news_type != "FedSpeak":
            await self._step()
            return

        content = str(new_data.get("content", "")).strip()
        if not content:
            await self._step()
            return

        raw_score = self.fedspeak_template_scores.get(content)
        source = "fedspeak_template"
        if raw_score is None:
            raw_score = self._fedspeak_score(content)
            source = "fedspeak_keyword"

        if abs(raw_score) >= self.config.fedspeak_min_abs_score:
            self.fed_events.append(
                {
                    "ts": now,
                    "score": float(raw_score),
                    "headline": content[:160],
                    "source": source,
                }
            )
            LOG.info(
                "macro_event source=%s score=%.2f headline=%s",
                source,
                raw_score,
                content[:160],
            )
        else:
            LOG.info(
                "skip_macro_event source=%s reason=low_abs_score score=%.2f min=%.2f headline=%s",
                source,
                raw_score,
                self.config.fedspeak_min_abs_score,
                content[:160],
            )

        await self._step()

    async def bot_handle_market_resolved(self, market_id: str, winning_symbol: str, tick: int):
        await super().bot_handle_market_resolved(market_id, winning_symbol, tick)
        now = time.monotonic()
        self.market_resolved_at = now
        self.suspend_until = max(self.suspend_until, now + self.config.resolution_cooldown_seconds)
        self.fed_events.clear()
        self.cpi_events.clear()
        LOG.warning(
            "market_resolved market_id=%s winner=%s tick=%s; clearing macro state and suspending new entries for %.1fs",
            market_id,
            winning_symbol,
            tick,
            self.config.resolution_cooldown_seconds,
        )
        await self._step()

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int):
        prev = {symbol: int(self.positions.get(symbol, 0)) for symbol in self.SYMBOLS}
        await super().bot_handle_order_fill(order_id, qty, price)

        changed = [symbol for symbol in self.SYMBOLS if int(self.positions.get(symbol, 0)) != prev[symbol]]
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
            state = self._state(now)
            snap = self.snapshot()
            pnl = aggregate_executor_pnl(
                self.executors,
                {symbol: self.latest_mids[symbol] for symbol in self.SYMBOLS},
            )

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
            target_probs = state["target_probs"]
            market_prob_raw = state["market_prob_raw"]
            edge_ticks = state["edge_ticks"]
            assert isinstance(mids, dict)
            assert isinstance(target_probs, dict)
            assert isinstance(market_prob_raw, dict)
            assert isinstance(edge_ticks, dict)

            fair_prices = {symbol: round(1000.0 * float(target_probs[symbol]), 1) for symbol in self.SYMBOLS}
            market_prices = {symbol: round(float(mids[symbol]), 1) for symbol in self.SYMBOLS}
            edges = {symbol: round(float(edge_ticks[symbol]), 1) for symbol in self.SYMBOLS}
            raw_probs = {symbol: round(1000.0 * float(market_prob_raw[symbol]), 1) for symbol in self.SYMBOLS}
            positions = {symbol: int(self.positions.get(symbol, 0)) for symbol in self.SYMBOLS}

            LOG.info(
                "status pnl=%.2f bot_pnl=%.2f bot_realized=%.2f cash=%s pressure=%.2f model_w=%.2f basket=%.2f fair=%s mid=%s q=%s edge=%s pos=%s invert=%s fed=%.2f cpi_bps=%.2f last_macro_age=%s open_orders=%d",
                snap["estimated_pnl"],
                pnl["marked_pnl_ticks"],
                pnl["realized_pnl_ticks"],
                snap["cash"],
                float(state["pressure"]),
                float(state["model_weight"]),
                float(state["basket_mispricing_ticks"]),
                fair_prices,
                market_prices,
                raw_probs,
                edges,
                positions,
                self.config.invert_trade_direction,
                float(state["fed_state"]),
                float(state["cpi_state_bps"]),
                None
                if state["last_macro_age_seconds"] is None
                else round(float(state["last_macro_age_seconds"]), 2),
                len(snap["open_orders"]),
            )
            await asyncio.sleep(self.config.status_interval_seconds)

    async def refresh_loop(self) -> None:
        while True:
            await self._step()
            await asyncio.sleep(self.config.refresh_interval_seconds)

    async def shutdown(self) -> None:
        self.shutting_down = True
        for symbol in self.SYMBOLS:
            with contextlib.suppress(Exception):
                await self.executors[symbol].cancel_all()
        await asyncio.sleep(0.25)
        for symbol in self.SYMBOLS:
            with contextlib.suppress(Exception):
                await self.executors[symbol].cancel_all()


async def run_bot(args: argparse.Namespace) -> None:
    load_env_file(args.env_file)
    if not (args.host and args.username and args.password):
        raise SystemExit("Missing host/username/password. Use .env or CLI flags.")

    config = BotConfig(
        order_size=args.order_size,
        max_units=args.max_units,
        max_gross_units=args.max_gross_units,
        force_market_orders=args.force_market_orders,
        invert_trade_direction=args.invert_trade_direction,
        cpi_min_surprise=args.cpi_min_surprise,
        cpi_weight=args.cpi_weight,
        cpi_decay_seconds=args.cpi_decay_seconds,
        fedspeak_min_abs_score=args.fedspeak_min_abs_score,
        fed_weight=args.fed_weight,
        fed_decay_seconds=args.fed_decay_seconds,
        fedspeak_use_template_scores=args.fedspeak_use_template_scores,
        fedspeak_score_map_path=args.fedspeak_score_map_path,
        event_history_horizon_seconds=args.event_history_horizon_seconds,
        base_prob_cut=args.base_prob_cut,
        base_prob_hold=args.base_prob_hold,
        base_prob_hike=args.base_prob_hike,
        pressure_scale=args.pressure_scale,
        hold_abs_pressure_weight=args.hold_abs_pressure_weight,
        pressure_clip=args.pressure_clip,
        base_model_weight=args.base_model_weight,
        max_model_weight=args.max_model_weight,
        signal_strength_at_max_model_weight=args.signal_strength_at_max_model_weight,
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
        max_cut_spread=args.max_cut_spread,
        max_hold_spread=args.max_hold_spread,
        max_hike_spread=args.max_hike_spread,
        max_component_age_seconds=args.max_component_age_seconds,
        stale_order_seconds=args.stale_order_seconds,
        min_trade_cooldown_seconds=args.min_trade_cooldown_seconds,
        resolution_flatten=args.resolution_flatten,
        resolution_cooldown_seconds=args.resolution_cooldown_seconds,
        refresh_interval_seconds=args.refresh_interval_seconds,
        status_interval_seconds=args.status_interval_seconds,
    )

    bot = RatesResolutionValueBot(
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
    parser = argparse.ArgumentParser(description="Always-on rates resolution value bot (R_CUT / R_HOLD / R_HIKE)")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--host", default=None)
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--log-dir", default="logs/rates-resolution-value")
    parser.add_argument("--duration", type=float, default=0.0, help="0 means run until Ctrl+C")
    parser.add_argument("--dry-run", action="store_true")

    parser.add_argument("--order-size", type=int, default=1)
    parser.add_argument("--max-units", type=int, default=3)
    parser.add_argument("--max-gross-units", type=int, default=6)
    parser.add_argument("--force-market-orders", action="store_true")
    parser.add_argument("--invert-trade-direction", dest="invert_trade_direction", action="store_true")
    parser.add_argument("--no-invert-trade-direction", dest="invert_trade_direction", action="store_false")
    parser.set_defaults(invert_trade_direction=False)

    parser.add_argument("--cpi-min-surprise", type=float, default=0.0002)
    parser.add_argument("--cpi-weight", type=float, default=0.1)
    parser.add_argument("--cpi-decay-seconds", type=float, default=240.0)
    parser.add_argument("--fedspeak-min-abs-score", type=float, default=20.0)
    parser.add_argument("--fed-weight", type=float, default=1.0)
    parser.add_argument("--fed-decay-seconds", type=float, default=180.0)
    parser.add_argument(
        "--fedspeak-score-map-path",
        default="research/artifacts/fedspeak_template_score_map.json",
        help="Path to learned FedSpeak template score map JSON.",
    )
    parser.add_argument("--fedspeak-use-template-scores", dest="fedspeak_use_template_scores", action="store_true")
    parser.add_argument("--no-fedspeak-use-template-scores", dest="fedspeak_use_template_scores", action="store_false")
    parser.set_defaults(fedspeak_use_template_scores=True)
    parser.add_argument("--event-history-horizon-seconds", type=float, default=1800.0)

    parser.add_argument("--base-prob-cut", type=float, default=7.0 / 26.0)
    parser.add_argument("--base-prob-hold", type=float, default=8.0 / 26.0)
    parser.add_argument("--base-prob-hike", type=float, default=11.0 / 26.0)
    parser.add_argument("--pressure-scale", type=float, default=0.35)
    parser.add_argument("--hold-abs-pressure-weight", type=float, default=1.25)
    parser.add_argument("--pressure-clip", type=float, default=12.0)
    parser.add_argument("--base-model-weight", type=float, default=0.0)
    parser.add_argument("--max-model-weight", type=float, default=0.85)
    parser.add_argument("--signal-strength-at-max-model-weight", type=float, default=12.0)

    parser.add_argument("--entry-edge-ticks", type=float, default=18.0)
    parser.add_argument("--exit-edge-ticks", type=float, default=8.0)
    parser.add_argument("--edge-per-extra-unit", type=float, default=12.0)

    parser.add_argument("--min-hold-seconds", type=float, default=3.0)
    parser.add_argument("--base-hold-seconds", type=float, default=25.0)
    parser.add_argument("--hold-seconds-per-entry-edge", type=float, default=0.60)
    parser.add_argument("--hold-edge-cap", type=float, default=40.0)
    parser.add_argument("--max-hold-seconds", type=float, default=120.0)
    parser.add_argument("--adverse-move-ticks", type=float, default=35.0)
    parser.add_argument("--take-profit-ticks", type=float, default=45.0)

    parser.add_argument("--max-cut-spread", type=int, default=14)
    parser.add_argument("--max-hold-spread", type=int, default=14)
    parser.add_argument("--max-hike-spread", type=int, default=14)
    parser.add_argument("--max-component-age-seconds", type=float, default=1.0)
    parser.add_argument("--stale-order-seconds", type=float, default=0.75)
    parser.add_argument("--min-trade-cooldown-seconds", type=float, default=1.0)

    parser.add_argument("--resolution-flatten", dest="resolution_flatten", action="store_true")
    parser.add_argument("--no-resolution-flatten", dest="resolution_flatten", action="store_false")
    parser.set_defaults(resolution_flatten=True)
    parser.add_argument("--resolution-cooldown-seconds", type=float, default=60.0)
    parser.add_argument("--refresh-interval-seconds", type=float, default=0.25)
    parser.add_argument("--status-interval-seconds", type=float, default=5.0)
    return parser.parse_args()


def _coalesce_arg(value: Optional[str], env_key: str) -> Optional[str]:
    return value if value is not None else __import__("os").environ.get(env_key)


def main() -> None:
    args = parse_args()
    load_env_file(args.env_file)
    args.host = _coalesce_arg(args.host, "UTC_HOST")
    args.username = _coalesce_arg(args.username, "UTC_USERNAME")
    args.password = _coalesce_arg(args.password, "UTC_PASSWORD")
    configure_strategy_logging(Path(args.log_dir), logger=LOG)
    write_run_metadata(Path(args.log_dir), args=vars(args), logger=LOG)
    asyncio.run(run_bot(args))


if __name__ == "__main__":
    main()
