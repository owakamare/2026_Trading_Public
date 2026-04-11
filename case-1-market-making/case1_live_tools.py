from __future__ import annotations

import asyncio
import contextlib
import json
import os
import threading
import time

import grpc
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Optional

from IPython.display import Markdown, clear_output, display
from utcxchangelib import Side, XChangeClient


def load_env_file(path: str | Path = ".env") -> dict[str, str]:
    env_path = Path(path)
    if not env_path.exists():
        return {}
    loaded: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)
        loaded[key] = value
    return loaded


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _best_level(levels: dict[int, int], *, reverse: bool) -> Optional[tuple[int, int]]:
    best: Optional[tuple[int, int]] = None
    for px, qty in levels.items():
        if qty <= 0:
            continue
        if best is None:
            best = (px, qty)
            continue
        if reverse:
            if px > best[0]:
                best = (px, qty)
        elif px < best[0]:
            best = (px, qty)
    return best


@dataclass
class Mark:
    price: Optional[float]
    source: str


class NotebookXChangeClient(XChangeClient):
    def __init__(self, host: str, username: str, password: str, log_dir: Path) -> None:
        super().__init__(host, username, password, silent=True)
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.log_dir / "events.jsonl"
        self.state_lock = threading.Lock()
        self.connected_event = threading.Event()
        self.auth_ok = False
        self.last_trade: dict[str, dict[str, Any]] = {}
        self.recent_events: deque[dict[str, Any]] = deque(maxlen=500)
        self.recent_news: deque[dict[str, Any]] = deque(maxlen=100)
        self.last_top: dict[str, tuple[Optional[int], Optional[int], Optional[int], Optional[int]]] = {}

    async def cancel_all_open_orders(self) -> list[str]:
        order_ids = list(self.open_orders.keys())
        if not order_ids:
            return []
        self._write_event("cancel_all_start", order_ids=order_ids)
        for order_id in order_ids:
            with contextlib.suppress(Exception):
                await self.cancel_order(order_id)
        return order_ids

    def _write_event(self, event: str, **payload: Any) -> None:
        record = {"wall_time": _utc_now(), "event": event, **payload}
        with self.state_lock:
            self.recent_events.append(record)
        with self.events_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")

    def _top_of_book(self, symbol: str) -> dict[str, Any]:
        book = self.order_books[symbol]
        bid = _best_level(book.bids, reverse=True)
        ask = _best_level(book.asks, reverse=False)
        return {
            "symbol": symbol,
            "best_bid_px": bid[0] if bid else None,
            "best_bid_qty": bid[1] if bid else None,
            "best_ask_px": ask[0] if ask else None,
            "best_ask_qty": ask[1] if ask else None,
            "mid_px": ((bid[0] + ask[0]) / 2.0) if bid and ask else None,
        }

    def _mark_for_symbol(self, symbol: str, position: int) -> Mark:
        tob = self._top_of_book(symbol)
        if position > 0 and tob["best_bid_px"] is not None:
            return Mark(float(tob["best_bid_px"]), "best_bid")
        if position < 0 and tob["best_ask_px"] is not None:
            return Mark(float(tob["best_ask_px"]), "best_ask")
        if tob["mid_px"] is not None:
            return Mark(float(tob["mid_px"]), "mid")
        if symbol in self.last_trade:
            return Mark(float(self.last_trade[symbol]["price"]), "last_trade")
        return Mark(None, "unmarked")

    def handle_authenticate_response(self, msg) -> None:
        super().handle_authenticate_response(msg)
        self.auth_ok = bool(msg.success)
        self.connected_event.set()
        self._write_event("authenticated", success=self.auth_ok)

    def handle_position_snapshot(self, msg) -> None:
        super().handle_position_snapshot(msg)
        self._write_event("position_snapshot", positions=dict(self.positions))

    async def cancel_all_open_orders(self) -> None:
        order_ids = list(self.open_orders.keys())
        for order_id in order_ids:
            with contextlib.suppress(Exception):
                await self.cancel_order(order_id)

    async def handle_order_fill(self, msg) -> None:
        if msg.id not in self.open_orders:
            self._write_event(
                "orphan_order_fill",
                order_id=msg.id,
                qty=msg.qty,
                price=msg.px,
                positions=dict(self.positions),
            )
            # Still notify strategy logic so local order/executor state can reconcile.
            await self.bot_handle_order_fill(msg.id, msg.qty, msg.px)
            return

        # The exchange sends authoritative cash_update / position_update messages.
        # Avoid mutating self.positions here as well, or fills get double-counted locally.
        order_info = self.open_orders[msg.id]
        order_info[1] -= msg.qty
        if order_info[1] <= 0 and not order_info[2]:
            self.open_orders.pop(msg.id, None)
        await self.bot_handle_order_fill(msg.id, msg.qty, msg.px)

    async def handle_order_rejected(self, msg) -> None:
        if msg.id not in self.open_orders:
            self._write_event("orphan_order_rejected", order_id=msg.id, reason=msg.reason)
            # Even if the order is no longer tracked in open_orders, strategies may still
            # need this callback to clear active local state for that order id.
            await self.bot_handle_order_rejected(msg.id, msg.reason)
            return
        await super().handle_order_rejected(msg)

    async def handle_cancel_response(self, msg) -> None:
        if msg.id not in self.open_orders:
            result_type = msg.WhichOneof("result")
            error = None if result_type == "ok" else msg.error
            success = result_type == "ok"
            self._write_event(
                "orphan_cancel_response",
                order_id=msg.id,
                success=success,
                error=error,
            )
            # Notify strategy callback even for orphan responses so executors can clear
            # stale active_order_id and avoid repeated cancel loops.
            await self.bot_handle_cancel_response(msg.id, success, error)
            return
        await super().handle_cancel_response(msg)

    async def process_message(self, msg) -> None:
        if msg == grpc.aio.EOF:
            self._write_event("stream_eof")
            self.connected_event.set()
            await super().process_message(msg)
            return
        msg_type = msg.WhichOneof("body")
        await super().process_message(msg)
        if msg_type == "cash_update":
            self._write_event("cash_update", cash=self.positions["cash"])
        elif msg_type == "position_update":
            self._write_event(
                "position_update",
                symbol=msg.position_update.symbol,
                value=msg.position_update.value,
                positions=dict(self.positions),
            )
        elif msg_type == "error":
            self._write_event("exchange_error", error=msg.error)

    async def bot_handle_cancel_response(self, order_id: str, success: bool, error: Optional[str]) -> None:
        self._write_event("cancel_response", order_id=order_id, success=success, error=error)

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int):
        self._write_event(
            "order_fill",
            order_id=order_id,
            qty=qty,
            price=price,
            positions=dict(self.positions),
        )

    async def bot_handle_order_rejected(self, order_id: str, reason: str) -> None:
        self._write_event("order_rejected", order_id=order_id, reason=reason)

    async def bot_handle_trade_msg(self, symbol: str, price: int, qty: int):
        self.last_trade[symbol] = {"price": price, "qty": qty, "wall_time": _utc_now()}
        self._write_event("trade", symbol=symbol, price=price, qty=qty)

    async def bot_handle_book_update(self, symbol: str) -> None:
        tob = self._top_of_book(symbol)
        signature = (
            tob["best_bid_px"],
            tob["best_bid_qty"],
            tob["best_ask_px"],
            tob["best_ask_qty"],
        )
        if self.last_top.get(symbol) != signature:
            self.last_top[symbol] = signature
            self._write_event("top_of_book", **tob)

    async def bot_handle_swap_response(self, swap: str, qty: int, success: bool):
        self._write_event("swap_response", swap=swap, qty=qty, success=success, positions=dict(self.positions))

    async def bot_handle_news(self, news_release: dict):
        with self.state_lock:
            self.recent_news.append(news_release)
        self._write_event("news", news_release=news_release)

    async def bot_handle_market_resolved(self, market_id: str, winning_symbol: str, tick: int):
        self._write_event("market_resolved", market_id=market_id, winning_symbol=winning_symbol, tick=tick)

    async def bot_handle_settlement_payout(self, user: str, market_id: str, amount: int, tick: int):
        self._write_event(
            "settlement_payout",
            user=user,
            market_id=market_id,
            amount=amount,
            tick=tick,
        )

    def snapshot(self) -> dict[str, Any]:
        with self.state_lock:
            positions = dict(self.positions)
            recent_events = list(self.recent_events)[-20:]
            recent_news = list(self.recent_news)[-10:]
            open_orders = {
                order_id: {
                    "symbol": order_info[0].symbol,
                    "remaining_qty": order_info[1],
                    "is_market": order_info[2],
                }
                for order_id, order_info in self.open_orders.items()
            }
        top_books = {symbol: self._top_of_book(symbol) for symbol in self.symbols}
        marks = {
            symbol: self._mark_for_symbol(symbol, positions.get(symbol, 0))
            for symbol in self.symbols
            if positions.get(symbol, 0) != 0
        }
        inventory_value = 0.0
        mark_sources = {}
        for symbol, mark in marks.items():
            if mark.price is not None:
                inventory_value += positions[symbol] * mark.price
            mark_sources[symbol] = {"price": mark.price, "source": mark.source}
        return {
            "wall_time": _utc_now(),
            "positions": positions,
            "cash": positions.get("cash", 0),
            "inventory_value": inventory_value,
            "estimated_pnl": positions.get("cash", 0) + inventory_value,
            "mark_sources": mark_sources,
            "open_orders": open_orders,
            "top_books": top_books,
            "recent_events": recent_events,
            "recent_news": recent_news,
            "connected": self.auth_ok,
        }


