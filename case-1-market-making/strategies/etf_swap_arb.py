from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from utcxchangelib import Side

CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from case1_live_tools import NotebookXChangeClient, load_env_file  # noqa: E402
from case1_logging import configure_strategy_logging, write_run_metadata  # noqa: E402


LOG = logging.getLogger("etf_swap_arb")
SWAP_FEE_TICKS = 5.0


@dataclass(slots=True)
class BotConfig:
    min_arb_profit: float = 2.0
    entry_spread_cost_mult: float = 0.25
    entry_edge_per_inventory_unit: float = 0.5
    min_edge_to_spread_ratio: float = 0.0

    entry_size_intercept: int = 1
    edge_per_extra_unit: float = 2.0
    max_arb_size: int = 10

    max_leg_spread: int = 10
    max_component_age_seconds: float = 1.0
    require_flat_before_entry: bool = True

    force_market_orders: bool = True
    marketable_limit_improve_ticks: int = 0
    leg_priority_mode: str = "bottleneck_first"

    cancel_open_entry_orders_before_swap: bool = True
    post_legs_settle_seconds: float = 0.10
    post_cancel_settle_seconds: float = 0.05
    swap_response_timeout_seconds: float = 0.50
    post_swap_settle_seconds: float = 0.05

    repair_residual_positions: bool = True
    repair_with_market_orders: bool = True
    repair_residual_seconds: float = 0.10
    repair_cooldown_seconds: float = 1.0

    allow_new_arb_with_open_orders: bool = False
    refresh_interval_seconds: float = 0.25
    cooldown_after_arb_seconds: float = 0.50
    status_interval_seconds: float = 5.0

    news_suspend_seconds: float = 2.0
    cancel_on_news: bool = True
    flatten_on_news: bool = False
    flatten_on_resolution: bool = True

    max_net_etf: int = 25
    max_net_stock: int = 25


@dataclass(slots=True)
class LegQuote:
    symbol: str
    bid: int
    ask: int
    bid_qty: int
    ask_qty: int
    mid: float
    spread: float
    age_seconds: float


@dataclass(slots=True)
class LegIntent:
    symbol: str
    side: Side
    px_hint: int
    available_qty: int
    spread: float


@dataclass(slots=True)
class ArbCandidate:
    direction: str
    swap_name: str
    raw_edge_ticks: float
    required_edge_ticks: float
    edge_surplus_ticks: float
    edge_to_spread_ratio: Optional[float]
    qty: int
    max_qty: int
    spread_sum: float
    inventory_pressure: int
    score: float
    legs: tuple[LegIntent, ...]


@dataclass(slots=True)
class FillAccumulator:
    buy_qty: int = 0
    buy_notional: float = 0.0
    sell_qty: int = 0
    sell_notional: float = 0.0

    def record(self, side: Side, qty: int, price: int) -> None:
        if side == Side.BUY:
            self.buy_qty += qty
            self.buy_notional += float(qty) * float(price)
        else:
            self.sell_qty += qty
            self.sell_notional += float(qty) * float(price)

    def avg_buy_price(self) -> Optional[float]:
        if self.buy_qty <= 0:
            return None
        return self.buy_notional / self.buy_qty

    def avg_sell_price(self) -> Optional[float]:
        if self.sell_qty <= 0:
            return None
        return self.sell_notional / self.sell_qty


@dataclass
class SwapAwaiter:
    swap_name: str
    qty: int
    event: asyncio.Event = field(default_factory=asyncio.Event)
    success: Optional[bool] = None


