from __future__ import annotations

import json
import math
import statistics
from bisect import bisect_right
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional


def parse_wall_time(raw: str) -> float:
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()


def clip(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


@dataclass(slots=True)
class TopOfBookPoint:
    t: float
    bid: Optional[float]
    ask: Optional[float]
    mid: Optional[float]


class TopOfBookSeries:
    def __init__(self) -> None:
        self.times: list[float] = []
        self.bids: list[Optional[float]] = []
        self.asks: list[Optional[float]] = []
        self.mids: list[Optional[float]] = []

    def append(self, t: float, bid: Optional[float], ask: Optional[float], mid: Optional[float]) -> None:
        self.times.append(t)
        self.bids.append(bid)
        self.asks.append(ask)
        self.mids.append(mid)

    def at_or_before(self, t: float) -> Optional[TopOfBookPoint]:
        idx = bisect_right(self.times, t) - 1
        if idx < 0:
            return None
        return TopOfBookPoint(
            t=self.times[idx],
            bid=self.bids[idx],
            ask=self.asks[idx],
            mid=self.mids[idx],
        )


@dataclass(slots=True)
class NewsEvent:
    t: float
    payload: dict[str, Any]


@dataclass(slots=True)
class ResolutionEvent:
    t: float
    payload: dict[str, Any]


@dataclass(slots=True)
class TradeEvent:
    t: float
    symbol: str
    price: float
    qty: int


@dataclass(slots=True)
class EventTape:
    books: dict[str, TopOfBookSeries]
    news: list[NewsEvent]
    resolutions: list[ResolutionEvent]
    trades: list[TradeEvent]
    first_t: float
    last_t: float


def load_event_tape(path: Path) -> EventTape:
    books: dict[str, TopOfBookSeries] = {}
    news: list[NewsEvent] = []
    resolutions: list[ResolutionEvent] = []
    trades: list[TradeEvent] = []
    first_t: Optional[float] = None
    last_t: Optional[float] = None

    with path.open(encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            wt = rec.get("wall_time")
            if not wt:
                continue
            t = parse_wall_time(wt)
            first_t = t if first_t is None else min(first_t, t)
            last_t = t if last_t is None else max(last_t, t)

            evt = rec.get("event")
            if evt == "top_of_book":
                symbol = rec.get("symbol")
                if not isinstance(symbol, str):
                    continue
                bid_raw = rec.get("best_bid_px")
                ask_raw = rec.get("best_ask_px")
                mid_raw = rec.get("mid_px")
                bid = float(bid_raw) if isinstance(bid_raw, (int, float)) else None
                ask = float(ask_raw) if isinstance(ask_raw, (int, float)) else None
                mid = float(mid_raw) if isinstance(mid_raw, (int, float)) else None
                series = books.setdefault(symbol, TopOfBookSeries())
                series.append(t=t, bid=bid, ask=ask, mid=mid)
            elif evt == "trade":
                symbol = rec.get("symbol")
                price = rec.get("price")
                qty = rec.get("qty")
                if isinstance(symbol, str) and isinstance(price, (int, float)) and isinstance(qty, (int, float)):
                    trades.append(TradeEvent(t=t, symbol=str(symbol), price=float(price), qty=int(qty)))
            elif evt == "news":
                news.append(NewsEvent(t=t, payload=rec))
            elif evt == "market_resolved":
                resolutions.append(ResolutionEvent(t=t, payload=rec))

    if first_t is None or last_t is None:
        raise ValueError(f"No events in file: {path}")
    news.sort(key=lambda x: x.t)
    resolutions.sort(key=lambda x: x.t)
    trades.sort(key=lambda x: x.t)
    return EventTape(books=books, news=news, resolutions=resolutions, trades=trades, first_t=first_t, last_t=last_t)


def build_grid(start_t: float, end_t: float, step_seconds: float) -> list[float]:
    out: list[float] = []
    t = start_t
    while t <= end_t:
        out.append(t)
        t += step_seconds
    return out


@dataclass(slots=True)
class Quote:
    bid: Optional[float]
    ask: Optional[float]
    mid: Optional[float]
    age_seconds: Optional[float]

    @property
    def spread(self) -> Optional[float]:
        if self.bid is None or self.ask is None:
            return None
        return self.ask - self.bid


@dataclass(slots=True)
class MarketSnapshot:
    t: float
    quotes: dict[str, Quote]

    def quote(self, symbol: str) -> Quote:
        return self.quotes.get(symbol, Quote(bid=None, ask=None, mid=None, age_seconds=None))

    def mids(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for symbol, q in self.quotes.items():
            if q.mid is not None:
                out[symbol] = q.mid
        return out


def snapshot_at(tape: EventTape, t: float) -> MarketSnapshot:
    quotes: dict[str, Quote] = {}
    for symbol, series in tape.books.items():
        point = series.at_or_before(t)
        if point is None:
            quotes[symbol] = Quote(bid=None, ask=None, mid=None, age_seconds=None)
        else:
            quotes[symbol] = Quote(
                bid=point.bid,
                ask=point.ask,
                mid=point.mid,
                age_seconds=max(0.0, t - point.t),
            )
    return MarketSnapshot(t=t, quotes=quotes)


@dataclass(slots=True)
class OrderIntent:
    symbol: str
    side: str  # "buy" | "sell"
    qty: int
    purpose: str  # "entry" | "exit" | "flatten"
    reason: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class PositionState:
    qty: int = 0
    entry_time: Optional[float] = None
    entry_price: Optional[float] = None
    entry_mid: Optional[float] = None
    entry_signal: Optional[float] = None
    entry_reason: str = ""


@dataclass(slots=True)
class FillRecord:
    t: float
    symbol: str
    side: str
    qty: int
    px: float
    purpose: str
    reason: str
    cash_after: float
    metadata: dict[str, Any]


@dataclass(slots=True)
class RoundTripRecord:
    symbol: str
    side: str
    qty: int
    entry_t: float
    exit_t: float
    hold_seconds: float
    entry_px: float
    exit_px: float
    pnl_ticks: float
    entry_reason: str
    exit_reason: str


@dataclass(slots=True)
class Portfolio:
    cash: float = 0.0
    realized_pnl_ticks: float = 0.0
    positions: dict[str, PositionState] = field(default_factory=dict)
    fills: list[FillRecord] = field(default_factory=list)
    round_trips: list[RoundTripRecord] = field(default_factory=list)

    def position(self, symbol: str) -> PositionState:
        return self.positions.setdefault(symbol, PositionState())

    def qty(self, symbol: str) -> int:
        return self.position(symbol).qty

    def hold_time(self, symbol: str, now: float) -> Optional[float]:
        pos = self.position(symbol)
        if pos.qty == 0 or pos.entry_time is None:
            return None
        return now - pos.entry_time

    def unrealized_ticks(self, symbol: str, mark_px: Optional[float]) -> Optional[float]:
        pos = self.position(symbol)
        if pos.qty == 0 or mark_px is None or pos.entry_price is None:
            return None
        if pos.qty > 0:
            return (mark_px - pos.entry_price) * abs(pos.qty)
        return (pos.entry_price - mark_px) * abs(pos.qty)

    def post_entry_move_ticks(self, symbol: str, mark_px: Optional[float]) -> Optional[float]:
        pos = self.position(symbol)
        if pos.qty == 0 or mark_px is None or pos.entry_mid is None:
            return None
        if pos.qty > 0:
            return (mark_px - pos.entry_mid) * abs(pos.qty)
        return (pos.entry_mid - mark_px) * abs(pos.qty)

    def mark_to_market_equity(self, mids: dict[str, float]) -> float:
        equity = self.cash
        for symbol, pos in self.positions.items():
            if pos.qty == 0:
                continue
            mid = mids.get(symbol)
            if mid is None:
                continue
            equity += pos.qty * mid
        return equity

    def execute(self, intent: OrderIntent, px: float, t: float) -> None:
        if intent.qty <= 0:
            return
        side_mult = 1 if intent.side == "buy" else -1
        signed_qty = side_mult * intent.qty
        pos = self.position(intent.symbol)
        old_qty = pos.qty
        old_entry_px = pos.entry_price
        old_entry_t = pos.entry_time
        old_entry_reason = pos.entry_reason

        # Cash update.
        if intent.side == "buy":
            self.cash -= px * intent.qty
        else:
            self.cash += px * intent.qty

        # Realized PnL when reducing/flipping.
        closed_qty = 0
        if old_qty != 0 and old_qty * signed_qty < 0:
            closed_qty = min(abs(old_qty), abs(signed_qty))
            if old_entry_px is not None:
                pnl_per = (px - old_entry_px) if old_qty > 0 else (old_entry_px - px)
                realized = pnl_per * closed_qty
                self.realized_pnl_ticks += realized
                if old_entry_t is not None:
                    self.round_trips.append(
                        RoundTripRecord(
                            symbol=intent.symbol,
                            side="long" if old_qty > 0 else "short",
                            qty=closed_qty,
                            entry_t=old_entry_t,
                            exit_t=t,
                            hold_seconds=max(0.0, t - old_entry_t),
                            entry_px=old_entry_px,
                            exit_px=px,
                            pnl_ticks=realized,
                            entry_reason=old_entry_reason,
                            exit_reason=intent.reason,
                        )
                    )

        new_qty = old_qty + signed_qty

        entry_mid_raw = intent.metadata.get("entry_mid_px")
        entry_mid = float(entry_mid_raw) if isinstance(entry_mid_raw, (int, float)) else None
        entry_signal_raw = intent.metadata.get("lag")
        entry_signal = float(entry_signal_raw) if isinstance(entry_signal_raw, (int, float)) else None

        if new_qty == 0:
            self.positions[intent.symbol] = PositionState()
        elif old_qty == 0:
            self.positions[intent.symbol] = PositionState(
                qty=new_qty,
                entry_time=t,
                entry_price=px,
                entry_mid=entry_mid,
                entry_signal=entry_signal,
                entry_reason=intent.reason,
            )
        elif old_qty * new_qty > 0:
            # Same direction after trade.
            if abs(new_qty) > abs(old_qty) and old_qty * signed_qty > 0:
                add_qty = abs(signed_qty)
                old_abs = abs(old_qty)
                new_abs = abs(new_qty)
                old_px = pos.entry_price if pos.entry_price is not None else px
                merged_px = ((old_abs * old_px) + (add_qty * px)) / max(1, new_abs)
                merged_mid: Optional[float] = pos.entry_mid
                if entry_mid is not None:
                    base_mid = pos.entry_mid if pos.entry_mid is not None else entry_mid
                    merged_mid = ((old_abs * base_mid) + (add_qty * entry_mid)) / max(1, new_abs)
                merged_signal: Optional[float] = pos.entry_signal
                if entry_signal is not None:
                    base_sig = pos.entry_signal if pos.entry_signal is not None else entry_signal
                    merged_signal = ((old_abs * base_sig) + (add_qty * entry_signal)) / max(1, new_abs)
                pos.qty = new_qty
                pos.entry_price = merged_px
                pos.entry_mid = merged_mid
                pos.entry_signal = merged_signal
                self.positions[intent.symbol] = pos
            else:
                pos.qty = new_qty
                self.positions[intent.symbol] = pos
        else:
            # Flip through zero in one trade.
            self.positions[intent.symbol] = PositionState(
                qty=new_qty,
                entry_time=t,
                entry_price=px,
                entry_mid=entry_mid,
                entry_signal=entry_signal,
                entry_reason=intent.reason,
            )

        self.fills.append(
            FillRecord(
                t=t,
                symbol=intent.symbol,
                side=intent.side,
                qty=intent.qty,
                px=px,
                purpose=intent.purpose,
                reason=intent.reason,
                cash_after=self.cash,
                metadata=dict(intent.metadata),
            )
        )


@dataclass(slots=True)
class BacktestConfig:
    grid_seconds: float = 0.5
    fill_model: str = "conservative"  # "mid" | "touch" | "conservative"
    slippage_ticks: float = 0.5
    flatten_end: bool = True


def fill_price(quote: Quote, side: str, *, fill_model: str, slippage_ticks: float) -> Optional[float]:
    if fill_model == "mid":
        return quote.mid
    if side == "buy":
        if quote.ask is None:
            return None
        base = quote.ask
        if fill_model == "touch":
            return base
        return base + max(0.0, slippage_ticks)
    if quote.bid is None:
        return None
    base = quote.bid
    if fill_model == "touch":
        return base
    return base - max(0.0, slippage_ticks)


def reason_bucket(reason: str) -> str:
    if not reason:
        return "unknown"
    return reason.split()[0]


def _safe_mean(values: Iterable[float]) -> float:
    vals = list(values)
    if not vals:
        return 0.0
    return float(statistics.mean(vals))


def run_backtest(
    *,
    strategy,
    tape: EventTape,
    config: BacktestConfig,
) -> dict[str, Any]:
    portfolio = Portfolio()
    equity_curve: list[tuple[float, float]] = []
    news_idx = 0
    resolution_idx = 0
    trade_idx = 0
    has_on_trade = hasattr(strategy, "on_trade")
    grid = build_grid(tape.first_t, tape.last_t, config.grid_seconds)

    for t in grid:
        while news_idx < len(tape.news) and tape.news[news_idx].t <= t:
            strategy.on_news(tape.news[news_idx])
            news_idx += 1
        while resolution_idx < len(tape.resolutions) and tape.resolutions[resolution_idx].t <= t:
            strategy.on_resolution(tape.resolutions[resolution_idx])
            resolution_idx += 1
        if has_on_trade:
            while trade_idx < len(tape.trades) and tape.trades[trade_idx].t <= t:
                strategy.on_trade(tape.trades[trade_idx])
                trade_idx += 1

        snapshot = snapshot_at(tape, t)
        intents: list[OrderIntent] = strategy.step(snapshot=snapshot, portfolio=portfolio)
        for intent in intents:
            if intent.qty <= 0:
                continue
            quote = snapshot.quote(intent.symbol)
            px = fill_price(
                quote,
                intent.side,
                fill_model=config.fill_model,
                slippage_ticks=config.slippage_ticks,
            )
            if px is None:
                continue
            portfolio.execute(intent=intent, px=px, t=t)

        equity_curve.append((t, portfolio.mark_to_market_equity(snapshot.mids())))

    if config.flatten_end and grid:
        t_last = grid[-1]
        snap_last = snapshot_at(tape, t_last)
        for symbol, pos in list(portfolio.positions.items()):
            if pos.qty == 0:
                continue
            side = "sell" if pos.qty > 0 else "buy"
            flatten_intent = OrderIntent(
                symbol=symbol,
                side=side,
                qty=abs(pos.qty),
                purpose="flatten",
                reason="end_of_backtest",
                metadata={},
            )
            quote = snap_last.quote(symbol)
            px = fill_price(
                quote,
                flatten_intent.side,
                fill_model=config.fill_model,
                slippage_ticks=config.slippage_ticks,
            )
            if px is None:
                continue
            portfolio.execute(intent=flatten_intent, px=px, t=t_last)
        equity_curve.append((t_last, portfolio.mark_to_market_equity(snap_last.mids())))

    # Metrics.
    if equity_curve:
        final_equity = equity_curve[-1][1]
    else:
        final_equity = 0.0
    returns = [equity_curve[i][1] - equity_curve[i - 1][1] for i in range(1, len(equity_curve))]
    ret_sigma = statistics.pstdev(returns) if len(returns) >= 2 else 0.0
    step_ir = (_safe_mean(returns) / ret_sigma) if ret_sigma > 1e-12 else 0.0

    peak = -math.inf
    max_drawdown = 0.0
    for _, eq in equity_curve:
        peak = max(peak, eq)
        max_drawdown = max(max_drawdown, peak - eq)

    exit_fills = [f for f in portfolio.fills if f.purpose in {"exit", "flatten"}]
    adverse_exits = [f for f in exit_fills if reason_bucket(f.reason) == "adverse_stop"]
    reason_counts: dict[str, int] = {}
    for f in exit_fills:
        k = reason_bucket(f.reason)
        reason_counts[k] = reason_counts.get(k, 0) + 1

    wins = [r for r in portfolio.round_trips if r.pnl_ticks > 0.0]
    summary = {
        "final_equity_ticks": final_equity,
        "realized_pnl_ticks": portfolio.realized_pnl_ticks,
        "n_fills": len(portfolio.fills),
        "n_exit_fills": len(exit_fills),
        "n_round_trips": len(portfolio.round_trips),
        "round_trip_win_rate": (len(wins) / len(portfolio.round_trips)) if portfolio.round_trips else 0.0,
        "round_trip_mean_ticks": _safe_mean(r.pnl_ticks for r in portfolio.round_trips),
        "round_trip_median_ticks": statistics.median([r.pnl_ticks for r in portfolio.round_trips]) if portfolio.round_trips else 0.0,
        "median_hold_seconds": statistics.median([r.hold_seconds for r in portfolio.round_trips]) if portfolio.round_trips else 0.0,
        "step_ir": step_ir,
        "max_drawdown_ticks": max_drawdown,
        "adverse_exit_rate": (len(adverse_exits) / len(exit_fills)) if exit_fills else 0.0,
        "exit_reason_counts": reason_counts,
        "grid_points": len(grid),
    }

    return {
        "summary": summary,
        "fills": [asdict(f) for f in portfolio.fills],
        "round_trips": [asdict(r) for r in portfolio.round_trips],
        "equity_curve": [{"t": t, "equity": e} for t, e in equity_curve],
    }