class LiveNotebookSession:
    def __init__(self, host: str, username: str, password: str, log_dir: str | Path = "logs/notebook") -> None:
        self.host = host
        self.username = username
        self.password = password
        self.log_dir = Path(log_dir)
        self.client = NotebookXChangeClient(host, username, password, self.log_dir)
        self.loop = asyncio.new_event_loop()
        self.thread: Optional[threading.Thread] = None

    def start(self, wait_timeout: float = 10.0) -> bool:
        if self.thread is not None:
            return self.client.auth_ok
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.client.connected_event.wait(timeout=wait_timeout)
        return self.client.auth_ok

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self.client.connect())
        except Exception as exc:
            self.client._write_event("thread_exception", error=repr(exc))
            self.client.connected_event.set()
            raise

    def place_limit(self, symbol: str, qty: int, side: str, px: int) -> str:
        return asyncio.run_coroutine_threadsafe(
            self.client.place_order(symbol, qty, Side.BUY if side.lower() == "buy" else Side.SELL, px),
            self.loop,
        ).result(timeout=10)

    def place_market(self, symbol: str, qty: int, side: str) -> str:
        return asyncio.run_coroutine_threadsafe(
            self.client.place_order(symbol, qty, Side.BUY if side.lower() == "buy" else Side.SELL, None),
            self.loop,
        ).result(timeout=10)

    def cancel(self, order_id: str) -> None:
        asyncio.run_coroutine_threadsafe(self.client.cancel_order(order_id), self.loop).result(timeout=10)

    def cancel_all(self) -> list[str]:
        return asyncio.run_coroutine_threadsafe(self.client.cancel_all_open_orders(), self.loop).result(timeout=10)

    def swap(self, swap_name: str, qty: int) -> None:
        asyncio.run_coroutine_threadsafe(self.client.place_swap_order(swap_name, qty), self.loop).result(timeout=10)

    async def cancel_all_open_orders(self) -> None:
        await self.client.cancel_all_open_orders()

    def snapshot(self) -> dict[str, Any]:
        return self.client.snapshot()


    def flatten_all(self) -> dict[str, Any]:
        """Cancels all open orders and submits market orders to flatten all inventory."""
        canceled = self.cancel_all()
        time.sleep(0.5)  # Wait for cancels to free up position caps
        
        snap = self.snapshot()
        positions = snap.get("positions", {})
        
        orders_placed = {}
        for symbol, qty in positions.items():
            if symbol == "cash" or qty == 0:
                continue
                
            side = "sell" if qty > 0 else "buy"
            abs_qty = int(abs(qty))
            
            try:
                order_id = self.place_market(symbol=symbol, qty=abs_qty, side=side)
                orders_placed[symbol] = order_id
            except Exception as e:
                pass
                
        return {"canceled": canceled, "flatten_orders": orders_placed}