@dataclass
class ArbCycle:
    cycle_id: int
    candidate: ArbCandidate
    started_at: float
    pre_estimated_pnl: float
    pre_cash: int
    leg_order: list[str] = field(default_factory=list)
    entry_order_ids: list[str] = field(default_factory=list)
    repair_order_ids: list[str] = field(default_factory=list)
    fills_by_symbol: dict[str, FillAccumulator] = field(
        default_factory=lambda: {symbol: FillAccumulator() for symbol in ("A", "B", "C", "ETF")}
    )
    swap_requested_qty: int = 0
    swap_response: Optional[SwapAwaiter] = None
    residual_before_repair: dict[str, int] = field(default_factory=dict)
    residual_after_repair: dict[str, int] = field(default_factory=dict)
    matched_fill_ticks: Optional[float] = None
    estimated_pnl_delta: Optional[float] = None
    cash_delta: Optional[int] = None
    notes: list[str] = field(default_factory=list)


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

        self.last_arb_time = float("-inf")
        self.last_repair_time = float("-inf")
        self.suspend_until = float("-inf")

        self.arb_in_flight = False
        self._cycle_lock = asyncio.Lock()
        self._cycle_seq = 0
        self.active_cycle: Optional[ArbCycle] = None
        self.order_contexts: dict[str, dict[str, Any]] = {}

        self.arb_count = 0
        self.arb_buy_count = 0
        self.arb_sell_count = 0
        self.total_estimated_arb_ticks = 0.0
        self.total_matched_fill_ticks = 0.0
        self.last_cycle_summary: Optional[dict[str, Any]] = None

    def _position_snapshot(self) -> dict[str, int]:
        return {symbol: int(self.positions.get(symbol, 0)) for symbol in self.SYMBOLS}

    def _nonflat_positions(self) -> dict[str, int]:
        return {symbol: pos for symbol, pos in self._position_snapshot().items() if pos != 0}

    def _inventory_pressure(self) -> int:
        positions = self._position_snapshot()
        return max(abs(pos) for pos in positions.values()) if positions else 0

    def _quote_state(self, symbol: str, now: float) -> Optional[LegQuote]:
        tob = self._top_of_book(symbol)
        bid = tob.get("best_bid_px")
        ask = tob.get("best_ask_px")
        bid_qty = tob.get("best_bid_qty")
        ask_qty = tob.get("best_ask_qty")
        mid = tob.get("mid_px")
        if None in (bid, ask, bid_qty, ask_qty, mid):
            return None
        if not all(isinstance(value, (int, float)) for value in (bid, ask, bid_qty, ask_qty, mid)):
            return None
        if ask <= bid:
            return None
        if int(bid_qty) <= 0 or int(ask_qty) <= 0:
            return None
        age_seconds = now - self.mid_update_time.get(symbol, float("-inf"))
        if age_seconds > self.config.max_component_age_seconds:
            return None
        spread = float(ask) - float(bid)
        if spread > self.config.max_leg_spread:
            return None
        return LegQuote(
            symbol=symbol,
            bid=int(bid),
            ask=int(ask),
            bid_qty=int(bid_qty),
            ask_qty=int(ask_qty),
            mid=float(mid),
            spread=spread,
            age_seconds=age_seconds,
        )

    def _quotes_state(self, now: float) -> Optional[dict[str, LegQuote]]:
        quotes: dict[str, LegQuote] = {}
        for symbol in self.SYMBOLS:
            state = self._quote_state(symbol, now)
            if state is None:
                return None
            quotes[symbol] = state
        return quotes

    def _required_edge_ticks(self, spread_sum: float, inventory_pressure: int) -> float:
        return (
            self.config.min_arb_profit
            + self.config.entry_spread_cost_mult * spread_sum
            + self.config.entry_edge_per_inventory_unit * max(0, inventory_pressure)
        )

    def _book_cap_for_direction(self, quotes: dict[str, LegQuote], direction: str) -> int:
        positions = self._position_snapshot()
        if direction == "buy_etf":
            return int(
                min(
                    quotes["ETF"].ask_qty,
                    quotes["A"].bid_qty,
                    quotes["B"].bid_qty,
                    quotes["C"].bid_qty,
                    max(0, self.config.max_net_etf - positions["ETF"]),
                    max(0, self.config.max_net_stock + positions["A"]),
                    max(0, self.config.max_net_stock + positions["B"]),
                    max(0, self.config.max_net_stock + positions["C"]),
                    self.config.max_arb_size,
                )
            )
        return int(
            min(
                quotes["ETF"].bid_qty,
                quotes["A"].ask_qty,
                quotes["B"].ask_qty,
                quotes["C"].ask_qty,
                max(0, self.config.max_net_etf + positions["ETF"]),
                max(0, self.config.max_net_stock - positions["A"]),
                max(0, self.config.max_net_stock - positions["B"]),
                max(0, self.config.max_net_stock - positions["C"]),
                self.config.max_arb_size,
            )
        )

    def _target_qty(self, max_qty: int, raw_edge_ticks: float, required_edge_ticks: float) -> int:
        if max_qty <= 0:
            return 0
        if raw_edge_ticks < required_edge_ticks:
            return 0
        if self.config.edge_per_extra_unit <= 0:
            return min(max_qty, self.config.max_arb_size)
        surplus = max(0.0, raw_edge_ticks - required_edge_ticks)
        extra_units = int(surplus // self.config.edge_per_extra_unit)
        target = max(1, int(self.config.entry_size_intercept) + extra_units)
        return max(1, min(max_qty, self.config.max_arb_size, target))

    def _ordered_legs(self, intents: list[LegIntent]) -> tuple[LegIntent, ...]:
        mode = self.config.leg_priority_mode
        if mode == "etf_first":
            ordered = sorted(
                intents,
                key=lambda leg: (0 if leg.symbol == "ETF" else 1, leg.available_qty, -leg.spread, leg.symbol),
            )
        elif mode == "components_first":
            ordered = sorted(
                intents,
                key=lambda leg: (1 if leg.symbol == "ETF" else 0, leg.available_qty, -leg.spread, leg.symbol),
            )
        else:
            ordered = sorted(
                intents,
                key=lambda leg: (leg.available_qty, -leg.spread, 0 if leg.symbol == "ETF" else 1, leg.symbol),
            )
        return tuple(ordered)

    def _candidate_for_direction(self, quotes: dict[str, LegQuote], direction: str) -> Optional[ArbCandidate]:
        comp_bids = float(quotes["A"].bid + quotes["B"].bid + quotes["C"].bid)
        comp_asks = float(quotes["A"].ask + quotes["B"].ask + quotes["C"].ask)
        etf_bid = float(quotes["ETF"].bid)
        etf_ask = float(quotes["ETF"].ask)
        spread_sum = sum(quotes[symbol].spread for symbol in self.SYMBOLS)
        inventory_pressure = self._inventory_pressure()
        required_edge = self._required_edge_ticks(spread_sum, inventory_pressure)

        if direction == "buy_etf":
            raw_edge = comp_bids - etf_ask - SWAP_FEE_TICKS
            intents = [
                LegIntent("ETF", Side.BUY, quotes["ETF"].ask, quotes["ETF"].ask_qty, quotes["ETF"].spread),
                LegIntent("A", Side.SELL, quotes["A"].bid, quotes["A"].bid_qty, quotes["A"].spread),
                LegIntent("B", Side.SELL, quotes["B"].bid, quotes["B"].bid_qty, quotes["B"].spread),
                LegIntent("C", Side.SELL, quotes["C"].bid, quotes["C"].bid_qty, quotes["C"].spread),
            ]
            swap_name = "fromETF"
        else:
            raw_edge = etf_bid - comp_asks - SWAP_FEE_TICKS
            intents = [
                LegIntent("ETF", Side.SELL, quotes["ETF"].bid, quotes["ETF"].bid_qty, quotes["ETF"].spread),
                LegIntent("A", Side.BUY, quotes["A"].ask, quotes["A"].ask_qty, quotes["A"].spread),
                LegIntent("B", Side.BUY, quotes["B"].ask, quotes["B"].ask_qty, quotes["B"].spread),
                LegIntent("C", Side.BUY, quotes["C"].ask, quotes["C"].ask_qty, quotes["C"].spread),
            ]
            swap_name = "toETF"

        edge_to_spread_ratio = None if spread_sum <= 0 else float(raw_edge) / float(spread_sum)
        if raw_edge < required_edge:
            return None
        if (
            self.config.min_edge_to_spread_ratio > 0
            and edge_to_spread_ratio is not None
            and edge_to_spread_ratio < self.config.min_edge_to_spread_ratio
        ):
            return None

        max_qty = self._book_cap_for_direction(quotes, direction)
        qty = self._target_qty(max_qty, raw_edge, required_edge)
        if qty <= 0:
            return None

        edge_surplus = raw_edge - required_edge
        ordered_legs = self._ordered_legs(intents)
        return ArbCandidate(
            direction=direction,
            swap_name=swap_name,
            raw_edge_ticks=float(raw_edge),
            required_edge_ticks=float(required_edge),
            edge_surplus_ticks=float(edge_surplus),
            edge_to_spread_ratio=None if edge_to_spread_ratio is None else float(edge_to_spread_ratio),
            qty=int(qty),
            max_qty=int(max_qty),
            spread_sum=float(spread_sum),
            inventory_pressure=int(inventory_pressure),
            score=float(edge_surplus) * int(qty),
            legs=ordered_legs,
        )

    def _candidate_now(self, now: float) -> Optional[ArbCandidate]:
        quotes = self._quotes_state(now)
        if quotes is None:
            return None
        candidates = [
            candidate
            for candidate in (
                self._candidate_for_direction(quotes, "buy_etf"),
                self._candidate_for_direction(quotes, "sell_etf"),
            )
            if candidate is not None
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda candidate: (candidate.score, candidate.raw_edge_ticks, candidate.qty))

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

    async def _place_tracked_order(
        self,
        symbol: str,
        side: Side,
        qty: int,
        *,
        stage: str,
        cycle_id: Optional[int],
        px_hint: Optional[int],
    ) -> Optional[str]:
        if qty <= 0:
            return None
        px = None if self.config.force_market_orders else self._marketable_limit_px(symbol, side)
        if px is None and not self.config.force_market_orders:
            return None
        try:
            if self.dry_run:
                order_id = f"dryrun-{stage}-{symbol}-{int(time.time() * 1000)}"
            else:
                order_id = await self.place_order(symbol, qty, side, px)
        except Exception as exc:  # pragma: no cover - exchange/network dependent
            LOG.warning(
                "order_submit_failed symbol=%s side=%s qty=%s stage=%s error=%s",
                symbol,
                side.name.lower(),
                qty,
                stage,
                exc,
            )
            return None

        self.order_contexts[order_id] = {
            "symbol": symbol,
            "side": side,
            "stage": stage,
            "cycle_id": cycle_id,
            "qty": int(qty),
            "px_hint": px_hint,
            "order_style": "market" if px is None else "marketable_limit",
        }
        LOG.info(
            "submit order_id=%s symbol=%s side=%s qty=%s stage=%s style=%s px=%s cycle=%s",
            order_id,
            symbol,
            side.name.lower(),
            qty,
            stage,
            "market" if px is None else "marketable_limit",
            "MKT" if px is None else px,
            cycle_id,
        )
        return order_id

    async def _cancel_cycle_open_orders(self, cycle: ArbCycle, *, stage: Optional[str] = None) -> None:
        order_ids = []
        for order_id, context in self.order_contexts.items():
            if context.get("cycle_id") != cycle.cycle_id:
                continue
            if order_id not in self.open_orders:
                continue
            if stage is not None and context.get("stage") != stage:
                continue
            order_ids.append(order_id)
        for order_id in order_ids:
            with contextlib.suppress(Exception):
                await self.cancel_order(order_id)

    def _derive_swap_qty(self, direction: str) -> int:
        positions = self._position_snapshot()
        if direction == "buy_etf":
            return max(0, min(positions["ETF"], -positions["A"], -positions["B"], -positions["C"]))
        return max(0, min(-positions["ETF"], positions["A"], positions["B"], positions["C"]))

    def _matched_fill_ticks(self, cycle: ArbCycle) -> Optional[float]:
        swap_qty = int(cycle.swap_requested_qty)
        if swap_qty <= 0:
            return None
        fills = cycle.fills_by_symbol
        if cycle.candidate.direction == "buy_etf":
            etf_buy = fills["ETF"].avg_buy_price()
            comp_sell_prices = [fills[symbol].avg_sell_price() for symbol in self.COMPONENTS]
            if etf_buy is None or any(price is None for price in comp_sell_prices):
                return None
            return (sum(comp_sell_prices) - float(etf_buy) - SWAP_FEE_TICKS) * swap_qty

        etf_sell = fills["ETF"].avg_sell_price()
        comp_buy_prices = [fills[symbol].avg_buy_price() for symbol in self.COMPONENTS]
        if etf_sell is None or any(price is None for price in comp_buy_prices):
            return None
        return (float(etf_sell) - sum(comp_buy_prices) - SWAP_FEE_TICKS) * swap_qty

    async def _repair_inventory(self, *, reason: str, cycle_id: Optional[int]) -> None:
        now = time.monotonic()
        if reason in {"flat_guard", "news"} and now - self.last_repair_time < self.config.repair_cooldown_seconds:
            return
        residual = self._nonflat_positions()
        if not residual:
            return
        self.last_repair_time = now
        LOG.warning("repair_start reason=%s residual=%s", reason, residual)
        self._write_event("strategy_etf_swap_repair_start", reason=reason, residual=residual, cycle_id=cycle_id)
        with contextlib.suppress(Exception):
            await self.cancel_all_open_orders()
        await asyncio.sleep(0.05)
        for symbol, pos in residual.items():
            side = Side.SELL if pos > 0 else Side.BUY
            qty = abs(pos)
            if qty <= 0:
                continue
            px = None if self.config.repair_with_market_orders else self._marketable_limit_px(symbol, side)
            if px is None and not self.config.repair_with_market_orders:
                continue
            try:
                if self.dry_run:
                    order_id = f"dryrun-repair-{symbol}-{int(time.time() * 1000)}"
                else:
                    order_id = await self.place_order(symbol, qty, side, px)
            except Exception as exc:  # pragma: no cover - exchange/network dependent
                LOG.warning(
                    "repair_submit_failed symbol=%s side=%s qty=%s error=%s",
                    symbol,
                    side.name.lower(),
                    qty,
                    exc,
                )
                continue
            self.order_contexts[order_id] = {
                "symbol": symbol,
                "side": side,
                "stage": "repair",
                "cycle_id": cycle_id,
                "qty": qty,
                "px_hint": px,
                "order_style": "market" if px is None else "marketable_limit",
            }
            LOG.warning(
                "repair_submit order_id=%s symbol=%s side=%s qty=%s style=%s cycle=%s",
                order_id,
                symbol,
                side.name.lower(),
                qty,
                "market" if px is None else "marketable_limit",
                cycle_id,
            )
            if self.active_cycle is not None and self.active_cycle.cycle_id == cycle_id:
                self.active_cycle.repair_order_ids.append(order_id)

    def _finalize_cycle(self, cycle: ArbCycle) -> None:
        snap = self.snapshot()
        cycle.estimated_pnl_delta = float(snap["estimated_pnl"]) - float(cycle.pre_estimated_pnl)
        cycle.cash_delta = int(snap["cash"]) - int(cycle.pre_cash)
        cycle.matched_fill_ticks = self._matched_fill_ticks(cycle)
        if cycle.matched_fill_ticks is not None:
            self.total_matched_fill_ticks += cycle.matched_fill_ticks

        self.arb_count += 1
        if cycle.candidate.direction == "buy_etf":
            self.arb_buy_count += 1
        else:
            self.arb_sell_count += 1
        self.total_estimated_arb_ticks += cycle.candidate.raw_edge_ticks * cycle.swap_requested_qty

        self.last_cycle_summary = {
            "cycle_id": cycle.cycle_id,
            "direction": cycle.candidate.direction,
            "planned_qty": cycle.candidate.qty,
            "swap_qty": cycle.swap_requested_qty,
            "raw_edge": round(cycle.candidate.raw_edge_ticks, 2),
            "required_edge": round(cycle.candidate.required_edge_ticks, 2),
            "matched_fill_ticks": None if cycle.matched_fill_ticks is None else round(cycle.matched_fill_ticks, 2),
            "est_pnl_delta": round(cycle.estimated_pnl_delta, 2) if cycle.estimated_pnl_delta is not None else None,
            "cash_delta": cycle.cash_delta,
            "residual_after": cycle.residual_after_repair,
        }
        self._write_event(
            "strategy_etf_swap_cycle_closed",
            cycle_id=cycle.cycle_id,
            direction=cycle.candidate.direction,
            planned_qty=cycle.candidate.qty,
            swap_qty=cycle.swap_requested_qty,
            raw_edge_ticks=cycle.candidate.raw_edge_ticks,
            required_edge_ticks=cycle.candidate.required_edge_ticks,
            spread_sum=cycle.candidate.spread_sum,
            matched_fill_ticks=cycle.matched_fill_ticks,
            estimated_pnl_delta=cycle.estimated_pnl_delta,
            cash_delta=cycle.cash_delta,
            residual_before_repair=cycle.residual_before_repair,
            residual_after_repair=cycle.residual_after_repair,
            notes=cycle.notes,
        )
        LOG.info(
            "cycle_closed cycle=%s direction=%s planned_qty=%s swap_qty=%s raw_edge=%.2f req_edge=%.2f matched_fill_ticks=%s est_pnl_delta=%s cash_delta=%s residual_after=%s",
            cycle.cycle_id,
            cycle.candidate.direction,
            cycle.candidate.qty,
            cycle.swap_requested_qty,
            cycle.candidate.raw_edge_ticks,
            cycle.candidate.required_edge_ticks,
            None if cycle.matched_fill_ticks is None else round(cycle.matched_fill_ticks, 2),
            None if cycle.estimated_pnl_delta is None else round(cycle.estimated_pnl_delta, 2),
            cycle.cash_delta,
            cycle.residual_after_repair,
        )

    async def _execute_candidate(self, candidate: ArbCandidate) -> None:
        if self.arb_in_flight:
            return
        async with self._cycle_lock:
            if self.arb_in_flight or self.shutting_down or self.market_resolved:
                return
            self.arb_in_flight = True
            now = time.monotonic()
            snap = self.snapshot()
            self._cycle_seq += 1
            cycle = ArbCycle(
                cycle_id=self._cycle_seq,
                candidate=candidate,
                started_at=now,
                pre_estimated_pnl=float(snap["estimated_pnl"]),
                pre_cash=int(snap["cash"]),
            )
            self.active_cycle = cycle
            self._write_event(
                "strategy_etf_swap_cycle_start",
                cycle_id=cycle.cycle_id,
                direction=candidate.direction,
                swap_name=candidate.swap_name,
                raw_edge_ticks=candidate.raw_edge_ticks,
                required_edge_ticks=candidate.required_edge_ticks,
                edge_surplus_ticks=candidate.edge_surplus_ticks,
                qty=candidate.qty,
                score=candidate.score,
                spread_sum=candidate.spread_sum,
                inventory_pressure=candidate.inventory_pressure,
                edge_to_spread_ratio=candidate.edge_to_spread_ratio,
                leg_order=[leg.symbol for leg in candidate.legs],
            )
            LOG.info(
                "cycle_start cycle=%s direction=%s qty=%s raw_edge=%.2f req_edge=%.2f score=%.2f spread_sum=%.2f ratio=%s leg_order=%s",
                cycle.cycle_id,
                candidate.direction,
                candidate.qty,
                candidate.raw_edge_ticks,
                candidate.required_edge_ticks,
                candidate.score,
                candidate.spread_sum,
                None if candidate.edge_to_spread_ratio is None else round(candidate.edge_to_spread_ratio, 3),
                [leg.symbol for leg in candidate.legs],
            )
            try:
                if self.dry_run:
                    cycle.swap_requested_qty = candidate.qty
                    cycle.residual_before_repair = {}
                    cycle.residual_after_repair = {}
                    cycle.notes.append("dry_run")
                    self._finalize_cycle(cycle)
                    return

                for leg in candidate.legs:
                    order_id = await self._place_tracked_order(
                        leg.symbol,
                        leg.side,
                        candidate.qty,
                        stage="entry",
                        cycle_id=cycle.cycle_id,
                        px_hint=leg.px_hint,
                    )
                    if order_id is not None:
                        cycle.entry_order_ids.append(order_id)
                        cycle.leg_order.append(leg.symbol)
                await asyncio.sleep(self.config.post_legs_settle_seconds)

                if self.config.cancel_open_entry_orders_before_swap:
                    await self._cancel_cycle_open_orders(cycle, stage="entry")
                    await asyncio.sleep(self.config.post_cancel_settle_seconds)

                cycle.swap_requested_qty = self._derive_swap_qty(candidate.direction)
                fill_ratio = 0.0 if candidate.qty <= 0 else cycle.swap_requested_qty / candidate.qty
                cycle.notes.append(f"fill_ratio={fill_ratio:.3f}")
                if cycle.swap_requested_qty > 0:
                    cycle.swap_response = SwapAwaiter(candidate.swap_name, cycle.swap_requested_qty)
                    await self.place_swap_order(candidate.swap_name, cycle.swap_requested_qty)
                    LOG.info(
                        "swap_submit cycle=%s swap=%s qty=%s fill_ratio=%.3f",
                        cycle.cycle_id,
                        candidate.swap_name,
                        cycle.swap_requested_qty,
                        fill_ratio,
                    )
                    try:
                        await asyncio.wait_for(
                            cycle.swap_response.event.wait(), timeout=self.config.swap_response_timeout_seconds
                        )
                    except asyncio.TimeoutError:
                        cycle.notes.append("swap_response_timeout")
                        LOG.warning(
                            "swap_response_timeout cycle=%s swap=%s qty=%s timeout=%.2f",
                            cycle.cycle_id,
                            candidate.swap_name,
                            cycle.swap_requested_qty,
                            self.config.swap_response_timeout_seconds,
                        )
                    else:
                        cycle.notes.append(f"swap_success={cycle.swap_response.success}")
                else:
                    cycle.notes.append("swap_qty_zero")
                    LOG.warning(
                        "swap_skipped cycle=%s direction=%s reason=no_clean_swap_inventory pos=%s",
                        cycle.cycle_id,
                        candidate.direction,
                        self._position_snapshot(),
                    )

                await asyncio.sleep(self.config.post_swap_settle_seconds)
                cycle.residual_before_repair = self._nonflat_positions()
                if self.config.repair_residual_positions:
                    await self._repair_inventory(reason=f"cycle_{cycle.cycle_id}", cycle_id=cycle.cycle_id)
                    await asyncio.sleep(self.config.repair_residual_seconds)
                cycle.residual_after_repair = self._nonflat_positions()
                self._finalize_cycle(cycle)
            finally:
                self.last_arb_time = time.monotonic()
                self.arb_in_flight = False
                self.active_cycle = None

    async def _step(self, now: Optional[float] = None) -> None:
        if self.shutting_down or self.market_resolved or self.arb_in_flight:
            return
        now = time.monotonic() if now is None else now
        if now < self.suspend_until:
            return
        if now - self.last_arb_time < self.config.cooldown_after_arb_seconds:
            return
        if not self.config.allow_new_arb_with_open_orders and self.open_orders:
            return
        residual = self._nonflat_positions()
        if residual:
            if self.config.require_flat_before_entry:
                await self._repair_inventory(reason="flat_guard", cycle_id=None)
                return
        candidate = self._candidate_now(now)
        if candidate is None:
            return
        await self._execute_candidate(candidate)

    async def refresh_loop(self) -> None:
        while not self.shutting_down:
            with contextlib.suppress(Exception):
                await self._step()
            await asyncio.sleep(self.config.refresh_interval_seconds)

    async def status_loop(self) -> None:
        while not self.shutting_down:
            snap = self.snapshot()
            candidate = None if self.arb_in_flight else self._candidate_now(time.monotonic())
            candidate_view = None
            if candidate is not None:
                candidate_view = {
                    "direction": candidate.direction,
                    "qty": candidate.qty,
                    "raw": round(candidate.raw_edge_ticks, 2),
                    "req": round(candidate.required_edge_ticks, 2),
                    "score": round(candidate.score, 2),
                }
            active_view = None
            if self.active_cycle is not None:
                active_view = {
                    "cycle": self.active_cycle.cycle_id,
                    "direction": self.active_cycle.candidate.direction,
                    "planned_qty": self.active_cycle.candidate.qty,
                    "swap_qty": self.active_cycle.swap_requested_qty,
                }
            LOG.info(
                "status pnl=%.2f cash=%s arbs=%s buy=%s sell=%s est_total_ticks=%.2f matched_total_ticks=%.2f in_flight=%s open_orders=%s candidate=%s active=%s last_cycle=%s pos=%s",
                snap["estimated_pnl"],
                snap["cash"],
                self.arb_count,
                self.arb_buy_count,
                self.arb_sell_count,
                self.total_estimated_arb_ticks,
                self.total_matched_fill_ticks,
                self.arb_in_flight,
                len(snap["open_orders"]),
                candidate_view,
                active_view,
                self.last_cycle_summary,
                self._position_snapshot(),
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
        if self.active_cycle is not None and self.active_cycle.swap_response is not None:
            pending = self.active_cycle.swap_response
            if pending.swap_name == swap and pending.qty == qty and pending.success is None:
                pending.success = success
                pending.event.set()
        if success:
            LOG.info("swap_response swap=%s qty=%s success=%s", swap, qty, success)
        else:
            LOG.warning("swap_response swap=%s qty=%s success=%s", swap, qty, success)

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int) -> None:
        await super().bot_handle_order_fill(order_id, qty, price)
        context = self.order_contexts.get(order_id)
        if context is None:
            LOG.info("fill order_id=%s qty=%s px=%s context=untracked", order_id, qty, price)
            return
        cycle_id = context.get("cycle_id")
        symbol = str(context["symbol"])
        side = context["side"]
        stage = str(context.get("stage", "unknown"))
        if self.active_cycle is not None and self.active_cycle.cycle_id == cycle_id:
            self.active_cycle.fills_by_symbol[symbol].record(side, qty, price)
        if order_id not in self.open_orders:
            self.order_contexts.pop(order_id, None)
        LOG.info(
            "fill order_id=%s cycle=%s stage=%s symbol=%s side=%s qty=%s px=%s pos=%s",
            order_id,
            cycle_id,
            stage,
            symbol,
            side.name.lower(),
            qty,
            price,
            self._position_snapshot(),
        )

    async def bot_handle_order_rejected(self, order_id: str, reason: str) -> None:
        await super().bot_handle_order_rejected(order_id, reason)
        context = self.order_contexts.pop(order_id, None)
        LOG.warning("order_rejected order_id=%s reason=%s context=%s", order_id, reason, context)
        if self.active_cycle is not None and context is not None:
            self.active_cycle.notes.append(f"rejected:{context.get('symbol')}:{reason}")

    async def bot_handle_cancel_response(self, order_id: str, success: bool, error: Optional[str]) -> None:
        await super().bot_handle_cancel_response(order_id, success, error)
        context = self.order_contexts.get(order_id)
        if success or order_id not in self.open_orders:
            self.order_contexts.pop(order_id, None)
        LOG.info(
            "cancel_response order_id=%s success=%s error=%s context=%s",
            order_id,
            success,
            error,
            context,
        )

    async def bot_handle_news(self, news_release: dict) -> None:
        await super().bot_handle_news(news_release)
        now = time.monotonic()
        self.suspend_until = max(self.suspend_until, now + self.config.news_suspend_seconds)
        if self.config.cancel_on_news and not self.arb_in_flight:
            with contextlib.suppress(Exception):
                await self.cancel_all_open_orders()
        if self.config.flatten_on_news and not self.arb_in_flight:
            await self._repair_inventory(reason="news", cycle_id=None)

    async def bot_handle_market_resolved(self, market_id: str, winning_symbol: str, tick: int) -> None:
        await super().bot_handle_market_resolved(market_id, winning_symbol, tick)
        self.market_resolved = True
        LOG.warning(
            "market_resolved market_id=%s winner=%s tick=%s arbs=%s est_total_ticks=%.2f matched_total_ticks=%.2f",
            market_id,
            winning_symbol,
            tick,
            self.arb_count,
            self.total_estimated_arb_ticks,
            self.total_matched_fill_ticks,
        )
        if self.config.flatten_on_resolution and not self.dry_run:
            with contextlib.suppress(Exception):
                await self._repair_inventory(reason="resolution", cycle_id=None)

    async def shutdown(self) -> None:
        self.shutting_down = True
        with contextlib.suppress(Exception):
            await self.cancel_all_open_orders()
        await asyncio.sleep(0.05)
        if self._nonflat_positions():
            with contextlib.suppress(Exception):
                await self._repair_inventory(reason="shutdown", cycle_id=None)


async def run_bot(args: argparse.Namespace) -> None:
    load_env_file(args.env_file)
    if not (args.host and args.username and args.password):
        raise SystemExit("Missing host/username/password. Use .env or CLI flags.")

    config = BotConfig(
        min_arb_profit=args.min_arb_profit,
        entry_spread_cost_mult=args.entry_spread_cost_mult,
        entry_edge_per_inventory_unit=args.entry_edge_per_inventory_unit,
        min_edge_to_spread_ratio=args.min_edge_to_spread_ratio,
        entry_size_intercept=args.entry_size_intercept,
        edge_per_extra_unit=args.edge_per_extra_unit,
        max_arb_size=args.max_arb_size,
        max_leg_spread=args.max_leg_spread,
        max_component_age_seconds=args.max_component_age_seconds,
        require_flat_before_entry=args.require_flat_before_entry,
        force_market_orders=args.force_market_orders,
        marketable_limit_improve_ticks=args.marketable_limit_improve_ticks,
        leg_priority_mode=args.leg_priority_mode,
        cancel_open_entry_orders_before_swap=args.cancel_open_entry_orders_before_swap,
        post_legs_settle_seconds=args.post_legs_settle_seconds,
        post_cancel_settle_seconds=args.post_cancel_settle_seconds,
        swap_response_timeout_seconds=args.swap_response_timeout_seconds,
        post_swap_settle_seconds=args.post_swap_settle_seconds,
        repair_residual_positions=args.repair_residual_positions,
        repair_with_market_orders=args.repair_with_market_orders,
        repair_residual_seconds=args.repair_residual_seconds,
        repair_cooldown_seconds=args.repair_cooldown_seconds,
        allow_new_arb_with_open_orders=args.allow_new_arb_with_open_orders,
        refresh_interval_seconds=args.refresh_interval_seconds,
        cooldown_after_arb_seconds=args.cooldown_after_arb_seconds,
        status_interval_seconds=args.status_interval_seconds,
        news_suspend_seconds=args.news_suspend_seconds,
        cancel_on_news=args.cancel_on_news,
        flatten_on_news=args.flatten_on_news,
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

    inherited_orders = [
        order_id for order_id, order_info in bot.open_orders.items() if order_info[0].symbol in bot.SYMBOLS
    ]
    inherited_positions = bot._nonflat_positions()
    if inherited_orders:
        LOG.warning("Starting with inherited open orders=%s", inherited_orders)
    if inherited_positions:
        LOG.warning("Starting with inherited positions=%s", inherited_positions)

    LOG.info(
        "connected dry_run=%s min_arb=%.2f spread_mult=%.2f edge_per_inv=%.2f size_intercept=%s edge_per_extra_unit=%.2f max_arb_size=%s",
        args.dry_run,
        config.min_arb_profit,
        config.entry_spread_cost_mult,
        config.entry_edge_per_inventory_unit,
        config.entry_size_intercept,
        config.edge_per_extra_unit,
        config.max_arb_size,
    )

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

    LOG.info(
        "final arbs=%s buy=%s sell=%s est_total_ticks=%.2f matched_total_ticks=%.2f",
        bot.arb_count,
        bot.arb_buy_count,
        bot.arb_sell_count,
        bot.total_estimated_arb_ticks,
        bot.total_matched_fill_ticks,
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ETF swap arbitrage bot")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--host", default=None)
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--log-dir", default="logs/etf-swap-arb")
    parser.add_argument("--duration", type=float, default=0.0, help="0 means run until Ctrl+C")
    parser.add_argument("--dry-run", action="store_true")

    parser.add_argument("--min-arb-profit", type=float, default=2.0)
    parser.add_argument("--entry-spread-cost-mult", type=float, default=0.25)
    parser.add_argument("--entry-edge-per-inventory-unit", type=float, default=0.5)
    parser.add_argument("--min-edge-to-spread-ratio", type=float, default=0.0)
    parser.add_argument("--entry-size-intercept", type=int, default=1)
    parser.add_argument("--edge-per-extra-unit", type=float, default=2.0)
    parser.add_argument("--max-arb-size", type=int, default=10)

    parser.add_argument("--max-leg-spread", type=int, default=10)
    parser.add_argument("--max-component-age-seconds", type=float, default=1.0)
    parser.add_argument("--require-flat-before-entry", dest="require_flat_before_entry", action="store_true")
    parser.add_argument("--allow-nonflat-entry", dest="require_flat_before_entry", action="store_false")
    parser.set_defaults(require_flat_before_entry=True)

    parser.add_argument("--force-market-orders", dest="force_market_orders", action="store_true")
    parser.add_argument("--use-market-orders", dest="force_market_orders", action="store_true")
    parser.add_argument("--use-limit-orders", dest="force_market_orders", action="store_false")
    parser.set_defaults(force_market_orders=True)
    parser.add_argument("--marketable-limit-improve-ticks", type=int, default=0)
    parser.add_argument(
        "--leg-priority-mode",
        choices=("bottleneck_first", "etf_first", "components_first"),
        default="bottleneck_first",
    )

    parser.add_argument(
        "--cancel-open-entry-orders-before-swap",
        dest="cancel_open_entry_orders_before_swap",
        action="store_true",
    )
    parser.add_argument(
        "--no-cancel-open-entry-orders-before-swap",
        dest="cancel_open_entry_orders_before_swap",
        action="store_false",
    )
    parser.set_defaults(cancel_open_entry_orders_before_swap=True)
    parser.add_argument("--post-legs-settle-seconds", type=float, default=0.10)
    parser.add_argument("--post-cancel-settle-seconds", type=float, default=0.05)
    parser.add_argument("--swap-response-timeout-seconds", type=float, default=0.50)
    parser.add_argument("--post-swap-settle-seconds", type=float, default=0.05)

    parser.add_argument("--repair-residual-positions", dest="repair_residual_positions", action="store_true")
    parser.add_argument("--no-repair-residual-positions", dest="repair_residual_positions", action="store_false")
    parser.set_defaults(repair_residual_positions=True)
    parser.add_argument("--repair-with-market-orders", dest="repair_with_market_orders", action="store_true")
    parser.add_argument("--repair-with-limit-orders", dest="repair_with_market_orders", action="store_false")
    parser.set_defaults(repair_with_market_orders=True)
    parser.add_argument("--repair-residual-seconds", type=float, default=0.10)
    parser.add_argument("--repair-cooldown-seconds", type=float, default=1.0)

    parser.add_argument("--allow-new-arb-with-open-orders", action="store_true", default=False)
    parser.add_argument("--refresh-interval-seconds", "--check-interval-seconds", type=float, default=0.25)
    parser.add_argument("--cooldown-after-arb-seconds", type=float, default=0.50)
    parser.add_argument("--status-interval-seconds", type=float, default=5.0)

    parser.add_argument("--news-suspend-seconds", "--flatten-on-news-seconds", type=float, default=2.0)
    parser.add_argument("--cancel-on-news", dest="cancel_on_news", action="store_true")
    parser.add_argument("--no-cancel-on-news", dest="cancel_on_news", action="store_false")
    parser.set_defaults(cancel_on_news=True)
    parser.add_argument("--flatten-on-news", dest="flatten_on_news", action="store_true")
    parser.add_argument("--no-flatten-on-news", dest="flatten_on_news", action="store_false")
    parser.set_defaults(flatten_on_news=False)
    parser.add_argument("--flatten-on-resolution", action="store_true", default=True)
    parser.add_argument("--no-flatten-on-resolution", dest="flatten_on_resolution", action="store_false")

    parser.add_argument("--max-net-etf", type=int, default=25)
    parser.add_argument("--max-net-stock", type=int, default=25)
    return parser.parse_args()


def _coalesce_arg(value: Optional[str], env_key: str) -> Optional[str]:
    return value if value is not None else os.environ.get(env_key)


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
