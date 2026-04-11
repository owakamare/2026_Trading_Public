from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from utcxchangelib import Side

CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from case1_logging import configure_strategy_logging, write_run_metadata
from case1_live_tools import NotebookXChangeClient, load_env_file


LOG = logging.getLogger("pre_resolution_sweep")


@dataclass
class SweepConfig:
    sweep_tick: int = 3750
    resolution_tick: int = 4050

    max_position: int = 100
    order_size: int = 5
    max_sweep_orders: int = 20
    min_seconds_between_orders: float = 0.05

    max_limit_price: int = 999
    limit_aggression_ticks: int = 0
    allow_market_fallback: bool = True
    winner_reselect_each_order: bool = True

    cancel_before_sweep: bool = True
    cancel_wait_seconds: float = 0.10

    refresh_interval_seconds: float = 0.20
    status_interval_seconds: float = 5.0


class PreResolutionSweepBot(NotebookXChangeClient):
    RATE_SYMBOLS = ("R_HIKE", "R_CUT", "R_HOLD")

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        log_dir: Path,
        config: SweepConfig,
    ) -> None:
        super().__init__(host, username, password, log_dir)
        self.config = config

        self.current_tick: int = 0
        self.market_resolved: bool = False
        self.sweep_triggered: bool = False
        self.sweep_completed: bool = False
        self.cancel_done: bool = False

        self.winner_symbol: Optional[str] = None
        self.last_submit_at: float = float("-inf")
        self.sweep_orders_sent: int = 0
        self.sweep_qty_submitted: int = 0
        self._sweep_lock = asyncio.Lock()

    def _extract_tick(self, news_release: dict) -> Optional[int]:
        tick = news_release.get("tick")
        if isinstance(tick, (int, float)):
            return int(tick)
        new_data = news_release.get("new_data")
        if isinstance(new_data, dict):
            nested_tick = new_data.get("tick")
            if isinstance(nested_tick, (int, float)):
                return int(nested_tick)
        return None

    def _pick_winner_symbol(self) -> Optional[str]:
        candidates: list[tuple[int, int, str]] = []
        for symbol in self.RATE_SYMBOLS:
            tob = self._top_of_book(symbol)
            bid = tob.get("best_bid_px")
            ask = tob.get("best_ask_px")
            if not isinstance(bid, int):
                continue
            spread = 10_000 if not isinstance(ask, int) else max(0, ask - bid)
            # Rank by highest bid first, then tightest spread.
            candidates.append((bid, -spread, symbol))
        if not candidates:
            return None
        candidates.sort(reverse=True)
        return candidates[0][2]

    def _target_buy_qty(self, symbol: str) -> int:
        pos = int(self.positions.get(symbol, 0))
        return max(0, int(self.config.max_position) - pos)

    def _limit_price_for_buy(self, symbol: str) -> Optional[int]:
        tob = self._top_of_book(symbol)
        ask = tob.get("best_ask_px")
        if not isinstance(ask, int):
            return None
        px = ask + int(self.config.limit_aggression_ticks)
        px = min(px, int(self.config.max_limit_price))
        if px < 1:
            return 1
        return px

    async def _submit_aggressive_buy(self, symbol: str, qty: int) -> bool:
        limit_px = self._limit_price_for_buy(symbol)
        side = Side.BUY
        order_style = "limit"

        if limit_px is None:
            if not self.config.allow_market_fallback:
                LOG.warning("skip_submit symbol=%s qty=%s reason=no_valid_limit_px", symbol, qty)
                return False
            order_style = "market"

        try:
            order_id = await self.place_order(
                symbol,
                qty,
                side,
                None if order_style == "market" else limit_px,
            )
        except Exception as exc:
            LOG.warning(
                "sweep_submit_failed symbol=%s qty=%s style=%s px=%s error=%s",
                symbol,
                qty,
                order_style,
                limit_px,
                exc,
            )
            return False

        self.sweep_orders_sent += 1
        self.sweep_qty_submitted += qty
        self.last_submit_at = time.monotonic()

        LOG.info(
            "sweep_submit order_id=%s symbol=%s qty=%s style=%s px=%s orders_sent=%s qty_submitted=%s",
            order_id,
            symbol,
            qty,
            order_style,
            "MKT" if order_style == "market" else limit_px,
            self.sweep_orders_sent,
            self.sweep_qty_submitted,
        )
        return True

    async def _maybe_step_sweep(self) -> None:
        if not self.sweep_triggered or self.sweep_completed or self.market_resolved:
            return

        now = time.monotonic()
        if now - self.last_submit_at < self.config.min_seconds_between_orders:
            return

        async with self._sweep_lock:
            if self.sweep_orders_sent >= self.config.max_sweep_orders:
                self.sweep_completed = True
                LOG.info(
                    "sweep_complete reason=max_orders_reached orders_sent=%s qty_submitted=%s",
                    self.sweep_orders_sent,
                    self.sweep_qty_submitted,
                )
                return

            if self.config.cancel_before_sweep and not self.cancel_done:
                try:
                    await self.cancel_all_open_orders()
                    self.cancel_done = True
                    if self.config.cancel_wait_seconds > 0.0:
                        await asyncio.sleep(self.config.cancel_wait_seconds)
                except Exception as exc:
                    LOG.warning("cancel_before_sweep_failed error=%s", exc)

            if self.config.winner_reselect_each_order or self.winner_symbol is None:
                self.winner_symbol = self._pick_winner_symbol()
            symbol = self.winner_symbol
            if symbol is None:
                LOG.warning("sweep_wait reason=no_winner_symbol")
                return

            remaining_target_qty = self._target_buy_qty(symbol)
            if remaining_target_qty <= 0:
                self.sweep_completed = True
                LOG.info(
                    "sweep_complete reason=target_reached symbol=%s pos=%s orders_sent=%s",
                    symbol,
                    int(self.positions.get(symbol, 0)),
                    self.sweep_orders_sent,
                )
                return

            qty = min(int(self.config.order_size), remaining_target_qty)
            if qty <= 0:
                self.sweep_completed = True
                LOG.info("sweep_complete reason=non_positive_qty")
                return

            submitted = await self._submit_aggressive_buy(symbol, qty)
            if not submitted:
                # Failed submission should not permanently disable future sweep attempts.
                return

            if self.sweep_orders_sent >= self.config.max_sweep_orders:
                self.sweep_completed = True
                LOG.info(
                    "sweep_complete reason=max_orders_reached_post_submit orders_sent=%s qty_submitted=%s",
                    self.sweep_orders_sent,
                    self.sweep_qty_submitted,
                )

    async def bot_handle_news(self, news_release: dict) -> None:
        await super().bot_handle_news(news_release)

        tick = self._extract_tick(news_release)
        if tick is not None:
            self.current_tick = tick

        if self.market_resolved:
            return

        if not self.sweep_triggered and self.current_tick >= self.config.sweep_tick:
            self.sweep_triggered = True
            LOG.info(
                "sweep_triggered current_tick=%s sweep_tick=%s max_position=%s order_size=%s max_orders=%s",
                self.current_tick,
                self.config.sweep_tick,
                self.config.max_position,
                self.config.order_size,
                self.config.max_sweep_orders,
            )

        await self._maybe_step_sweep()

    async def bot_handle_book_update(self, symbol: str) -> None:
        await super().bot_handle_book_update(symbol)
        if symbol in self.RATE_SYMBOLS:
            await self._maybe_step_sweep()

    async def bot_handle_market_resolved(self, market_id: str, winning_symbol: str, tick: int) -> None:
        await super().bot_handle_market_resolved(market_id, winning_symbol, tick)
        self.market_resolved = True
        self.current_tick = max(self.current_tick, int(tick))
        LOG.warning(
            "market_resolved market_id=%s winner=%s tick=%s sweep_triggered=%s orders_sent=%s qty_submitted=%s",
            market_id,
            winning_symbol,
            tick,
            self.sweep_triggered,
            self.sweep_orders_sent,
            self.sweep_qty_submitted,
        )

    async def bot_handle_settlement_payout(self, user: str, market_id: str, amount: int, tick: int) -> None:
        await super().bot_handle_settlement_payout(user, market_id, amount, tick)
        LOG.warning(
            "settlement_payout user=%s market_id=%s amount=%s tick=%s",
            user,
            market_id,
            amount,
            tick,
        )

    async def status_loop(self) -> None:
        while not self.shutting_down:
            snap = self.snapshot()
            parts = [
                f"tick={self.current_tick}",
                f"resolved={self.market_resolved}",
                f"triggered={self.sweep_triggered}",
                f"completed={self.sweep_completed}",
                f"winner={self.winner_symbol}",
                f"orders_sent={self.sweep_orders_sent}/{self.config.max_sweep_orders}",
                f"qty_submitted={self.sweep_qty_submitted}",
                f"pnl={snap['estimated_pnl']:.2f}",
                f"cash={snap['cash']}",
                f"open_orders={len(snap['open_orders'])}",
            ]
            pos_parts = [f"{s}={int(self.positions.get(s, 0))}" for s in self.RATE_SYMBOLS if int(self.positions.get(s, 0)) != 0]
            if pos_parts:
                parts.append("pos=" + ",".join(pos_parts))
            LOG.info(" | ".join(parts))
            await asyncio.sleep(self.config.status_interval_seconds)

    async def refresh_loop(self) -> None:
        while not self.shutting_down:
            with contextlib.suppress(Exception):
                await self._maybe_step_sweep()
            await asyncio.sleep(self.config.refresh_interval_seconds)


