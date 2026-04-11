from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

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


LOG = logging.getLogger("rates_cpi_delayed_fade")


@dataclass
class BotConfig:
    order_size: int = 1
    max_units: int = 1
    force_market_orders: bool = False

    cpi_min_surprise: float = 0.0
    reversal_checkpoint_seconds: float = 7.5
    entry_delay_seconds: float = 10.0
    exit_after_news_seconds: float = 60.0
    signal_window_seconds: float = 2.0

    min_entry_move_ticks: float = 80.0
    entry_move_ticks_per_extra_unit: float = 80.0
    max_concurrent_symbols: int = 3

    min_hold_seconds: float = 0.40
    adverse_move_ticks: float = 120.0
    take_profit_ticks: float = 120.0

    max_rate_spread: int = 14
    max_component_age_seconds: float = 1.00

    stale_order_seconds: float = 0.75
    min_trade_cooldown_seconds: float = 0.50

    avoid_resolution_crossing: bool = True
    resolution_tick: int = 4050
    ticks_per_second: float = 5.0
    resolution_safety_seconds: float = 5.0
    resolution_cooldown_seconds: float = 60.0

    refresh_interval_seconds: float = 0.20
    status_interval_seconds: float = 5.0

    def execution_config(self) -> TakerExecutionConfig:
        return TakerExecutionConfig(
            order_size=self.order_size,
            max_position=self.max_units,
            stale_order_seconds=self.stale_order_seconds,
            min_trade_cooldown_seconds=self.min_trade_cooldown_seconds,
            flatten_full_exit=True,
            force_market_orders=self.force_market_orders,
        )


@dataclass
class PendingCpiEvent:
    event_id: str
    set_at: float
    tick: Optional[int]
    actual: float
    forecast: float
    surprise: float
    pre_mids: dict[str, float]
    checkpoint_mids: dict[str, float] = field(default_factory=dict)
    checkpoint_recorded_at: Optional[float] = None
    evaluated: bool = False


