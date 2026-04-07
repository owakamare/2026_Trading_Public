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
from typing import Any, Optional

from utcxchangelib import Side

CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from case1_live_tools import NotebookXChangeClient, load_env_file
from case1_logging import configure_strategy_logging, write_run_metadata


LOG = logging.getLogger("etf_swap_arb")
SWAP_FEE_TICKS = 5.0


@dataclass
class BotConfig:
    min_arb_profit: float = 2.0
    max_arb_size: int = 10
    max_leg_spread: int = 10
    max_component_age_seconds: float = 1.0

    use_market_orders: bool = True
    marketable_limit_improve_ticks: int = 0
    post_legs_settle_seconds: float = 0.10
    allow_new_arb_with_open_orders: bool = False

    check_interval_seconds: float = 0.25
    cooldown_after_arb_seconds: float = 0.50
    status_interval_seconds: float = 5.0

    flatten_on_news_seconds: float = 2.0
    flatten_on_resolution: bool = True

    max_net_etf: int = 25
    max_net_stock: int = 25


class ETFSwapArbBot(NotebookXChangeClient):
    SYMBOLS = ("A", "B", "C", "ETF")
    COMPONENTS = ("A", "B", "C")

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
        self.market_resolved = False

        self.tob: dict[str, dict[str, Optional[float]]] = {
            s: {"bid": None, "bid_qty": None, "ask": None, "ask_qty": None, "mid": None} for s in self.SYMBOLS
        }
        self.mid_update_time: dict[str, float] = {s: float("-inf") for s in self.SYMBOLS}

        self.arb_in_flight = False
        self.last_arb_time = float("-inf")
        self.suspend_until = float("-inf")

        self.arb_count = 0
        self.arb_buy_count = 0
        self.arb_sell_count = 0
        self.total_estimated_arb_ticks = 0.0

    def _quotes_fresh(self, now: float) -> bool:
        return all(now - self.mid_update_time[s] <= self.config.max_component_age_seconds for s in self.SYMBOLS)

    def _all_quotes_valid(self, now: float) -> bool:
        if not self._quotes_fresh(now):
            return False
        for s in self.SYMBOLS:
            bid = self.tob[s]["bid"]
            ask = self.tob[s]["ask"]
            bq = self.tob[s]["bid_qty"]
            aq = self.tob[s]["ask_qty"]
            if None in (bid, ask, bq, aq):
                return False
            if not isinstance(bid, (int, float)) or not isinstance(ask, (int, float)):
                return False
            if ask <= bid:
                return False
            if float(bq) <= 0 or float(aq) <= 0:
                return False
            spread = float(ask) - float(bid)
            if spread > self.config.max_leg_spread:
                return False
        return True

    def _get_leg_prices(self) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        for s in self.SYMBOLS:
            out[s] = {
                "bid": float(self.tob[s]["bid"]),
                "ask": float(self.tob[s]["ask"]),
                "bid_qty": float(self.tob[s]["bid_qty"]),
                "ask_qty": float(self.tob[s]["ask_qty"]),
            }
        return out

    def _compute_arb(self, now: float) -> Optional[dict[str, Any]]:
        if not self._all_quotes_valid(now):
            return None

        px = self._get_leg_prices()
        etf_bid = px["ETF"]["bid"]
        etf_ask = px["ETF"]["ask"]

        comp_bids = px["A"]["bid"] + px["B"]["bid"] + px["C"]["bid"]
        comp_asks = px["A"]["ask"] + px["B"]["ask"] + px["C"]["ask"]

        buy_profit = comp_bids - etf_ask - SWAP_FEE_TICKS
        sell_profit = etf_bid - comp_asks - SWAP_FEE_TICKS

        # Buy-side: buy ETF, sell components, then swap fromETF.
        buy_size = int(
            min(
                px["ETF"]["ask_qty"],
                px["A"]["bid_qty"],
                px["B"]["bid_qty"],
                px["C"]["bid_qty"],
                max(0, self.config.max_net_etf - int(self.positions.get("ETF", 0))),
                max(0, self.config.max_net_stock + int(self.positions.get("A", 0))),
                max(0, self.config.max_net_stock + int(self.positions.get("B", 0))),
                max(0, self.config.max_net_stock + int(self.positions.get("C", 0))),
                self.config.max_arb_size,
            )
        )

        # Sell-side: sell ETF, buy components, then swap toETF.
        sell_size = int(
            min(
                px["ETF"]["bid_qty"],
                px["A"]["ask_qty"],
                px["B"]["ask_qty"],
                px["C"]["ask_qty"],
                max(0, self.config.max_net_etf + int(self.positions.get("ETF", 0))),
                max(0, self.config.max_net_stock - int(self.positions.get("A", 0))),
                max(0, self.config.max_net_stock - int(self.positions.get("B", 0))),
                max(0, self.config.max_net_stock - int(self.positions.get("C", 0))),
                self.config.max_arb_size,
            )
        )

        candidates: list[dict[str, Any]] = []
        if buy_profit >= self.config.min_arb_profit and buy_size > 0:
            candidates.append(
                {
                    "direction": "buy_etf",
                    "estimated_profit_ticks_per_unit": float(buy_profit),
                    "qty": int(buy_size),
                    "swap": "fromETF",
                    "legs": {
                        "ETF": ("buy", etf_ask),
                        "A": ("sell", px["A"]["bid"]),
                        "B": ("sell", px["B"]["bid"]),
                        "C": ("sell", px["C"]["bid"]),
                    },
                }
            )
        if sell_profit >= self.config.min_arb_profit and sell_size > 0:
            candidates.append(
                {
                    "direction": "sell_etf",
                    "estimated_profit_ticks_per_unit": float(sell_profit),
                    "qty": int(sell_size),
                    "swap": "toETF",
                    "legs": {
                        "ETF": ("sell", etf_bid),
                        "A": ("buy", px["A"]["ask"]),
                        "B": ("buy", px["B"]["ask"]),
                        "C": ("buy", px["C"]["ask"]),
                    },
                }
            )
        if not candidates:
            return None
        return max(candidates, key=lambda c: c["estimated_profit_ticks_per_unit"])

    def _marketable_limit_px(self, symbol: str, side: Side) -> Optional[int]:
        tob = self._top_of_book(symbol)
        if side == Side.BUY:
            ask = tob.get("best_ask_px")
            if not isinstance(ask, int):
                return None
            return int(ask + self.config.marketable_limit_improve_ticks)
        bid = tob.get("best_bid_px")
        if not isinstance(bid, int):
            return None
        return int(max(1, bid - self.config.marketable_limit_improve_ticks))

    async def _place_leg(self, symbol: str, side: Side, qty: int) -> Optional[str]:
        try:
            if self.config.use_market_orders:
                return await self.place_order(symbol, qty, side, None)
            px = self._marketable_limit_px(symbol, side)
            if px is None:
                return None
            return await self.place_order(symbol, qty, side, px)
        except Exception as exc:
            LOG.warning("leg_submit_failed symbol=%s side=%s qty=%s error=%s", symbol, side, qty, exc)
            return None

    def _derive_swap_qty(self, direction: str) -> int:
        etf_pos = int(self.positions.get("ETF", 0))
        a_pos = int(self.positions.get("A", 0))
        b_pos = int(self.positions.get("B", 0))
        c_pos = int(self.positions.get("C", 0))

        if direction == "buy_etf":
            # fromETF consumes ETF long and gives components to cover short component legs.
            return max(0, min(etf_pos, -a_pos, -b_pos, -c_pos))
        # sell_etf
        # toETF consumes long components and gives ETF to cover short ETF.
        return max(0, min(-etf_pos, a_pos, b_pos, c_pos))

    async def _execute_arb(self, arb: dict[str, Any]) -> None:
        if self.arb_in_flight:
            return

        self.arb_in_flight = True
        direction = str(arb["direction"])
        qty = int(arb["qty"])
        edge = float(arb["estimated_profit_ticks_per_unit"])
        LOG.info("arb_start direction=%s qty=%s est_edge_ticks=%.2f", direction, qty, edge)

        try:
            if self.dry_run:
                self.arb_count += 1
                self.total_estimated_arb_ticks += edge * qty
                if direction == "buy_etf":
                    self.arb_buy_count += 1
                else:
                    self.arb_sell_count += 1
                LOG.info(
                    "arb_dry_run count=%s side=%s est_ticks=%.2f total_est_ticks=%.2f",
                    self.arb_count,
                    direction,
                    edge * qty,
                    self.total_estimated_arb_ticks,
                )
                return

            # Submit all legs quickly to lock pricing.
            for symbol, (side_str, _px_hint) in arb["legs"].items():
                side = Side.BUY if side_str == "buy" else Side.SELL
                order_id = await self._place_leg(symbol, side, qty)
                LOG.info(
                    "leg_submit order_id=%s symbol=%s side=%s qty=%s style=%s",
                    order_id,
                    symbol,
                    side_str,
                    qty,
                    "market" if self.config.use_market_orders else "marketable_limit",
                )

            await asyncio.sleep(self.config.post_legs_settle_seconds)
            swap_qty = self._derive_swap_qty(direction)
            if swap_qty <= 0:
                LOG.warning(
                    "swap_skipped direction=%s reason=insufficient_position_for_clean_swap pos=%s",
                    direction,
                    {s: int(self.positions.get(s, 0)) for s in self.SYMBOLS},
                )
                return

            swap_name = str(arb["swap"])
            await self.place_swap_order(swap_name, swap_qty)
            self.arb_count += 1
            if direction == "buy_etf":
                self.arb_buy_count += 1
            else:
                self.arb_sell_count += 1
            self.total_estimated_arb_ticks += edge * swap_qty
            LOG.info(
                "arb_executed count=%s direction=%s swap=%s swap_qty=%s est_ticks=%.2f total_est_ticks=%.2f",
                self.arb_count,
                direction,
                swap_name,
                swap_qty,
                edge * swap_qty,
                self.total_estimated_arb_ticks,
            )
        finally:
            self.last_arb_time = time.monotonic()
            self.arb_in_flight = False

    async def _flatten_all_positions(self) -> None:
        await self.cancel_all_open_orders()
        await asyncio.sleep(0.05)
        for symbol in self.SYMBOLS:
            pos = int(self.positions.get(symbol, 0))
            if pos == 0:
                continue
            side = Side.SELL if pos > 0 else Side.BUY
            qty = abs(pos)
            with contextlib.suppress(Exception):
                await self.place_order(symbol, qty, side, None)
                LOG.warning("flatten_submit symbol=%s side=%s qty=%s", symbol, "sell" if pos > 0 else "buy", qty)

    async def _check_and_execute(self) -> None:
        if self.shutting_down or self.market_resolved or self.arb_in_flight:
            return
        now = time.monotonic()
        if now < self.suspend_until:
            return
        if now - self.last_arb_time < self.config.cooldown_after_arb_seconds:
            return
        if not self.config.allow_new_arb_with_open_orders and len(self.open_orders) > 0:
            return

        arb = self._compute_arb(now)
        if arb is None:
            return
        await self._execute_arb(arb)

    async def arb_loop(self) -> None:
        while not self.shutting_down:
            with contextlib.suppress(Exception):
                await self._check_and_execute()
            await asyncio.sleep(self.config.check_interval_seconds)

    async def status_loop(self) -> None:
        while not self.shutting_down:
            snap = self.snapshot()
            arb_now = self._compute_arb(time.monotonic())
            arb_str = "none"
            if arb_now is not None:
                arb_str = (
                    f"{arb_now['direction']} qty={arb_now['qty']} edge={arb_now['estimated_profit_ticks_per_unit']:.2f}"
                )
            LOG.info(
                "status pnl=%.2f cash=%s arbs=%s buy=%s sell=%s est_total_ticks=%.2f in_flight=%s open_orders=%s arb_now=%s pos=%s",
                snap["estimated_pnl"],
                snap["cash"],
                self.arb_count,
                self.arb_buy_count,
                self.arb_sell_count,
                self.total_estimated_arb_ticks,
                self.arb_in_flight,
                len(snap["open_orders"]),
                arb_str,
                {s: int(self.positions.get(s, 0)) for s in self.SYMBOLS},
            )
            await asyncio.sleep(self.config.status_interval_seconds)

    async def bot_handle_book_update(self, symbol: str) -> None:
        await super().bot_handle_book_update(symbol)
        if symbol not in self.SYMBOLS:
            return
        tob = self._top_of_book(symbol)
        self.tob[symbol]["bid"] = tob.get("best_bid_px")
        self.tob[symbol]["bid_qty"] = tob.get("best_bid_qty")
        self.tob[symbol]["ask"] = tob.get("best_ask_px")
        self.tob[symbol]["ask_qty"] = tob.get("best_ask_qty")
        self.tob[symbol]["mid"] = tob.get("mid_px")
        self.mid_update_time[symbol] = time.monotonic()

    async def bot_handle_swap_response(self, swap: str, qty: int, success: bool) -> None:
        await super().bot_handle_swap_response(swap, qty, success)
        if success:
            LOG.info("swap_response swap=%s qty=%s success=%s", swap, qty, success)
        else:
            LOG.warning("swap_response swap=%s qty=%s success=%s", swap, qty, success)

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int) -> None:
        await super().bot_handle_order_fill(order_id, qty, price)
        LOG.info("fill order_id=%s qty=%s px=%s", order_id, qty, price)

    async def bot_handle_order_rejected(self, order_id: str, reason: str) -> None:
        await super().bot_handle_order_rejected(order_id, reason)
        LOG.warning("order_rejected order_id=%s reason=%s", order_id, reason)

    async def bot_handle_cancel_response(self, order_id: str, success: bool, error: Optional[str]) -> None:
        await super().bot_handle_cancel_response(order_id, success, error)
        LOG.info("cancel_response order_id=%s success=%s error=%s", order_id, success, error)

    async def bot_handle_news(self, news_release: dict) -> None:
        await super().bot_handle_news(news_release)
        now = time.monotonic()
        kind = str(news_release.get("kind", ""))
        new_data = news_release.get("new_data", {}) or {}
        if kind == "structured":
            subtype = str(new_data.get("structured_subtype", ""))
            if subtype in {"earnings", "cpi_print"}:
                self.suspend_until = max(self.suspend_until, now + self.config.flatten_on_news_seconds)
        elif kind == "unstructured":
            self.suspend_until = max(self.suspend_until, now + self.config.flatten_on_news_seconds)

    async def bot_handle_market_resolved(self, market_id: str, winning_symbol: str, tick: int) -> None:
        await super().bot_handle_market_resolved(market_id, winning_symbol, tick)
        self.market_resolved = True
        LOG.warning(
            "market_resolved market_id=%s winner=%s tick=%s arbs=%s est_total_ticks=%.2f",
            market_id,
            winning_symbol,
            tick,
            self.arb_count,
            self.total_estimated_arb_ticks,
        )
        if self.config.flatten_on_resolution and not self.dry_run:
            with contextlib.suppress(Exception):
                await self._flatten_all_positions()

    async def shutdown(self) -> None:
        self.shutting_down = True
        with contextlib.suppress(Exception):
            await self.cancel_all_open_orders()


