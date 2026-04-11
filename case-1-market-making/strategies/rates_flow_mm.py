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
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from case1_live_tools import NotebookXChangeClient, load_env_file  # noqa: E402
from case1_logging import configure_strategy_logging, write_run_metadata  # noqa: E402
from case1_risk import SymbolRiskLimits, clamp_requested_limit, load_risk_limits  # noqa: E402
from utcxchangelib import Side  # noqa: E402

LOG = logging.getLogger("rates_flow_mm")


@dataclass
class BotConfig:
    symbols: tuple[str, ...] = ("R_HIKE", "R_CUT")
    risk_path: str = "../risk.yaml"

    requested_order_size: Optional[int] = None
    requested_max_position: Optional[int] = None

    flow_window_seconds: float = 2.0
    min_flow_volume: int = 40
    large_trade_multiplier: float = 2.0
    large_trade_weight: float = 3.0

    flow_mode: str = "fade"  # fade | follow
    lean_imbalance_threshold: float = 0.30
    one_sided_imbalance_threshold: float = 0.60

    fair_blend_weight: float = 0.35
    min_fair_edge_ticks: float = 2.0

    neutral_offset_ticks: int = 1
    lean_offset_ticks: int = 3

    min_spread: int = 2
    max_spread: int = 14
    max_age_seconds: float = 1.0

    inventory_skew_per_unit: float = 0.20
    inventory_soft_limit_frac: float = 0.70
    inventory_risk_off_imbalance: float = 0.85
    inventory_risk_off_cooldown_seconds: float = 2.0

    stale_order_seconds: float = 1.25
    min_requote_interval: float = 0.35
    refresh_interval_seconds: float = 0.20
    status_interval_seconds: float = 5.0

    any_news_cooldown_seconds: float = 1.5
    cpi_cooldown_seconds: float = 3.0
    earnings_cooldown_seconds: float = 6.0
    fedspeak_cooldown_seconds: float = 2.0
    flatten_on_news: bool = True
    flatten_on_resolution: bool = True
    flatten_on_shutdown: bool = True


@dataclass
class QuoteSide:
    order_id: Optional[str] = None
    px: Optional[int] = None
    qty: int = 0
    placed_at: float = float("-inf")
    pending_cancel: bool = False


@dataclass
class SymbolState:
    limits: SymbolRiskLimits
    order_size: int
    max_position: int
    latest_bid: Optional[float] = None
    latest_ask: Optional[float] = None
    latest_mid: Optional[float] = None
    update_time: float = float("-inf")
    last_requote_at: float = float("-inf")
    suspend_until: float = float("-inf")
    trade_buf: deque[tuple[float, int, bool, bool]] = None  # type: ignore[assignment]
    recent_sizes: deque[int] = None  # type: ignore[assignment]
    quote_bid: QuoteSide = None  # type: ignore[assignment]
    quote_ask: QuoteSide = None  # type: ignore[assignment]
    fill_buy: int = 0
    fill_sell: int = 0

    def __post_init__(self) -> None:
        self.trade_buf = deque(maxlen=10000)
        self.recent_sizes = deque(maxlen=500)
        self.quote_bid = QuoteSide()
        self.quote_ask = QuoteSide()


