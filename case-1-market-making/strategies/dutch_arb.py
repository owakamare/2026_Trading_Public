from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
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

from case1_action_engine import (
    ActionType,
    SingleSymbolTakerExecutor,
    StrategyAction,
    TakerExecutionConfig,
)
from case1_live_tools import NotebookXChangeClient, load_env_file
from case1_logging import configure_strategy_logging, write_run_metadata

LOG = logging.getLogger("dutch_arb")


@dataclass
class BotConfig:
    order_size: int = 1
    max_units: int = 10
    min_profit_ticks: float = 2.0
    max_spread: int = 14
    force_market_orders: bool = False

    max_component_age_seconds: float = 1.00
    stale_order_seconds: float = 0.75
    min_trade_cooldown_seconds: float = 0.50
    process_interval_seconds: float = 0.20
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


class DutchArbBot(NotebookXChangeClient):
    SYMBOL_HIKE = "R_HIKE"
    SYMBOL_HOLD = "R_HOLD"
    SYMBOL_CUT = "R_CUT"
    SYMBOLS = (SYMBOL_HIKE, SYMBOL_HOLD, SYMBOL_CUT)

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

        self.latest_mids: dict[str, Optional[float]] = {s: None for s in self.SYMBOLS}
        self.mid_update_time: dict[str, float] = {s: float("-inf") for s in self.SYMBOLS}

        exec_cfg = config.execution_config()
        self.executors: dict[str, SingleSymbolTakerExecutor] = {
            s: SingleSymbolTakerExecutor(self, s, exec_cfg, LOG, dry_run=dry_run) for s in self.SYMBOLS
        }
        self.recent_fill_by_symbol: dict[str, tuple[float, int]] = {}

    def _best_prices(self, symbol: str) -> tuple[Optional[int], Optional[int], Optional[float]]:
        tob = self._top_of_book(symbol)
        return tob["best_bid_px"], tob["best_ask_px"], tob.get("mid_px")

    def _basket_state(self, now: float) -> Optional[dict[str, float]]:
        mids = {}
        spreads = {}
        for s in self.SYMBOLS:
            bid, ask, mid = self._best_prices(s)
            if None in (bid, ask, mid):
                return None
            if ask <= bid:
                return None
            if now - self.mid_update_time[s] > self.config.max_component_age_seconds:
                return None
            mids[s] = float(mid)
            spreads[s] = float(ask - bid)

        sum_mid = sum(mids.values())
        total_spread = sum(spreads.values())
        return {
            "sum_mid": sum_mid,
            "edge": sum_mid - 1000.0,
            "total_spread": total_spread,
            "max_leg_spread": max(spreads.values()),
            **{f"{s.lower()}_mid": m for s, m in mids.items()},
        }

    def _current_units_estimate(self) -> int:
        positions = sorted(int(self.positions.get(s, 0)) for s in self.SYMBOLS)
        return positions[len(positions) // 2]

    def _would_increase_any_leg(self, target_pos: int) -> bool:
        for symbol in self.SYMBOLS:
            if self._would_increase_leg(int(self.positions.get(symbol, 0)), target_pos):
                return True
        return False

    def _would_increase_leg(self, current: int, target: int) -> bool:
        if current == target or target == 0:
            return False
        return current * target <= 0 or abs(target) > abs(current)

    def _has_recent_in_flight_order(self, now: float) -> bool:
        for ex in self.executors.values():
            if ex.active_order_id is not None and now - ex.active_order_sent_at < self.config.stale_order_seconds:
                return True
        return False

    def _reconcile_recent_fills(self, now: float) -> None:
        for symbol, ex in self.executors.items():
            position = int(self.positions.get(symbol, 0))
            if position == 0:
                self.recent_fill_by_symbol.pop(symbol, None)
                continue
            if ex.position_opened_at is not None:
                continue

            fill = self.recent_fill_by_symbol.get(symbol)
            if fill is None:
                continue
            fill_time, fill_price = fill
            if now - fill_time > 2.0:
                self.recent_fill_by_symbol.pop(symbol, None)
                continue

            ex.position_opened_at = now
            ex.position_entry_price = float(fill_price)
            ex.position_entry_mid = self._top_of_book(symbol).get("mid_px")
            ex.position_entry_lag = None
            LOG.info(
                "reconciled_recent_fill symbol=%s pos=%s fill_price=%s age=%.3f",
                symbol,
                position,
                fill_price,
                now - fill_time,
            )

    async def _step(self, now: Optional[float] = None) -> None:
        if self.shutting_down:
            return
        now = time.monotonic() if now is None else now
        self._reconcile_recent_fills(now)
        if self._has_recent_in_flight_order(now):
            return
        state = self._basket_state(now)

        if state is None:
            return

        current_pos = self._current_units_estimate()
        edge = state["edge"]
        total_spread = state["total_spread"]

        target_pos = current_pos
        reason = "hold"

        entry_cost = (total_spread / 2.0) + self.config.min_profit_ticks
        flip_cost = total_spread + self.config.min_profit_ticks

        if current_pos == 0:
            if edge > entry_cost:
                target_pos = -self.config.max_units
                reason = f"overpriced_edge={edge:.2f}_cost={entry_cost:.2f}"
            elif edge < -entry_cost:
                target_pos = self.config.max_units
                reason = f"underpriced_edge={edge:.2f}_cost={entry_cost:.2f}"
        else:
            if current_pos > 0 and edge > flip_cost:
                target_pos = -self.config.max_units
                reason = f"reversal_to_short_edge={edge:.2f}_cost={flip_cost:.2f}"
            elif current_pos < 0 and edge < -flip_cost:
                target_pos = self.config.max_units
                reason = f"reversal_to_long_edge={edge:.2f}_cost={flip_cost:.2f}"

        allow_position_increase = state["max_leg_spread"] <= self.config.max_spread
        if not allow_position_increase and self._would_increase_any_leg(target_pos):
            LOG.debug("skip_entry reason=leg_spread_too_wide max_leg_spread=%s", state["max_leg_spread"])

        actions: dict[str, Optional[StrategyAction]] = {}
        metadata = {**state, "current_pos": current_pos, "target_pos": target_pos}

        for s in self.SYMBOLS:
            current = int(self.positions.get(s, 0))
            leg_target = current if not allow_position_increase and self._would_increase_leg(current, target_pos) else target_pos
            actions[s] = self._action_to_target(s, current, leg_target, reason, metadata)

        for s in self.SYMBOLS:
            await self.executors[s].step(actions[s], now=now)

    def _action_to_target(
        self,
        symbol: str,
        current: int,
        target: int,
        reason: str,
        metadata: dict,
    ) -> Optional[StrategyAction]:
        if current == target:
            return None
        if target == 0:
            return StrategyAction(kind=ActionType.EXIT, symbol=symbol, reason=reason, metadata=metadata)

        if abs(target) > abs(current):
            qty = abs(target) - abs(current)
            kind = ActionType.ENTER_LONG if target > 0 else ActionType.ENTER_SHORT
            return StrategyAction(kind=kind, symbol=symbol, reason=reason, qty=qty, metadata=metadata)

        return StrategyAction(kind=ActionType.EXIT, symbol=symbol, reason=reason, metadata=metadata)

    def _find_executor_for_order(self, order_id: str) -> Optional[SingleSymbolTakerExecutor]:
        for symbol in self.SYMBOLS:
            ex = self.executors[symbol]
            if ex.active_order_id == order_id:
                return ex
            if order_id in ex._known_orders:  # noqa: SLF001 - executor-private routing aid.
                return ex
        return None

    async def bot_handle_book_update(self, symbol: str) -> None:
        await super().bot_handle_book_update(symbol)
        if symbol in self.SYMBOLS:
            mid = self._top_of_book(symbol).get("mid_px")
            if mid is not None:
                self.latest_mids[symbol] = float(mid)
                self.mid_update_time[symbol] = time.monotonic()
            await self._step()

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int):
        await super().bot_handle_order_fill(order_id, qty, price)
        ex = self._find_executor_for_order(order_id)
        if ex is not None:
            self.recent_fill_by_symbol[ex.symbol] = (time.monotonic(), int(price))
            ex.on_fill(order_id, qty, price)
        else:
            LOG.warning("fill routing failed order_id=%s qty=%s px=%s", order_id, qty, price)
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
            state = self._basket_state(now)
            snap = self.snapshot()
            pos_desc = ", ".join([f"{s}={int(self.positions.get(s, 0))}" for s in self.SYMBOLS])

            if state:
                LOG.info(
                    "status pnl=%.2f sum=%.2f edge=%.2f positions={%s} cash=%s",
                    snap["estimated_pnl"],
                    state["sum_mid"],
                    state["edge"],
                    pos_desc,
                    snap["cash"],
                )
            else:
                LOG.info("status pnl=%.2f positions={%s} state=MISSING", snap["estimated_pnl"], pos_desc)

            await asyncio.sleep(self.config.status_interval_seconds)

    async def refresh_loop(self) -> None:
        while not self.shutting_down:
            await self._step()
            await asyncio.sleep(self.config.process_interval_seconds)

    async def process_loop(self) -> None:
        # Backwards-compatible alias used by older tooling/scripts.
        await self.refresh_loop()

    async def shutdown(self) -> None:
        self.shutting_down = True
        for s in self.SYMBOLS:
            with contextlib.suppress(Exception):
                await self.executors[s].cancel_all()