async def run_bot(args: argparse.Namespace) -> None:
    load_env_file(args.env_file)
    if not (args.host and args.username and args.password):
        raise SystemExit("Missing host/username/password. Use .env or CLI flags.")

    config = BotConfig(
        min_arb_profit=args.min_arb_profit,
        max_arb_size=args.max_arb_size,
        max_leg_spread=args.max_leg_spread,
        max_component_age_seconds=args.max_component_age_seconds,
        use_market_orders=args.use_market_orders,
        marketable_limit_improve_ticks=args.marketable_limit_improve_ticks,
        post_legs_settle_seconds=args.post_legs_settle_seconds,
        allow_new_arb_with_open_orders=args.allow_new_arb_with_open_orders,
        check_interval_seconds=args.check_interval_seconds,
        cooldown_after_arb_seconds=args.cooldown_after_arb_seconds,
        status_interval_seconds=args.status_interval_seconds,
        flatten_on_news_seconds=args.flatten_on_news_seconds,
        flatten_on_resolution=args.flatten_on_resolution,
        max_net_etf=args.max_net_etf,
        max_net_stock=args.max_net_stock,
    )

    bot = ETFSwapArbBot(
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

    while not bot.auth_ok and not stop_event.is_set():
        if connect_task.done():
            connect_task.result()
        if deadline and time.monotonic() >= deadline:
            stop_event.set()
            break
        await asyncio.sleep(0.1)

    if not bot.auth_ok:
        raise SystemExit("Bot failed to authenticate.")

    LOG.info(
        "connected dry_run=%s min_arb=%.2f max_arb_size=%s max_leg_spread=%s",
        args.dry_run,
        config.min_arb_profit,
        config.max_arb_size,
        config.max_leg_spread,
    )

    arb_task = asyncio.create_task(bot.arb_loop())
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
        arb_task.cancel()
        status_task.cancel()
        with contextlib.suppress(Exception):
            await bot.shutdown()
        for task in (arb_task, status_task, connect_task):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    LOG.info(
        "final arbs=%s buy=%s sell=%s est_total_ticks=%.2f",
        bot.arb_count,
        bot.arb_buy_count,
        bot.arb_sell_count,
        bot.total_estimated_arb_ticks,
    )


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="ETF swap arbitrage bot")
    p.add_argument("--env-file", default=".env")
    p.add_argument("--host", default=None)
    p.add_argument("--username", default=None)
    p.add_argument("--password", default=None)
    p.add_argument("--log-dir", default="logs/etf-swap-arb")
    p.add_argument("--duration", type=float, default=0.0)
    p.add_argument("--dry-run", action="store_true")

    p.add_argument("--min-arb-profit", type=float, default=2.0)
    p.add_argument("--max-arb-size", type=int, default=10)
    p.add_argument("--max-leg-spread", type=int, default=10)
    p.add_argument("--max-component-age-seconds", type=float, default=1.0)

    p.add_argument("--use-market-orders", action="store_true", default=True)
    p.add_argument("--use-limit-orders", dest="use_market_orders", action="store_false")
    p.add_argument("--marketable-limit-improve-ticks", type=int, default=0)
    p.add_argument("--post-legs-settle-seconds", type=float, default=0.10)
    p.add_argument("--allow-new-arb-with-open-orders", action="store_true", default=False)

    p.add_argument("--check-interval-seconds", type=float, default=0.25)
    p.add_argument("--cooldown-after-arb-seconds", type=float, default=0.50)
    p.add_argument("--status-interval-seconds", type=float, default=5.0)

    p.add_argument("--flatten-on-news-seconds", type=float, default=2.0)
    p.add_argument("--flatten-on-resolution", action="store_true", default=True)
    p.add_argument("--no-flatten-on-resolution", dest="flatten_on_resolution", action="store_false")

    p.add_argument("--max-net-etf", type=int, default=25)
    p.add_argument("--max-net-stock", type=int, default=25)
    return p.parse_args()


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
    write_run_metadata(Path(args.log_dir), argv=sys.argv, args=vars(args), logger=LOG)

    try:
        asyncio.run(run_bot(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