async def run_bot(args: argparse.Namespace) -> None:
    load_env_file(args.env_file)
    if not (args.host and args.username and args.password):
        raise SystemExit("Missing host/username/password. Use .env or CLI flags.")

    config = SweepConfig(
        sweep_tick=args.sweep_tick,
        resolution_tick=args.resolution_tick,
        max_position=args.max_position,
        order_size=args.order_size,
        max_sweep_orders=args.max_sweep_orders,
        min_seconds_between_orders=args.min_seconds_between_orders,
        max_limit_price=args.max_limit_price,
        limit_aggression_ticks=args.limit_aggression_ticks,
        allow_market_fallback=args.allow_market_fallback,
        winner_reselect_each_order=args.winner_reselect_each_order,
        cancel_before_sweep=args.cancel_before_sweep,
        cancel_wait_seconds=args.cancel_wait_seconds,
        refresh_interval_seconds=args.refresh_interval_seconds,
        status_interval_seconds=args.status_interval_seconds,
    )

    bot = PreResolutionSweepBot(
        host=args.host,
        username=args.username,
        password=args.password,
        log_dir=Path(args.log_dir),
        config=config,
    )

    stop_event = asyncio.Event()

    def _request_stop(*_args) -> None:
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _request_stop)

    LOG.info("connecting to exchange")
    connect_task = asyncio.create_task(bot.connect())
    deadline = time.monotonic() + args.duration if args.duration else None

    while not bot.auth_ok and not stop_event.is_set():
        if connect_task.done():
            connect_task.result()
        if deadline and time.monotonic() >= deadline:
            stop_event.set()
            break
        await asyncio.sleep(0.1)

    if not bot.auth_ok:
        raise SystemExit("Bot failed to authenticate.")

    LOG.info("connected successfully")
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
        LOG.info("shutting down")
        bot.shutting_down = True
        refresh_task.cancel()
        status_task.cancel()
        with contextlib.suppress(Exception):
            await bot.cancel_all_open_orders()
        connect_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await connect_task
        LOG.info("shutdown complete")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Pre-resolution sweep bot for rate contracts.")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--host", default=None)
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)

    parser.add_argument("--sweep-tick", type=int, default=3750)
    parser.add_argument("--resolution-tick", type=int, default=4050)
    parser.add_argument("--max-position", type=int, default=100)
    parser.add_argument("--order-size", type=int, default=5)
    parser.add_argument("--max-sweep-orders", type=int, default=20, help="Hard cap on submitted sweep orders.")
    parser.add_argument("--min-seconds-between-orders", type=float, default=0.05)

    parser.add_argument("--max-limit-price", type=int, default=999, help="Aggressive buy limits are capped at this price.")
    parser.add_argument("--limit-aggression-ticks", type=int, default=0, help="Use best_ask + this amount, then cap by max-limit-price.")
    parser.add_argument("--allow-market-fallback", action="store_true", default=True)
    parser.add_argument("--no-allow-market-fallback", dest="allow_market_fallback", action="store_false")
    parser.add_argument("--winner-reselect-each-order", action="store_true", default=True)
    parser.add_argument("--no-winner-reselect-each-order", dest="winner_reselect_each_order", action="store_false")

    parser.add_argument("--cancel-before-sweep", action="store_true", default=True)
    parser.add_argument("--no-cancel-before-sweep", dest="cancel_before_sweep", action="store_false")
    parser.add_argument("--cancel-wait-seconds", type=float, default=0.10)

    parser.add_argument("--duration", type=float, default=900.0)
    parser.add_argument("--refresh-interval-seconds", type=float, default=0.20)
    parser.add_argument("--status-interval-seconds", type=float, default=5.0)
    parser.add_argument("--log-dir", type=str, default="logs/pre-sweep")
    return parser.parse_args()


def _coalesce_arg(value: Optional[str], env_key: str) -> Optional[str]:
    if value is not None:
        return value
    import os

    return os.environ.get(env_key)


def main() -> None:
    args = parse_args()
    load_env_file(args.env_file)
    args.host = _coalesce_arg(args.host, "UTC_HOST")
    args.username = _coalesce_arg(args.username, "UTC_USERNAME")
    args.password = _coalesce_arg(args.password, "UTC_PASSWORD")

    configure_strategy_logging(Path(args.log_dir), logger=LOG)
    write_run_metadata(Path(args.log_dir), argv=sys.argv, args=vars(args))

    try:
        asyncio.run(run_bot(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
