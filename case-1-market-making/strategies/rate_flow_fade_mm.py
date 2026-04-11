"""
Rate Flow Fade Market-Making Bot (v2 — throttled).

Alpha: Aggressive trade flow in rate symbols predicts REVERSAL.
Strategy: POST limit orders, bias against flow imbalance.

Key fixes from v1:
- Quoting ONLY from refresh_loop (every 0.5s), NOT from book callbacks
- In-flight guard prevents concurrent cancel/place cycles
- Proper order tracking with open_orders dict
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
import sys
from typing import Optional, Any

CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from case1_logging import configure_strategy_logging, write_run_metadata
from case1_live_tools import NotebookXChangeClient, load_env_file
from utcxchangelib import Side

LOG = logging.getLogger("rate_flow_fade")


@dataclass
class BotConfig:
    symbols: tuple[str, ...] = ("R_HIKE",)
    order_size: int = 40
    max_position: int = 200

    # Quote placement
    quote_offset_ticks: int = 1
    directional_lean_ticks: int = 2

    # Flow tracking
    flow_window_seconds: float = 2.0
    min_flow_volume: int = 40
    large_trade_multiplier: float = 2.0
    large_trade_weight: float = 3.0

    # Signal thresholds
    lean_imbalance_threshold: float = 0.3
    one_sided_imbalance_threshold: float = 0.6

    # Inventory management
    inventory_skew_per_unit: float = 0.5

    # Risk
    flatten_on_news_seconds: float = 5.0
    flatten_on_resolution: bool = True

    # Timing — THIS IS THE KEY: minimum time between requotes
    min_requote_interval: float = 0.5   # seconds between quote updates
    refresh_interval_seconds: float = 0.5
    status_interval_seconds: float = 5.0

    duration: float = 0.0


class RateFlowFadeMM(NotebookXChangeClient):

    def __init__(
        self,
        host: str, username: str, password: str,
        log_dir: Path, config: BotConfig, dry_run: bool = False,
    ) -> None:
        super().__init__(host, username, password, log_dir)
        self.config = config
        self.dry_run = dry_run
        self.shutting_down = False
        self.connected = False

        # Market data
        self.latest_bid: dict[str, Optional[float]] = {s: None for s in config.symbols}
        self.latest_ask: dict[str, Optional[float]] = {s: None for s in config.symbols}
        self.latest_mid: dict[str, Optional[float]] = {s: None for s in config.symbols}

        # Flow tracking
        self.trade_buf: dict[str, deque[tuple[float, int, bool, bool]]] = {
            s: deque(maxlen=10000) for s in config.symbols
        }
        self.recent_sizes: dict[str, deque[int]] = {
            s: deque(maxlen=500) for s in config.symbols
        }

        # Order management — only ONE bid and ONE ask per symbol at a time
        self.my_bid_id: dict[str, Optional[str]] = {s: None for s in config.symbols}
        self.my_ask_id: dict[str, Optional[str]] = {s: None for s in config.symbols}
        self.my_bid_px: dict[str, Optional[float]] = {s: None for s in config.symbols}
        self.my_ask_px: dict[str, Optional[float]] = {s: None for s in config.symbols}
        self.last_requote_time: dict[str, float] = {s: 0.0 for s in config.symbols}

        # Guard against concurrent requote cycles
        self._requoting: dict[str, bool] = {s: False for s in config.symbols}

        # Stats
        self.fill_count: dict[str, int] = {s: 0 for s in config.symbols}
        self.buy_fills: dict[str, int] = {s: 0 for s in config.symbols}
        self.sell_fills: dict[str, int] = {s: 0 for s in config.symbols}

        # Cooldown
        self.suspend_until: float = 0.0
        self.market_resolved: bool = False

    # ── Flow computation ──

    def _median_size(self, sym: str) -> float:
        sizes = self.recent_sizes[sym]
        if not sizes:
            return 40.0
        s = sorted(sizes)
        return float(s[len(s) // 2])

    def _compute_imbalance(self, sym: str, now: float) -> Optional[float]:
        buf = self.trade_buf[sym]
        cutoff = now - self.config.flow_window_seconds
        while buf and buf[0][0] < cutoff:
            buf.popleft()
        if not buf:
            return None
        wb = ws = 0.0
        raw_total = 0
        for _t, qty, is_buy, is_large in buf:
            w = float(qty) * (self.config.large_trade_weight if is_large else 1.0)
            if is_buy:
                wb += w
            else:
                ws += w
            raw_total += qty
        if raw_total < self.config.min_flow_volume:
            return None
        total = wb + ws
        return (wb - ws) / total if total > 0 else None

    # ── Quote price computation ──

    def _desired_quotes(self, sym: str, now: float) -> tuple[Optional[int], Optional[int]]:
        """Return (bid_px, ask_px) as integers, or None for don't-quote-that-side."""
        bid = self.latest_bid[sym]
        ask = self.latest_ask[sym]
        if bid is None or ask is None:
            return None, None

        base_bid = int(bid)
        base_ask = int(ask)

        our_bid: Optional[int] = base_bid - self.config.quote_offset_ticks
        our_ask: Optional[int] = base_ask + self.config.quote_offset_ticks

        imbalance = self._compute_imbalance(sym, now)
        if imbalance is not None:
            abs_imb = abs(imbalance)
            if abs_imb >= self.config.one_sided_imbalance_threshold:
                if imbalance > 0:
                    # Heavy buying → fade → only sell
                    our_bid = None
                    our_ask = base_ask
                else:
                    our_bid = base_bid
                    our_ask = None
            elif abs_imb >= self.config.lean_imbalance_threshold:
                lean = self.config.directional_lean_ticks
                if imbalance > 0:
                    our_ask = base_ask
                    our_bid = base_bid - lean
                else:
                    our_bid = base_bid
                    our_ask = base_ask + lean

        # Inventory skew
        pos = self.positions.get(sym, 0)
        if pos != 0 and self.config.inventory_skew_per_unit > 0:
            skew = int(round(self.config.inventory_skew_per_unit * pos / self.config.order_size))
            if our_bid is not None:
                our_bid -= skew
            if our_ask is not None:
                our_ask -= skew

        # Sanity: don't cross
        if our_bid is not None and our_ask is not None and our_bid >= our_ask:
            mid = (our_bid + our_ask) // 2
            our_bid = mid - 1
            our_ask = mid + 1

        return our_bid, our_ask

    def _quotes_changed(self, sym: str, new_bid: Optional[int], new_ask: Optional[int]) -> bool:
        """Only requote if prices actually changed."""
        return new_bid != self.my_bid_px[sym] or new_ask != self.my_ask_px[sym]

    # ── Order management ──

    async def _requote_symbol(self, sym: str) -> None:
        """Cancel existing orders and place new ones. Guarded against concurrency."""
        if self._requoting[sym]:
            return
        self._requoting[sym] = True
        try:
            now = time.monotonic()

            # Throttle: respect minimum interval
            elapsed = now - self.last_requote_time[sym]
            if elapsed < self.config.min_requote_interval:
                return

            desired_bid, desired_ask = self._desired_quotes(sym, now)

            # Skip if nothing changed
            if not self._quotes_changed(sym, desired_bid, desired_ask):
                return

            if self.dry_run:
                pos = self.positions.get(sym, 0)
                imb = self._compute_imbalance(sym, now)
                LOG.info("DRY %s bid=%s ask=%s pos=%d imb=%s",
                         sym, desired_bid, desired_ask, pos,
                         f"{imb:+.2f}" if imb is not None else "N/A")
                self.my_bid_px[sym] = desired_bid
                self.my_ask_px[sym] = desired_ask
                self.last_requote_time[sym] = now
                return

            # 1. Cancel existing orders (one at a time, await each)
            for attr in ("my_bid_id", "my_ask_id"):
                oid = getattr(self, attr)[sym]
                if oid is not None:
                    with contextlib.suppress(Exception):
                        await self.cancel_order(oid)
                    getattr(self, attr)[sym] = None

            # Small delay to let cancels process
            await asyncio.sleep(0.05)

            pos = self.positions.get(sym, 0)
            max_pos = self.config.max_position

            # 2. Place bid if desired and not at long limit
            if desired_bid is not None and pos < max_pos:
                qty = min(self.config.order_size, max_pos - pos)
                if qty > 0:
                    try:
                        oid = await self.place_order(sym, qty, Side.BUY, desired_bid)
                        self.my_bid_id[sym] = oid
                    except Exception as e:
                        LOG.warning("Bid failed %s: %s", sym, e)

            # 3. Place ask if desired and not at short limit
            if desired_ask is not None and pos > -max_pos:
                qty = min(self.config.order_size, max_pos + pos)
                if qty > 0:
                    try:
                        oid = await self.place_order(sym, qty, Side.SELL, desired_ask)
                        self.my_ask_id[sym] = oid
                    except Exception as e:
                        LOG.warning("Ask failed %s: %s", sym, e)

            self.my_bid_px[sym] = desired_bid
            self.my_ask_px[sym] = desired_ask
            self.last_requote_time[sym] = now

        finally:
            self._requoting[sym] = False

    async def _cancel_all_my_orders(self, sym: str) -> None:
        """Cancel both sides for a symbol."""
        for attr in ("my_bid_id", "my_ask_id"):
            oid = getattr(self, attr)[sym]
            if oid is not None:
                with contextlib.suppress(Exception):
                    await self.cancel_order(oid)
                getattr(self, attr)[sym] = None
        self.my_bid_px[sym] = None
        self.my_ask_px[sym] = None

    async def _flatten_symbol(self, sym: str, reason: str) -> None:
        pos = self.positions.get(sym, 0)
        await self._cancel_all_my_orders(sym)
        if pos == 0 or self.dry_run:
            if pos != 0:
                LOG.info("DRY FLATTEN %s pos=%d reason=%s", sym, pos, reason)
            return
        try:
            side = Side.SELL if pos > 0 else Side.BUY
            await self.place_order(sym, abs(pos), side)
            LOG.info("FLATTEN %s pos=%d reason=%s", sym, pos, reason)
        except Exception as e:
            LOG.warning("Flatten failed %s: %s", sym, e)

    # ── XChangeClient callbacks ──
    # CRITICAL: book_update does NOT trigger requoting.
    # Only the refresh_loop does, at controlled intervals.

    def handle_authenticate_response(self, msg) -> None:
        super().handle_authenticate_response(msg)
        if self.auth_ok:
            self.connected = True

    async def bot_handle_book_update(self, symbol: str) -> None:
        await super().bot_handle_book_update(symbol)
        # Just update local state, do NOT requote here
        if symbol in self.config.symbols:
            tob = self._top_of_book(symbol)
            self.latest_bid[symbol] = tob.get("best_bid_px")
            self.latest_ask[symbol] = tob.get("best_ask_px")
            self.latest_mid[symbol] = tob.get("mid_px")

    async def bot_handle_trade_msg(self, symbol: str, price: int, qty: int) -> None:
        await super().bot_handle_trade_msg(symbol, price, qty)
        if symbol not in self.trade_buf:
            return
        mid = self.latest_mid.get(symbol)
        if mid is None:
            return
        now = time.monotonic()
        is_buy = price >= mid
        median = self._median_size(symbol)
        is_large = qty >= median * self.config.large_trade_multiplier
        self.trade_buf[symbol].append((now, qty, is_buy, is_large))
        self.recent_sizes[symbol].append(qty)

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int) -> None:
        await super().bot_handle_order_fill(order_id, qty, price)
        for sym in self.config.symbols:
            if order_id == self.my_bid_id.get(sym):
                self.fill_count[sym] += 1
                self.buy_fills[sym] += 1
                self.my_bid_id[sym] = None  # order consumed
                self.my_bid_px[sym] = None  # force requote
                LOG.info("FILL BUY %s qty=%d px=%d pos=%s", sym, qty, price, self.positions.get(sym, "?"))
                break
            elif order_id == self.my_ask_id.get(sym):
                self.fill_count[sym] += 1
                self.sell_fills[sym] += 1
                self.my_ask_id[sym] = None
                self.my_ask_px[sym] = None
                LOG.info("FILL SELL %s qty=%d px=%d pos=%s", sym, qty, price, self.positions.get(sym, "?"))
                break

    async def bot_handle_cancel_response(self, order_id: str, success: bool, error: Optional[str]) -> None:
        await super().bot_handle_cancel_response(order_id, success, error)
        # Clean up tracked order IDs
        for sym in self.config.symbols:
            if order_id == self.my_bid_id.get(sym):
                self.my_bid_id[sym] = None
            elif order_id == self.my_ask_id.get(sym):
                self.my_ask_id[sym] = None

    async def bot_handle_order_rejected(self, order_id: str, reason: str) -> None:
        await super().bot_handle_order_rejected(order_id, reason)
        for sym in self.config.symbols:
            if order_id == self.my_bid_id.get(sym):
                self.my_bid_id[sym] = None
                LOG.warning("BID REJECTED %s: %s", sym, reason)
            elif order_id == self.my_ask_id.get(sym):
                self.my_ask_id[sym] = None
                LOG.warning("ASK REJECTED %s: %s", sym, reason)

    async def bot_handle_news(self, news_release: dict) -> None:
        await super().bot_handle_news(news_release)
        now = time.monotonic()
        kind = str(news_release.get("kind", ""))
        nd = news_release.get("new_data", {}) or {}
        if kind == "structured":
            subtype = str(nd.get("structured_subtype", ""))
            if subtype in ("earnings", "cpi_print"):
                self.suspend_until = max(self.suspend_until, now + self.config.flatten_on_news_seconds)
                for sym in self.config.symbols:
                    await self._flatten_symbol(sym, f"news_{subtype}")
        elif kind == "unstructured":
            self.suspend_until = max(self.suspend_until, now + self.config.flatten_on_news_seconds)
            for sym in self.config.symbols:
                await self._flatten_symbol(sym, "news")

    async def bot_handle_market_resolved(self, market_id: str, winning_symbol: str, tick: int) -> None:
        await super().bot_handle_market_resolved(market_id, winning_symbol, tick)
        self.market_resolved = True
        if self.config.flatten_on_resolution:
            for sym in self.config.symbols:
                await self._cancel_all_my_orders(sym)

    # ── Main loops ──

    async def refresh_loop(self) -> None:
        """The ONLY place that triggers requoting — at controlled intervals."""
        while not self.shutting_down:
            if not self.market_resolved and time.monotonic() >= self.suspend_until:
                for sym in self.config.symbols:
                    try:
                        await self._requote_symbol(sym)
                    except Exception as e:
                        LOG.warning("Requote error %s: %s", sym, e)
            await asyncio.sleep(self.config.refresh_interval_seconds)

    async def status_loop(self) -> None:
        while not self.shutting_down:
            now = time.monotonic()
            snap = self.snapshot()
            for sym in self.config.symbols:
                imb = self._compute_imbalance(sym, now)
                pos = self.positions.get(sym, 0)
                LOG.info(
                    "STATUS %s pos=%d fills=%d(B%d/S%d) imb=%s bid=%s ask=%s pnl=%.0f",
                    sym, pos,
                    self.fill_count.get(sym, 0),
                    self.buy_fills.get(sym, 0),
                    self.sell_fills.get(sym, 0),
                    f"{imb:+.2f}" if imb is not None else "N/A",
                    self.my_bid_px[sym], self.my_ask_px[sym],
                    snap["estimated_pnl"],
                )
            await asyncio.sleep(self.config.status_interval_seconds)

    async def shutdown(self) -> None:
        self.shutting_down = True
        for sym in self.config.symbols:
            await self._cancel_all_my_orders(sym)
        await asyncio.sleep(0.3)
        # Second pass in case first cancels were still in flight
        for sym in self.config.symbols:
            await self._cancel_all_my_orders(sym)


