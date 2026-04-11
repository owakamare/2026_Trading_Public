from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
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
from case1_valuation import Case1Valuer  # noqa: E402


LOG = logging.getLogger("a_news_template")


@dataclass
class BotConfig:
    symbol: str = "A"
    initial_size: int = 1
    max_units: int = 5
    force_market_orders: bool = False

    signal_window_seconds: float = 2.0
    signal_strength_per_extra_unit: float = 2.0
    min_signal_replace_seconds: float = 0.15

    use_template_scores: bool = True
    template_score_map_path: str = "research/artifacts/company_news_template_map.json"
    template_min_abs_score: float = 3.0
    template_min_samples: int = 2
    template_min_hit_rate: float = 0.55
    template_trade_all_signals: bool = False
    template_proportional_sizing: bool = True
    template_score_at_max_units: float = 35.0

    use_keyword_fallback: bool = True
    keyword_min_abs_score: float = 1.0

    macro_overlap_block_seconds: float = 2.0
    earnings_overlap_block_seconds: float = 2.0

    min_value_edge: float = 1.0  # Ticks of edge required to enter/hold
    pe_ratio: float = 14.0
    initial_eps: float = 2.0
    price_baseline: float = 1100.0
    pe_multiplier: float = 10.7  # (From regression: 150 / 14.0 ≈ 10.7)
    auto_anchor: bool = True

    min_hold_seconds: float = 0.40
    base_hold_seconds: float = 0.90
    hold_seconds_per_entry_strength: float = 0.25
    hold_strength_cap: float = 20.0
    max_hold_seconds: float = 2.50
    max_hold_seconds_per_entry_strength: float = 0.15
    max_hold_seconds_cap: float = 5.0
    adverse_move_ticks: float = 10.0
    take_profit_ticks: float = 16.0

    max_symbol_spread: int = 20
    max_component_age_seconds: float = 1.00

    stale_order_seconds: float = 0.75
    min_trade_cooldown_seconds: float = 0.50

    resolution_flatten: bool = True
    resolution_cooldown_seconds: float = 60.0

    refresh_interval_seconds: float = 0.20
    status_interval_seconds: float = 5.0

    def execution_config(self) -> TakerExecutionConfig:
        return TakerExecutionConfig(
            order_size=self.initial_size,
            max_position=self.max_units,
            stale_order_seconds=self.stale_order_seconds,
            min_trade_cooldown_seconds=self.min_trade_cooldown_seconds,
            flatten_full_exit=False,
            force_market_orders=self.force_market_orders,
        )


