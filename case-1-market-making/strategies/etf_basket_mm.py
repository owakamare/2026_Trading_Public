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


LOG = logging.getLogger("etf_basket_mm")


@dataclass
class BotConfig:
    risk_path: str = "../risk.yaml"
    symbol: str = "ETF"

    basket_intercept: float = 37.04
    basket_weight_a: float = 0.992
    basket_weight_b: float = 1.041
    basket_weight_c: float = 0.933

    requested_order_size: Optional[int] = None
    requested_max_position: Optional[int] = None

    min_join_edge_ticks: float = 6.0
    two_sided_residual_abs: float = 6.0
    one_sided_residual_abs: float = 14.0
    inventory_risk_off_residual_abs: float = 24.0
    quote_offset_ticks: int = 0
    max_etf_spread: int = 12
    max_component_age_seconds: float = 1.0

    inventory_skew_per_unit: float = 0.30
    inventory_soft_limit_frac: float = 0.65

    any_news_cooldown_seconds: float = 1.5
    earnings_cooldown_seconds: float = 6.0
    cpi_cooldown_seconds: float = 3.0
    fedspeak_cooldown_seconds: float = 2.0
    flatten_on_news: bool = True
    flatten_on_resolution: bool = True

    min_requote_interval: float = 0.40
    refresh_interval_seconds: float = 0.20
    status_interval_seconds: float = 5.0


@dataclass
class QuoteOrderState:
    order_id: Optional[str] = None
    px: Optional[int] = None
    qty: int = 0
    pending_cancel: bool = False