async def run_bot(args: argparse.Namespace) -> None:
    load_env_file(args.env_file)
    if not (args.host and args.username and args.password):
        raise SystemExit("Missing host/username/password. Use .env or CLI flags.")

    config = BotConfig(
        symbols=tuple(args.symbols),
        order_size=args.order_size,
        max_position=args.max_position,
        quote_offset_ticks=args.quote_offset_ticks,
        directional_lean_ticks=args.directional_lean_ticks,
        lean_imbalance_threshold=args.lean_imbalance_threshold,
        one_sided_imbalance_threshold=args.one_sided_imbalance_threshold,
        flow_window_seconds=args.flow_window_seconds,
        min_flow_volume=args.min_flow_volume,
        large_trade_weight=args.large_trade_weight,
        min_requote_interval=args.min_requote_interval,
        refresh_interval_seconds=args.refresh_interval_seconds,
        status_interval_seconds=args.status_interval_seconds,
        duration=args.duration,
    )

    bot = RateFlowFadeMM(
        host=args.host, username=args.username, password=args.password,
        log_dir=Path(args.log_dir), config=config, dry_run=args.dry_run,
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

    LOG.info("Connected. dry_run=%s symbols=%s order_size=%d max_pos=%d",
             args.dry_run, config.symbols, config.order_size, config.max_position)

    refresh_task = asyncio.create_task(bot.refresh_loop())
    status_task = asyncio.create_task(bot.status_loop())

    try:
        while not stop_event.is_set():
            if connect_task.done():
                try:
                    connect_task.result()
                except Exception as e:
                    LOG.error("Connection error: %s", e)
                    break
            if deadline and time.monotonic() >= deadline:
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

    LOG.info("Final: fills=%s positions=%s",
             bot.fill_count, {s: bot.positions.get(s, 0) for s in config.symbols})


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Rate flow fade MM bot")
    p.add_argument("--env-file", default=".env")
    p.add_argument("--host", default=None)
    p.add_argument("--username", default=None)
    p.add_argument("--password", default=None)
    p.add_argument("--log-dir", default="logs/rate-flow-fade")
    p.add_argument("--duration", type=float, default=0.0)
    p.add_argument("--dry-run", action="store_true")

    p.add_argument("--symbols", nargs="+", default=["R_HIKE"])
    p.add_argument("--order-size", type=int, default=40)
    p.add_argument("--max-position", type=int, default=200)
    p.add_argument("--quote-offset-ticks", type=int, default=1)
    p.add_argument("--directional-lean-ticks", type=int, default=2)
    p.add_argument("--lean-imbalance-threshold", type=float, default=0.3)
    p.add_argument("--one-sided-imbalance-threshold", type=float, default=0.6)
    p.add_argument("--flow-window-seconds", type=float, default=2.0)
    p.add_argument("--min-flow-volume", type=int, default=40)
    p.add_argument("--large-trade-weight", type=float, default=3.0)
    p.add_argument("--min-requote-interval", type=float, default=0.5)
    p.add_argument("--refresh-interval-seconds", type=float, default=0.5)
    p.add_argument("--status-interval-seconds", type=float, default=5.0)
    return p.parse_args()


def _coalesce(value, env_key):
    return value if value is not None else __import__("os").environ.get(env_key)


def main() -> None:
    args = parse_args()
    load_env_file(args.env_file)
    args.host = _coalesce(args.host, "UTC_HOST")
    args.username = _coalesce(args.username, "UTC_USERNAME")
    args.password = _coalesce(args.password, "UTC_PASSWORD")
    configure_strategy_logging(Path(args.log_dir), logger=LOG)
    write_run_metadata(Path(args.log_dir), args=vars(args), logger=LOG)
    asyncio.run(run_bot(args))


if __name__ == "__main__":
    main()
