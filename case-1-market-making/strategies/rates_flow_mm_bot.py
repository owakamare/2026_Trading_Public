from __future__ import annotations

import argparse
import asyncio
import contextlib
import grpc
import logging
import os
import signal
import sys
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from case1_live_tools import NotebookXChangeClient, load_env_file  # noqa: E402
from case1_logging import configure_strategy_logging, write_run_metadata  # noqa: E402
from case1_risk import clamp_requested_limit, load_risk_limits  # noqa: E402
from utcxchangelib import Side  # noqa: E402


LOG = logging.getLogger("rates_flow_mm")


@dataclass
class BotConfig:
    risk_path: str | None = None
    symbols: tuple[str, ...] = ("R_HIKE", "R_CUT")

    requested_order_size: Optional[int] = None
    requested_max_position: Optional[int] = None

    min_spread: int = 4
    max_spread: int = 18
    max_quote_age_seconds: float = 1.0
    quote_offset_ticks: int = 0
    directional_lean_ticks: int = 2

    flow_window_seconds: float = 2.0
    min_flow_volume: int = 40
    large_trade_multiplier: float = 2.0
    large_trade_weight: float = 3.0
    two_sided_imbalance_threshold: float = 0.15
    one_sided_imbalance_threshold: float = 0.40
    risk_off_imbalance_threshold: float = 0.70

    inventory_skew_per_unit: float = 0.25
    inventory_soft_limit_frac: float = 0.50
    risk_off_cooldown_seconds: float = 0.75

    any_news_cooldown_seconds: float = 1.5
    cpi_cooldown_seconds: float = 3.0
    fedspeak_cooldown_seconds: float = 2.0
    flatten_on_news: bool = True
    flatten_on_resolution: bool = True

    min_requote_interval: float = 0.25
    refresh_interval_seconds: float = 0.20
    status_interval_seconds: float = 5.0


@dataclass
class QuoteOrderState:
    order_id: Optional[str] = None
    px: Optional[int] = None
    qty: int = 0
    pending_cancel: bool = False


@dataclass
class SymbolRiskRuntime:
    order_size: int
    max_position: int
    max_outstanding_volume: int
    max_open_orders: int


@dataclass(slots=True)
class TradeBufItem:
    ts: float
    qty: int
    is_buy: bool
    is_large: bool