async def run_bot(args: argparse.Namespace) -> None:
    load_env_file(args.env_file)
    if not (args.host and args.username and args.password):
        raise SystemExit("Missing host/username/password. Use .env or CLI flags.")

    config = BotConfig(
        order_size=args.order_size,
        max_units=args.max_units,
        min_profit_ticks=args.min_profit_ticks,
        max_spread=args.max_spread,
        force_market_orders=args.force_market_orders,
        max_component_age_seconds=args.max_component_age_seconds,
        stale_order_seconds=args.stale_order_seconds,
        min_trade_cooldown_seconds=args.min_trade_cooldown_seconds,
        process_interval_seconds=args.process_interval_seconds,
        status_interval_seconds=args.status_interval_seconds,
    )

    bot = DutchArbBot(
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
    deadline = time.monotonic() + args.duration if args.duration > 0 else None

    while not bot.connected and not stop_event.is_set():
        if connect_task.done():
            connect_task.result()
        if deadline and time.monotonic() >= deadline:
            stop_event.set()
            break
        await asyncio.sleep(0.1)

    if not bot.connected:
        raise SystemExit("Bot failed to authenticate.")

    for s in bot.SYMBOLS:
        bot.executors[s].note_existing_position(time.monotonic())

    inherited_orders = [
        order_id
        for order_id, order_info in bot.open_orders.items()
        if order_info[0].symbol in bot.SYMBOLS
    ]
    if inherited_orders:
        LOG.warning("Starting with inherited open orders=%s", inherited_orders)

    LOG.info("Connected. dry_run=%s max_units=%s", args.dry_run, config.max_units)
    status_task = asyncio.create_task(bot.status_loop())
    refresh_task = asyncio.create_task(bot.refresh_loop())

    try:
        while not stop_event.is_set():
            if connect_task.done():
                connect_task.result()
            if deadline and time.monotonic() >= deadline:
                stop_event.set()
                break
            await asyncio.sleep(0.25)
    finally:
        status_task.cancel()
        refresh_task.cancel()
        await bot.shutdown()
        for t in (status_task, refresh_task, connect_task):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t


def _coalesce_arg(value: Optional[str], env_key: str) -> Optional[str]:
    return value if value is not None else os.environ.get(env_key)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Dutch Arb Bot (Prediction Market Sum Arb)")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--host", default=None)
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--log-dir", default="logs/dutch-arb")
    parser.add_argument("--duration", type=float, default=0.0, help="0 means run until Ctrl+C")
    parser.add_argument("--dry-run", action="store_true")

    parser.add_argument("--order-size", type=int, default=1)
    parser.add_argument("--max-units", type=int, default=10)
    parser.add_argument("--min-profit-ticks", type=float, default=2.0)
    parser.add_argument("--entry-threshold", dest="min_profit_ticks", type=float, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    parser.add_argument("--max-spread", type=int, default=15)
    parser.add_argument("--force-market-orders", action="store_true")

    parser.add_argument("--max-component-age-seconds", type=float, default=1.0)
    parser.add_argument("--stale-order-seconds", type=float, default=0.75)
    parser.add_argument("--min-trade-cooldown-seconds", type=float, default=0.5)
    parser.add_argument("--process-interval-seconds", type=float, default=0.20)
    parser.add_argument("--status-interval-seconds", type=float, default=5.0)

    return parser.parse_args()


def main():
    args = parse_args()
    load_env_file(args.env_file)
    args.host = _coalesce_arg(args.host, "UTC_HOST")
    args.username = _coalesce_arg(args.username, "UTC_USERNAME")
    args.password = _coalesce_arg(args.password, "UTC_PASSWORD")

    configure_strategy_logging(Path(args.log_dir), logger=LOG)
    write_run_metadata(Path(args.log_dir), args=vars(args), logger=LOG)

    try:
        asyncio.run(run_bot(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
