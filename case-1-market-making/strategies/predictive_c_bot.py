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
    aggregate_executor_pnl,
)
from case1_logging import configure_strategy_logging, write_run_metadata
from case1_live_tools import NotebookXChangeClient, load_env_file
from case1_valuation import Case1Valuer

LOG = logging.getLogger("predictive_c")


@dataclass
class BotConfig:
    symbol: str = "C"
    r_hike_symbol: str = "R_HIKE"
    r_hold_symbol: str = "R_HOLD"
    r_cut_symbol: str = "R_CUT"

    order_size: int = 5
    max_units: int = 40
    force_market_orders: bool = False

    initial_eps: float = 2.0
    min_value_edge: float = 2.0

    min_hold_seconds: float = 0.20
    adverse_move_ticks: float = 15.0
    take_profit_ticks: float = 30.0
    max_hold_seconds: float = 8.0
    max_component_age_seconds: float = 1.0
    stale_order_seconds: float = 0.5
    min_trade_cooldown_seconds: float = 0.1
    hybrid_execution: bool = True
    entry_market_residual_abs: float = 14.0
    passive_entry_timeout_seconds: float = 0.35
    passive_exit_timeout_seconds: float = 0.35

    status_interval_seconds: float = 5.0
    refresh_interval_seconds: float = 0.1

    def execution_config(self) -> TakerExecutionConfig:
        return TakerExecutionConfig(
            order_size=self.order_size,
            max_position=self.max_units,
            stale_order_seconds=self.stale_order_seconds,
            min_trade_cooldown_seconds=self.min_trade_cooldown_seconds,
            flatten_full_exit=True,
            force_market_orders=self.force_market_orders,
        )