class RatesFlowMM(NotebookXChangeClient):

    RATES = ("R_HIKE", "R_HOLD", "R_CUT")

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
        self.force_refresh = False
        self.market_resolved = False
        self._quote_lock = asyncio.Lock()

        all_limits = load_risk_limits(config.risk_path)
        missing = [sym for sym in config.symbols if sym not in all_limits]
        if missing:
            raise ValueError(f"Missing symbols in risk.yaml: {missing}")

        self.symbol_state: dict[str, SymbolState] = {}
        for sym in config.symbols:
            lim = all_limits[sym]
            req_size = config.requested_order_size if config.requested_order_size is not None else min(8, lim.max_order_size)
            req_pos = config.requested_max_position if config.requested_max_position is not None else min(30, lim.max_absolute_position)
            self.symbol_state[sym] = SymbolState(
                limits=lim,
                order_size=clamp_requested_limit(req_size, lim.max_order_size),
                max_position=clamp_requested_limit(req_pos, lim.max_absolute_position),
            )

    async def process_message(self, msg) -> None:
        if msg == grpc.aio.EOF:
            self._write_event("stream_eof")
            self.connected_event.set()
            raise EOFError("Exchange stream closed")
        await super().process_message(msg)

    def _top(self, symbol: str) -> tuple[Optional[int], Optional[int], Optional[float]]:
        tob = self._top_of_book(symbol)
        return tob.get("best_bid_px"), tob.get("best_ask_px"), tob.get("mid_px")

    @staticmethod
    def _median_size(sizes: deque[int]) -> float:
        if not sizes:
            return 40.0
        s = sorted(sizes)
        return float(s[len(s) // 2])

    def _imbalance(self, sym: str, now: float) -> Optional[float]:
        st = self.symbol_state[sym]
        cutoff = now - self.config.flow_window_seconds
        while st.trade_buf and st.trade_buf[0][0] < cutoff:
            st.trade_buf.popleft()
        if not st.trade_buf:
            return None
        weighted_buy = weighted_sell = 0.0
        raw_total = 0
        for _t, qty, is_buy, is_large in st.trade_buf:
            w = float(qty) * (self.config.large_trade_weight if is_large else 1.0)
            if is_buy:
                weighted_buy += w
            else:
                weighted_sell += w
            raw_total += qty
        if raw_total < self.config.min_flow_volume:
            return None
        total = weighted_buy + weighted_sell
        return (weighted_buy - weighted_sell) / total if total > 0 else None

    def _implied_fair(self, sym: str) -> Optional[float]:
        mids: dict[str, float] = {}
        for rs in self.RATES:
            mid = self._top(rs)[2]
            if mid is None:
                return None
            mids[rs] = float(mid)
        if sym not in mids:
            return None
        others = [s for s in self.RATES if s != sym]
        return 1000.0 - mids[others[0]] - mids[others[1]]

    def _side_capacity(self, sym: str, side: Side, position: int) -> int:
        max_pos = self.symbol_state[sym].max_position
        if side == Side.BUY:
            return max(0, max_pos - position)
        return max(0, max_pos + position)

    def _symbol_open_volume(self, sym: str) -> int:
        total = 0
        for order_info in self.open_orders.values():
            order, remaining_qty, _ = order_info
            if order.symbol == sym:
                total += int(remaining_qty)
        return total

    def _symbol_open_orders(self, sym: str) -> int:
        count = 0
        for order_info in self.open_orders.values():
            if order_info[0].symbol == sym:
                count += 1
        return count

    def _desired_quotes(self, sym: str, now: float) -> tuple[Optional[tuple[int, int]], Optional[tuple[int, int]], dict[str, float | int | None]]:
        st = self.symbol_state[sym]
        bid, ask, mid = self._top(sym)
        if bid is None or ask is None or mid is None:
            return None, None, {"mid": None, "spread": None, "imbalance": None, "fair": None, "edge_bid": None, "edge_ask": None}
        spread = float(ask - bid)
        if spread < self.config.min_spread or spread > self.config.max_spread:
            return None, None, {"mid": float(mid), "spread": spread, "imbalance": None, "fair": None, "edge_bid": None, "edge_ask": None}
        age = now - st.update_time
        if age > self.config.max_age_seconds:
            return None, None, {"mid": float(mid), "spread": spread, "imbalance": None, "fair": None, "edge_bid": None, "edge_ask": None}
        if now < st.suspend_until or self.market_resolved:
            return None, None, {"mid": float(mid), "spread": spread, "imbalance": None, "fair": None, "edge_bid": None, "edge_ask": None}

        imb = self._imbalance(sym, now)
        implied = self._implied_fair(sym)
        fair = float(mid)
        if implied is not None:
            fair = (1.0 - self.config.fair_blend_weight) * fair + self.config.fair_blend_weight * implied

        position = int(self.positions.get(sym, 0))
        fair_adj = fair - self.config.inventory_skew_per_unit * position
        edge_bid = fair_adj - float(bid)
        edge_ask = float(ask) - fair_adj

        bid_px = int(bid - self.config.neutral_offset_ticks)
        ask_px = int(ask + self.config.neutral_offset_ticks)

        allow_bid = edge_bid >= self.config.min_fair_edge_ticks and self._side_capacity(sym, Side.BUY, position) > 0
        allow_ask = edge_ask >= self.config.min_fair_edge_ticks and self._side_capacity(sym, Side.SELL, position) > 0

        soft_limit = max(1, int(round(st.max_position * self.config.inventory_soft_limit_frac)))
        if position >= soft_limit:
            allow_bid = False
            ask_px = int(ask)
        if position <= -soft_limit:
            allow_ask = False
            bid_px = int(bid)

        if imb is not None:
            abs_imb = abs(imb)
            if abs_imb >= self.config.one_sided_imbalance_threshold:
                if self.config.flow_mode == "fade":
                    if imb > 0:
                        allow_bid = False
                        ask_px = int(ask)
                    else:
                        allow_ask = False
                        bid_px = int(bid)
                else:
                    if imb > 0:
                        allow_ask = False
                        bid_px = int(bid)
                    else:
                        allow_bid = False
                        ask_px = int(ask)
            elif abs_imb >= self.config.lean_imbalance_threshold:
                if self.config.flow_mode == "fade":
                    if imb > 0:
                        bid_px = int(bid - self.config.lean_offset_ticks)
                        ask_px = int(ask)
                    else:
                        ask_px = int(ask + self.config.lean_offset_ticks)
                        bid_px = int(bid)
                else:
                    if imb > 0:
                        ask_px = int(ask + self.config.lean_offset_ticks)
                        bid_px = int(bid)
                    else:
                        bid_px = int(bid - self.config.lean_offset_ticks)
                        ask_px = int(ask)

        # Hard risk-off: if inventory is on the wrong side of a strong flow pulse, flatten.
        if imb is not None and abs(position) > 0 and abs(imb) >= self.config.inventory_risk_off_imbalance:
            adverse = (position > 0 and imb < 0) or (position < 0 and imb > 0)
            if adverse:
                allow_bid = False
                allow_ask = False

        max_out = int(st.limits.max_outstanding_volume)
        open_volume = self._symbol_open_volume(sym)
        open_count = self._symbol_open_orders(sym)

        desired_bid: Optional[tuple[int, int]] = None
        if allow_bid and open_count < st.limits.max_open_orders:
            qty = min(st.order_size, self._side_capacity(sym, Side.BUY, position), max(0, max_out - open_volume))
            if qty > 0:
                desired_bid = (bid_px, int(qty))

        desired_ask: Optional[tuple[int, int]] = None
        if allow_ask and open_count < st.limits.max_open_orders:
            qty = min(st.order_size, self._side_capacity(sym, Side.SELL, position), max(0, max_out - open_volume))
            if qty > 0:
                desired_ask = (ask_px, int(qty))

        meta = {
            "mid": float(mid),
            "spread": spread,
            "imbalance": float(imb) if imb is not None else None,
            "fair": fair,
            "fair_adj": fair_adj,
            "edge_bid": edge_bid,
            "edge_ask": edge_ask,
            "implied_fair": implied,
        }
        return desired_bid, desired_ask, meta

    async def _cancel_side(self, sym: str, side_state: QuoteSide) -> None:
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

    async def _submit_side(self, sym: str, side: Side, side_state: QuoteSide, quote: tuple[int, int]) -> None:
        px, qty = quote
        if self.dry_run:
            side_state.order_id = f"dry-{sym}-{side.name.lower()}-{int(time.time()*1000)}"
            side_state.px = px
            side_state.qty = qty
            side_state.placed_at = time.monotonic()
            side_state.pending_cancel = False
            return
        order_id = await self.place_order(sym, qty, side, px)
        side_state.order_id = order_id
        side_state.px = px
        side_state.qty = qty
        side_state.placed_at = time.monotonic()
        side_state.pending_cancel = False
        LOG.info("submit symbol=%s side=%s px=%s qty=%s pos=%s", sym, side.name.lower(), px, qty, self.positions.get(sym, 0))

    async def _sync_side(self, sym: str, side: Side, side_state: QuoteSide, desired: Optional[tuple[int, int]], now: float) -> None:
        if side_state.order_id is not None:
            if now - side_state.placed_at >= self.config.stale_order_seconds:
                await self._cancel_side(sym, side_state)
                return
            if side_state.pending_cancel:
                return

        if desired is None:
            await self._cancel_side(sym, side_state)
            return

        desired_px, desired_qty = desired
        if side_state.order_id is not None:
            if side_state.px == desired_px and side_state.qty == desired_qty:
                return
            await self._cancel_side(sym, side_state)
            return

        await self._submit_side(sym, side, side_state, desired)

    async def _flatten_symbol(self, sym: str, reason: str) -> None:
        st = self.symbol_state[sym]
        await self._cancel_side(sym, st.quote_bid)
        await self._cancel_side(sym, st.quote_ask)
        pos = int(self.positions.get(sym, 0))
        if pos == 0:
            return
        if self.dry_run:
            LOG.info("DRY flatten symbol=%s pos=%s reason=%s", sym, pos, reason)
            return
        side = Side.SELL if pos > 0 else Side.BUY
        await self.place_order(sym, abs(pos), side)
        LOG.warning("flatten symbol=%s pos=%s reason=%s", sym, pos, reason)

    async def _refresh_symbol(self, sym: str, now: float) -> None:
        st = self.symbol_state[sym]
        if not self.force_refresh and now - st.last_requote_at < self.config.min_requote_interval:
            return

        desired_bid, desired_ask, meta = self._desired_quotes(sym, now)

        imb = meta.get("imbalance")
        pos = int(self.positions.get(sym, 0))
        if imb is not None and abs(pos) > 0 and abs(float(imb)) >= self.config.inventory_risk_off_imbalance:
            adverse = (pos > 0 and float(imb) < 0) or (pos < 0 and float(imb) > 0)
            if adverse:
                await self._flatten_symbol(sym, f"inventory_risk_off imb={float(imb):+.2f}")
                st.suspend_until = max(st.suspend_until, now + self.config.inventory_risk_off_cooldown_seconds)
                st.last_requote_at = now
                return

        await self._sync_side(sym, Side.BUY, st.quote_bid, desired_bid, now)
        await self._sync_side(sym, Side.SELL, st.quote_ask, desired_ask, now)
        st.last_requote_at = now

    def _news_cooldown(self, news_release: dict) -> tuple[float, str]:
        kind = str(news_release.get("kind", ""))
        data = news_release.get("new_data", {}) or {}
        if kind == "structured":
            subtype = str(data.get("structured_subtype", ""))
            if subtype == "earnings":
                return self.config.earnings_cooldown_seconds, "earnings"
            if subtype == "cpi_print":
                return self.config.cpi_cooldown_seconds, "cpi_print"
            return self.config.any_news_cooldown_seconds, subtype or "structured"
        if kind == "unstructured":
            text = str(data.get("content", "")).lower()
            if data.get("type") == "FedSpeak" or "fed" in text:
                return self.config.fedspeak_cooldown_seconds, "fedspeak"
            return self.config.any_news_cooldown_seconds, "unstructured"
        return self.config.any_news_cooldown_seconds, "news"

    def _find_side(self, order_id: str) -> Optional[tuple[str, QuoteSide, str]]:
        for sym, st in self.symbol_state.items():
            if st.quote_bid.order_id == order_id:
                return sym, st.quote_bid, "buy"
            if st.quote_ask.order_id == order_id:
                return sym, st.quote_ask, "sell"
        return None

    async def bot_handle_book_update(self, symbol: str) -> None:
        await super().bot_handle_book_update(symbol)
        if symbol in self.symbol_state:
            bid, ask, mid = self._top(symbol)
            st = self.symbol_state[symbol]
            st.latest_bid = float(bid) if bid is not None else None
            st.latest_ask = float(ask) if ask is not None else None
            st.latest_mid = float(mid) if mid is not None else None
            st.update_time = time.monotonic()

    async def bot_handle_trade_msg(self, symbol: str, price: int, qty: int):
        await super().bot_handle_trade_msg(symbol, price, qty)
        if symbol not in self.symbol_state:
            return
        st = self.symbol_state[symbol]
        mid = self._top(symbol)[2]
        if mid is None:
            return
        now = time.monotonic()
        is_buy = price >= mid
        med = self._median_size(st.recent_sizes)
        is_large = qty >= med * self.config.large_trade_multiplier
        st.trade_buf.append((now, int(qty), bool(is_buy), bool(is_large)))
        st.recent_sizes.append(int(qty))

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int):
        await super().bot_handle_order_fill(order_id, qty, price)
        found = self._find_side(order_id)
        if found is None:
            return
        sym, side_state, side_name = found
        if order_id not in self.open_orders:
            side_state.order_id = None
            side_state.px = None
            side_state.qty = 0
            side_state.pending_cancel = False
        else:
            side_state.qty = int(self.open_orders[order_id][1])
        st = self.symbol_state[sym]
        if side_name == "buy":
            st.fill_buy += int(qty)
        else:
            st.fill_sell += int(qty)
        self.force_refresh = True
        LOG.info("fill symbol=%s order_id=%s side=%s qty=%s px=%s pos=%s", sym, order_id, side_name, qty, price, self.positions.get(sym, 0))

    async def bot_handle_cancel_response(self, order_id: str, success: bool, error: Optional[str]) -> None:
        await super().bot_handle_cancel_response(order_id, success, error)
        found = self._find_side(order_id)
        if found is None:
            return
        _sym, side_state, _ = found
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
        found = self._find_side(order_id)
        if found is None:
            return
        sym, side_state, side_name = found
        side_state.order_id = None
        side_state.px = None
        side_state.qty = 0
        side_state.pending_cancel = False
        self.force_refresh = True
        LOG.warning("order_rejected symbol=%s side=%s order_id=%s reason=%s", sym, side_name, order_id, reason)

    async def bot_handle_news(self, news_release: dict):
        await super().bot_handle_news(news_release)
        cooldown, reason = self._news_cooldown(news_release)
        now = time.monotonic()
        for sym, st in self.symbol_state.items():
            st.suspend_until = max(st.suspend_until, now + cooldown)
            if self.config.flatten_on_news:
                await self._flatten_symbol(sym, f"news_{reason}")
        self.force_refresh = True
        LOG.warning("news_suspend reason=%s seconds=%.2f", reason, cooldown)

    async def bot_handle_market_resolved(self, market_id: str, winning_symbol: str, tick: int):
        await super().bot_handle_market_resolved(market_id, winning_symbol, tick)
        self.market_resolved = True
        now = time.monotonic()
        for sym, st in self.symbol_state.items():
            st.suspend_until = max(st.suspend_until, now + self.config.cpi_cooldown_seconds)
            if self.config.flatten_on_resolution:
                await self._flatten_symbol(sym, f"market_resolved {market_id}")
        self.force_refresh = True

    async def refresh_loop(self) -> None:
        while not self.shutting_down:
            now = time.monotonic()
            async with self._quote_lock:
                for sym in self.config.symbols:
                    try:
                        await self._refresh_symbol(sym, now)
                    except Exception as exc:
                        LOG.warning("refresh_error symbol=%s err=%s", sym, exc)
                self.force_refresh = False
            await asyncio.sleep(self.config.refresh_interval_seconds)

    async def status_loop(self) -> None:
        while not self.shutting_down:
            now = time.monotonic()
            snap = self.snapshot()
            for sym in self.config.symbols:
                st = self.symbol_state[sym]
                imb = self._imbalance(sym, now)
                bid, ask, mid = self._top(sym)
                spread = (ask - bid) if (bid is not None and ask is not None) else None
                LOG.info(
                    "status symbol=%s pnl=%.2f cash=%s pos=%s mid=%s spread=%s imb=%s q_bid=%s q_ask=%s suspended=%s fills_buy=%s fills_sell=%s open_orders=%s",
                    sym,
                    snap["estimated_pnl"],
                    snap["cash"],
                    self.positions.get(sym, 0),
                    mid,
                    spread,
                    None if imb is None else round(float(imb), 3),
                    st.quote_bid.px,
                    st.quote_ask.px,
                    int(now < st.suspend_until),
                    st.fill_buy,
                    st.fill_sell,
                    self._symbol_open_orders(sym),
                )
            await asyncio.sleep(self.config.status_interval_seconds)

    async def shutdown(self) -> None:
        self.shutting_down = True
        for sym in self.config.symbols:
            st = self.symbol_state[sym]
            await self._cancel_side(sym, st.quote_bid)
            await self._cancel_side(sym, st.quote_ask)
        await asyncio.sleep(0.25)
        for sym in self.config.symbols:
            st = self.symbol_state[sym]
            await self._cancel_side(sym, st.quote_bid)
            await self._cancel_side(sym, st.quote_ask)
        if self.config.flatten_on_shutdown:
            for sym in self.config.symbols:
                await self._flatten_symbol(sym, "shutdown")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Rates flow-aware passive market maker")
    p.add_argument("--env-file", default=".env")
    p.add_argument("--host", default=None)
    p.add_argument("--username", default=None)
    p.add_argument("--password", default=None)
    p.add_argument("--log-dir", default="logs/rates-flow-mm")
    p.add_argument("--duration", type=float, default=0.0)
    p.add_argument("--dry-run", action="store_true")

    p.add_argument("--symbols", nargs="+", default=["R_HIKE", "R_CUT"])
    p.add_argument("--risk-path", default="../risk.yaml")
    p.add_argument("--order-size", type=int, default=None)
    p.add_argument("--max-position", type=int, default=None)

    p.add_argument("--flow-window-seconds", type=float, default=2.0)
    p.add_argument("--min-flow-volume", type=int, default=40)
    p.add_argument("--large-trade-multiplier", type=float, default=2.0)
    p.add_argument("--large-trade-weight", type=float, default=3.0)
    p.add_argument("--flow-mode", choices=["fade", "follow"], default="fade")
    p.add_argument("--lean-imbalance-threshold", type=float, default=0.30)
    p.add_argument("--one-sided-imbalance-threshold", type=float, default=0.60)

    p.add_argument("--fair-blend-weight", type=float, default=0.35)
    p.add_argument("--min-fair-edge-ticks", type=float, default=2.0)

    p.add_argument("--neutral-offset-ticks", type=int, default=1)
    p.add_argument("--lean-offset-ticks", type=int, default=3)

    p.add_argument("--min-spread", type=int, default=2)
    p.add_argument("--max-spread", type=int, default=14)
    p.add_argument("--max-age-seconds", type=float, default=1.0)

    p.add_argument("--inventory-skew-per-unit", type=float, default=0.20)
    p.add_argument("--inventory-soft-limit-frac", type=float, default=0.70)
    p.add_argument("--inventory-risk-off-imbalance", type=float, default=0.85)
    p.add_argument("--inventory-risk-off-cooldown-seconds", type=float, default=2.0)

    p.add_argument("--stale-order-seconds", type=float, default=1.25)
    p.add_argument("--min-requote-interval", type=float, default=0.35)
    p.add_argument("--refresh-interval-seconds", type=float, default=0.20)
    p.add_argument("--status-interval-seconds", type=float, default=5.0)

    p.add_argument("--any-news-cooldown-seconds", type=float, default=1.5)
    p.add_argument("--cpi-cooldown-seconds", type=float, default=3.0)
    p.add_argument("--earnings-cooldown-seconds", type=float, default=6.0)
    p.add_argument("--fedspeak-cooldown-seconds", type=float, default=2.0)

    p.add_argument("--flatten-on-news", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--flatten-on-resolution", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--flatten-on-shutdown", action=argparse.BooleanOptionalAction, default=True)
    return p.parse_args()


def _coalesce_arg(value: Optional[str], env_key: str) -> Optional[str]:
    return value if value else os.environ.get(env_key)


async def run_bot(args: argparse.Namespace) -> None:
    load_env_file(args.env_file)
    host = _coalesce_arg(args.host, "UTC_HOST")
    username = _coalesce_arg(args.username, "UTC_USERNAME")
    password = _coalesce_arg(args.password, "UTC_PASSWORD")
    if not (host and username and password):
        raise SystemExit("Missing host/username/password. Use .env or CLI flags.")

    config = BotConfig(
        symbols=tuple(args.symbols),
        risk_path=args.risk_path,
        requested_order_size=args.order_size,
        requested_max_position=args.max_position,
        flow_window_seconds=args.flow_window_seconds,
        min_flow_volume=args.min_flow_volume,
        large_trade_multiplier=args.large_trade_multiplier,
        large_trade_weight=args.large_trade_weight,
        flow_mode=args.flow_mode,
        lean_imbalance_threshold=args.lean_imbalance_threshold,
        one_sided_imbalance_threshold=args.one_sided_imbalance_threshold,
        fair_blend_weight=args.fair_blend_weight,
        min_fair_edge_ticks=args.min_fair_edge_ticks,
        neutral_offset_ticks=args.neutral_offset_ticks,
        lean_offset_ticks=args.lean_offset_ticks,
        min_spread=args.min_spread,
        max_spread=args.max_spread,
        max_age_seconds=args.max_age_seconds,
        inventory_skew_per_unit=args.inventory_skew_per_unit,
        inventory_soft_limit_frac=args.inventory_soft_limit_frac,
        inventory_risk_off_imbalance=args.inventory_risk_off_imbalance,
        inventory_risk_off_cooldown_seconds=args.inventory_risk_off_cooldown_seconds,
        stale_order_seconds=args.stale_order_seconds,
        min_requote_interval=args.min_requote_interval,
        refresh_interval_seconds=args.refresh_interval_seconds,
        status_interval_seconds=args.status_interval_seconds,
        any_news_cooldown_seconds=args.any_news_cooldown_seconds,
        cpi_cooldown_seconds=args.cpi_cooldown_seconds,
        earnings_cooldown_seconds=args.earnings_cooldown_seconds,
        fedspeak_cooldown_seconds=args.fedspeak_cooldown_seconds,
        flatten_on_news=args.flatten_on_news,
        flatten_on_resolution=args.flatten_on_resolution,
        flatten_on_shutdown=args.flatten_on_shutdown,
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

    try:
        while not bot.connected_event.is_set() and not stop_event.is_set():
            if connect_task.done():
                _consume_connect_task()
                if stop_event.is_set():
                    break
            if deadline and time.monotonic() >= deadline:
                stop_event.set()
                break
            await asyncio.sleep(0.10)

        if not bot.auth_ok:
            if connect_task.done() and not stream_closed:
                connect_task.result()
            raise SystemExit("Authentication failed or connection closed before auth completed.")

        limit_summary = {
            sym: {
                "order_size": bot.symbol_state[sym].order_size,
                "max_position": bot.symbol_state[sym].max_position,
                "risk_max_order": bot.symbol_state[sym].limits.max_order_size,
                "risk_max_abs_position": bot.symbol_state[sym].limits.max_absolute_position,
            }
            for sym in config.symbols
        }
        LOG.info("Connected. dry_run=%s symbols=%s limits=%s", args.dry_run, config.symbols, limit_summary)

        refresh_task = asyncio.create_task(bot.refresh_loop())
        status_task = asyncio.create_task(bot.status_loop())

        while not stop_event.is_set():
            if connect_task.done():
                _consume_connect_task()
                if stop_event.is_set():
                    break
            if deadline and time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.25)

    finally:
        if refresh_task:
            refresh_task.cancel()
        if status_task:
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
