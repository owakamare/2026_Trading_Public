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

from case1_action_engine import ActionType, SingleSymbolTakerExecutor, StrategyAction, TakerExecutionConfig
from case1_logging import configure_strategy_logging, write_run_metadata
from case1_live_tools import NotebookXChangeClient, load_env_file


LOG = logging.getLogger("etf_basket_rv")


@dataclass
class BotConfig:
    order_size: int = 1
    max_position: int = 1
    entry_size_intercept: int = 1
    force_market_orders: bool = False
    basket_intercept: float = 37.04
    basket_weight_a: float = 0.992
    basket_weight_b: float = 1.041
    basket_weight_c: float = 0.933
    entry_residual_abs: float = 12.0
    entry_residual_per_extra_unit: float = 10.0
    exit_residual_abs: float = 3.0
    min_hold_seconds: float = 0.75
    base_hold_seconds: float = 2.0
    hold_seconds_per_entry_residual: float = 0.20
    hold_residual_cap: float = 40.0
    max_hold_seconds: float = 7.0
    adverse_move_ticks: float = 4.0
    take_profit_ticks: float = 10.0
    min_trade_cooldown_seconds: float = 1.0
    max_etf_spread: int = 12
    max_component_age_seconds: float = 1.5
    require_conversion_edge: bool = False
    min_conversion_edge: float = 0.0
    conversion_fee_ticks: float = 5.0
    news_cooldown_seconds: float = 2.0
    earnings_cooldown_seconds: float = 6.0
    stale_order_seconds: float = 1.0
    refresh_interval_seconds: float = 0.5
    status_interval_seconds: float = 5.0

    def execution_config(self) -> TakerExecutionConfig:
        return TakerExecutionConfig(
            order_size=self.order_size,
            max_position=self.max_position,
            stale_order_seconds=self.stale_order_seconds,
            min_trade_cooldown_seconds=self.min_trade_cooldown_seconds,
            flatten_full_exit=True,
            force_market_orders=self.force_market_orders,
        )


