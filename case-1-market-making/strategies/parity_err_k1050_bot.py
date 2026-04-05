from __future__ import annotations

import argparse
import asyncio
import contextlib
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


LOG = logging.getLogger("parity_err_k1050")


@dataclass
class BotConfig:
    order_size: int = 1
    max_units: int = 2
    force_market_orders: bool = False
    strike: float = 1050.0
    entry_signal: str = "mid_error"
    entry_error_abs: float = 4.0
    entry_error_spread_mult: float = 0.08
    entry_error_per_extra_unit: float = 3.0
    exit_error_abs: float = 0.5
    min_hold_seconds: float = 1.0
    base_hold_seconds: float = 2.5
    hold_seconds_per_entry_error: float = 0.45
    hold_error_cap: float = 8.0
    max_hold_seconds: float = 6.0
    adverse_move_ticks: float = 4.0
    take_profit_ticks: float = 6.0
    max_b_spread: int = 7
    max_option_spread: int = 6
    max_total_spread: int = 16
    require_directional_bound_gap: bool = True
    min_directional_bound_gap: float = 0.0
    entry_completion_timeout_seconds: float = 1.25
    max_component_age_seconds: float = 0.90
    min_trade_cooldown_seconds: float = 1.0
    stale_order_seconds: float = 0.50
    news_cooldown_seconds: float = 2.0
    earnings_cooldown_seconds: float = 6.0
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