class ETFBasketMM(NotebookXChangeClient):
    SYMBOL_A = "A"
    SYMBOL_B = "B"
    SYMBOL_C = "C"
    SYMBOL_ETF = "ETF"
    COMPONENTS = (SYMBOL_A, SYMBOL_B, SYMBOL_C)
    ALL_SYMBOLS = (SYMBOL_A, SYMBOL_B, SYMBOL_C, SYMBOL_ETF)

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
        if self.SYMBOL_ETF not in risk_limits:
            raise ValueError(f"ETF limits not found in risk file {config.risk_path}")
        self.etf_limits = risk_limits[self.SYMBOL_ETF]

        requested_order_size = config.requested_order_size or min(12, self.etf_limits.max_order_size)
        requested_max_position = config.requested_max_position or min(40, self.etf_limits.max_absolute_position)
        self.order_size = clamp_requested_limit(requested_order_size, self.etf_limits.max_order_size)
        self.max_position = clamp_requested_limit(requested_max_position, self.etf_limits.max_absolute_position)
        self.max_outstanding_volume = int(self.etf_limits.max_outstanding_volume)
        self.max_open_orders = int(self.etf_limits.max_open_orders)

        self.latest_mids: dict[str, Optional[float]] = {symbol: None for symbol in self.ALL_SYMBOLS}
        self.update_time: dict[str, float] = {symbol: float("-inf") for symbol in self.ALL_SYMBOLS}

        self.bid_state = QuoteOrderState()
        self.ask_state = QuoteOrderState()
        self._quote_lock = asyncio.Lock()
        self.last_requote_at: float = float("-inf")
        self.force_refresh: bool = False

        self.suspend_until: float = float("-inf")
        self.fill_count_buy = 0
        self.fill_count_sell = 0
        self.requote_count = 0

    async def process_message(self, msg) -> None:
        if msg == grpc.aio.EOF:
            self._write_event("stream_eof")
            self.connected_event.set()
            raise EOFError("Exchange stream closed.")
        await super().process_message(msg)

    def _best_prices(self, symbol: str) -> tuple[Optional[int], Optional[int], Optional[float]]:
        tob = self._top_of_book(symbol)
        return tob.get("best_bid_px"), tob.get("best_ask_px"), tob.get("mid_px")

    def _state(self, now: float) -> Optional[dict[str, float | int | bool]]:
        quotes: dict[str, tuple[float, float, float]] = {}
        for symbol in self.ALL_SYMBOLS:
            bid, ask, mid = self._best_prices(symbol)
            if None in (bid, ask, mid):
                return None
            if ask <= bid:
                return None
            age = now - self.update_time[symbol]
            if age > self.config.max_component_age_seconds:
                return None
            quotes[symbol] = (float(bid), float(ask), float(mid))

        etf_bid, etf_ask, etf_mid = quotes[self.SYMBOL_ETF]
        etf_spread = etf_ask - etf_bid
        if etf_spread > self.config.max_etf_spread:
            return None

        fair = (
            self.config.basket_intercept
            + self.config.basket_weight_a * quotes[self.SYMBOL_A][2]
            + self.config.basket_weight_b * quotes[self.SYMBOL_B][2]
            + self.config.basket_weight_c * quotes[self.SYMBOL_C][2]
        )
        position = int(self.positions.get(self.SYMBOL_ETF, 0))
        adjusted_fair = fair - self.config.inventory_skew_per_unit * position
        residual = etf_mid - fair
        bid_edge = adjusted_fair - etf_bid
        ask_edge = etf_ask - adjusted_fair

        soft_limit = max(1, int(round(self.max_position * self.config.inventory_soft_limit_frac)))
        return {
            "a_mid": quotes[self.SYMBOL_A][2],
            "b_mid": quotes[self.SYMBOL_B][2],
            "c_mid": quotes[self.SYMBOL_C][2],
            "etf_bid": etf_bid,
            "etf_ask": etf_ask,
            "etf_mid": etf_mid,
            "etf_spread": etf_spread,
            "fair_etf": fair,
            "adjusted_fair_etf": adjusted_fair,
            "residual": residual,
            "bid_edge": bid_edge,
            "ask_edge": ask_edge,
            "position": position,
            "soft_limit": soft_limit,
            "is_suspended": now < self.suspend_until,
        }

    def _side_capacity(self, side: Side, position: int) -> int:
        if side == Side.BUY:
            return max(0, self.max_position - position)
        return max(0, self.max_position + position)

    def _current_outstanding_volume(self) -> int:
        total = 0
        for order_info in self.open_orders.values():
            order, qty, _canceling = order_info
            if order.symbol == self.SYMBOL_ETF:
                total += int(qty)
        return total

    def _desired_quotes(self, state: dict[str, float | int | bool]) -> tuple[Optional[tuple[int, int]], Optional[tuple[int, int]]]:
        if bool(state["is_suspended"]):
            return None, None

        etf_bid = int(state["etf_bid"])
        etf_ask = int(state["etf_ask"])
        residual = float(state["residual"])
        bid_edge = float(state["bid_edge"])
        ask_edge = float(state["ask_edge"])
        position = int(state["position"])
        soft_limit = int(state["soft_limit"])

        if position * residual > 0 and abs(residual) >= self.config.inventory_risk_off_residual_abs:
            return None, None

        allow_bid = bid_edge >= self.config.min_join_edge_ticks and self._side_capacity(Side.BUY, position) > 0
        allow_ask = ask_edge >= self.config.min_join_edge_ticks and self._side_capacity(Side.SELL, position) > 0

        if abs(residual) >= self.config.one_sided_residual_abs:
            if residual < 0:
                allow_ask = False
            else:
                allow_bid = False
        elif abs(residual) > self.config.two_sided_residual_abs:
            if residual < 0:
                allow_ask = ask_edge >= (self.config.min_join_edge_ticks + abs(residual) * 0.25)
            else:
                allow_bid = bid_edge >= (self.config.min_join_edge_ticks + abs(residual) * 0.25)

        if position >= soft_limit:
            allow_bid = False
        if position <= -soft_limit:
            allow_ask = False

        bid_quote: Optional[tuple[int, int]] = None
        ask_quote: Optional[tuple[int, int]] = None

        if allow_bid:
            px = etf_bid - self.config.quote_offset_ticks
            qty = min(
                self.order_size,
                self._side_capacity(Side.BUY, position),
                max(0, self.max_outstanding_volume - self._current_outstanding_volume()),
            )
            if qty > 0:
                bid_quote = (px, qty)

        if allow_ask:
            px = etf_ask + self.config.quote_offset_ticks
            qty = min(
                self.order_size,
                self._side_capacity(Side.SELL, position),
                max(0, self.max_outstanding_volume - self._current_outstanding_volume()),
            )
            if qty > 0:
                ask_quote = (px, qty)

        return bid_quote, ask_quote

    async def _cancel_side(self, side_state: QuoteOrderState) -> None:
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

    async def _submit_side(self, side: Side, side_state: QuoteOrderState, quote: tuple[int, int]) -> None:
        px, qty = quote
        if self.dry_run:
            side_state.order_id = f"dry-{side.name.lower()}-{int(time.time() * 1000)}"
            side_state.px = px
            side_state.qty = qty
            side_state.pending_cancel = False
            return
        if len(self.open_orders) >= self.max_open_orders:
            return
        order_id = await self.place_order(self.SYMBOL_ETF, qty, side, px)
        side_state.order_id = order_id
        side_state.px = px
        side_state.qty = qty
        side_state.pending_cancel = False
        self.requote_count += 1
        LOG.info(
            "submit side=%s px=%s qty=%s pos=%s",
            side.name.lower(),
            px,
            qty,
            self.positions.get(self.SYMBOL_ETF, 0),
        )

    async def _sync_side(self, side: Side, side_state: QuoteOrderState, desired: Optional[tuple[int, int]]) -> None:
        if desired is None:
            await self._cancel_side(side_state)
            return
        desired_px, desired_qty = desired
        if side_state.order_id is not None:
            if side_state.pending_cancel:
                return
            if side_state.px == desired_px and side_state.qty == desired_qty:
                return
            await self._cancel_side(side_state)
            return
        await self._submit_side(side, side_state, desired)

    async def _market_flatten(self, reason: str) -> None:
        pos = int(self.positions.get(self.SYMBOL_ETF, 0))
        await self._cancel_side(self.bid_state)
        await self._cancel_side(self.ask_state)
        if pos == 0:
            return
        if self.dry_run:
            LOG.info("DRY flatten pos=%s reason=%s", pos, reason)
            return
        side = Side.SELL if pos > 0 else Side.BUY
        await self.place_order(self.SYMBOL_ETF, abs(pos), side)
        LOG.warning("flatten pos=%s reason=%s", pos, reason)

    async def _refresh_quotes(self, now: float) -> None:
        if self.shutting_down:
            return
        async with self._quote_lock:
            if not self.force_refresh and now - self.last_requote_at < self.config.min_requote_interval:
                return
            state = self._state(now)
            if state is None:
                await self._cancel_side(self.bid_state)
                await self._cancel_side(self.ask_state)
                self.last_requote_at = now
                self.force_refresh = False
                return

            position = int(state["position"])
            residual = float(state["residual"])
            if position * residual > 0 and abs(residual) >= self.config.inventory_risk_off_residual_abs:
                await self._market_flatten(f"risk_off residual={residual:.2f}")
                self.last_requote_at = now
                self.force_refresh = False
                return

            desired_bid, desired_ask = self._desired_quotes(state)
            await self._sync_side(Side.BUY, self.bid_state, desired_bid)
            await self._sync_side(Side.SELL, self.ask_state, desired_ask)
            self.last_requote_at = now
            self.force_refresh = False

    def _apply_news_cooldown(self, news_release: dict) -> tuple[float, str]:
        kind = str(news_release.get("kind", ""))
        new_data = news_release.get("new_data", {}) or {}
        if kind == "structured":
            subtype = str(new_data.get("structured_subtype", ""))
            if subtype == "earnings":
                return self.config.earnings_cooldown_seconds, "earnings"
            if subtype == "cpi_print":
                return self.config.cpi_cooldown_seconds, "cpi_print"
            return self.config.any_news_cooldown_seconds, subtype or "structured"
        if kind == "unstructured":
            text = str(new_data.get("content", "")).lower()
            if new_data.get("type") == "FedSpeak" or "fed" in text:
                return self.config.fedspeak_cooldown_seconds, "fedspeak"
            return self.config.any_news_cooldown_seconds, "unstructured"
        return self.config.any_news_cooldown_seconds, "news"

    def _find_side_for_order(self, order_id: str) -> Optional[QuoteOrderState]:
        if self.bid_state.order_id == order_id:
            return self.bid_state
        if self.ask_state.order_id == order_id:
            return self.ask_state
        return None

    async def bot_handle_book_update(self, symbol: str) -> None:
        await super().bot_handle_book_update(symbol)
        if symbol in self.ALL_SYMBOLS:
            mid = self._top_of_book(symbol).get("mid_px")
            if mid is not None:
                self.latest_mids[symbol] = float(mid)
                self.update_time[symbol] = time.monotonic()

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int) -> None:
        await super().bot_handle_order_fill(order_id, qty, price)
        side_state = self._find_side_for_order(order_id)
        if side_state is not None:
            if order_id not in self.open_orders:
                side_state.order_id = None
                side_state.px = None
                side_state.qty = 0
                side_state.pending_cancel = False
            else:
                remaining = int(self.open_orders[order_id][1])
                side_state.qty = remaining
            if side_state is self.bid_state:
                self.fill_count_buy += qty
            else:
                self.fill_count_sell += qty
            self.force_refresh = True
            LOG.info(
                "fill order_id=%s qty=%s px=%s pos=%s remaining=%s",
                order_id,
                qty,
                price,
                self.positions.get(self.SYMBOL_ETF, 0),
                side_state.qty,
            )

    async def bot_handle_cancel_response(self, order_id: str, success: bool, error: Optional[str]) -> None:
        await super().bot_handle_cancel_response(order_id, success, error)
        side_state = self._find_side_for_order(order_id)
        if side_state is None:
            return
        if success or order_id not in self.open_orders:
            side_state.order_id = None
            side_state.px = None
            side_state.qty = 0
            side_state.pending_cancel = False
        else:
            side_state.pending_cancel = False
        self.force_refresh = True

    async def bot_handle_order_rejected(self, order_id: str, reason: str) -> None:
        await super().bot_handle_order_rejected(order_id, reason)
        side_state = self._find_side_for_order(order_id)
        if side_state is None:
            return
        side_state.order_id = None
        side_state.px = None
        side_state.qty = 0
        side_state.pending_cancel = False
        self.force_refresh = True
        LOG.warning("order_rejected order_id=%s reason=%s", order_id, reason)

    async def bot_handle_news(self, news_release: dict):
        await super().bot_handle_news(news_release)
        cooldown, reason = self._apply_news_cooldown(news_release)
        now = time.monotonic()
        self.suspend_until = max(self.suspend_until, now + cooldown)
        LOG.warning("news_suspend reason=%s seconds=%.2f", reason, cooldown)
        if self.config.flatten_on_news:
            await self._market_flatten(f"news_{reason}")
        self.force_refresh = True

    async def bot_handle_market_resolved(self, market_id: str, winning_symbol: str, tick: int):
        await super().bot_handle_market_resolved(market_id, winning_symbol, tick)
        now = time.monotonic()
        self.suspend_until = max(self.suspend_until, now + self.config.cpi_cooldown_seconds)
        if self.config.flatten_on_resolution:
            await self._market_flatten(f"market_resolved {market_id}")
        self.force_refresh = True

    async def refresh_loop(self) -> None:
        while not self.shutting_down:
            await self._refresh_quotes(time.monotonic())
            await asyncio.sleep(self.config.refresh_interval_seconds)

    async def status_loop(self) -> None:
        while not self.shutting_down:
            now = time.monotonic()
            snap = self.snapshot()
            state = self._state(now)
            if state is None:
                LOG.info(
                    "status pnl=%.2f cash=%s state=unavailable pos=%s bid=%s ask=%s suspended=%s open_orders=%d fills_buy=%d fills_sell=%d",
                    snap["estimated_pnl"],
                    snap["cash"],
                    self.positions.get(self.SYMBOL_ETF, 0),
                    self.bid_state.px,
                    self.ask_state.px,
                    int(now < self.suspend_until),
                    len(snap["open_orders"]),
                    self.fill_count_buy,
                    self.fill_count_sell,
                )
            else:
                LOG.info(
                    "status pnl=%.2f cash=%s pos=%s fair=%.2f residual=%.2f bid_edge=%.2f ask_edge=%.2f etf_mid=%.2f spread=%.1f quote_bid=%s quote_ask=%s suspended=%s open_orders=%d fills_buy=%d fills_sell=%d",
                    snap["estimated_pnl"],
                    snap["cash"],
                    int(state["position"]),
                    float(state["fair_etf"]),
                    float(state["residual"]),
                    float(state["bid_edge"]),
                    float(state["ask_edge"]),
                    float(state["etf_mid"]),
                    float(state["etf_spread"]),
                    self.bid_state.px,
                    self.ask_state.px,
                    int(bool(state["is_suspended"])),
                    len(snap["open_orders"]),
                    self.fill_count_buy,
                    self.fill_count_sell,
                )
            await asyncio.sleep(self.config.status_interval_seconds)

    async def shutdown(self) -> None:
        self.shutting_down = True
        await self._cancel_side(self.bid_state)
        await self._cancel_side(self.ask_state)
        await asyncio.sleep(0.25)
        await self._cancel_side(self.bid_state)
        await self._cancel_side(self.ask_state)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ETF basket-fair passive market maker")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--host", default=None)
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--log-dir", default="logs/etf-basket-mm")
    parser.add_argument("--duration", type=float, default=0.0)
    parser.add_argument("--dry-run", action="store_true")

    parser.add_argument("--risk-path", default="../risk.yaml")
    parser.add_argument("--basket-intercept", type=float, default=37.04)
    parser.add_argument("--basket-weight-a", type=float, default=0.992)
    parser.add_argument("--basket-weight-b", type=float, default=1.041)
    parser.add_argument("--basket-weight-c", type=float, default=0.933)

    parser.add_argument("--order-size", type=int, default=None)
    parser.add_argument("--max-position", type=int, default=None)

    parser.add_argument("--min-join-edge-ticks", type=float, default=6.0)
    parser.add_argument("--two-sided-residual-abs", type=float, default=6.0)
    parser.add_argument("--one-sided-residual-abs", type=float, default=14.0)
    parser.add_argument("--inventory-risk-off-residual-abs", type=float, default=24.0)
    parser.add_argument("--quote-offset-ticks", type=int, default=0)
    parser.add_argument("--max-etf-spread", type=int, default=12)
    parser.add_argument("--max-component-age-seconds", type=float, default=1.0)
    parser.add_argument("--inventory-skew-per-unit", type=float, default=0.30)
    parser.add_argument("--inventory-soft-limit-frac", type=float, default=0.65)

    parser.add_argument("--any-news-cooldown-seconds", type=float, default=1.5)
    parser.add_argument("--earnings-cooldown-seconds", type=float, default=6.0)
    parser.add_argument("--cpi-cooldown-seconds", type=float, default=3.0)
    parser.add_argument("--fedspeak-cooldown-seconds", type=float, default=2.0)
    parser.add_argument("--flatten-on-news", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--flatten-on-resolution", action=argparse.BooleanOptionalAction, default=True)

    parser.add_argument("--min-requote-interval", type=float, default=0.40)
    parser.add_argument("--refresh-interval-seconds", type=float, default=0.20)
    parser.add_argument("--status-interval-seconds", type=float, default=5.0)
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
        risk_path=args.risk_path,
        basket_intercept=args.basket_intercept,
        basket_weight_a=args.basket_weight_a,
        basket_weight_b=args.basket_weight_b,
        basket_weight_c=args.basket_weight_c,
        requested_order_size=args.order_size,
        requested_max_position=args.max_position,
        min_join_edge_ticks=args.min_join_edge_ticks,
        two_sided_residual_abs=args.two_sided_residual_abs,
        one_sided_residual_abs=args.one_sided_residual_abs,
        inventory_risk_off_residual_abs=args.inventory_risk_off_residual_abs,
        quote_offset_ticks=args.quote_offset_ticks,
        max_etf_spread=args.max_etf_spread,
        max_component_age_seconds=args.max_component_age_seconds,
        inventory_skew_per_unit=args.inventory_skew_per_unit,
        inventory_soft_limit_frac=args.inventory_soft_limit_frac,
        any_news_cooldown_seconds=args.any_news_cooldown_seconds,
        earnings_cooldown_seconds=args.earnings_cooldown_seconds,
        cpi_cooldown_seconds=args.cpi_cooldown_seconds,
        fedspeak_cooldown_seconds=args.fedspeak_cooldown_seconds,
        flatten_on_news=args.flatten_on_news,
        flatten_on_resolution=args.flatten_on_resolution,
        min_requote_interval=args.min_requote_interval,
        refresh_interval_seconds=args.refresh_interval_seconds,
        status_interval_seconds=args.status_interval_seconds,
    )

    bot = ETFBasketMM(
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
        while not bot.connected_event.is_set() and not stop_event.is_set():
            if connect_task.done():
                _consume_connect_task()
            if deadline and time.monotonic() >= deadline:
                stop_event.set()
                break
            await asyncio.sleep(0.1)

        if not bot.auth_ok:
            if stream_closed:
                return
            raise SystemExit("Bot failed to authenticate.")

        LOG.info(
            "Connected. dry_run=%s order_size=%s max_position=%s max_open_orders=%s max_outstanding_volume=%s",
            args.dry_run,
            bot.order_size,
            bot.max_position,
            bot.max_open_orders,
            bot.max_outstanding_volume,
        )

        refresh_task = asyncio.create_task(bot.refresh_loop())
        status_task = asyncio.create_task(bot.status_loop())

        while not stop_event.is_set():
            if connect_task.done():
                _consume_connect_task()
            if deadline and time.monotonic() >= deadline:
                stop_event.set()
                break
            await asyncio.sleep(0.25)
    finally:
        bot.shutting_down = True
        if refresh_task:
            refresh_task.cancel()
        if status_task:
            status_task.cancel()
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