def format_status(snapshot: dict[str, Any]) -> str:
    lines = []
    lines.append(f"Wall time: {snapshot['wall_time']}")
    lines.append(f"Connected: {snapshot['connected']}")
    lines.append(f"Estimated PnL: {snapshot['estimated_pnl']:.2f}")
    lines.append(f"Cash: {snapshot['cash']}")
    lines.append("")
    lines.append("Positions:")
    active_positions = {k: v for k, v in snapshot['positions'].items() if v not in (0, None)}
    if active_positions:
        for symbol, position in sorted(active_positions.items()):
            if symbol == 'cash':
                continue
            mark = snapshot['mark_sources'].get(symbol, {'price': None, 'source': 'n/a'})
            lines.append(f"  {symbol}: {position} | mark={mark['price']} ({mark['source']})")
    else:
        lines.append("  flat")
    lines.append("")
    lines.append("Top of book:")
    for symbol in ["A", "B", "C", "ETF", "R_CUT", "R_HOLD", "R_HIKE"]:
        tob = snapshot['top_books'].get(symbol)
        if not tob:
            continue
        lines.append(
            f"  {symbol}: bid={tob['best_bid_px']} x {tob['best_bid_qty']} | "
            f"ask={tob['best_ask_px']} x {tob['best_ask_qty']} | mid={tob['mid_px']}"
        )
    lines.append("")
    lines.append("Open orders:")
    if snapshot['open_orders']:
        for order_id, order in snapshot['open_orders'].items():
            lines.append(
                f"  {order_id}: {order['symbol']} rem={order['remaining_qty']} "
                f"market={order['is_market']}"
            )
    else:
        lines.append("  none")
    lines.append("")
    lines.append("Recent events:")
    for event in snapshot['recent_events'][-10:]:
        lines.append(f"  {event['wall_time']} | {event['event']} | {event}")
    return "\n".join(lines)