class EtfBasketResidualBot(NotebookXChangeClient):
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

        self.latest_mids: dict[str, Optional[float]] = {"A": None, "B": None, "C": None, "ETF": None}
        self.mid_update_time: dict[str, float] = {symbol: float("-inf") for symbol in self.latest_mids}
        self.suspend_until: float = float("-inf")

        self.executor = SingleSymbolTakerExecutor(
            self,
            "ETF",
            config.execution_config(),
            LOG,
            dry_run=dry_run,
        )

    def _etf_best_prices(self) -> tuple[Optional[int], Optional[int], Optional[float]]:
        tob = self._top_of_book("ETF")
        return tob["best_bid_px"], tob["best_ask_px"], tob["mid_px"]

    def _fair_etf(self) -> Optional[float]:
        a_mid = self.latest_mids["A"]
        b_mid = self.latest_mids["B"]
        c_mid = self.latest_mids["C"]
        if a_mid is None or b_mid is None or c_mid is None:
            return None
        return (
            self.config.basket_intercept
            + self.config.basket_weight_a * a_mid
            + self.config.basket_weight_b * b_mid
            + self.config.basket_weight_c * c_mid
        )

    def _components_are_fresh(self, now: float) -> bool:
        for symbol in ("A", "B", "C"):
            if self.latest_mids[symbol] is None:
                return False
            age = now - self.mid_update_time[symbol]
            if age > self.config.max_component_age_seconds:
                return False
        return True

    def _residual_state(self, now: float) -> Optional[dict[str, float]]:
        if not self._components_are_fresh(now):
            return None
        etf_tob = self._top_of_book("ETF")
        a_tob = self._top_of_book("A")
        b_tob = self._top_of_book("B")
        c_tob = self._top_of_book("C")
        etf_bid = etf_tob.get("best_bid_px")
        etf_ask = etf_tob.get("best_ask_px")
        etf_mid = etf_tob.get("mid_px")
        a_bid = a_tob.get("best_bid_px")
        a_ask = a_tob.get("best_ask_px")
        a_mid = a_tob.get("mid_px")
        b_bid = b_tob.get("best_bid_px")
        b_ask = b_tob.get("best_ask_px")
        b_mid = b_tob.get("mid_px")
        c_bid = c_tob.get("best_bid_px")
        c_ask = c_tob.get("best_ask_px")
        c_mid = c_tob.get("mid_px")
        if None in (
            etf_bid,
            etf_ask,
            etf_mid,
            a_bid,
            a_ask,
            a_mid,
            b_bid,
            b_ask,
            b_mid,
            c_bid,
            c_ask,
            c_mid,
        ):
            return None
        if etf_ask <= etf_bid or a_ask <= a_bid or b_ask <= b_bid or c_ask <= c_bid:
            return None
        fair_etf = (
            self.config.basket_intercept
            + self.config.basket_weight_a * float(a_mid)
            + self.config.basket_weight_b * float(b_mid)
            + self.config.basket_weight_c * float(c_mid)
        )
        residual = float(etf_mid) - fair_etf
        to_edge = float(etf_bid) - (float(a_ask) + float(b_ask) + float(c_ask)) - self.config.conversion_fee_ticks
        from_edge = (float(a_bid) + float(b_bid) + float(c_bid)) - float(etf_ask) - self.config.conversion_fee_ticks
        return {
            "residual": residual,
            "fair_etf": fair_etf,
            "etf_mid": float(etf_mid),
            "etf_spread": float(etf_ask - etf_bid),
            "a_mid": float(a_mid),
            "b_mid": float(b_mid),
            "c_mid": float(c_mid),
            "to_edge": to_edge,
            "from_edge": from_edge,
            "best_conversion_edge": max(to_edge, from_edge),
        }

    def _entry_conversion_gate_ok(self, target_position: int, state: Optional[dict[str, float]]) -> bool:
        if target_position == 0:
            return True
        if state is None:
            return False
        if not self.config.require_conversion_edge:
            return True
        directional_edge = state["from_edge"] if target_position > 0 else state["to_edge"]
        return directional_edge >= self.config.min_conversion_edge

    def _position_hold_limit(self) -> float:
        entry_residual = self.executor.entry_lag
        if entry_residual is None:
            return self.config.max_hold_seconds
        residual_for_sizing = min(abs(entry_residual), self.config.hold_residual_cap)
        hold_limit = self.config.base_hold_seconds + self.config.hold_seconds_per_entry_residual * residual_for_sizing
        return max(self.config.min_hold_seconds, min(self.config.max_hold_seconds, hold_limit))

    def _residual_target_position(self, residual: float) -> int:
        base_units = max(1, min(self.config.max_position, int(self.config.entry_size_intercept)))
        if residual <= -self.config.entry_residual_abs:
            target_abs = base_units
            if self.config.max_position > 1 and self.config.entry_residual_per_extra_unit > 0:
                extra = abs(residual) - self.config.entry_residual_abs
                target_abs += int(max(0.0, extra) // self.config.entry_residual_per_extra_unit)
            return min(self.config.max_position, target_abs)
        if residual >= self.config.entry_residual_abs:
            target_abs = base_units
            if self.config.max_position > 1 and self.config.entry_residual_per_extra_unit > 0:
                extra = abs(residual) - self.config.entry_residual_abs
                target_abs += int(max(0.0, extra) // self.config.entry_residual_per_extra_unit)
            return -min(self.config.max_position, target_abs)
        return 0

    def _strategy_action(self, now: float) -> Optional[StrategyAction]:
        position = self.executor.current_position
        state = self._residual_state(now)
        hold_time = self.executor.hold_time(now)
        _etf_bid, _etf_ask, etf_mid = self._etf_best_prices()
        net_unrealized_ticks = self.executor.unrealized_ticks(etf_mid)
        post_entry_move_ticks = self.executor.post_entry_move_ticks(etf_mid)
        hold_limit = self._position_hold_limit()

        target_position = 0
        if now >= self.suspend_until and state is not None and state["etf_spread"] <= self.config.max_etf_spread:
            target_position = self._residual_target_position(state["residual"])
            if not self._entry_conversion_gate_ok(target_position, state):
                target_position = 0

        if position == 0:
            if target_position == 0:
                return None
            target_qty = abs(target_position)
            metadata = {"side": "buy" if target_position > 0 else "sell", "lag": state["residual"], **state}
            metadata["directional_conversion_edge"] = state["from_edge"] if target_position > 0 else state["to_edge"]
            metadata["target_position"] = target_position
            metadata["target_qty"] = target_qty
            return StrategyAction(
                kind=ActionType.ENTER_LONG if target_position > 0 else ActionType.ENTER_SHORT,
                symbol="ETF",
                reason="basket_residual",
                qty=target_qty,
                metadata=metadata,
            )

        should_exit = False
        reason = ""
        residual_value = 0.0
        meta: dict[str, float | str] = {
            "hold_time": -1.0 if hold_time is None else hold_time,
            "hold_limit": hold_limit,
        }
        if net_unrealized_ticks is not None:
            meta["net_unrealized_ticks"] = net_unrealized_ticks
        if post_entry_move_ticks is not None:
            meta["post_entry_move_ticks"] = post_entry_move_ticks

        if state is not None:
            residual_value = state["residual"]
            meta.update(state)
            if position > 0 and residual_value >= -self.config.exit_residual_abs:
                should_exit = True
                reason = f"residual_closed residual={residual_value:.2f}"
            elif position < 0 and residual_value <= self.config.exit_residual_abs:
                should_exit = True
                reason = f"residual_closed residual={residual_value:.2f}"

        if (
            not should_exit
            and hold_time is not None
            and hold_time >= self.config.min_hold_seconds
            and post_entry_move_ticks is not None
            and post_entry_move_ticks <= -self.config.adverse_move_ticks
        ):
            should_exit = True
            reason = f"adverse_stop move={post_entry_move_ticks:.2f}"

        if (
            not should_exit
            and hold_time is not None
            and hold_time >= self.config.min_hold_seconds
            and net_unrealized_ticks is not None
            and net_unrealized_ticks >= self.config.take_profit_ticks
        ):
            should_exit = True
            reason = f"take_profit net={net_unrealized_ticks:.2f}"

        if not should_exit and hold_time is not None and hold_time >= hold_limit:
            should_exit = True
            reason = f"time_stop hold={hold_time:.2f} limit={hold_limit:.2f}"

        if not should_exit:
            if target_position != 0 and position * target_position > 0 and abs(target_position) > abs(position):
                add_qty = abs(target_position) - abs(position)
                metadata = dict(state) if state is not None else {}
                metadata["side"] = "buy" if target_position > 0 else "sell"
                metadata["lag"] = residual_value
                if state is not None:
                    metadata["directional_conversion_edge"] = (
                        state["from_edge"] if target_position > 0 else state["to_edge"]
                    )
                metadata["target_position"] = target_position
                metadata["target_qty"] = add_qty
                return StrategyAction(
                    kind=ActionType.ENTER_LONG if target_position > 0 else ActionType.ENTER_SHORT,
                    symbol="ETF",
                    reason="basket_residual_scale_in",
                    qty=add_qty,
                    metadata=metadata,
                )
            return None

        meta["lag"] = residual_value
        return StrategyAction(
            kind=ActionType.EXIT,
            symbol="ETF",
            reason=reason,
            metadata=meta,
        )

    async def _step(self, now: Optional[float] = None) -> None:
        if self.shutting_down:
            return
        now = time.monotonic() if now is None else now
        await self.executor.step(self._strategy_action(now), now=now)

    async def bot_handle_book_update(self, symbol: str) -> None:
        await super().bot_handle_book_update(symbol)
        if symbol in self.latest_mids:
            mid = self._top_of_book(symbol).get("mid_px")
            if mid is not None:
                self.latest_mids[symbol] = float(mid)
                self.mid_update_time[symbol] = time.monotonic()
        if symbol in {"A", "B", "C", "ETF"}:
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
        await super().bot_handle_order_fill(order_id, qty, price)
        self.executor.on_fill(order_id, qty, price)
        await self._step()

    async def bot_handle_cancel_response(self, order_id: str, success: bool, error: Optional[str]) -> None:
        await super().bot_handle_cancel_response(order_id, success, error)
        self.executor.on_cancel_response(order_id, success, error)

    async def bot_handle_order_rejected(self, order_id: str, reason: str) -> None:
        await super().bot_handle_order_rejected(order_id, reason)
        self.executor.on_order_rejected(order_id, reason)

    async def status_loop(self) -> None:
        while True:
            _etf_bid, _etf_ask, etf_mid = self._etf_best_prices()
            now = time.monotonic()
            state = self._residual_state(now)
            action = self._strategy_action(now)
            snap = self.snapshot()
            bot_realized = self.executor.realized_pnl_ticks
            bot_pnl = self.executor.marked_pnl_ticks(etf_mid)
            LOG.info(
                "status pnl=%.2f bot_pnl=%.2f bot_realized=%.2f cash=%s etf_pos=%s etf_mid=%s fair_etf=%s residual=%s spread=%s to_edge=%s from_edge=%s gate=%s gate_min=%s action=%s open_orders=%d",
                snap["estimated_pnl"],
                bot_pnl,
                bot_realized,
                snap["cash"],
                self.executor.current_position,
                etf_mid,
                None if state is None else round(state["fair_etf"], 2),
                None if state is None else round(state["residual"], 2),
                None if state is None else round(state["etf_spread"], 2),
                None if state is None else round(state["to_edge"], 2),
                None if state is None else round(state["from_edge"], 2),
                self.config.require_conversion_edge,
                self.config.min_conversion_edge,
                None if action is None else {
                    "kind": action.kind.value,
                    "reason": action.reason,
                },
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
        order_size=args.order_size,
        max_position=args.max_position,
        entry_size_intercept=args.entry_size_intercept,
        force_market_orders=args.force_market_orders,
        basket_intercept=args.basket_intercept,
        basket_weight_a=args.basket_weight_a,
        basket_weight_b=args.basket_weight_b,
        basket_weight_c=args.basket_weight_c,
        entry_residual_abs=args.entry_residual_abs,
        entry_residual_per_extra_unit=args.entry_residual_per_extra_unit,
        exit_residual_abs=args.exit_residual_abs,
        min_hold_seconds=args.min_hold_seconds,
        base_hold_seconds=args.base_hold_seconds,
        hold_seconds_per_entry_residual=args.hold_seconds_per_entry_residual,
        hold_residual_cap=args.hold_residual_cap,
        max_hold_seconds=args.max_hold_seconds,
        adverse_move_ticks=args.adverse_move_ticks,
        take_profit_ticks=args.take_profit_ticks,
        min_trade_cooldown_seconds=args.min_trade_cooldown_seconds,
        max_etf_spread=args.max_etf_spread,
        max_component_age_seconds=args.max_component_age_seconds,
        require_conversion_edge=args.require_conversion_edge,
        min_conversion_edge=args.min_conversion_edge,
        conversion_fee_ticks=args.conversion_fee_ticks,
        news_cooldown_seconds=args.news_cooldown_seconds,
        earnings_cooldown_seconds=args.earnings_cooldown_seconds,
        stale_order_seconds=args.stale_order_seconds,
        refresh_interval_seconds=args.refresh_interval_seconds,
        status_interval_seconds=args.status_interval_seconds,
    )

    bot = EtfBasketResidualBot(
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
        order_id for order_id, order_info in bot.open_orders.items() if order_info[0].symbol == "ETF"
    ]
    if inherited_orders:
        LOG.warning("Starting with inherited ETF open orders=%s", inherited_orders)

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
    parser = argparse.ArgumentParser(description="ETF basket-residual mean-reversion bot for UTC Case 1")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--host", default=None)
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--log-dir", default="logs/etf-basket-rv")
    parser.add_argument("--duration", type=float, default=0.0, help="0 means run until Ctrl+C")
    parser.add_argument("--dry-run", action="store_true")

    parser.add_argument("--order-size", type=int, default=1)
    parser.add_argument("--max-position", type=int, default=1)
    parser.add_argument(
        "--entry-size-intercept",
        type=int,
        default=1,
        help="Base units for the first entry at threshold before residual-based extra-unit scaling.",
    )
    parser.add_argument("--force-market-orders", action="store_true")
    parser.add_argument("--basket-intercept", type=float, default=37.04)
    parser.add_argument("--basket-weight-a", type=float, default=0.992)
    parser.add_argument("--basket-weight-b", type=float, default=1.041)
    parser.add_argument("--basket-weight-c", type=float, default=0.933)
    parser.add_argument("--entry-residual-abs", type=float, default=12.0)
    parser.add_argument("--entry-residual-per-extra-unit", type=float, default=10.0)
    parser.add_argument("--exit-residual-abs", type=float, default=3.0)
    parser.add_argument("--min-hold-seconds", type=float, default=0.75)
    parser.add_argument("--base-hold-seconds", type=float, default=2.0)
    parser.add_argument("--hold-seconds-per-entry-residual", type=float, default=0.20)
    parser.add_argument("--hold-residual-cap", type=float, default=40.0)
    parser.add_argument("--max-hold-seconds", type=float, default=7.0)
    parser.add_argument("--adverse-move-ticks", type=float, default=4.0)
    parser.add_argument("--take-profit-ticks", type=float, default=10.0)
    parser.add_argument("--min-trade-cooldown-seconds", type=float, default=1.0)
    parser.add_argument("--max-etf-spread", type=int, default=12)
    parser.add_argument("--max-component-age-seconds", type=float, default=1.5)
    parser.add_argument("--require-conversion-edge", dest="require_conversion_edge", action="store_true")
    parser.add_argument("--no-require-conversion-edge", dest="require_conversion_edge", action="store_false")
    parser.set_defaults(require_conversion_edge=False)
    parser.add_argument("--min-conversion-edge", type=float, default=0.0)
    parser.add_argument("--conversion-fee-ticks", type=float, default=5.0)
    parser.add_argument("--news-cooldown-seconds", type=float, default=2.0)
    parser.add_argument("--earnings-cooldown-seconds", type=float, default=6.0)
    parser.add_argument("--stale-order-seconds", type=float, default=1.0)
    parser.add_argument("--refresh-interval-seconds", type=float, default=0.5)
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