class RatesCpiDelayedFadeBot(NotebookXChangeClient):
    RATE_SYMBOLS = ("R_CUT", "R_HOLD", "R_HIKE")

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

        self.latest_mids: dict[str, Optional[float]] = {s: None for s in self.RATE_SYMBOLS}
        self.mid_update_time: dict[str, float] = {s: float("-inf") for s in self.RATE_SYMBOLS}

        exec_cfg = config.execution_config()
        self.executors: dict[str, SingleSymbolTakerExecutor] = {
            s: SingleSymbolTakerExecutor(self, s, exec_cfg, LOG, dry_run=dry_run) for s in self.RATE_SYMBOLS
        }

        self.pending_cpi_events: list[PendingCpiEvent] = []
        self.entry_signals: dict[str, dict[str, Any]] = {}
        self.pending_entry_context: dict[str, dict[str, Any]] = {}
        self.active_trade_context: dict[str, dict[str, Any]] = {}

        self.suspend_until: float = float("-inf")
        self.market_resolved_at: float = float("-inf")
        self.last_cpi_at: float = float("-inf")

    def _best_prices(self, symbol: str) -> tuple[Optional[int], Optional[int], Optional[float]]:
        tob = self._top_of_book(symbol)
        return tob["best_bid_px"], tob["best_ask_px"], tob["mid_px"]

    def _symbol_state(self, symbol: str, now: float) -> Optional[dict[str, float]]:
        bid, ask, mid = self._best_prices(symbol)
        if None in (bid, ask, mid):
            return None
        if ask <= bid:
            return None
        if now - self.mid_update_time.get(symbol, float("-inf")) > self.config.max_component_age_seconds:
            return None
        return {
            "bid": float(bid),
            "ask": float(ask),
            "mid": float(mid),
            "spread": float(ask - bid),
            "age_seconds": now - self.mid_update_time[symbol],
        }

    def _quotes_ok_for_entry(self, state: dict[str, float]) -> bool:
        return state["spread"] <= self.config.max_rate_spread

    def _snapshot_rate_mids(self, now: float) -> dict[str, float]:
        mids: dict[str, float] = {}
        for symbol in self.RATE_SYMBOLS:
            state = self._symbol_state(symbol, now)
            if state is not None:
                mids[symbol] = float(state["mid"])
        return mids

    def _would_cross_resolution(self, tick: Optional[int]) -> bool:
        if not self.config.avoid_resolution_crossing:
            return False
        if tick is None:
            return False
        latest_safe_tick = self.config.resolution_tick - self.config.resolution_safety_seconds * self.config.ticks_per_second
        projected_exit_tick = float(tick) + self.config.exit_after_news_seconds * self.config.ticks_per_second
        return projected_exit_tick >= latest_safe_tick

    def _units_from_move(self, abs_move_ticks: float) -> int:
        base_units = max(1, int(self.config.order_size))
        if self.config.entry_move_ticks_per_extra_unit > 0:
            extra = int(max(0.0, abs_move_ticks - self.config.min_entry_move_ticks) // self.config.entry_move_ticks_per_extra_unit)
        else:
            extra = 0
        return max(1, min(self.config.max_units, base_units + extra))

    def _record_pending_cpi(self, news_release: dict, now: float) -> None:
        new_data = news_release.get("new_data", {}) or {}
        actual = new_data.get("actual")
        forecast = new_data.get("forecast")
        tick = news_release.get("tick")
        if not isinstance(actual, (int, float)) or not isinstance(forecast, (int, float)):
            return
        surprise = float(actual) - float(forecast)
        if abs(surprise) < self.config.cpi_min_surprise:
            LOG.info(
                "cpi_skip reason=small_surprise actual=%.6f forecast=%.6f surprise=%.6f min=%.6f tick=%s",
                float(actual),
                float(forecast),
                surprise,
                self.config.cpi_min_surprise,
                tick,
            )
            return
        if self._would_cross_resolution(tick if isinstance(tick, int) else None):
            LOG.info(
                "cpi_skip reason=would_cross_resolution tick=%s exit_after_news=%.2f resolution_tick=%s safety=%.2f",
                tick,
                self.config.exit_after_news_seconds,
                self.config.resolution_tick,
                self.config.resolution_safety_seconds,
            )
            return
        pre_mids = self._snapshot_rate_mids(now)
        if not pre_mids:
            LOG.info("cpi_skip reason=no_fresh_rate_mids tick=%s surprise=%.6f", tick, surprise)
            return
        event_id = f"cpi-{tick}-{int(time.time() * 1000)}"
        self.pending_cpi_events.append(
            PendingCpiEvent(
                event_id=event_id,
                set_at=now,
                tick=tick if isinstance(tick, int) else None,
                actual=float(actual),
                forecast=float(forecast),
                surprise=surprise,
                pre_mids=pre_mids,
            )
        )
        self.last_cpi_at = now
        self._write_event(
            "strategy_cpi_delayed_fade_watch",
            event_id=event_id,
            tick=tick,
            actual=float(actual),
            forecast=float(forecast),
            surprise=surprise,
            pre_mids=pre_mids,
            entry_delay_seconds=self.config.entry_delay_seconds,
            reversal_checkpoint_seconds=self.config.reversal_checkpoint_seconds,
            exit_after_news_seconds=self.config.exit_after_news_seconds,
        )
        LOG.info(
            "cpi_watch event_id=%s tick=%s surprise=%.6f pre_mids=%s",
            event_id,
            tick,
            surprise,
            {k: round(v, 2) for k, v in pre_mids.items()},
        )

    def _update_pending_cpi_events(self, now: float) -> None:
        keep: list[PendingCpiEvent] = []
        for ev in self.pending_cpi_events:
            age = now - ev.set_at
            if age > self.config.exit_after_news_seconds + self.config.signal_window_seconds + 2.0:
                continue
            if ev.checkpoint_recorded_at is None and age >= self.config.reversal_checkpoint_seconds:
                for symbol in ev.pre_mids:
                    state = self._symbol_state(symbol, now)
                    if state is not None:
                        ev.checkpoint_mids[symbol] = float(state["mid"])
                ev.checkpoint_recorded_at = now
                LOG.info(
                    "cpi_checkpoint event_id=%s age=%.3f checkpoint_mids=%s",
                    ev.event_id,
                    age,
                    {k: round(v, 2) for k, v in ev.checkpoint_mids.items()},
                )
            if not ev.evaluated and age >= self.config.entry_delay_seconds:
                ev.evaluated = True
                candidates = []
                for symbol, pre_mid in ev.pre_mids.items():
                    checkpoint_mid = ev.checkpoint_mids.get(symbol)
                    state = self._symbol_state(symbol, now)
                    if checkpoint_mid is None or state is None:
                        continue
                    if not self._quotes_ok_for_entry(state):
                        continue
                    entry_move = float(state["mid"]) - float(pre_mid)
                    checkpoint_move = float(checkpoint_mid) - float(pre_mid)
                    same_sign = entry_move * checkpoint_move > 0.0
                    reversal_started = same_sign and abs(entry_move) < abs(checkpoint_move)
                    if abs(entry_move) < self.config.min_entry_move_ticks or not reversal_started:
                        continue
                    direction = -1 if entry_move > 0 else 1
                    units = self._units_from_move(abs(entry_move))
                    signal = {
                        "event_id": ev.event_id,
                        "symbol": symbol,
                        "direction": direction,
                        "units": units,
                        "news_at": ev.set_at,
                        "created_at": now,
                        "expires_at": now + self.config.signal_window_seconds,
                        "target_exit_at": ev.set_at + self.config.exit_after_news_seconds,
                        "entry_move_ticks": entry_move,
                        "checkpoint_move_ticks": checkpoint_move,
                        "pre_mid": float(pre_mid),
                        "checkpoint_mid": float(checkpoint_mid),
                        "entry_mid": float(state["mid"]),
                        "spread": float(state["spread"]),
                        "tick": -1 if ev.tick is None else int(ev.tick),
                        "cpi_actual": ev.actual,
                        "cpi_forecast": ev.forecast,
                        "cpi_surprise": ev.surprise,
                        "signal_age_seconds": age,
                    }
                    candidates.append(signal)
                candidates.sort(key=lambda s: abs(float(s["entry_move_ticks"])), reverse=True)
                if self.config.max_concurrent_symbols > 0:
                    candidates = candidates[: self.config.max_concurrent_symbols]
                for signal_info in candidates:
                    symbol = str(signal_info["symbol"])
                    self.entry_signals[symbol] = signal_info
                    self._write_event("strategy_cpi_delayed_fade_signal", **signal_info)
                    LOG.info(
                        "entry_signal event_id=%s symbol=%s direction=%s units=%s move=%.2f checkpoint_move=%.2f spread=%.2f expires_in=%.2f",
                        signal_info["event_id"],
                        symbol,
                        signal_info["direction"],
                        signal_info["units"],
                        signal_info["entry_move_ticks"],
                        signal_info["checkpoint_move_ticks"],
                        signal_info["spread"],
                        self.config.signal_window_seconds,
                    )
                if not candidates:
                    LOG.info(
                        "cpi_no_signal event_id=%s age=%.3f reason=no_large_reversal pre_mids=%s checkpoint_mids=%s",
                        ev.event_id,
                        age,
                        {k: round(v, 2) for k, v in ev.pre_mids.items()},
                        {k: round(v, 2) for k, v in ev.checkpoint_mids.items()},
                    )
            if not ev.evaluated or age <= self.config.entry_delay_seconds + self.config.signal_window_seconds + 1.0:
                keep.append(ev)
        self.pending_cpi_events = keep

    def _active_signal(self, symbol: str, now: float) -> Optional[dict[str, Any]]:
        signal_info = self.entry_signals.get(symbol)
        if signal_info is None:
            return None
        if now >= self.suspend_until and now <= float(signal_info["expires_at"]):
            return signal_info
        self.entry_signals.pop(symbol, None)
        return None

    def _metadata(
        self,
        *,
        symbol: str,
        state: Optional[dict[str, float]],
        signal_info: Optional[dict[str, Any]],
        reason: str,
    ) -> dict[str, Any]:
        metadata: dict[str, Any] = {"reason_detail": reason}
        if state is not None:
            metadata.update(
                {
                    "mid": float(state["mid"]),
                    "spread": float(state["spread"]),
                    "quote_age_seconds": float(state["age_seconds"]),
                }
            )
        if signal_info is not None:
            for key, value in signal_info.items():
                if isinstance(value, (int, float, str)):
                    metadata[key] = value
        ctx = self.active_trade_context.get(symbol)
        if ctx is not None:
            for key, value in ctx.items():
                if isinstance(value, (int, float, str)):
                    metadata[f"active_{key}"] = value
        return metadata

    def _action_to_target(
        self,
        symbol: str,
        current: int,
        target: int,
        *,
        reason: str,
        metadata: dict[str, Any],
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
        return StrategyAction(kind=ActionType.EXIT, symbol=symbol, reason=f"{reason}_flip", metadata=dict(metadata))

    def _plan_symbol_action(self, symbol: str, now: float) -> Optional[StrategyAction]:
        executor = self.executors[symbol]
        current = int(self.positions.get(symbol, 0))
        state = self._symbol_state(symbol, now)

        if current == 0:
            if executor.active_order_id is None:
                self.active_trade_context.pop(symbol, None)
                pending_ctx = self.pending_entry_context.get(symbol)
                if pending_ctx is not None and now > float(pending_ctx.get("context_expires_at", float("-inf"))):
                    self.pending_entry_context.pop(symbol, None)
            signal_info = self._active_signal(symbol, now)
            if signal_info is None or state is None or not self._quotes_ok_for_entry(state):
                return None
            if now - executor.last_trade_time < self.config.min_trade_cooldown_seconds:
                return None
            target = int(signal_info["direction"]) * int(signal_info["units"])
            reason = "cpi_delayed_fade"
            metadata = self._metadata(symbol=symbol, state=state, signal_info=signal_info, reason=reason)
            self.pending_entry_context[symbol] = {
                "event_id": str(signal_info["event_id"]),
                "news_at": float(signal_info["news_at"]),
                "target_exit_at": float(signal_info["target_exit_at"]),
                "entry_move_ticks": float(signal_info["entry_move_ticks"]),
                "checkpoint_move_ticks": float(signal_info["checkpoint_move_ticks"]),
                "cpi_surprise": float(signal_info["cpi_surprise"]),
                "planned_direction": int(signal_info["direction"]),
                "planned_units": int(signal_info["units"]),
                "context_expires_at": now + max(5.0, self.config.stale_order_seconds + 2.0),
            }
            self.entry_signals.pop(symbol, None)
            return self._action_to_target(symbol, current, target, reason=reason, metadata=metadata)

        reason = "hold"
        target = current
        hold_time = executor.hold_time(now)
        move = None if state is None else executor.post_entry_move_ticks(float(state["mid"]))
        ctx = self.active_trade_context.get(symbol)
        if hold_time is not None and hold_time >= self.config.min_hold_seconds:
            if move is not None and move <= -self.config.adverse_move_ticks:
                target = 0
                reason = f"adverse_stop move={move:.2f}"
            elif move is not None and move >= self.config.take_profit_ticks:
                target = 0
                reason = f"take_profit move={move:.2f}"
            elif ctx is not None and now >= float(ctx.get("target_exit_at", float("inf"))):
                target = 0
                news_age = now - float(ctx.get("news_at", now))
                reason = f"time_exit news_age={news_age:.2f}"

        metadata = self._metadata(symbol=symbol, state=state, signal_info=None, reason=reason)
        if hold_time is not None:
            metadata["hold_time"] = hold_time
        if move is not None:
            metadata["move_ticks"] = move
        metadata["target_pos"] = target
        return self._action_to_target(symbol, current, target, reason=reason, metadata=metadata)

    async def _step(self, now: Optional[float] = None) -> None:
        if self.shutting_down:
            return
        now = time.monotonic() if now is None else now
        self._update_pending_cpi_events(now)
        for symbol in self.RATE_SYMBOLS:
            action = self._plan_symbol_action(symbol, now)
            await self.executors[symbol].step(action, now=now)

    def _find_executor_for_order(self, order_id: str) -> Optional[SingleSymbolTakerExecutor]:
        for symbol in self.RATE_SYMBOLS:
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
        if symbol in self.RATE_SYMBOLS:
            await self._step()

    async def bot_handle_news(self, news_release: dict):
        await super().bot_handle_news(news_release)
        now = time.monotonic()
        if now < self.suspend_until:
            return
        kind = str(news_release.get("kind", ""))
        new_data = news_release.get("new_data", {}) or {}
        if kind == "structured" and str(new_data.get("structured_subtype", "")) == "cpi_print":
            self._record_pending_cpi(news_release, now)
        await self._step(now)

    async def bot_handle_market_resolved(self, market_id: str, winning_symbol: str, tick: int):
        await super().bot_handle_market_resolved(market_id, winning_symbol, tick)
        now = time.monotonic()
        self.market_resolved_at = now
        self.suspend_until = max(self.suspend_until, now + self.config.resolution_cooldown_seconds)
        self.pending_cpi_events.clear()
        self.entry_signals.clear()
        for symbol in self.RATE_SYMBOLS:
            with contextlib.suppress(Exception):
                await self.executors[symbol].cancel_all()
        LOG.warning(
            "market_resolved market_id=%s winner=%s tick=%s; cleared pending signals and suspending entries for %.1fs",
            market_id,
            winning_symbol,
            tick,
            self.config.resolution_cooldown_seconds,
        )
        await self._step(now)

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int):
        prev = {s: int(self.positions.get(s, 0)) for s in self.RATE_SYMBOLS}
        await super().bot_handle_order_fill(order_id, qty, price)

        changed = [s for s in self.RATE_SYMBOLS if int(self.positions.get(s, 0)) != prev[s]]
        routed_symbol: Optional[str] = None
        if len(changed) == 1:
            routed_symbol = changed[0]
            self.executors[routed_symbol].on_fill(order_id, qty, price)
        else:
            ex = self._find_executor_for_order(order_id)
            if ex is not None:
                routed_symbol = ex.symbol
                ex.on_fill(order_id, qty, price)
            else:
                LOG.warning("fill routing fallback failed for order_id=%s qty=%s px=%s", order_id, qty, price)

        if routed_symbol is not None:
            prev_pos = prev[routed_symbol]
            new_pos = int(self.positions.get(routed_symbol, 0))
            if prev_pos == 0 and new_pos != 0 and routed_symbol in self.pending_entry_context:
                ctx = self.pending_entry_context.pop(routed_symbol)
                ctx["entry_fill_price"] = float(price)
                ctx["entry_fill_at"] = time.monotonic()
                self.active_trade_context[routed_symbol] = ctx
                LOG.info("active_trade_start symbol=%s context=%s", routed_symbol, ctx)
            elif new_pos == 0:
                self.active_trade_context.pop(routed_symbol, None)
                self.pending_entry_context.pop(routed_symbol, None)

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
            self.pending_entry_context.pop(ex.symbol, None)
            ex.on_order_rejected(order_id, reason)
        else:
            LOG.warning("order_rejected order_id=%s reason=%s (unrouted)", order_id, reason)

    async def status_loop(self) -> None:
        while True:
            now = time.monotonic()
            states = {symbol: self._symbol_state(symbol, now) for symbol in self.RATE_SYMBOLS}
            snap = self.snapshot()
            pnl = aggregate_executor_pnl(
                self.executors,
                {symbol: None if state is None else float(state["mid"]) for symbol, state in states.items()},
            )
            signals = {
                symbol: {
                    "direction": sig["direction"],
                    "units": sig["units"],
                    "move": round(float(sig["entry_move_ticks"]), 2),
                    "expires_in": round(float(sig["expires_at"]) - now, 3),
                }
                for symbol, sig in self.entry_signals.items()
                if now <= float(sig["expires_at"])
            }
            LOG.info(
                "status pnl=%.2f bot_pnl=%.2f bot_realized=%.2f cash=%s positions=%s mids=%s spreads=%s pending_cpi=%s signals=%s active=%s open_orders=%d",
                snap["estimated_pnl"],
                pnl["marked_pnl_ticks"],
                pnl["realized_pnl_ticks"],
                snap["cash"],
                {s: int(self.positions.get(s, 0)) for s in self.RATE_SYMBOLS},
                {s: None if states[s] is None else round(states[s]["mid"], 2) for s in self.RATE_SYMBOLS},
                {s: None if states[s] is None else round(states[s]["spread"], 2) for s in self.RATE_SYMBOLS},
                len(self.pending_cpi_events),
                signals,
                sorted(self.active_trade_context.keys()),
                len(snap["open_orders"]),
            )
            await asyncio.sleep(self.config.status_interval_seconds)

    async def refresh_loop(self) -> None:
        while True:
            await self._step()
            await asyncio.sleep(self.config.refresh_interval_seconds)

    async def shutdown(self) -> None:
        self.shutting_down = True
        for symbol in self.RATE_SYMBOLS:
            with contextlib.suppress(Exception):
                await self.executors[symbol].cancel_all()
        await asyncio.sleep(0.25)
        for symbol in self.RATE_SYMBOLS:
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
        cpi_min_surprise=args.cpi_min_surprise,
        reversal_checkpoint_seconds=args.reversal_checkpoint_seconds,
        entry_delay_seconds=args.entry_delay_seconds,
        exit_after_news_seconds=args.exit_after_news_seconds,
        signal_window_seconds=args.signal_window_seconds,
        min_entry_move_ticks=args.min_entry_move_ticks,
        entry_move_ticks_per_extra_unit=args.entry_move_ticks_per_extra_unit,
        max_concurrent_symbols=args.max_concurrent_symbols,
        min_hold_seconds=args.min_hold_seconds,
        adverse_move_ticks=args.adverse_move_ticks,
        take_profit_ticks=args.take_profit_ticks,
        max_rate_spread=args.max_rate_spread,
        max_component_age_seconds=args.max_component_age_seconds,
        stale_order_seconds=args.stale_order_seconds,
        min_trade_cooldown_seconds=args.min_trade_cooldown_seconds,
        avoid_resolution_crossing=args.avoid_resolution_crossing,
        resolution_tick=args.resolution_tick,
        ticks_per_second=args.ticks_per_second,
        resolution_safety_seconds=args.resolution_safety_seconds,
        resolution_cooldown_seconds=args.resolution_cooldown_seconds,
        refresh_interval_seconds=args.refresh_interval_seconds,
        status_interval_seconds=args.status_interval_seconds,
    )

    bot = RatesCpiDelayedFadeBot(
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

    for symbol in bot.RATE_SYMBOLS:
        bot.executors[symbol].note_existing_position(time.monotonic())

    inherited_orders = [
        order_id
        for order_id, order_info in bot.open_orders.items()
        if order_info[0].symbol in bot.RATE_SYMBOLS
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
    parser = argparse.ArgumentParser(description="CPI delayed fade bot for R_CUT / R_HOLD / R_HIKE")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--host", default=None)
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--log-dir", default="logs/rates-cpi-delayed-fade")
    parser.add_argument("--duration", type=float, default=0.0, help="0 means run until Ctrl+C")
    parser.add_argument("--dry-run", action="store_true")

    parser.add_argument("--order-size", type=int, default=1, help="Base units per qualifying symbol.")
    parser.add_argument("--max-units", type=int, default=1, help="Max absolute position per rate symbol.")
    parser.add_argument("--force-market-orders", action="store_true")

    parser.add_argument("--cpi-min-surprise", type=float, default=0.0)
    parser.add_argument("--reversal-checkpoint-seconds", type=float, default=7.5)
    parser.add_argument("--entry-delay-seconds", type=float, default=10.0)
    parser.add_argument("--exit-after-news-seconds", type=float, default=60.0)
    parser.add_argument("--signal-window-seconds", type=float, default=2.0)
    parser.add_argument("--min-entry-move-ticks", type=float, default=80.0)
    parser.add_argument("--entry-move-ticks-per-extra-unit", type=float, default=80.0)
    parser.add_argument("--max-concurrent-symbols", type=int, default=3)

    parser.add_argument("--min-hold-seconds", type=float, default=0.40)
    parser.add_argument("--adverse-move-ticks", type=float, default=120.0)
    parser.add_argument("--take-profit-ticks", type=float, default=120.0)

    parser.add_argument("--max-rate-spread", type=int, default=14)
    parser.add_argument("--max-component-age-seconds", type=float, default=1.0)
    parser.add_argument("--stale-order-seconds", type=float, default=0.75)
    parser.add_argument("--min-trade-cooldown-seconds", type=float, default=0.5)

    parser.add_argument("--avoid-resolution-crossing", dest="avoid_resolution_crossing", action="store_true")
    parser.add_argument("--allow-resolution-crossing", dest="avoid_resolution_crossing", action="store_false")
    parser.set_defaults(avoid_resolution_crossing=True)
    parser.add_argument("--resolution-tick", type=int, default=4050)
    parser.add_argument("--ticks-per-second", type=float, default=5.0)
    parser.add_argument("--resolution-safety-seconds", type=float, default=5.0)
    parser.add_argument("--resolution-cooldown-seconds", type=float, default=60.0)

    parser.add_argument("--refresh-interval-seconds", type=float, default=0.20)
    parser.add_argument("--status-interval-seconds", type=float, default=5.0)
    return parser.parse_args()


def _coalesce_arg(value: Optional[str], env_key: str) -> Optional[str]:
    return value if value is not None else os.environ.get(env_key)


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