def print_status(session: LiveNotebookSession) -> None:
    print(format_status(session.snapshot()))


async def live_status(session: LiveNotebookSession, interval: float = 1.0) -> None:
    while True:
        clear_output(wait=True)
        display(Markdown("## UTC Case 1 Live Status"))
        print(format_status(session.snapshot()))
        await asyncio.sleep(interval)


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Kill switch: Cancel all open orders and flatten all inventory.")
    parser.add_argument("--env", type=str, default=".env", help="Path to .env file")
    try:
        args = parser.parse_args()
    except Exception:
        sys.exit(1)

    env = load_env_file(args.env)
    host = env.get("UTC_HOST")
    username = env.get("UTC_USERNAME")
    password = env.get("UTC_PASSWORD")

    if not all([host, username, password]):
        print("Missing credentials in .env. Ensure UCTC_HOST, UCTC_USERNAME, UCTC_PASSWORD are set.")
        sys.exit(1)

    print(f"Connecting to {host} as {username}...")
    ts = time.strftime("%Y%m%d-%H%M%S")
    session = LiveNotebookSession(host, username, password, log_dir=Path(f"logs/kill-{ts}"))

    if not session.start():
        print("Failed to authenticate with the exchange.")
        sys.exit(1)

    print("Connected. Flattening all positions and canceling orders...")
    res = session.flatten_all()
    print(f"Canceled orders: {res['canceled']}")
    print(f"Market orders placed to flatten: {res['flatten_orders']}")

    if res['flatten_orders']:
        print("Sleeping 2 seconds for fills...")
        time.sleep(2.0)
        
    print("\nFinal Positions:")
    snap_final = session.snapshot()
    active_pos = {k: v for k, v in snap_final.get("positions", {}).items() if k != "cash" and v != 0}
    if active_pos:
        for sym, q in active_pos.items():
            print(f"  {sym}: {q}")
    else:
        print("  All flat.")
        
    print("\nKill protocol complete.")
    sys.exit(0)