class PredictiveCBot(NotebookXChangeClient):
    """Predictive arbitrage bot for C that leans on the rate markets."""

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
        self.executor = SingleSymbolTakerExecutor(
            self,
            self.symbol,
            config.execution_config(),
            LOG,
            dry_run=dry_run,
        )

        self.current_eps: float = config.initial_eps
        self.rate_symbols = (
            config.r_hike_symbol,
            config.r_hold_symbol,
            config.r_cut_symbol,
        )
        self.latest_rates: dict[str, float] = {
            config.r_hike_symbol: 50.0,
            config.r_hold_symbol: 50.0,
            config.r_cut_symbol: 50.0,
        }
        self.mid_update_time: dict[str, float] = {
            self.symbol: float("-inf"),
            **{s: float("-inf") for s in self.rate_symbols},
        }
        self.yield_t: float = Case1Valuer.Y0
        self.fair_value: float = 0.0
        self.update_count: int = 0
        self._update_fair_value()

    def _best_prices(self) -> tuple[Optional[int], Optional[int], Optional[float]]:
        tob = self._top_of_book(self.symbol)
        return tob["best_bid_px"], tob["best_ask_px"], tob.get("mid_px")

    def _rates_fresh(self, now: float) -> bool:
        return all(now - self.mid_update_time[s] <= self.config.max_component_age_seconds for s in self.rate_symbols)

    def _state(self, now: float) -> Optional[dict[str, float]]:
        bid, ask, mid = self._best_prices()
        if None in (bid, ask, mid) or ask <= bid:
            return None
        if now - self.mid_update_time[self.symbol] > self.config.max_component_age_seconds:
            return None
        if not self._rates_fresh(now):
            return None
        return {
            "bid": float(bid),
            "ask": float(ask),
            "mid": float(mid),
            "spread": float(ask - bid),
        }

    def _update_fair_value(self) -> None:
        """Re-calculate fair value based on normalized R-market probabilities."""
        qh = self.latest_rates.get(self.config.r_hike_symbol, 0.0)
        qld = self.latest_rates.get(self.config.r_hold_symbol, 0.0)
        qc = self.latest_rates.get(self.config.r_cut_symbol, 0.0)

        # Normalize: R-markets should represent probabilities summing to 1.0
        total = qh + qld + qc
        if total > 0.1:
            qh_n, qld_n, qc_n = qh / total, qld / total, qc / total
            self.yield_t = Case1Valuer.calculate_yield(qh_n, qld_n, qc_n)
            fv_raw = Case1Valuer.value_stock_c(self.current_eps, self.yield_t)
            # Safety: C should stay within reasonable bounds
            self.fair_value = max(100.0, min(fv_raw, 5000.0))
        else:
            self.yield_t = Case1Valuer.Y0
            self.fair_value = Case1Valuer.value_stock_c(self.current_eps, self.yield_t)

    def _plan_target(
        self, now: float, state: Optional[dict[str, float]]
    ) -> tuple[int, str, dict[str, float | int | str]]:
        pos = self.executor.current_position
        target = 0
        reason = "waiting"

        if state is None:
            # Do not force-flatten solely because one book update is stale/missing.
            # Forced exits on temporary data gaps create churn and spread bleed.
            target = pos
            reason = "waiting" if pos == 0 else "state_unavailable_hold"
            meta = {
                "mid": 0.0,
                "fv": self.fair_value,
                "yield": self.yield_t,
                "pos": pos,
                "target": target,
            }
            return target, reason, meta

        mid = state["mid"]
        edge = self.config.min_value_edge
        diff = mid - self.fair_value

        if diff < -edge:
            target = self.config.max_units
            reason = "undervalued"
        elif diff > edge:
            target = -self.config.max_units
            reason = "overvalued"
        elif pos != 0:
            if abs(diff) < edge * 0.3:
                target = 0
                reason = "converged"
            else:
                target = pos
                reason = "holding"

        hold_time = self.executor.hold_time(now)
        move = self.executor.post_entry_move_ticks(mid)
        if pos != 0 and move is not None and (hold_time is None or hold_time >= self.config.min_hold_seconds):
            if move <= -self.config.adverse_move_ticks:
                target = 0
                reason = f"adverse_stop({move:.1f})"
            elif move >= self.config.take_profit_ticks:
                target = 0
                reason = f"take_profit({move:.1f})"
        if pos != 0 and hold_time is not None and hold_time >= self.config.max_hold_seconds:
            target = 0
            reason = f"time_stop({hold_time:.1f})"

        meta = {
            "mid": float(state["mid"]) if state else 0.0,
            "fv": self.fair_value,
            "yield": self.yield_t,
            "residual": diff if state is not None else 0.0,
            "pos": pos,
            "target": target,
        }
        return target, reason, meta

    def _apply_execution_hints(
        self,
        action: StrategyAction,
        *,
        reason: str,
        metadata: dict[str, float | int | str],
    ) -> StrategyAction:
        if not self.config.hybrid_execution:
            return action

        hinted = dict(metadata)
        residual_abs = abs(float(hinted.get("residual", 0.0)))

        if action.kind in (ActionType.ENTER_LONG, ActionType.ENTER_SHORT):
            if residual_abs >= self.config.entry_market_residual_abs:
                hinted["execution_order_style"] = "market"
            else:
                hinted["execution_order_style"] = "passive_limit"
                hinted["stale_after_seconds"] = self.config.passive_entry_timeout_seconds
                hinted["stale_escalate_to_market"] = True
        elif action.kind == ActionType.EXIT:
            is_risk_exit = reason.startswith("adverse_stop") or reason.startswith("time_stop") or reason == "flip"
            if is_risk_exit:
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

    def _is_executor_order(self, order_id: str) -> bool:
        if order_id == self.executor.active_order_id:
            return True
        return order_id in self.executor._known_orders  # noqa: SLF001 - used for robust fill/cancel routing.

    async def _step(self, now: Optional[float] = None) -> None:
        if self.shutting_down:
            return
        now = time.monotonic() if now is None else now
        state = self._state(now)
        target, reason, meta = self._plan_target(now, state)

        current = self.executor.current_position
        action: Optional[StrategyAction] = None
        if current != target:
            if target == 0:
                action = StrategyAction(kind=ActionType.EXIT, symbol=self.symbol, reason=reason, metadata=meta)
            elif current == 0:
                action = StrategyAction(
                    kind=ActionType.ENTER_LONG if target > 0 else ActionType.ENTER_SHORT,
                    symbol=self.symbol,
                    reason=reason,
                    qty=abs(target),
                    metadata=meta,
                )
            elif current * target > 0 and abs(target) > abs(current):
                action = StrategyAction(
                    kind=ActionType.ENTER_LONG if target > 0 else ActionType.ENTER_SHORT,
                    symbol=self.symbol,
                    reason=f"{reason}_scale",
                    qty=abs(target) - abs(current),
                    metadata=meta,
                )
            else:
                action = StrategyAction(kind=ActionType.EXIT, symbol=self.symbol, reason="flip", metadata=meta)

        if action:
            action = self._apply_execution_hints(action, reason=reason, metadata=meta)
            await self.executor.step(action, now=now)

    async def bot_handle_book_update(self, symbol: str) -> None:
        await super().bot_handle_book_update(symbol)
        now = time.monotonic()
        if symbol == self.symbol:
            self.mid_update_time[symbol] = now
            await self._step(now)
        elif symbol in self.latest_rates:
            mid = self._top_of_book(symbol).get("mid_px")
            if mid is not None:
                self.mid_update_time[symbol] = now
                self.latest_rates[symbol] = float(mid)
                self._update_fair_value()
                await self._step(now)

    async def bot_handle_news(self, news: dict) -> None:
        await super().bot_handle_news(news)
        if news.get("kind") == "structured":
            nd = news.get("new_data", {})
            if nd.get("structured_subtype") == "earnings":
                asset = nd.get("asset") or news.get("symbol")
                if asset == self.symbol:
                    val = nd.get("value")
                    if val is not None:
                        self.current_eps = float(val)
                        self._update_fair_value()
                        LOG.info("earnings_update eps=%.4f fv=%.1f", self.current_eps, self.fair_value)
        await self._step()

    async def status_loop(self) -> None:
        while not self.shutting_down:
            now = time.monotonic()
            snap = self.snapshot()
            state = self._state(now)
            pnl = aggregate_executor_pnl(
                {self.symbol: self.executor},
                {self.symbol: state["mid"] if state else None},
            )

            LOG.info(
                "status pnl=%.2f bot_pnl=%.2f bot_realized=%.2f cash=%s pos=%d mid=%s fv=%.1f yield=%.6f open_orders=%d",
                snap["estimated_pnl"],
                pnl["marked_pnl_ticks"],
                pnl["realized_pnl_ticks"],
                snap["cash"],
                int(self.positions.get(self.symbol, 0)),
                f"{state['mid']:.1f}" if state else "None",
                self.fair_value,
                self.yield_t,
                len(snap["open_orders"]),
            )
            await asyncio.sleep(self.config.status_interval_seconds)

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int) -> None:
        await super().bot_handle_order_fill(order_id, qty, price)
        if self._is_executor_order(order_id):
            self.executor.on_fill(order_id, qty, price)
        else:
            LOG.warning("fill routing failed order_id=%s qty=%s px=%s (unrouted)", order_id, qty, price)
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
    parser = argparse.ArgumentParser(description="Predictive C bot")
    parser.add_argument("--env-file", type=str, default=".env")
    parser.add_argument("--host", type=str, default=None)
    parser.add_argument("--username", type=str, default=None)
    parser.add_argument("--password", type=str, default=None)
    parser.add_argument("--log-dir", type=str, default="logs/predictive-c")
    parser.add_argument("--dry-run", action="store_true")

    parser.add_argument("--order-size", type=int, default=5)
    parser.add_argument("--initial-size", dest="order_size", type=int, help="Deprecated alias for --order-size.")
    parser.add_argument("--max-units", type=int, default=40)
    parser.add_argument("--min-value-edge", type=float, default=2.0)
    parser.add_argument("--initial-eps", type=float, default=2.0)
    parser.add_argument("--min-hold-seconds", type=float, default=0.20)
    parser.add_argument("--adverse-move-ticks", type=float, default=15.0)
    parser.add_argument("--take-profit-ticks", type=float, default=30.0)
    parser.add_argument("--max-hold-seconds", type=float, default=8.0)
    parser.add_argument("--max-component-age-seconds", type=float, default=1.0)
    parser.add_argument("--stale-order-seconds", type=float, default=0.5)
    parser.add_argument("--min-trade-cooldown-seconds", type=float, default=0.1)
    parser.add_argument("--hybrid-execution", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--entry-market-residual-abs", type=float, default=14.0)
    parser.add_argument("--passive-entry-timeout-seconds", type=float, default=0.35)
    parser.add_argument("--passive-exit-timeout-seconds", type=float, default=0.35)
    parser.add_argument("--refresh-interval-seconds", type=float, default=0.1)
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
        initial_eps=args.initial_eps,
        min_value_edge=args.min_value_edge,
        min_hold_seconds=args.min_hold_seconds,
        adverse_move_ticks=args.adverse_move_ticks,
        take_profit_ticks=args.take_profit_ticks,
        max_hold_seconds=args.max_hold_seconds,
        max_component_age_seconds=args.max_component_age_seconds,
        stale_order_seconds=args.stale_order_seconds,
        min_trade_cooldown_seconds=args.min_trade_cooldown_seconds,
        hybrid_execution=args.hybrid_execution,
        entry_market_residual_abs=args.entry_market_residual_abs,
        passive_entry_timeout_seconds=args.passive_entry_timeout_seconds,
        passive_exit_timeout_seconds=args.passive_exit_timeout_seconds,
        status_interval_seconds=args.status_interval_seconds,
        refresh_interval_seconds=args.refresh_interval_seconds,
    )

    bot = PredictiveCBot(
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

    def _request_stop(*_args) -> None:
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _request_stop)

    try:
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

        LOG.info(
            "Connected. dry_run=%s order_size=%s max_units=%s min_value_edge=%.2f hybrid=%s entry_market_resid=%.2f",
            args.dry_run,
            config.order_size,
            config.max_units,
            config.min_value_edge,
            config.hybrid_execution,
            config.entry_market_residual_abs,
        )

        status_task = asyncio.create_task(bot.status_loop())
        refresh_task = asyncio.create_task(bot.refresh_loop())

        while not stop_event.is_set():
            if connect_task.done():
                connect_task.result()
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
        connect_task.cancel()
        with contextlib.suppress(Exception):
            await bot.shutdown()
        for task in (status_task, refresh_task, connect_task):
            if task:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task


def main() -> None:
    args = parse_args()

    configure_strategy_logging(Path(args.log_dir), logger=LOG)
    write_run_metadata(Path(args.log_dir), args=vars(args), logger=LOG)

    try:
        asyncio.run(run_bot(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
