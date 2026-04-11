from __future__ import annotations

import argparse
import asyncio
import contextlib
import grpc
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


LOG = logging.getLogger("b_options_signal")


@dataclass(slots=True)
class StrikeSnapshot:
    strike: int
    call_mid: float
    put_mid: float
    call_spread: float
    put_spread: float
    pair_spread: float
    synthetic_mid: float
    error: float
    weight: float


@dataclass(slots=True)
class SignalState:
    bid: float
    ask: float
    mid: float
    spread: float
    weighted_pair_spread: float
    consensus_err: float
    dispersion: float
    max_cross_strike_gap: float
    quality: float
    skew_gap: Optional[float]
    agreeing_strikes: int
    strikes: tuple[StrikeSnapshot, ...]


@dataclass
class BotConfig:
    symbol: str = "B"
    strikes: tuple[int, ...] = (950, 1000, 1050)

    order_size: int = 1
    max_units: int = 8
    force_market_orders: bool = False

    entry_size_intercept: int = 1
    entry_consensus_err_abs: float = 10.0
    entry_err_per_extra_unit: float = 4.0
    exit_consensus_err_abs: float = 3.0
    flip_consensus_err_abs: float = 8.0

    min_valid_strikes: int = 2
    min_agreeing_strikes: int = 2
    max_dispersion: float = 8.0
    max_cross_strike_gap: float = 16.0
    min_signal_to_spread_ratio: float = 0.60
    weight_power: float = 1.0

    max_b_spread: int = 12
    max_option_spread: int = 18
    max_pair_spread: int = 28
    max_component_age_seconds: float = 1.0

    hybrid_execution: bool = True
    entry_market_error_abs: float = 18.0
    passive_entry_timeout_seconds: float = 0.35
    passive_exit_timeout_seconds: float = 0.35

    macro_news_cooldown_seconds: float = 2.0
    earnings_cooldown_seconds: float = 4.0

    min_hold_seconds: float = 0.40
    base_hold_seconds: float = 1.20
    hold_seconds_per_entry_error: float = 0.12
    hold_error_cap: float = 20.0
    max_hold_seconds: float = 5.0
    adverse_move_ticks: float = 12.0
    take_profit_ticks: float = 22.0

    stale_order_seconds: float = 0.75
    min_trade_cooldown_seconds: float = 0.50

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