class ANewsTemplateMicroBot(NotebookXChangeClient):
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

        self.symbol = config.symbol.upper()
        self.latest_mid: Optional[float] = None
        self.mid_update_time: float = float("-inf")

        exec_cfg = config.execution_config()
        self.executor = SingleSymbolTakerExecutor(self, self.symbol, exec_cfg, LOG, dry_run=dry_run)

        self.current_eps: float = config.initial_eps
        self.price_baseline: float = config.price_baseline
        self.fair_value: float = 0.0
        self.calibrated: bool = False

        self.signal_set_at: float = float("-inf")
        self.signal_direction: int = 0
        self.signal_strength: float = 0.0
        self.signal_source: str = ""
        self.signal_metadata: dict[str, float | str | int] = {}

        self.entry_strength: Optional[float] = None
        self.entry_source: Optional[str] = None

        self.suspend_until: float = float("-inf")
        self.market_resolved_at: float = float("-inf")

        self.last_cpi_event_at: float = float("-inf")
        self.last_fedspeak_event_at: float = float("-inf")
        self.last_earnings_event_at: float = float("-inf")

        self.template_scores: dict[str, float] = {}
        self.template_info: dict[str, dict[str, float | int | str]] = {}
        self._load_template_scores()

    def _best_prices(self) -> tuple[Optional[int], Optional[int], Optional[float]]:
        tob = self._top_of_book(self.symbol)
        return tob["best_bid_px"], tob["best_ask_px"], tob["mid_px"]

    def _state(self, now: float) -> Optional[dict[str, float]]:
        bid, ask, mid = self._best_prices()
        if None in (bid, ask, mid):
            return None
        if ask <= bid:
            return None
        if now - self.mid_update_time > self.config.max_component_age_seconds:
            return None
        return {
            "bid": float(bid),
            "ask": float(ask),
            "mid": float(mid),
            "spread": float(ask - bid),
        }

    def _quotes_ok_for_entry(self, state: dict[str, float]) -> bool:
        return state["spread"] <= self.config.max_symbol_spread

    def _keyword_score(self, text: str) -> float:
        s = text.lower()
        positive = (
            "strong",
            "surge",
            "improvement",
            "leading",
            "growth",
            "innovative",
            "all-time high",
            "awarded",
            "partnership",
            "recognition",
            "exceptional",
            "approval",
            "successfully",
            "embrace",
            "boost",
            "expansion",
        )
        negative = (
            "shrink",
            "delayed",
            "setback",
            "unsuccessful",
            "fail",
            "debt",
            "sours",
            "decline",
            "termination",
            "criticism",
            "violations",
            "hamper",
            "flat",
            "loss",
            "frustration",
            "abandoned",
            "loses",
            "eroding",
        )
        score = 0.0
        for token in positive:
            if token in s:
                score += 1.0
        for token in negative:
            if token in s:
                score -= 1.0
        return score

    def _load_template_scores(self) -> None:
        if not self.config.use_template_scores:
            self.template_scores = {}
            self.template_info = {}
            return

        path = Path(self.config.template_score_map_path)
        if not path.is_absolute():
            path = CASE1_DIR / path
        if not path.exists():
            LOG.warning("Template score map not found at %s; running keyword-only fallback.", path)
            self.template_scores = {}
            self.template_info = {}
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # pragma: no cover - defensive path
            LOG.warning("Failed reading template score map %s: %s; running keyword-only fallback.", path, exc)
            self.template_scores = {}
            self.template_info = {}
            return

        scores_raw = payload.get("scores", {})
        templates_raw = payload.get("templates", {})
        scores: dict[str, float] = {}
        info: dict[str, dict[str, float | int | str]] = {}

        if isinstance(templates_raw, dict):
            for k, v in templates_raw.items():
                if not isinstance(k, str) or not isinstance(v, dict):
                    continue
                score = v.get("score")
                if isinstance(score, (int, float)):
                    scores[k] = float(score)
                safe_meta: dict[str, float | int | str] = {}
                for mk in (
                    "n_preferred",
                    "n_all",
                    "n_clean",
                    "hit_rate_preferred",
                    "hit_rate_all",
                    "hit_rate_clean",
                    "score",
                    "score_source",
                    "macro_overlap_frac",
                ):
                    mv = v.get(mk)
                    if isinstance(mv, (int, float, str)):
                        safe_meta[mk] = mv
                info[k] = safe_meta

        if isinstance(scores_raw, dict):
            for k, v in scores_raw.items():
                if isinstance(k, str) and isinstance(v, (int, float)):
                    scores[k] = float(v)
                    info.setdefault(k, {})

        self.template_scores = scores
        self.template_info = info
        LOG.info(
            "Loaded company-news template map from %s templates=%d n_samples=%s",
            path,
            len(self.template_scores),
            payload.get("n_samples"),
        )

    def _set_signal(
        self,
        *,
        direction: int,
        strength: float,
        source: str,
        now: float,
        metadata: dict[str, float | str | int],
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

        if source == "news_template" and self.config.template_proportional_sizing and self.config.max_units > 1:
            # In trade-all mode, any non-zero template score should map to >= 1 unit.
            score_min = 0.0 if self.config.template_trade_all_signals else max(
                0.0, float(self.config.template_min_abs_score)
            )
            if strength < score_min:
                return 0
            score_at_max = float(self.config.template_score_at_max_units)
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

    def _sync_entry_state(self, active_signal: Optional[dict[str, float | int | str]]) -> None:
        pos = self.executor.current_position
        if pos != 0:
            if self.entry_strength is None and active_signal is not None:
                self.entry_strength = abs(float(active_signal["strength"]))
                self.entry_source = str(active_signal["source"])
        else:
            self.entry_strength = None
            self.entry_source = None

    def _position_hold_limit(self) -> float:
        if self.entry_strength is None:
            return self.config.max_hold_seconds
        s = min(abs(self.entry_strength), self.config.hold_strength_cap)
        hold_limit = self.config.base_hold_seconds + self.config.hold_seconds_per_entry_strength * s
        max_hold_dynamic = self.config.max_hold_seconds + self.config.max_hold_seconds_per_entry_strength * s
        if self.config.max_hold_seconds_cap > 0.0:
            max_hold_dynamic = min(max_hold_dynamic, self.config.max_hold_seconds_cap)
        max_hold_dynamic = max(self.config.min_hold_seconds, max_hold_dynamic)
        return max(self.config.min_hold_seconds, min(max_hold_dynamic, hold_limit))

    def _base_metadata(
        self,
        state: Optional[dict[str, float]],
        signal: Optional[dict[str, float | int | str]],
        signal_units: int,
    ) -> dict[str, float | int | str]:
        meta: dict[str, float | int | str] = {
            "pos": self.executor.current_position,
            "signal_units": signal_units,
        }
        if state is not None:
            meta.update(
                {
                    "mid": float(state["mid"]),
                    "bid": float(state["bid"]),
                    "ask": float(state["ask"]),
                    "spread": float(state["spread"]),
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
        if self.entry_strength is not None:
            meta["entry_strength"] = float(self.entry_strength)
        if self.entry_source is not None:
            meta["entry_source"] = str(self.entry_source)
        return meta

    def _action_to_target(
        self,
        current: int,
        target: int,
        *,
        reason: str,
        metadata: dict[str, float | int | str],
    ) -> Optional[StrategyAction]:
        if current == target:
            return None
        if target == 0:
            return StrategyAction(kind=ActionType.EXIT, symbol=self.symbol, reason=reason, metadata=dict(metadata))
        if current == 0:
            return StrategyAction(
                kind=ActionType.ENTER_LONG if target > 0 else ActionType.ENTER_SHORT,
                symbol=self.symbol,
                reason=reason,
                qty=abs(target),
                metadata=dict(metadata),
            )
        if current * target > 0:
            if abs(target) > abs(current):
                return StrategyAction(
                    kind=ActionType.ENTER_LONG if target > 0 else ActionType.ENTER_SHORT,
                    symbol=self.symbol,
                    reason=f"{reason}_scale_in",
                    qty=abs(target) - abs(current),
                    metadata=dict(metadata),
                )
            return StrategyAction(
                kind=ActionType.EXIT,
                symbol=self.symbol,
                reason=f"{reason}_reduce",
                metadata=dict(metadata),
            )
        return StrategyAction(
            kind=ActionType.EXIT,
            symbol=self.symbol,
            reason=f"{reason}_flip",
            metadata=dict(metadata),
        )

    def _plan_target(
        self,
        *,
        now: float,
        state: Optional[dict[str, float]],
        signal: Optional[dict[str, float | int | str]],
    ) -> tuple[int, str, dict[str, float | int | str]]:
        pos = self.executor.current_position
        hold_time = self.executor.hold_time(now)
        hold_limit = self._position_hold_limit()

        # 1. Update Valuation Ground Truth
        # P = Baseline + ESP * PE * Mult
        self.fair_value = Case1Valuer.value_stock_a(
            self.current_eps,
            baseline=self.price_baseline,
            pe_multiplier=self.config.pe_multiplier
        )

        # The signal now primarily comes from the delta between mid and fair_value
        val_target = 0
        if state is not None:
            mid = state["mid"]
            fv = self.fair_value
            edge = self.config.min_value_edge

            if mid < fv - edge:
                val_target = self.config.max_units
            elif mid > fv + edge:
                val_target = -self.config.max_units
            elif pos != 0:
                # Tighten exit condition: if we are within half the edge of FV, we've captured the move
                if abs(mid - fv) < edge * 0.5:
                    val_target = 0

        # Template/Keyword signal can still serve as a lead or auxiliary signal
        # but the Fair Value derived from structured earnings is the primary anchor.
        signal_units = 0
        if signal is not None and state is not None and self._quotes_ok_for_entry(state):
            signal_units = self._target_units_from_signal(signal)

        # Precedence: 1. Valuation, 2. Sentiment Signal (if we are flat)
        target = val_target
        reason = "value_target" if val_target != 0 else "value_flat"

        if target == 0 and signal_units != 0:
            target = signal_units
            reason = str(signal.get("source", "signal"))

        if pos != 0:
            # If we already have a position, decide whether to hold or exit
            if self.market_resolved_at > float("-inf") and self.config.resolution_flatten:
                target = 0
                reason = "market_resolved"
            elif target != 0 and target * pos < 0:
                target = 0
                reason = "signal_flip"
            
            # Adverse move/Take profit can still apply as hard stops
            move = None if state is None else self.executor.post_entry_move_ticks(float(state["mid"]))
            if (
                target != 0
                and hold_time is not None
                and hold_time >= self.config.min_hold_seconds
                and move is not None
                and move <= -self.config.adverse_move_ticks
            ):
                target = 0
                reason = f"adverse_stop move={move:.2f}"
            elif (
                target != 0
                and hold_time is not None
                and hold_time >= self.config.min_hold_seconds
                and move is not None
                and move >= self.config.take_profit_ticks
            ):
                target = 0
                reason = f"take_profit move={move:.2f}"
            elif target != 0 and hold_time is not None and hold_time >= hold_limit:
                # Time stop still applies for sentiment-driven entries
                if reason != "value_target":
                    target = 0
                    reason = f"time_stop hold={hold_time:.2f} limit={hold_limit:.2f}"

            metadata = self._base_metadata(state, signal, signal_units)
            metadata.update({
                "hold_limit": hold_limit,
                "has_inventory": 1,
                "fair_value": float(self.fair_value),
                "eps": float(self.current_eps),
            })
            if hold_time is not None:
                metadata["hold_time"] = hold_time
            if move is not None:
                metadata["move_ticks"] = move
            return target, reason, metadata

        metadata = self._base_metadata(state, signal, signal_units)
        metadata.update({
            "has_inventory": 0,
            "fair_value": float(self.fair_value),
            "eps": float(self.current_eps),
        })
        return target, reason, metadata

    async def _step(self, now: Optional[float] = None) -> None:
        if self.shutting_down:
            return
        now = time.monotonic() if now is None else now
        state = self._state(now)
        signal = self._active_signal(now)
        self._sync_entry_state(signal)
        target, reason, metadata = self._plan_target(now=now, state=state, signal=signal)
        current = self.executor.current_position
        action = self._action_to_target(
            current,
            target,
            reason=reason,
            metadata={**metadata, "target_pos": target},
        )
        await self.executor.step(action, now=now)
        self._sync_entry_state(signal)

    def _find_executor_for_order(self, order_id: str) -> Optional[SingleSymbolTakerExecutor]:
        ex = self.executor
        if ex.active_order_id == order_id:
            return ex
        if order_id in ex._known_orders:  # noqa: SLF001 - routing aid
            return ex
        return None

    async def bot_handle_book_update(self, symbol: str) -> None:
        await super().bot_handle_book_update(symbol)
        now = time.monotonic()
        if symbol != self.symbol:
            return
        mid = self._top_of_book(symbol).get("mid_px")
        if mid is not None:
            self.latest_mid = float(mid)
            self.mid_update_time = now
            if not self.calibrated and self.config.auto_anchor:
                # FV = Baseline + EPS0 * PE * Mult -> Baseline = FV - EPS0 * PE * Mult
                # Anchor Baseline such that current Mid == FairValue at start
                equity_val = self.config.initial_eps * self.config.pe_ratio * self.config.pe_multiplier
                self.price_baseline = self.latest_mid - equity_val
                self.calibrated = True
                LOG.info("CALIBRATION A_Baseline anchored to %.2f (mid=%.1f eps=%.1f)", 
                         self.price_baseline, self.latest_mid, self.config.initial_eps)
        await self._step(now)

    async def bot_handle_news(self, news_release: dict):
        await super().bot_handle_news(news_release)
        now = time.monotonic()
        kind = str(news_release.get("kind", ""))
        new_data = news_release.get("new_data", {}) or {}

        if kind == "structured":
            subtype = str(new_data.get("structured_subtype", ""))
            if subtype == "cpi_print":
                self.last_cpi_event_at = now
            elif subtype == "earnings":
                self.last_earnings_event_at = now
                new_eps = new_data.get("value")
                if isinstance(new_eps, (int, float)):
                    self.current_eps = float(new_eps)
                    self.fair_value = Case1Valuer.value_stock_a(
                        self.current_eps,
                        baseline=self.price_baseline,
                        pe_multiplier=self.config.pe_multiplier
                    )
                    LOG.info(
                        "earnings_update symbol=%s new_eps=%.4f new_fair_value=%.2f",
                        self.symbol,
                        self.current_eps,
                        self.fair_value,
                    )
            await self._step()
            return

        if kind != "unstructured":
            await self._step()
            return

        news_type = str(new_data.get("type", ""))
        if news_type == "FedSpeak":
            self.last_fedspeak_event_at = now
            await self._step()
            return

        if news_type != "News":
            await self._step()
            return

        content = str(new_data.get("content", "")).strip()
        if not content:
            await self._step()
            return

        overlap_reasons: list[str] = []
        if now - self.last_cpi_event_at <= self.config.macro_overlap_block_seconds:
            overlap_reasons.append("near_cpi")
        if now - self.last_fedspeak_event_at <= self.config.macro_overlap_block_seconds:
            overlap_reasons.append("near_fedspeak")
        if now - self.last_earnings_event_at <= self.config.earnings_overlap_block_seconds:
            overlap_reasons.append("near_earnings")
        if overlap_reasons:
            LOG.info(
                "skip_signal source=news_template reason=macro_overlap overlap=%s headline=%s",
                ",".join(overlap_reasons),
                content[:160],
            )
            await self._step()
            return

        template_hit = content in self.template_scores
        score: Optional[float] = None
        source = "news_keyword"
        metadata: dict[str, float | str | int] = {"headline": content[:160]}

        if self.config.use_template_scores and template_hit:
            info = self.template_info.get(content, {})
            raw_score = float(self.template_scores[content])
            n = float(info.get("n_preferred", info.get("n_all", 0.0)))
            hit_up = float(info.get("hit_rate_preferred", info.get("hit_rate_all", 0.5)))
            hit_directional = hit_up if raw_score > 0.0 else (1.0 - hit_up)
            metadata.update(
                {
                    "template_hit": 1,
                    "template_n": n,
                    "template_hit_rate_up": hit_up,
                    "template_hit_rate_directional": hit_directional,
                    "template_score": raw_score,
                    "template_score_source": str(info.get("score_source", "unknown")),
                }
            )
            if self.config.template_trade_all_signals:
                if raw_score == 0.0:
                    LOG.info(
                        "skip_signal source=news_template reason=zero_score headline=%s",
                        content[:160],
                    )
                else:
                    score = raw_score
                    source = "news_template"
            elif n < float(self.config.template_min_samples):
                LOG.info(
                    "skip_signal source=news_template reason=low_samples n=%.1f min=%s headline=%s",
                    n,
                    self.config.template_min_samples,
                    content[:160],
                )
            elif hit_directional < float(self.config.template_min_hit_rate):
                LOG.info(
                    "skip_signal source=news_template reason=low_hit_rate hit_dir=%.3f min=%.3f headline=%s",
                    hit_directional,
                    self.config.template_min_hit_rate,
                    content[:160],
                )
            elif abs(raw_score) < float(self.config.template_min_abs_score):
                LOG.info(
                    "skip_signal source=news_template reason=low_abs_score score=%.3f min=%.3f headline=%s",
                    raw_score,
                    self.config.template_min_abs_score,
                    content[:160],
                )
            else:
                score = raw_score
                source = "news_template"
        elif self.config.use_template_scores:
            metadata["template_hit"] = 0

        if score is None and self.config.use_keyword_fallback and (not template_hit):
            fallback = self._keyword_score(content)
            metadata["keyword_score"] = float(fallback)
            if abs(fallback) >= float(self.config.keyword_min_abs_score):
                score = fallback
                source = "news_keyword"
            else:
                LOG.info(
                    "skip_signal source=news_keyword reason=low_abs_score score=%.3f min=%.3f headline=%s",
                    fallback,
                    self.config.keyword_min_abs_score,
                    content[:160],
                )

        if score is not None and score != 0.0:
            direction = 1 if score > 0.0 else -1
            self._set_signal(
                direction=direction,
                strength=abs(float(score)),
                source=source,
                now=now,
                metadata=metadata,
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
        prev = int(self.positions.get(self.symbol, 0))
        await super().bot_handle_order_fill(order_id, qty, price)
        if int(self.positions.get(self.symbol, 0)) != prev:
            self.executor.on_fill(order_id, qty, price)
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
            signal = self._active_signal(now)
            hold_time = self.executor.hold_time(now)
            move = None if state is None else self.executor.post_entry_move_ticks(float(state["mid"]))
            snap = self.snapshot()
            pnl = aggregate_executor_pnl(
                {self.symbol: self.executor},
                {self.symbol: None if state is None else float(state["mid"])},
            )
            LOG.info(
                "status pnl=%.2f bot_pnl=%.2f bot_realized=%.2f cash=%s pos=%s mid=%s fv=%s spread=%s signal=%s hold=%s move=%s open_orders=%d",
                snap["estimated_pnl"],
                pnl["marked_pnl_ticks"],
                pnl["realized_pnl_ticks"],
                snap["cash"],
                int(self.positions.get(self.symbol, 0)),
                None if state is None else round(state["mid"], 2),
                round(self.fair_value, 2),
                None if state is None else round(state["spread"], 2),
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
        with contextlib.suppress(Exception):
            await self.executor.cancel_all()
        await asyncio.sleep(0.25)
        with contextlib.suppress(Exception):
            await self.executor.cancel_all()


async def run_bot(args: argparse.Namespace) -> None:
    load_env_file(args.env_file)
    if not (args.host and args.username and args.password):
        raise SystemExit("Missing host/username/password. Use .env or CLI flags.")

    config = BotConfig(
        symbol=args.symbol,
        initial_size=args.initial_size,
        max_units=args.max_units,
        force_market_orders=args.force_market_orders,
        signal_window_seconds=args.signal_window_seconds,
        signal_strength_per_extra_unit=args.signal_strength_per_extra_unit,
        min_signal_replace_seconds=args.min_signal_replace_seconds,
        use_template_scores=args.use_template_scores,
        template_score_map_path=args.template_score_map_path,
        template_min_abs_score=args.template_min_abs_score,
        template_min_samples=args.template_min_samples,
        template_min_hit_rate=args.template_min_hit_rate,
        template_trade_all_signals=args.template_trade_all_signals,
        template_proportional_sizing=args.template_proportional_sizing,
        template_score_at_max_units=args.template_score_at_max_units,
        use_keyword_fallback=args.use_keyword_fallback,
        keyword_min_abs_score=args.keyword_min_abs_score,
        macro_overlap_block_seconds=args.macro_overlap_block_seconds,
        earnings_overlap_block_seconds=args.earnings_overlap_block_seconds,
        min_hold_seconds=args.min_hold_seconds,
        base_hold_seconds=args.base_hold_seconds,
        hold_seconds_per_entry_strength=args.hold_seconds_per_entry_strength,
        hold_strength_cap=args.hold_strength_cap,
        max_hold_seconds=args.max_hold_seconds,
        max_hold_seconds_per_entry_strength=args.max_hold_seconds_per_entry_strength,
        max_hold_seconds_cap=args.max_hold_seconds_cap,
        adverse_move_ticks=args.adverse_move_ticks,
        take_profit_ticks=args.take_profit_ticks,
        max_symbol_spread=args.max_symbol_spread,
        max_component_age_seconds=args.max_component_age_seconds,
        stale_order_seconds=args.stale_order_seconds,
        min_trade_cooldown_seconds=args.min_trade_cooldown_seconds,
        resolution_flatten=args.resolution_flatten,
        resolution_cooldown_seconds=args.resolution_cooldown_seconds,
        refresh_interval_seconds=args.refresh_interval_seconds,
        status_interval_seconds=args.status_interval_seconds,
        min_value_edge=args.min_value_edge,
        pe_ratio=args.pe_ratio,
        initial_eps=args.initial_eps,
        price_baseline=args.price_baseline,
        pe_multiplier=args.pe_multiplier,
        auto_anchor=args.auto_anchor,
    )

    bot = ANewsTemplateMicroBot(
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

    bot.executor.note_existing_position(time.monotonic())
    inherited_orders = [
        order_id
        for order_id, order_info in bot.open_orders.items()
        if order_info[0].symbol == bot.symbol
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
    parser = argparse.ArgumentParser(description="Template-driven company News micro bot (default symbol: A)")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--host", default=None)
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--log-dir", default="logs/a-news-template-micro")
    parser.add_argument("--duration", type=float, default=0.0, help="0 means run until Ctrl+C")
    parser.add_argument("--dry-run", action="store_true")

    parser.add_argument("--symbol", default="A")
    parser.add_argument("--initial-size", type=int, default=1)
    parser.add_argument("--max-units", type=int, default=5)
    parser.add_argument("--force-market-orders", action="store_true")

    parser.add_argument("--signal-window-seconds", type=float, default=2.0)
    parser.add_argument("--signal-strength-per-extra-unit", type=float, default=2.0)
    parser.add_argument("--min-signal-replace-seconds", type=float, default=0.15)

    parser.add_argument("--use-template-scores", dest="use_template_scores", action="store_true")
    parser.add_argument("--no-use-template-scores", dest="use_template_scores", action="store_false")
    parser.set_defaults(use_template_scores=True)
    parser.add_argument(
        "--template-score-map-path",
        default="research/artifacts/company_news_template_map.json",
        help="Path to learned company-news template score map JSON.",
    )
    parser.add_argument("--template-min-abs-score", type=float, default=3.0)
    parser.add_argument("--template-min-samples", type=int, default=2)
    parser.add_argument("--template-min-hit-rate", type=float, default=0.55)
    parser.add_argument("--template-trade-all-signals", dest="template_trade_all_signals", action="store_true")
    parser.add_argument("--no-template-trade-all-signals", dest="template_trade_all_signals", action="store_false")
    parser.set_defaults(template_trade_all_signals=False)
    parser.add_argument("--template-proportional-sizing", dest="template_proportional_sizing", action="store_true")
    parser.add_argument("--no-template-proportional-sizing", dest="template_proportional_sizing", action="store_false")
    parser.set_defaults(template_proportional_sizing=True)
    parser.add_argument("--template-score-at-max-units", type=float, default=35.0)

    parser.add_argument("--use-keyword-fallback", dest="use_keyword_fallback", action="store_true")
    parser.add_argument("--no-use-keyword-fallback", dest="use_keyword_fallback", action="store_false")
    parser.set_defaults(use_keyword_fallback=True)
    parser.add_argument("--keyword-min-abs-score", type=float, default=1.0)

    parser.add_argument("--macro-overlap-block-seconds", type=float, default=2.0)
    parser.add_argument("--earnings-overlap-block-seconds", type=float, default=2.0)

    parser.add_argument("--min-hold-seconds", type=float, default=0.40)
    parser.add_argument("--base-hold-seconds", type=float, default=0.90)
    parser.add_argument("--hold-seconds-per-entry-strength", type=float, default=0.25)
    parser.add_argument("--hold-strength-cap", type=float, default=20.0)
    parser.add_argument("--max-hold-seconds", type=float, default=2.5)
    parser.add_argument("--max-hold-seconds-per-entry-strength", type=float, default=0.15)
    parser.add_argument("--max-hold-seconds-cap", type=float, default=5.0)
    parser.add_argument("--adverse-move-ticks", type=float, default=10.0)
    parser.add_argument("--take-profit-ticks", type=float, default=16.0)

    parser.add_argument("--max-symbol-spread", type=int, default=20)
    parser.add_argument("--max-component-age-seconds", type=float, default=1.0)
    parser.add_argument("--stale-order-seconds", type=float, default=0.75)
    parser.add_argument("--min-trade-cooldown-seconds", type=float, default=0.5)

    parser.add_argument("--resolution-flatten", dest="resolution_flatten", action="store_true")
    parser.add_argument("--no-resolution-flatten", dest="resolution_flatten", action="store_false")
    parser.set_defaults(resolution_flatten=True)
    parser.add_argument("--resolution-cooldown-seconds", type=float, default=60.0)
    parser.add_argument("--refresh-interval-seconds", type=float, default=0.20)
    parser.add_argument("--status-interval-seconds", type=float, default=5.0)

    parser.add_argument("--min-value-edge", type=float, default=1.0)
    parser.add_argument("--pe-ratio", type=float, default=14.0)
    parser.add_argument("--initial-eps", type=float, default=2.0)
    parser.add_argument("--price-baseline", type=float, default=1100.0)
    parser.add_argument("--pe-multiplier", type=float, default=10.7)
    parser.add_argument("--auto-anchor", dest="auto_anchor", action="store_true")
    parser.add_argument("--no-auto-anchor", dest="auto_anchor", action="store_false")
    parser.set_defaults(auto_anchor=True)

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