class RatesFlowMM(NotebookXChangeClient):
    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        log_dir: Path,
        config: BotConfig,
        *,
        dry_run: bool = False,
    ) -> None:
        super().__init__(host, username, password, log_dir)
        self.config = config
        self.dry_run = dry_run
        self.shutting_down = False

        risk_limits = load_risk_limits(config.risk_path)
        self.symbol_runtime: dict[str, SymbolRiskRuntime] = {}
        for symbol in config.symbols:
            if symbol not in risk_limits:
                raise ValueError(f"{symbol} limits not found in risk file {config.risk_path or 'risk.yaml'}")
            hard = risk_limits[symbol]
            requested_order_size = config.requested_order_size or min(10, hard.max_order_size)
            requested_max_position = config.requested_max_position or min(40, hard.max_absolute_position)
            self.symbol_runtime[symbol] = SymbolRiskRuntime(
                order_size=clamp_requested_limit(requested_order_size, hard.max_order_size),
                max_position=clamp_requested_limit(requested_max_position, hard.max_absolute_position),
                max_outstanding_volume=int(hard.max_outstanding_volume),
                max_open_orders=int(hard.max_open_orders),
            )

        self.latest_mids: dict[str, Optional[float]] = {symbol: None for symbol in config.symbols}
        self.update_time: dict[str, float] = {symbol: float("-inf") for symbol in config.symbols}

        self.trade_buf: dict[str, deque[TradeBufItem]] = {
            symbol: deque(maxlen=10000) for symbol in config.symbols
        }
        self.recent_sizes: dict[str, deque[int]] = {
            symbol: deque(maxlen=500) for symbol in config.symbols
        }

        self.bid_state: dict[str, QuoteOrderState] = {symbol: QuoteOrderState() for symbol in config.symbols}
        self.ask_state: dict[str, QuoteOrderState] = {symbol: QuoteOrderState() for symbol in config.symbols}
        self._quote_lock = asyncio.Lock()
        self.last_requote_at: dict[str, float] = {symbol: float("-inf") for symbol in config.symbols}
        self.last_risk_off_flatten_at: dict[str, float] = {symbol: float("-inf") for symbol in config.symbols}
        self.force_refresh: set[str] = set(config.symbols)

        self.suspend_until: float = float("-inf")
        self.fill_count_buy: dict[str, int] = {symbol: 0 for symbol in config.symbols}
        self.fill_count_sell: dict[str, int] = {symbol: 0 for symbol in config.symbols}
        self.requote_count: dict[str, int] = {symbol: 0 for symbol in config.symbols}

    async def process_message(self, msg) -> None:
        if msg == grpc.aio.EOF:
            self._write_event("stream_eof")
            self.connected_event.set()
            raise EOFError("Exchange stream closed.")
        await super().process_message(msg)

    def _best_prices(self, symbol: str) -> tuple[Optional[int], Optional[int], Optional[float]]:
        tob = self._top_of_book(symbol)
        return tob.get("best_bid_px"), tob.get("best_ask_px"), tob.get("mid_px")

    def _median_size(self, symbol: str) -> float:
        sizes = self.recent_sizes[symbol]
        if not sizes:
            return 40.0
        s = sorted(sizes)
        return float(s[len(s) // 2])

    def _compute_imbalance(self, symbol: str, now: float) -> Optional[float]:
        buf = self.trade_buf[symbol]
        cutoff = now - self.config.flow_window_seconds
        while buf and buf[0].ts < cutoff:
            buf.popleft()
        if not buf:
            return None
        wb = ws = 0.0
        raw_total = 0
        for item in buf:
            w = float(item.qty) * (self.config.large_trade_weight if item.is_large else 1.0)
            if item.is_buy:
                wb += w
            else:
                ws += w
            raw_total += item.qty
        if raw_total < self.config.min_flow_volume:
            return None
        total = wb + ws
        return (wb - ws) / total if total > 0 else None

    def _current_outstanding_volume(self, symbol: str) -> int:
        total = 0
        for order_info in self.open_orders.values():
            order, qty, _canceling = order_info
            if order.symbol == symbol:
                total += int(qty)
        return total

    def _side_capacity(self, symbol: str, side: Side, position: int) -> int:
        max_position = self.symbol_runtime[symbol].max_position
        if side == Side.BUY:
            return max(0, max_position - position)
        return max(0, max_position + position)

    def _state(self, symbol: str, now: float) -> Optional[dict[str, float | int | bool | None]]:
        bid, ask, mid = self._best_prices(symbol)
        if None in (bid, ask, mid):
            return None
        bid_f = float(bid)
        ask_f = float(ask)
        mid_f = float(mid)
        if ask_f <= bid_f:
            return None
        age = now - self.update_time[symbol]
        if age > self.config.max_quote_age_seconds:
            return None
        spread = ask_f - bid_f
        if spread < self.config.min_spread or spread > self.config.max_spread:
            return None

        position = int(self.positions.get(symbol, 0))
        order_size = max(1, self.symbol_runtime[symbol].order_size)
        skew_ticks = round(self.config.inventory_skew_per_unit * position / order_size) if position else 0
        soft_limit = max(1, int(round(self.symbol_runtime[symbol].max_position * self.config.inventory_soft_limit_frac)))
        imbalance = self._compute_imbalance(symbol, now)
        return {
            "bid": bid_f,
            "ask": ask_f,
            "mid": mid_f,
            "spread": spread,
            "age": age,
            "position": position,
            "soft_limit": soft_limit,
            "imbalance": imbalance,
            "skew_ticks": int(skew_ticks),
            "is_suspended": now < self.suspend_until,
        }

    def _desired_quotes(self, symbol: str, state: dict[str, float | int | bool | None]) -> tuple[Optional[tuple[int, int]], Optional[tuple[int, int]]]:
        if bool(state["is_suspended"]):
            return None, None

        runtime = self.symbol_runtime[symbol]
        bid_px = int(state["bid"])
        ask_px = int(state["ask"])
        position = int(state["position"])
        soft_limit = int(state["soft_limit"])
        imbalance_raw = state["imbalance"]
        imbalance = float(imbalance_raw) if imbalance_raw is not None else None
        skew_ticks = int(state["skew_ticks"])

        desired_bid = bid_px - self.config.quote_offset_ticks - skew_ticks
        desired_ask = ask_px + self.config.quote_offset_ticks - skew_ticks
        allow_bid = self._side_capacity(symbol, Side.BUY, position) > 0
        allow_ask = self._side_capacity(symbol, Side.SELL, position) > 0

        if position >= soft_limit:
            allow_bid = False
        if position <= -soft_limit:
            allow_ask = False

        if imbalance is not None:
            abs_imb = abs(imbalance)
            if abs_imb >= self.config.one_sided_imbalance_threshold:
                if imbalance > 0:
                    allow_bid = False
                    desired_ask = ask_px - skew_ticks
                else:
                    allow_ask = False
                    desired_bid = bid_px - skew_ticks
            elif abs_imb >= self.config.two_sided_imbalance_threshold:
                if imbalance > 0:
                    desired_bid -= self.config.directional_lean_ticks
                    desired_ask = ask_px - skew_ticks
                else:
                    desired_ask += self.config.directional_lean_ticks
                    desired_bid = bid_px - skew_ticks

        if allow_bid and desired_ask is not None and desired_bid >= desired_ask:
            desired_bid = desired_ask - 1
        if allow_ask and desired_bid is not None and desired_bid >= desired_ask:
            desired_ask = desired_bid + 1

        bid_quote: Optional[tuple[int, int]] = None
        ask_quote: Optional[tuple[int, int]] = None
        outstanding_remaining = max(0, runtime.max_outstanding_volume - self._current_outstanding_volume(symbol))

        if allow_bid:
            qty = min(runtime.order_size, self._side_capacity(symbol, Side.BUY, position), outstanding_remaining)
            if qty > 0:
                bid_quote = (desired_bid, qty)
        if allow_ask:
            qty = min(runtime.order_size, self._side_capacity(symbol, Side.SELL, position), outstanding_remaining)
            if qty > 0:
                ask_quote = (desired_ask, qty)
        return bid_quote, ask_quote

    async def _cancel_side(self, symbol: str, side_state: QuoteOrderState) -> None:
        if side_state.order_id is None or side_state.pending_cancel:
            return
        if self.dry_run:
            side_state.order_id = None
            side_state.px = None
            side_state.qty = 0
            side_state.pending_cancel = False
            return
        side_state.pending_cancel = True
        with contextlib.suppress(Exception):
            await self.cancel_order(side_state.order_id)

    async def _submit_side(self, symbol: str, side: Side, side_state: QuoteOrderState, quote: tuple[int, int]) -> None:
        px, qty = quote
        if self.dry_run:
            side_state.order_id = f"dry-{symbol}-{side.name.lower()}-{int(time.time() * 1000)}"
            side_state.px = px
            side_state.qty = qty
            side_state.pending_cancel = False
            return
        if len(self.open_orders) >= self.symbol_runtime[symbol].max_open_orders:
            return
        order_id = await self.place_order(symbol, qty, side, px)
        side_state.order_id = order_id
        side_state.px = px
        side_state.qty = qty
        side_state.pending_cancel = False
        self.requote_count[symbol] += 1
        LOG.info("submit symbol=%s side=%s px=%s qty=%s pos=%s", symbol, side.name.lower(), px, qty, self.positions.get(symbol, 0))

    async def _sync_side(self, symbol: str, side: Side, side_state: QuoteOrderState, desired: Optional[tuple[int, int]]) -> None:
        if desired is None:
            await self._cancel_side(symbol, side_state)
            return
        desired_px, desired_qty = desired
        if side_state.order_id is not None:
            if side_state.pending_cancel:
                return
            if side_state.px == desired_px and side_state.qty == desired_qty:
                return
            await self._cancel_side(symbol, side_state)
            return
        await self._submit_side(symbol, side, side_state, desired)

    async def _market_flatten(self, symbol: str, reason: str) -> None:
        pos = int(self.positions.get(symbol, 0))
        await self._cancel_side(symbol, self.bid_state[symbol])
        await self._cancel_side(symbol, self.ask_state[symbol])
        if pos == 0:
            return
        if self.dry_run:
            LOG.info("DRY flatten symbol=%s pos=%s reason=%s", symbol, pos, reason)
            return
        side = Side.SELL if pos > 0 else Side.BUY
        await self.place_order(symbol, abs(pos), side)
        self.last_risk_off_flatten_at[symbol] = time.monotonic()
        LOG.warning("flatten symbol=%s pos=%s reason=%s", symbol, pos, reason)

    async def _refresh_symbol(self, symbol: str, now: float) -> None:
        if self.shutting_down:
            return
        if symbol not in self.force_refresh and now - self.last_requote_at[symbol] < self.config.min_requote_interval:
            return
        state = self._state(symbol, now)
        if state is None:
            await self._cancel_side(symbol, self.bid_state[symbol])
            await self._cancel_side(symbol, self.ask_state[symbol])
            self.last_requote_at[symbol] = now
            self.force_refresh.discard(symbol)
            return

        position = int(state["position"])
        imbalance_raw = state["imbalance"]
        imbalance = float(imbalance_raw) if imbalance_raw is not None else None
        if imbalance is not None and abs(imbalance) >= self.config.risk_off_imbalance_threshold:
            if (position > 0 and imbalance > 0) or (position < 0 and imbalance < 0):
                if now - self.last_risk_off_flatten_at[symbol] >= self.config.risk_off_cooldown_seconds:
                    await self._market_flatten(symbol, f"risk_off imb={imbalance:+.2f}")
                self.last_requote_at[symbol] = now
                self.force_refresh.discard(symbol)
                return

        desired_bid, desired_ask = self._desired_quotes(symbol, state)
        await self._sync_side(symbol, Side.BUY, self.bid_state[symbol], desired_bid)
        await self._sync_side(symbol, Side.SELL, self.ask_state[symbol], desired_ask)
        self.last_requote_at[symbol] = now
        self.force_refresh.discard(symbol)

    async def _refresh_quotes(self, now: float) -> None:
        async with self._quote_lock:
            for symbol in self.config.symbols:
                await self._refresh_symbol(symbol, now)

    def _apply_news_cooldown(self, news_release: dict) -> tuple[float, str]:
        kind = str(news_release.get("kind", ""))
        new_data = news_release.get("new_data", {}) or {}
        if kind == "structured":
            subtype = str(new_data.get("structured_subtype", ""))
            if subtype == "cpi_print":
                return self.config.cpi_cooldown_seconds, "cpi_print"
            return self.config.any_news_cooldown_seconds, subtype or "structured"
        if kind == "unstructured":
            text = str(new_data.get("content", "")).lower()
            if new_data.get("type") == "FedSpeak" or "fed" in text:
                return self.config.fedspeak_cooldown_seconds, "fedspeak"
            return self.config.any_news_cooldown_seconds, "unstructured"
        return self.config.any_news_cooldown_seconds, "news"

    def _find_symbol_side(self, order_id: str) -> tuple[Optional[str], Optional[str]]:
        for symbol in self.config.symbols:
            if self.bid_state[symbol].order_id == order_id:
                return symbol, "bid"
            if self.ask_state[symbol].order_id == order_id:
                return symbol, "ask"
        return None, None

    async def bot_handle_book_update(self, symbol: str) -> None:
        await super().bot_handle_book_update(symbol)
        if symbol in self.config.symbols:
            mid = self._top_of_book(symbol).get("mid_px")
            if mid is not None:
                self.latest_mids[symbol] = float(mid)
                self.update_time[symbol] = time.monotonic()
                self.force_refresh.add(symbol)

    async def bot_handle_trade_msg(self, symbol: str, price: int, qty: int) -> None:
        await super().bot_handle_trade_msg(symbol, price, qty)
        if symbol not in self.trade_buf:
            return
        mid = self.latest_mids.get(symbol)
        if mid is None:
            return
        is_buy = price >= mid
        median_size = self._median_size(symbol)
        is_large = qty >= median_size * self.config.large_trade_multiplier
        self.trade_buf[symbol].append(TradeBufItem(ts=time.monotonic(), qty=qty, is_buy=is_buy, is_large=is_large))
        self.recent_sizes[symbol].append(qty)
        self.force_refresh.add(symbol)

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int) -> None:
        await super().bot_handle_order_fill(order_id, qty, price)
        symbol, side_name = self._find_symbol_side(order_id)
        if symbol is None or side_name is None:
            return
        side_state = self.bid_state[symbol] if side_name == "bid" else self.ask_state[symbol]
        if order_id not in self.open_orders:
            side_state.order_id = None
            side_state.px = None
            side_state.qty = 0
            side_state.pending_cancel = False
        else:
            remaining = int(self.open_orders[order_id][1])
            side_state.qty = remaining
        if side_name == "bid":
            self.fill_count_buy[symbol] += qty
        else:
            self.fill_count_sell[symbol] += qty
        self.force_refresh.add(symbol)
        LOG.info(
            "fill symbol=%s order_id=%s side=%s qty=%s px=%s pos=%s remaining=%s",
            symbol,
            order_id,
            side_name,
            qty,
            price,
            self.positions.get(symbol, 0),
            side_state.qty,
        )

    async def bot_handle_cancel_response(self, order_id: str, success: bool, error: Optional[str]) -> None:
        await super().bot_handle_cancel_response(order_id, success, error)
        symbol, side_name = self._find_symbol_side(order_id)
        if symbol is None or side_name is None:
            return
        side_state = self.bid_state[symbol] if side_name == "bid" else self.ask_state[symbol]
        if success or order_id not in self.open_orders:
            side_state.order_id = None
            side_state.px = None
            side_state.qty = 0
            side_state.pending_cancel = False
        else:
            side_state.pending_cancel = False
        self.force_refresh.add(symbol)

    async def bot_handle_order_rejected(self, order_id: str, reason: str) -> None:
        await super().bot_handle_order_rejected(order_id, reason)
        symbol, side_name = self._find_symbol_side(order_id)
        if symbol is None or side_name is None:
            return
        side_state = self.bid_state[symbol] if side_name == "bid" else self.ask_state[symbol]
        side_state.order_id = None
        side_state.px = None
        side_state.qty = 0
        side_state.pending_cancel = False
        self.force_refresh.add(symbol)
        LOG.warning("order_rejected symbol=%s order_id=%s side=%s reason=%s", symbol, order_id, side_name, reason)

    async def bot_handle_news(self, news_release: dict):
        await super().bot_handle_news(news_release)
        cooldown, reason = self._apply_news_cooldown(news_release)
        now = time.monotonic()
        self.suspend_until = max(self.suspend_until, now + cooldown)
        LOG.warning("news_suspend reason=%s seconds=%.2f", reason, cooldown)
        if self.config.flatten_on_news:
            for symbol in self.config.symbols:
                await self._market_flatten(symbol, f"news_{reason}")
        self.force_refresh.update(self.config.symbols)

    async def bot_handle_market_resolved(self, market_id: str, winning_symbol: str, tick: int):
        await super().bot_handle_market_resolved(market_id, winning_symbol, tick)
        now = time.monotonic()
        self.suspend_until = max(self.suspend_until, now + self.config.cpi_cooldown_seconds)
        if self.config.flatten_on_resolution:
            for symbol in self.config.symbols:
                await self._market_flatten(symbol, f"market_resolved {market_id}")
        self.force_refresh.update(self.config.symbols)

    async def refresh_loop(self) -> None:
        while not self.shutting_down:
            await self._refresh_quotes(time.monotonic())
            await asyncio.sleep(self.config.refresh_interval_seconds)

    async def status_loop(self) -> None:
        while not self.shutting_down:
            now = time.monotonic()
            snap = self.snapshot()
            parts: list[str] = []
            for symbol in self.config.symbols:
                state = self._state(symbol, now)
                if state is None:
                    parts.append(
                        f"{symbol}:state=na pos={self.positions.get(symbol, 0)} bid={self.bid_state[symbol].px} ask={self.ask_state[symbol].px}"
                    )
                    continue
                imbalance_raw = state['imbalance']
                imbalance = f"{float(imbalance_raw):+.2f}" if imbalance_raw is not None else "None"
                parts.append(
                    f"{symbol}:pos={int(state['position'])} mid={float(state['mid']):.1f} spr={float(state['spread']):.1f} imb={imbalance} q=({self.bid_state[symbol].px},{self.ask_state[symbol].px}) fills=({self.fill_count_buy[symbol]},{self.fill_count_sell[symbol]})"
                )
            LOG.info(
                "status pnl=%.2f cash=%s suspended=%s open_orders=%d %s",
                snap["estimated_pnl"],
                snap["cash"],
                int(now < self.suspend_until),
                len(snap["open_orders"]),
                " | ".join(parts),
            )
            await asyncio.sleep(self.config.status_interval_seconds)

    async def shutdown(self) -> None:
        self.shutting_down = True
        for symbol in self.config.symbols:
            await self._cancel_side(symbol, self.bid_state[symbol])
            await self._cancel_side(symbol, self.ask_state[symbol])
        await asyncio.sleep(0.25)
        for symbol in self.config.symbols:
            await self._cancel_side(symbol, self.bid_state[symbol])
            await self._cancel_side(symbol, self.ask_state[symbol])


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Rates flow-aware passive market maker")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--host", default=None)
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--log-dir", default="logs/rates-flow-mm")
    parser.add_argument("--duration", type=float, default=0.0)
    parser.add_argument("--dry-run", action="store_true")

    parser.add_argument("--risk-path", default=None)
    parser.add_argument("--symbols", nargs="+", default=["R_HIKE", "R_CUT"])
    parser.add_argument("--order-size", type=int, default=None)
    parser.add_argument("--max-position", type=int, default=None)

    parser.add_argument("--min-spread", type=int, default=4)
    parser.add_argument("--max-spread", type=int, default=18)
    parser.add_argument("--max-quote-age-seconds", type=float, default=1.0)
    parser.add_argument("--quote-offset-ticks", type=int, default=0)
    parser.add_argument("--directional-lean-ticks", type=int, default=2)

    parser.add_argument("--flow-window-seconds", type=float, default=2.0)
    parser.add_argument("--min-flow-volume", type=int, default=40)
    parser.add_argument("--large-trade-multiplier", type=float, default=2.0)
    parser.add_argument("--large-trade-weight", type=float, default=3.0)
    parser.add_argument("--two-sided-imbalance-threshold", type=float, default=0.15)
    parser.add_argument("--one-sided-imbalance-threshold", type=float, default=0.40)
    parser.add_argument("--risk-off-imbalance-threshold", type=float, default=0.70)

    parser.add_argument("--inventory-skew-per-unit", type=float, default=0.25)
    parser.add_argument("--inventory-soft-limit-frac", type=float, default=0.50)
    parser.add_argument("--risk-off-cooldown-seconds", type=float, default=0.75)

    parser.add_argument("--any-news-cooldown-seconds", type=float, default=1.5)
    parser.add_argument("--cpi-cooldown-seconds", type=float, default=3.0)
    parser.add_argument("--fedspeak-cooldown-seconds", type=float, default=2.0)
    parser.add_argument("--flatten-on-news", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--flatten-on-resolution", action=argparse.BooleanOptionalAction, default=True)

    parser.add_argument("--min-requote-interval", type=float, default=0.25)
    parser.add_argument("--refresh-interval-seconds", type=float, default=0.20)
    parser.add_argument("--status-interval-seconds", type=float, default=5.0)
    return parser.parse_args()


async def run_bot(args: argparse.Namespace) -> None:
    load_env_file(args.env_file)
    host = args.host or os.environ.get("UTC_HOST")
    username = args.username or os.environ.get("UTC_USERNAME")
    password = args.password or os.environ.get("UTC_PASSWORD")
    if not (host and username and password):
        raise SystemExit("Missing host/username/password. Use .env or CLI flags.")

    config = BotConfig(
        risk_path=args.risk_path,
        symbols=tuple(args.symbols),
        requested_order_size=args.order_size,
        requested_max_position=args.max_position,
        min_spread=args.min_spread,
        max_spread=args.max_spread,
        max_quote_age_seconds=args.max_quote_age_seconds,
        quote_offset_ticks=args.quote_offset_ticks,
        directional_lean_ticks=args.directional_lean_ticks,
        flow_window_seconds=args.flow_window_seconds,
        min_flow_volume=args.min_flow_volume,
        large_trade_multiplier=args.large_trade_multiplier,
        large_trade_weight=args.large_trade_weight,
        two_sided_imbalance_threshold=args.two_sided_imbalance_threshold,
        one_sided_imbalance_threshold=args.one_sided_imbalance_threshold,
        risk_off_imbalance_threshold=args.risk_off_imbalance_threshold,
        inventory_skew_per_unit=args.inventory_skew_per_unit,
        inventory_soft_limit_frac=args.inventory_soft_limit_frac,
        risk_off_cooldown_seconds=args.risk_off_cooldown_seconds,
        any_news_cooldown_seconds=args.any_news_cooldown_seconds,
        cpi_cooldown_seconds=args.cpi_cooldown_seconds,
        fedspeak_cooldown_seconds=args.fedspeak_cooldown_seconds,
        flatten_on_news=args.flatten_on_news,
        flatten_on_resolution=args.flatten_on_resolution,
        min_requote_interval=args.min_requote_interval,
        refresh_interval_seconds=args.refresh_interval_seconds,
        status_interval_seconds=args.status_interval_seconds,
    )

    bot = RatesFlowMM(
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

    while not stop_event.is_set():
        if connect_task.done():
            _consume_connect_task()
            break
        if bot.connected:
            break
        if deadline is not None and time.monotonic() >= deadline:
            stop_event.set()
            break
        await asyncio.sleep(0.1)

    if not bot.connected and not stream_closed:
        raise SystemExit("Bot failed to authenticate.")

    if bot.connected:
        LOG.info(
            "Connected. dry_run=%s symbols=%s order_sizes=%s max_positions=%s risk_path=%s",
            args.dry_run,
            config.symbols,
            {s: bot.symbol_runtime[s].order_size for s in config.symbols},
            {s: bot.symbol_runtime[s].max_position for s in config.symbols},
            args.risk_path or "auto",
        )
        refresh_task = asyncio.create_task(bot.refresh_loop())
        status_task = asyncio.create_task(bot.status_loop())

    try:
        while not stop_event.is_set():
            if connect_task.done():
                _consume_connect_task()
            if deadline is not None and time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.25)
    finally:
        if refresh_task is not None:
            refresh_task.cancel()
        if status_task is not None:
            status_task.cancel()
        with contextlib.suppress(Exception):
            await bot.shutdown()
        for task in (refresh_task, status_task, connect_task):
            if task is None:
                continue
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


def main() -> None:
    args = parse_args()
    configure_strategy_logging(Path(args.log_dir), logger=LOG)
    write_run_metadata(Path(args.log_dir), args=vars(args), logger=LOG)
    asyncio.run(run_bot(args))


if __name__ == "__main__":
    main()