class BOptionsSignalBot(NotebookXChangeClient):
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
        self.option_symbols = tuple(
            sym
            for strike in self.config.strikes
            for sym in (f"{self.symbol}_C_{strike}", f"{self.symbol}_P_{strike}")
        )
        self.watched_symbols = (self.symbol, *self.option_symbols)
        self.mid_update_time: dict[str, float] = {symbol: float("-inf") for symbol in self.watched_symbols}

        self.executor = SingleSymbolTakerExecutor(
            self,
            self.symbol,
            config.execution_config(),
            LOG,
            dry_run=dry_run,
        )

        self.suspend_until: float = float("-inf")
        self.last_macro_news_at: float = float("-inf")
        self.last_earnings_news_at: float = float("-inf")

        self.entry_signal_abs: Optional[float] = None
        self.entry_quality: Optional[float] = None

    async def process_message(self, msg) -> None:
        if msg == grpc.aio.EOF:
            self._write_event("stream_eof")
            self.connected_event.set()
            raise EOFError("Exchange stream closed.")
        await super().process_message(msg)

    def _is_executor_order(self, order_id: str) -> bool:
        if order_id == self.executor.active_order_id:
            return True
        return order_id in self.executor._known_orders  # noqa: SLF001 - robust routing across callbacks.

    def _best_prices(self, symbol: str) -> tuple[Optional[int], Optional[int], Optional[float]]:
        tob = self._top_of_book(symbol)
        return tob.get("best_bid_px"), tob.get("best_ask_px"), tob.get("mid_px")

    def _symbol_is_fresh(self, symbol: str, now: float) -> bool:
        return now - self.mid_update_time.get(symbol, float("-inf")) <= self.config.max_component_age_seconds

    def _pair_snapshot(self, strike: int, now: float, b_mid: float) -> Optional[StrikeSnapshot]:
        call_sym = f"{self.symbol}_C_{strike}"
        put_sym = f"{self.symbol}_P_{strike}"
        if not self._symbol_is_fresh(call_sym, now) or not self._symbol_is_fresh(put_sym, now):
            return None

        c_bid, c_ask, c_mid = self._best_prices(call_sym)
        p_bid, p_ask, p_mid = self._best_prices(put_sym)
        if None in (c_bid, c_ask, c_mid, p_bid, p_ask, p_mid):
            return None
        if c_ask <= c_bid or p_ask <= p_bid:
            return None

        call_spread = float(c_ask - c_bid)
        put_spread = float(p_ask - p_bid)
        if call_spread > self.config.max_option_spread or put_spread > self.config.max_option_spread:
            return None

        pair_spread = call_spread + put_spread
        if pair_spread > self.config.max_pair_spread:
            return None

        synthetic_mid = float(c_mid) - float(p_mid) + float(strike)
        error = synthetic_mid - b_mid
        denom = max(1.0, pair_spread)
        weight = 1.0 / (denom ** max(0.0, float(self.config.weight_power)))
        return StrikeSnapshot(
            strike=strike,
            call_mid=float(c_mid),
            put_mid=float(p_mid),
            call_spread=call_spread,
            put_spread=put_spread,
            pair_spread=pair_spread,
            synthetic_mid=synthetic_mid,
            error=error,
            weight=weight,
        )

    def _state(self, now: float) -> Optional[SignalState]:
        if not self._symbol_is_fresh(self.symbol, now):
            return None

        bid, ask, mid = self._best_prices(self.symbol)
        if None in (bid, ask, mid):
            return None
        if ask <= bid:
            return None

        spread = float(ask - bid)
        if spread > self.config.max_b_spread:
            return None

        b_mid = float(mid)
        strikes: list[StrikeSnapshot] = []
        for strike in self.config.strikes:
            snap = self._pair_snapshot(strike, now, b_mid)
            if snap is not None:
                strikes.append(snap)
        if len(strikes) < self.config.min_valid_strikes:
            return None

        weight_sum = sum(s.weight for s in strikes)
        if weight_sum <= 0.0:
            return None

        consensus_err = sum(s.weight * s.error for s in strikes) / weight_sum
        weighted_pair_spread = sum(s.weight * s.pair_spread for s in strikes) / weight_sum
        variance = sum(s.weight * ((s.error - consensus_err) ** 2) for s in strikes) / weight_sum
        dispersion = math.sqrt(max(0.0, variance))

        synthetic_values = [s.synthetic_mid for s in strikes]
        max_cross_strike_gap = max(synthetic_values) - min(synthetic_values)
        quality = abs(consensus_err) / max(1.0, spread + weighted_pair_spread)
        skew_gap = None
        if len(strikes) >= 2:
            lowest = min(strikes, key=lambda s: s.strike)
            highest = max(strikes, key=lambda s: s.strike)
            skew_gap = highest.synthetic_mid - lowest.synthetic_mid

        sign = 1.0 if consensus_err > 0 else -1.0 if consensus_err < 0 else 0.0
        agreeing_strikes = sum(1 for s in strikes if sign == 0.0 or s.error == 0.0 or (s.error > 0) == (sign > 0))

        return SignalState(
            bid=float(bid),
            ask=float(ask),
            mid=b_mid,
            spread=spread,
            weighted_pair_spread=weighted_pair_spread,
            consensus_err=consensus_err,
            dispersion=dispersion,
            max_cross_strike_gap=max_cross_strike_gap,
            quality=quality,
            skew_gap=skew_gap,
            agreeing_strikes=agreeing_strikes,
            strikes=tuple(strikes),
        )

    def _quotes_ok_for_entry(self, state: SignalState) -> bool:
        return (
            len(state.strikes) >= self.config.min_valid_strikes
            and state.dispersion <= self.config.max_dispersion
            and state.max_cross_strike_gap <= self.config.max_cross_strike_gap
            and state.quality >= self.config.min_signal_to_spread_ratio
            and state.agreeing_strikes >= min(self.config.min_agreeing_strikes, len(state.strikes))
        )

    def _target_units_from_signal(self, state: SignalState) -> int:
        strength = abs(state.consensus_err)
        if strength < self.config.entry_consensus_err_abs:
            return 0
        units = max(1, int(self.config.entry_size_intercept))
        if self.config.max_units > units and self.config.entry_err_per_extra_unit > 0.0:
            extra = int((strength - self.config.entry_consensus_err_abs) // self.config.entry_err_per_extra_unit)
            units += max(0, extra)
        units = min(self.config.max_units, units)
        return units if state.consensus_err > 0.0 else -units

    def _sync_entry_state(self, state: Optional[SignalState]) -> None:
        pos = self.executor.current_position
        if pos != 0:
            if self.entry_signal_abs is None and state is not None:
                self.entry_signal_abs = abs(state.consensus_err)
                self.entry_quality = state.quality
        else:
            self.entry_signal_abs = None
            self.entry_quality = None

    def _position_hold_limit(self) -> float:
        if self.entry_signal_abs is None:
            return self.config.max_hold_seconds
        strength = min(abs(self.entry_signal_abs), self.config.hold_error_cap)
        hold_limit = self.config.base_hold_seconds + self.config.hold_seconds_per_entry_error * strength
        return max(self.config.min_hold_seconds, min(self.config.max_hold_seconds, hold_limit))

    def _base_metadata(self, state: Optional[SignalState], target: int) -> dict[str, float | int | str]:
        meta: dict[str, float | int | str] = {
            "pos": self.executor.current_position,
            "target": target,
            "suspended": int(time.monotonic() < self.suspend_until),
        }
        if state is not None:
            meta.update(
                {
                    "b_mid": state.mid,
                    "b_spread": state.spread,
                    "consensus_err": state.consensus_err,
                    "dispersion": state.dispersion,
                    "cross_strike_gap": state.max_cross_strike_gap,
                    "quality": state.quality,
                    "weighted_pair_spread": state.weighted_pair_spread,
                    "valid_strikes": len(state.strikes),
                    "agreeing_strikes": state.agreeing_strikes,
                }
            )
            if state.skew_gap is not None:
                meta["skew_gap"] = state.skew_gap
            for snap in state.strikes:
                meta[f"err_{snap.strike}"] = snap.error
                meta[f"syn_{snap.strike}"] = snap.synthetic_mid
                meta[f"pair_spread_{snap.strike}"] = snap.pair_spread
        if self.entry_signal_abs is not None:
            meta["entry_signal_abs"] = self.entry_signal_abs
        if self.entry_quality is not None:
            meta["entry_quality"] = self.entry_quality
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
                qty=abs(current) - abs(target),
                metadata=dict(metadata),
            )
        return StrategyAction(
            kind=ActionType.EXIT,
            symbol=self.symbol,
            reason=f"{reason}_flip",
            metadata=dict(metadata),
        )

    def _apply_execution_hints(
        self,
        action: StrategyAction,
        *,
        reason: str,
        metadata: dict[str, float | int | str],
    ) -> StrategyAction:
        if not self.config.hybrid_execution or self.config.force_market_orders:
            return action

        hinted = dict(metadata)
        consensus_abs = abs(float(hinted.get("consensus_err", 0.0)))
        if action.kind in (ActionType.ENTER_LONG, ActionType.ENTER_SHORT):
            if consensus_abs >= self.config.entry_market_error_abs:
                hinted["execution_order_style"] = "market"
            else:
                hinted["execution_order_style"] = "passive_limit"
                hinted["stale_after_seconds"] = self.config.passive_entry_timeout_seconds
                hinted["stale_escalate_to_market"] = True
        elif action.kind == ActionType.EXIT:
            risk_exit = (
                reason.startswith("adverse_stop")
                or reason.startswith("time_stop")
                or reason.startswith("signal_flip")
                or reason.startswith("news_suspended")
                or reason.startswith("chain_degraded")
                or reason == "flip"
            )
            if risk_exit:
                hinted["execution_order_style"] = "market"
            else:
                hinted["execution_order_style"] = "passive_limit"
                hinted["stale_after_seconds"] = self.config.passive_exit_timeout_seconds
                hinted["stale_escalate_to_market"] = True
        return StrategyAction(
            kind=action.kind,
            symbol=action.symbol,
            reason=action.reason,
            qty=action.qty,
            metadata=hinted,
        )

    def _plan_target(
        self,
        *,
        now: float,
        state: Optional[SignalState],
    ) -> tuple[int, str, dict[str, float | int | str]]:
        pos = self.executor.current_position
        hold_time = self.executor.hold_time(now)
        hold_limit = self._position_hold_limit()
        suspended = now < self.suspend_until

        if state is None:
            if pos == 0:
                return 0, "waiting", self._base_metadata(state, 0)
            meta = self._base_metadata(state, pos)
            meta["hold_limit"] = hold_limit
            return pos, "state_unavailable_hold", meta

        signal_units = 0
        if not suspended and self._quotes_ok_for_entry(state):
            signal_units = self._target_units_from_signal(state)

        target = signal_units
        reason = "options_consensus" if signal_units != 0 else "flat_wait"

        if pos != 0:
            target = pos
            reason = "hold"

            if suspended:
                target = 0
                reason = "news_suspended"
            elif not self._quotes_ok_for_entry(state):
                target = 0
                reason = "chain_degraded"
            elif abs(state.consensus_err) <= self.config.exit_consensus_err_abs:
                target = 0
                reason = f"converged err={state.consensus_err:.2f}"
            else:
                current_sign = 1 if pos > 0 else -1
                signal_sign = 1 if state.consensus_err > 0 else -1
                if signal_sign != current_sign and abs(state.consensus_err) >= self.config.flip_consensus_err_abs:
                    target = 0
                    reason = f"signal_flip err={state.consensus_err:.2f}"
                elif signal_units != 0 and signal_units * pos > 0:
                    target = signal_units
                    reason = "signal_scale"

            move = self.executor.post_entry_move_ticks(state.mid)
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
                target = 0
                reason = f"time_stop hold={hold_time:.2f} limit={hold_limit:.2f}"

            meta = self._base_metadata(state, target)
            meta["hold_limit"] = hold_limit
            meta["has_inventory"] = 1
            if hold_time is not None:
                meta["hold_time"] = hold_time
            if move is not None:
                meta["move_ticks"] = move
            return target, reason, meta

        meta = self._base_metadata(state, target)
        meta["has_inventory"] = 0
        return target, reason, meta

    async def _step(self, now: Optional[float] = None) -> None:
        if self.shutting_down:
            return
        now = time.monotonic() if now is None else now
        state = self._state(now)
        self._sync_entry_state(state)
        target, reason, metadata = self._plan_target(now=now, state=state)
        action = self._action_to_target(self.executor.current_position, target, reason=reason, metadata=metadata)
        if action is not None:
            action = self._apply_execution_hints(action, reason=reason, metadata=metadata)
            await self.executor.step(action, now=now)
        self._sync_entry_state(state)

    async def bot_handle_book_update(self, symbol: str) -> None:
        await super().bot_handle_book_update(symbol)
        if symbol in self.mid_update_time:
            self.mid_update_time[symbol] = time.monotonic()
            await self._step()

    async def bot_handle_news(self, news_release: dict) -> None:
        await super().bot_handle_news(news_release)
        now = time.monotonic()
        kind = str(news_release.get("kind", ""))
        new_data = news_release.get("new_data", {}) or {}
        if kind == "structured":
            subtype = str(new_data.get("structured_subtype", ""))
            asset = str(new_data.get("asset") or news_release.get("symbol") or "")
            if subtype in {"cpi_print", "fedspeak"} and self.config.macro_news_cooldown_seconds > 0.0:
                self.last_macro_news_at = now
                self.suspend_until = max(self.suspend_until, now + self.config.macro_news_cooldown_seconds)
                LOG.info(
                    "macro_news_suspend subtype=%s until=%.3f seconds=%.2f",
                    subtype,
                    self.suspend_until,
                    self.config.macro_news_cooldown_seconds,
                )
            elif subtype == "earnings" and asset.upper() == self.symbol and self.config.earnings_cooldown_seconds > 0.0:
                self.last_earnings_news_at = now
                self.suspend_until = max(self.suspend_until, now + self.config.earnings_cooldown_seconds)
                LOG.info(
                    "earnings_suspend asset=%s until=%.3f seconds=%.2f",
                    asset,
                    self.suspend_until,
                    self.config.earnings_cooldown_seconds,
                )
        await self._step(now)

    async def status_loop(self) -> None:
        while not self.shutting_down:
            now = time.monotonic()
            snap = self.snapshot()
            state = self._state(now)
            pnl = aggregate_executor_pnl({self.symbol: self.executor}, {self.symbol: state.mid if state else None})

            LOG.info(
                "status pnl=%.2f bot_pnl=%.2f bot_realized=%.2f cash=%s b_pos=%d b_mid=%s consensus_err=%s quality=%s dispersion=%s valid=%s suspended=%s open_orders=%d",
                snap["estimated_pnl"],
                pnl["marked_pnl_ticks"],
                pnl["realized_pnl_ticks"],
                snap["cash"],
                int(self.positions.get(self.symbol, 0)),
                f"{state.mid:.1f}" if state else "None",
                f"{state.consensus_err:.2f}" if state else "None",
                f"{state.quality:.2f}" if state else "None",
                f"{state.dispersion:.2f}" if state else "None",
                len(state.strikes) if state else 0,
                int(now < self.suspend_until),
                len(snap["open_orders"]),
            )
            await asyncio.sleep(self.config.status_interval_seconds)

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int) -> None:
        await super().bot_handle_order_fill(order_id, qty, price)
        if self._is_executor_order(order_id):
            self.executor.on_fill(order_id, qty, price)
        else:
            LOG.warning("fill routing failed order_id=%s qty=%s px=%s", order_id, qty, price)
        await self._step()

    async def bot_handle_cancel_response(self, order_id: str, success: bool, error: Optional[str]) -> None:
        await super().bot_handle_cancel_response(order_id, success, error)
        if self._is_executor_order(order_id):
            self.executor.on_cancel_response(order_id, success, error)
        else:
            LOG.info("cancel_response order_id=%s success=%s error=%s (unrouted)", order_id, success, error)

    async def bot_handle_order_rejected(self, order_id: str, reason: str) -> None:
        await super().bot_handle_order_rejected(order_id, reason)
        if self._is_executor_order(order_id):
            self.executor.on_order_rejected(order_id, reason)
        else:
            LOG.warning("order_rejected order_id=%s reason=%s (unrouted)", order_id, reason)

    async def refresh_loop(self) -> None:
        while not self.shutting_down:
            await self._step()
            await asyncio.sleep(self.config.refresh_interval_seconds)

    async def shutdown(self) -> None:
        self.shutting_down = True
        with contextlib.suppress(Exception):
            await self.executor.cancel_all()
        await asyncio.sleep(0.5)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="B options signal bot")
    parser.add_argument("--env-file", type=str, default=".env")
    parser.add_argument("--host", type=str, default=None)
    parser.add_argument("--username", type=str, default=None)
    parser.add_argument("--password", type=str, default=None)
    parser.add_argument("--log-dir", type=str, default="logs/b-options-signal")
    parser.add_argument("--dry-run", action="store_true")

    parser.add_argument("--order-size", type=int, default=1)
    parser.add_argument("--max-units", type=int, default=8)
    parser.add_argument("--entry-size-intercept", type=int, default=1)
    parser.add_argument("--entry-consensus-err-abs", type=float, default=10.0)
    parser.add_argument("--entry-err-per-extra-unit", type=float, default=4.0)
    parser.add_argument("--exit-consensus-err-abs", type=float, default=3.0)
    parser.add_argument("--flip-consensus-err-abs", type=float, default=8.0)
    parser.add_argument("--min-valid-strikes", type=int, default=2)
    parser.add_argument("--min-agreeing-strikes", type=int, default=2)
    parser.add_argument("--max-dispersion", type=float, default=8.0)
    parser.add_argument("--max-cross-strike-gap", type=float, default=16.0)
    parser.add_argument("--min-signal-to-spread-ratio", type=float, default=0.60)
    parser.add_argument("--weight-power", type=float, default=1.0)

    parser.add_argument("--max-b-spread", type=int, default=12)
    parser.add_argument("--max-option-spread", type=int, default=18)
    parser.add_argument("--max-pair-spread", type=int, default=28)
    parser.add_argument("--max-component-age-seconds", type=float, default=1.0)

    parser.add_argument("--hybrid-execution", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--entry-market-error-abs", type=float, default=18.0)
    parser.add_argument("--passive-entry-timeout-seconds", type=float, default=0.35)
    parser.add_argument("--passive-exit-timeout-seconds", type=float, default=0.35)

    parser.add_argument("--macro-news-cooldown-seconds", type=float, default=2.0)
    parser.add_argument("--earnings-cooldown-seconds", type=float, default=4.0)

    parser.add_argument("--min-hold-seconds", type=float, default=0.40)
    parser.add_argument("--base-hold-seconds", type=float, default=1.20)
    parser.add_argument("--hold-seconds-per-entry-error", type=float, default=0.12)
    parser.add_argument("--hold-error-cap", type=float, default=20.0)
    parser.add_argument("--max-hold-seconds", type=float, default=5.0)
    parser.add_argument("--adverse-move-ticks", type=float, default=12.0)
    parser.add_argument("--take-profit-ticks", type=float, default=22.0)

    parser.add_argument("--stale-order-seconds", type=float, default=0.75)
    parser.add_argument("--min-trade-cooldown-seconds", type=float, default=0.50)
    parser.add_argument("--refresh-interval-seconds", type=float, default=0.20)
    parser.add_argument("--status-interval-seconds", type=float, default=5.0)
    parser.add_argument("--duration", type=float, default=0.0)

    parser.add_argument("--force-market-orders", action="store_true")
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
        force_market_orders=args.force_market_orders,
        entry_size_intercept=args.entry_size_intercept,
        entry_consensus_err_abs=args.entry_consensus_err_abs,
        entry_err_per_extra_unit=args.entry_err_per_extra_unit,
        exit_consensus_err_abs=args.exit_consensus_err_abs,
        flip_consensus_err_abs=args.flip_consensus_err_abs,
        min_valid_strikes=args.min_valid_strikes,
        min_agreeing_strikes=args.min_agreeing_strikes,
        max_dispersion=args.max_dispersion,
        max_cross_strike_gap=args.max_cross_strike_gap,
        min_signal_to_spread_ratio=args.min_signal_to_spread_ratio,
        weight_power=args.weight_power,
        max_b_spread=args.max_b_spread,
        max_option_spread=args.max_option_spread,
        max_pair_spread=args.max_pair_spread,
        max_component_age_seconds=args.max_component_age_seconds,
        hybrid_execution=args.hybrid_execution,
        entry_market_error_abs=args.entry_market_error_abs,
        passive_entry_timeout_seconds=args.passive_entry_timeout_seconds,
        passive_exit_timeout_seconds=args.passive_exit_timeout_seconds,
        macro_news_cooldown_seconds=args.macro_news_cooldown_seconds,
        earnings_cooldown_seconds=args.earnings_cooldown_seconds,
        min_hold_seconds=args.min_hold_seconds,
        base_hold_seconds=args.base_hold_seconds,
        hold_seconds_per_entry_error=args.hold_seconds_per_entry_error,
        hold_error_cap=args.hold_error_cap,
        max_hold_seconds=args.max_hold_seconds,
        adverse_move_ticks=args.adverse_move_ticks,
        take_profit_ticks=args.take_profit_ticks,
        stale_order_seconds=args.stale_order_seconds,
        min_trade_cooldown_seconds=args.min_trade_cooldown_seconds,
        refresh_interval_seconds=args.refresh_interval_seconds,
        status_interval_seconds=args.status_interval_seconds,
    )

    bot = BOptionsSignalBot(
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

        bot.executor.note_existing_position(time.monotonic())
        inherited_orders = [
            order_id
            for order_id, order_info in bot.open_orders.items()
            if order_info[0].symbol == bot.symbol
        ]
        if inherited_orders:
            LOG.warning("Starting with inherited open orders=%s", inherited_orders)

        LOG.info(
            "Connected. dry_run=%s max_units=%s entry_err=%.2f exit_err=%.2f dispersion<=%.2f quality>=%.2f hybrid=%s",
            args.dry_run,
            config.max_units,
            config.entry_consensus_err_abs,
            config.exit_consensus_err_abs,
            config.max_dispersion,
            config.min_signal_to_spread_ratio,
            config.hybrid_execution,
        )

        status_task = asyncio.create_task(bot.status_loop())
        refresh_task = asyncio.create_task(bot.refresh_loop())

        while not stop_event.is_set():
            if connect_task.done():
                _consume_connect_task()
            if deadline and time.monotonic() >= deadline:
                stop_event.set()
                break
            await asyncio.sleep(0.5)
    finally:
        bot.shutting_down = True
        if status_task:
            status_task.cancel()
        if refresh_task:
            refresh_task.cancel()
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