class ParityErrK1050Bot(NotebookXChangeClient):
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

        strike_int = int(round(self.config.strike))
        if abs(self.config.strike - float(strike_int)) > 1e-9:
            raise ValueError(f"strike must map to an integer option symbol, got {self.config.strike}")
        self.symbol_b = "B"
        self.symbol_call = f"B_C_{strike_int}"
        self.symbol_put = f"B_P_{strike_int}"
        self.strategy_tag = f"parity_err_k{strike_int}"
        self.leg_symbols = (self.symbol_b, self.symbol_call, self.symbol_put)
        self.latest_mids: dict[str, Optional[float]] = {s: None for s in self.leg_symbols}
        self.mid_update_time: dict[str, float] = {s: float("-inf") for s in self.leg_symbols}
        self.suspend_until: float = float("-inf")

        exec_cfg = config.execution_config()
        self.executors: dict[str, SingleSymbolTakerExecutor] = {
            s: SingleSymbolTakerExecutor(self, s, exec_cfg, LOG, dry_run=dry_run) for s in self.leg_symbols
        }

        self.inventory_opened_at: Optional[float] = None
        self.entry_error: Optional[float] = None
        self.entry_signal_value: Optional[float] = None
        self.desired_units: int = 0
        self.phase: str = "flat"
        self.phase_started_at: float = time.monotonic()
        self.entry_started_at: Optional[float] = None

    def _best_prices(self, symbol: str) -> tuple[Optional[int], Optional[int], Optional[float]]:
        tob = self._top_of_book(symbol)
        return tob["best_bid_px"], tob["best_ask_px"], tob["mid_px"]

    def _components_are_fresh(self, now: float) -> bool:
        for symbol in self.leg_symbols:
            if self.latest_mids[symbol] is None:
                return False
            age = now - self.mid_update_time[symbol]
            if age > self.config.max_component_age_seconds:
                return False
        return True

    def _parity_state(self, now: float) -> Optional[dict[str, float]]:
        if not self._components_are_fresh(now):
            return None

        b_bid, b_ask, b_mid = self._best_prices(self.symbol_b)
        c_bid, c_ask, c_mid = self._best_prices(self.symbol_call)
        p_bid, p_ask, p_mid = self._best_prices(self.symbol_put)
        if None in (b_bid, b_ask, b_mid, c_bid, c_ask, c_mid, p_bid, p_ask, p_mid):
            return None
        if b_ask <= b_bid or c_ask <= c_bid or p_ask <= p_bid:
            return None

        err = float(c_mid) - float(p_mid) - (float(b_mid) - self.config.strike)
        short_bound_gap = float(c_bid) - float(p_ask) - (float(b_ask) - self.config.strike)
        long_bound_gap = (float(b_bid) - self.config.strike) - (float(c_ask) - float(p_bid))
        bound_skew = short_bound_gap - long_bound_gap
        return {
            "error": err,
            "short_bound_gap": short_bound_gap,
            "long_bound_gap": long_bound_gap,
            "bound_skew": bound_skew,
            "b_mid": float(b_mid),
            "call_mid": float(c_mid),
            "put_mid": float(p_mid),
            "b_spread": float(b_ask - b_bid),
            "call_spread": float(c_ask - c_bid),
            "put_spread": float(p_ask - p_bid),
            "total_spread": float((b_ask - b_bid) + (c_ask - c_bid) + (p_ask - p_bid)),
        }

    def _positions(self) -> dict[str, int]:
        return {s: int(self.positions.get(s, 0)) for s in self.leg_symbols}

    def _has_inventory(self) -> bool:
        return any(self.positions.get(s, 0) != 0 for s in self.leg_symbols)

    def _set_phase(self, phase: str, now: float) -> None:
        if phase == self.phase:
            return
        self.phase = phase
        self.phase_started_at = now

    def _complete_units(self) -> Optional[int]:
        pos = self._positions()
        u_b = pos[self.symbol_b]
        u_c = -pos[self.symbol_call]
        u_p = pos[self.symbol_put]
        if u_b == u_c == u_p:
            return int(u_b)
        return None

    def _leg_imbalance(self, units: int) -> int:
        targets = self._leg_targets_from_units(units)
        pos = self._positions()
        return sum(abs(pos[symbol] - targets[symbol]) for symbol in self.leg_symbols)

    def _current_units_estimate(self) -> int:
        pos = self._positions()
        # One "unit" targets: +B, -Call, +Put.
        u_b = pos[self.symbol_b]
        u_c = -pos[self.symbol_call]
        u_p = pos[self.symbol_put]
        if u_b == u_c == u_p:
            return int(u_b)
        # Use rounded average when legs are mildly imbalanced.
        return int(round((u_b + u_c + u_p) / 3.0))

    def _signal_value(self, state: dict[str, float]) -> float:
        if self.config.entry_signal == "bound_skew":
            return float(state["bound_skew"])
        return float(state["error"])

    def _required_entry_abs(self, state: dict[str, float]) -> float:
        return self.config.entry_error_abs + self.config.entry_error_spread_mult * float(state["total_spread"])

    def _target_units(self, signal_value: float, state: dict[str, float]) -> int:
        required_abs = self._required_entry_abs(state)
        abs_sig = abs(signal_value)
        if abs_sig < required_abs:
            return 0
        units = 1
        if self.config.max_units > 1 and self.config.entry_error_per_extra_unit > 0:
            extra = abs_sig - required_abs
            units += int(max(0.0, extra) // self.config.entry_error_per_extra_unit)
        units = min(self.config.max_units, units)
        return units if signal_value > 0 else -units

    def _leg_targets_from_units(self, units: int) -> dict[str, int]:
        return {
            self.symbol_b: units,
            self.symbol_call: -units,
            self.symbol_put: units,
        }

    def _position_hold_limit(self) -> float:
        if self.entry_error is None:
            return self.config.max_hold_seconds
        err_for_sizing = min(abs(self.entry_error), self.config.hold_error_cap)
        hold_limit = self.config.base_hold_seconds + self.config.hold_seconds_per_entry_error * err_for_sizing
        return max(self.config.min_hold_seconds, min(self.config.max_hold_seconds, hold_limit))

    def _directional_bound_gap(self, target_units: int, state: dict[str, float]) -> float:
        return float(state["short_bound_gap"] if target_units > 0 else state["long_bound_gap"])

    def _entry_directional_gate_ok(self, target_units: int, state: Optional[dict[str, float]]) -> bool:
        if target_units == 0:
            return True
        if state is None:
            return False
        if not self.config.require_directional_bound_gap:
            return True
        return self._directional_bound_gap(target_units, state) >= self.config.min_directional_bound_gap

    def _signal_quality_ok_for_entry(self, state: dict[str, float]) -> bool:
        return (
            state["b_spread"] <= self.config.max_b_spread
            and state["call_spread"] <= self.config.max_option_spread
            and state["put_spread"] <= self.config.max_option_spread
            and state["total_spread"] <= self.config.max_total_spread
        )

    def _maybe_update_inventory_timers(self, now: float, state: Optional[dict[str, float]]) -> None:
        complete_units = self._complete_units()
        has_inventory = self._has_inventory()
        if complete_units is not None and complete_units != 0 and self.inventory_opened_at is None:
            self.inventory_opened_at = now
            if state is not None:
                self.entry_error = float(state["error"])
                self.entry_signal_value = self._signal_value(state)
        elif not has_inventory:
            self.inventory_opened_at = None
            self.entry_error = None
            self.entry_signal_value = None

    def _signal_move_proxy(self, current_signal: float, units: int) -> Optional[float]:
        if units == 0:
            return None
        reference = self.entry_signal_value if self.entry_signal_value is not None else self.entry_error
        if reference is None:
            return None
        sign = 1.0 if units > 0 else -1.0
        # Positive when signal moved in favor of current units.
        return -sign * (current_signal - reference)

    def _base_metadata(self, state: Optional[dict[str, float]], units: int, signal_units: int) -> dict[str, float | int | str]:
        metadata: dict[str, float | int | str] = {
            "units": units,
            "signal_units": signal_units,
            "desired_units": int(self.desired_units),
            "phase": self.phase,
        }
        if self.entry_error is not None:
            metadata["entry_error"] = float(self.entry_error)
        if self.entry_signal_value is not None:
            metadata["entry_signal"] = float(self.entry_signal_value)
        if state is not None:
            metadata.update(
                {
                    "signal_value": self._signal_value(state),
                    "error": float(state["error"]),
                    "short_bound_gap": float(state["short_bound_gap"]),
                    "long_bound_gap": float(state["long_bound_gap"]),
                    "bound_skew": float(state["bound_skew"]),
                    "b_mid": float(state["b_mid"]),
                    "call_mid": float(state["call_mid"]),
                    "put_mid": float(state["put_mid"]),
                    "b_spread": float(state["b_spread"]),
                    "call_spread": float(state["call_spread"]),
                    "put_spread": float(state["put_spread"]),
                    "total_spread": float(state["total_spread"]),
                }
            )
        return metadata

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
            return StrategyAction(
                kind=ActionType.EXIT,
                symbol=symbol,
                reason=reason,
                metadata=dict(metadata),
            )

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

    def _plan_target_units(self, now: float, state: Optional[dict[str, float]]) -> tuple[int, str, dict[str, float | int | str]]:
        complete_units = self._complete_units()
        units = 0 if complete_units is None else int(complete_units)
        hold_time = None if self.inventory_opened_at is None else now - self.inventory_opened_at
        hold_limit = self._position_hold_limit()

        signal_units = 0
        signal_value = None
        required_entry_abs = None
        if state is not None:
            signal_value = self._signal_value(state)
            required_entry_abs = self._required_entry_abs(state)
            signal_units = self._target_units(signal_value, state)

        has_inventory = self._has_inventory()
        reason = "flat_wait"
        target_units = 0

        if not has_inventory:
            self.desired_units = 0
            self.entry_started_at = None
            self._set_phase("flat", now)
            if now >= self.suspend_until and state is not None and self._signal_quality_ok_for_entry(state):
                if signal_units != 0 and self._entry_directional_gate_ok(signal_units, state):
                    self.desired_units = signal_units
                    self.entry_started_at = now
                    self._set_phase("entering", now)
                    target_units = signal_units
                    reason = self.strategy_tag
                else:
                    reason = "edge_gate"
            metadata = self._base_metadata(state, units, signal_units)
            if required_entry_abs is not None:
                metadata["required_entry_abs"] = required_entry_abs
            if state is not None and signal_units != 0:
                metadata["directional_bound_gap"] = self._directional_bound_gap(signal_units, state)
            metadata["complete_units"] = units
            metadata["has_inventory"] = 0
            return target_units, reason, metadata

        if complete_units is None:
            if self.desired_units != 0:
                if self.entry_started_at is None:
                    self.entry_started_at = now
                elapsed = now - self.entry_started_at
                if elapsed >= self.config.entry_completion_timeout_seconds:
                    self.desired_units = 0
                    self.entry_started_at = None
                    self._set_phase("exiting", now)
                    reason = f"entry_timeout_flatten hold={elapsed:.2f}"
                    target_units = 0
                else:
                    self._set_phase("entering", now)
                    reason = "entry_repair"
                    target_units = self.desired_units
            else:
                self._set_phase("exiting", now)
                reason = "exit_repair"
                target_units = 0
            metadata = self._base_metadata(state, 0, signal_units)
            metadata["hold_limit"] = hold_limit
            if hold_time is not None:
                metadata["hold_time"] = hold_time
            if required_entry_abs is not None:
                metadata["required_entry_abs"] = required_entry_abs
            metadata["leg_imbalance"] = self._leg_imbalance(self.desired_units)
            metadata["complete_units"] = 0
            metadata["has_inventory"] = 1
            return target_units, reason, metadata

        if self.desired_units == 0:
            self.desired_units = units
        self.entry_started_at = None
        self._set_phase("open", now)
        target_units = units
        reason = "hold"
        if state is not None and abs(float(state["error"])) <= self.config.exit_error_abs:
            reason = "parity_closed"
            target_units = 0
        else:
            move = None if state is None or signal_value is None else self._signal_move_proxy(signal_value, units)
            if (
                hold_time is not None
                and hold_time >= self.config.min_hold_seconds
                and move is not None
                and move <= -self.config.adverse_move_ticks
            ):
                reason = f"adverse_stop move={move:.2f}"
                target_units = 0
            elif (
                hold_time is not None
                and hold_time >= self.config.min_hold_seconds
                and move is not None
                and move >= self.config.take_profit_ticks
            ):
                reason = f"take_profit move={move:.2f}"
                target_units = 0
            elif hold_time is not None and hold_time >= hold_limit:
                reason = f"time_stop hold={hold_time:.2f} limit={hold_limit:.2f}"
                target_units = 0
            elif (
                signal_units != 0
                and signal_units * units > 0
                and abs(signal_units) > abs(units)
                and self._entry_directional_gate_ok(signal_units, state)
            ):
                reason = "parity_scale_in"
                target_units = signal_units

        if target_units == 0:
            self.desired_units = 0
            self._set_phase("exiting", now)
        elif target_units != units:
            self.desired_units = target_units
            self.entry_started_at = now
            self._set_phase("entering", now)
        else:
            self.desired_units = units

        metadata = self._base_metadata(state, units, signal_units)
        metadata["hold_limit"] = hold_limit
        if hold_time is not None:
            metadata["hold_time"] = hold_time
        if required_entry_abs is not None:
            metadata["required_entry_abs"] = required_entry_abs
        if state is not None and target_units != 0:
            metadata["directional_bound_gap"] = self._directional_bound_gap(target_units, state)
        metadata["complete_units"] = units
        metadata["has_inventory"] = 1
        return target_units, reason, metadata

    async def _step(self, now: Optional[float] = None) -> None:
        if self.shutting_down:
            return
        now = time.monotonic() if now is None else now
        state = self._parity_state(now)
        self._maybe_update_inventory_timers(now, state)

        target_units, reason, metadata = self._plan_target_units(now, state)
        leg_targets = self._leg_targets_from_units(target_units)
        positions = self._positions()

        actions: dict[str, Optional[StrategyAction]] = {}
        for symbol in self.leg_symbols:
            actions[symbol] = self._action_to_target(
                symbol,
                positions[symbol],
                leg_targets[symbol],
                reason=reason,
                metadata={**metadata, "target_units": target_units, "target_pos": leg_targets[symbol]},
            )

        for symbol in self.leg_symbols:
            await self.executors[symbol].step(actions[symbol], now=now)

        # If we just completed the basket, initialize reference error now.
        completed_units = self._complete_units()
        if completed_units is not None and completed_units != 0 and self.entry_error is None and state is not None:
            self.entry_error = float(state["error"])
            self.entry_signal_value = self._signal_value(state)
            if self.inventory_opened_at is None:
                self.inventory_opened_at = now

    def _find_executor_for_order(self, order_id: str) -> Optional[SingleSymbolTakerExecutor]:
        for symbol in self.leg_symbols:
            ex = self.executors[symbol]
            if ex.active_order_id == order_id:
                return ex
            if order_id in ex._known_orders:  # noqa: SLF001 - internal routing aid
                return ex
        return None

    async def bot_handle_book_update(self, symbol: str) -> None:
        await super().bot_handle_book_update(symbol)
        if symbol in self.latest_mids:
            mid = self._top_of_book(symbol).get("mid_px")
            if mid is not None:
                self.latest_mids[symbol] = float(mid)
                self.mid_update_time[symbol] = time.monotonic()
        if symbol in self.leg_symbols:
            await self._step()

    async def bot_handle_news(self, news_release: dict):
        await super().bot_handle_news(news_release)
        now = time.monotonic()
        cooldown = self.config.news_cooldown_seconds
        if news_release.get("kind") == "structured":
            subtype = news_release.get("new_data", {}).get("structured_subtype")
            if subtype == "earnings":
                cooldown = max(cooldown, self.config.earnings_cooldown_seconds)
        self.suspend_until = max(self.suspend_until, now + cooldown)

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
            state = self._parity_state(now)
            complete_units = self._complete_units()
            units = 0 if complete_units is None else complete_units
            display_units = units if complete_units is not None else self.desired_units
            snap = self.snapshot()
            hold_time = None if self.inventory_opened_at is None else now - self.inventory_opened_at
            move = None
            if state is not None and complete_units is not None and complete_units != 0:
                move = self._signal_move_proxy(self._signal_value(state), units)
            pnl = aggregate_executor_pnl(
                self.executors,
                {
                    self.symbol_b: None if state is None else float(state["b_mid"]),
                    self.symbol_call: None if state is None else float(state["call_mid"]),
                    self.symbol_put: None if state is None else float(state["put_mid"]),
                },
            )
            LOG.info(
                "status pnl=%.2f bot_pnl=%.2f bot_realized=%.2f cash=%s units=%s desired=%s phase=%s imbalance=%s b_pos=%s call_pos=%s put_pos=%s signal=%s error=%s b_spread=%s call_spread=%s put_spread=%s total_spread=%s hold=%s move=%s open_orders=%d",
                snap["estimated_pnl"],
                pnl["marked_pnl_ticks"],
                pnl["realized_pnl_ticks"],
                snap["cash"],
                display_units,
                self.desired_units,
                self.phase,
                None if complete_units is not None else self._leg_imbalance(self.desired_units),
                int(self.positions.get(self.symbol_b, 0)),
                int(self.positions.get(self.symbol_call, 0)),
                int(self.positions.get(self.symbol_put, 0)),
                None if state is None else round(self._signal_value(state), 3),
                None if state is None else round(state["error"], 3),
                None if state is None else round(state["b_spread"], 2),
                None if state is None else round(state["call_spread"], 2),
                None if state is None else round(state["put_spread"], 2),
                None if state is None else round(state["total_spread"], 2),
                None if hold_time is None else round(hold_time, 2),
                None if move is None else round(move, 2),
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
        strike=args.strike,
        entry_signal=args.entry_signal,
        entry_error_abs=args.entry_error_abs,
        entry_error_spread_mult=args.entry_error_spread_mult,
        entry_error_per_extra_unit=args.entry_error_per_extra_unit,
        exit_error_abs=args.exit_error_abs,
        min_hold_seconds=args.min_hold_seconds,
        base_hold_seconds=args.base_hold_seconds,
        hold_seconds_per_entry_error=args.hold_seconds_per_entry_error,
        hold_error_cap=args.hold_error_cap,
        max_hold_seconds=args.max_hold_seconds,
        adverse_move_ticks=args.adverse_move_ticks,
        take_profit_ticks=args.take_profit_ticks,
        max_b_spread=args.max_b_spread,
        max_option_spread=args.max_option_spread,
        max_total_spread=args.max_total_spread,
        require_directional_bound_gap=args.require_directional_bound_gap,
        min_directional_bound_gap=args.min_directional_bound_gap,
        entry_completion_timeout_seconds=args.entry_completion_timeout_seconds,
        max_component_age_seconds=args.max_component_age_seconds,
        min_trade_cooldown_seconds=args.min_trade_cooldown_seconds,
        stale_order_seconds=args.stale_order_seconds,
        news_cooldown_seconds=args.news_cooldown_seconds,
        earnings_cooldown_seconds=args.earnings_cooldown_seconds,
        refresh_interval_seconds=args.refresh_interval_seconds,
        status_interval_seconds=args.status_interval_seconds,
    )

    bot = ParityErrK1050Bot(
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
    parser = argparse.ArgumentParser(description="Parity error bot for B call/put pair + B underlying")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--host", default=None)
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--log-dir", default="logs/parity-err-k1050")
    parser.add_argument("--duration", type=float, default=0.0, help="0 means run until Ctrl+C")
    parser.add_argument("--dry-run", action="store_true")

    parser.add_argument("--order-size", type=int, default=1)
    parser.add_argument("--max-units", type=int, default=2)
    parser.add_argument("--force-market-orders", action="store_true")
    parser.add_argument("--strike", type=float, default=1050.0)
    parser.add_argument("--entry-signal", choices=("mid_error", "bound_skew"), default="mid_error")
    parser.add_argument("--entry-error-abs", type=float, default=4.0)
    parser.add_argument("--entry-error-spread-mult", type=float, default=0.08)
    parser.add_argument("--entry-error-per-extra-unit", type=float, default=3.0)
    parser.add_argument("--exit-error-abs", type=float, default=0.5)
    parser.add_argument("--min-hold-seconds", type=float, default=1.0)
    parser.add_argument("--base-hold-seconds", type=float, default=2.5)
    parser.add_argument("--hold-seconds-per-entry-error", type=float, default=0.45)
    parser.add_argument("--hold-error-cap", type=float, default=8.0)
    parser.add_argument("--max-hold-seconds", type=float, default=6.0)
    parser.add_argument("--adverse-move-ticks", type=float, default=4.0)
    parser.add_argument("--take-profit-ticks", type=float, default=6.0)
    parser.add_argument("--max-b-spread", type=int, default=7)
    parser.add_argument("--max-option-spread", type=int, default=6)
    parser.add_argument("--max-total-spread", type=int, default=16)
    parser.add_argument("--require-directional-bound-gap", dest="require_directional_bound_gap", action="store_true")
    parser.add_argument("--no-require-directional-bound-gap", dest="require_directional_bound_gap", action="store_false")
    parser.set_defaults(require_directional_bound_gap=True)
    parser.add_argument("--min-directional-bound-gap", type=float, default=0.0)
    parser.add_argument("--entry-completion-timeout-seconds", type=float, default=1.25)
    parser.add_argument("--max-component-age-seconds", type=float, default=0.90)
    parser.add_argument("--min-trade-cooldown-seconds", type=float, default=1.0)
    parser.add_argument("--stale-order-seconds", type=float, default=0.50)
    parser.add_argument("--news-cooldown-seconds", type=float, default=2.0)
    parser.add_argument("--earnings-cooldown-seconds", type=float, default=6.0)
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
