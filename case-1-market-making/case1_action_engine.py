from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

from utcxchangelib import Side


class ActionType(str, Enum):
    HOLD = "hold"
    ENTER_LONG = "enter_long"
    ENTER_SHORT = "enter_short"
    EXIT = "exit"
    CANCEL_ALL = "cancel_all"


@dataclass(slots=True)
class StrategyAction:
    kind: ActionType
    symbol: str
    reason: str = ""
    qty: Optional[int] = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class TakerExecutionConfig:
    order_size: int = 1
    max_position: int = 1
    stale_order_seconds: float = 1.0
    min_trade_cooldown_seconds: float = 1.5
    flatten_full_exit: bool = True
    force_market_orders: bool = False


class SingleSymbolTakerExecutor:
    def __init__(self, client, symbol: str, config: TakerExecutionConfig, logger: logging.Logger, *, dry_run: bool = False):
        self.client = client
        self.symbol = symbol
        self.config = config
        self.logger = logger
        self.dry_run = dry_run

        self.last_trade_time: float = float("-inf")
        self.position_opened_at: Optional[float] = None
        self.position_entry_price: Optional[float] = None
        self.position_entry_mid: Optional[float] = None
        self.position_entry_lag: Optional[float] = None
        self.realized_pnl_ticks: float = 0.0
        self.cycle_realized_ticks: float = 0.0
        self.closed_trade_count: int = 0
        self.last_closed_trade_realized_ticks: Optional[float] = None
        self.last_closed_trade_at: Optional[float] = None

        self.active_order_id: Optional[str] = None
        self.active_order_side: Optional[Side] = None
        self.active_order_px: Optional[int] = None
        self.active_order_qty: int = 0
        self.active_order_sent_at: float = 0.0
        self.active_order_purpose: Optional[str] = None
        self.active_order_reason: str = ""
        self.active_order_metadata: dict[str, Any] = {}
        self._pending_submit: bool = False
        self._cancel_requested_order_id: Optional[str] = None
        self._no_such_order_cancel_logged: set[str] = set()
        self._escalate_next_entry_market: bool = False
        self._escalate_next_exit_market: bool = False
        self._escalate_after_cancel_order_id: Optional[str] = None
        self._escalate_after_cancel_purpose: Optional[str] = None

        self._decision_lock = asyncio.Lock()
        self._known_orders: dict[str, dict[str, Any]] = {}

    @property
    def current_position(self) -> int:
        return int(self.client.positions.get(self.symbol, 0))

    def hold_time(self, now: float) -> Optional[float]:
        if self.position_opened_at is None:
            return None
        return now - self.position_opened_at

    @property
    def entry_lag(self) -> Optional[float]:
        return self.position_entry_lag

    def unrealized_ticks(self, mark_px: Optional[float]) -> Optional[float]:
        if mark_px is None or self.position_entry_price is None:
            return None
        position = self.current_position
        if position > 0:
            return float(mark_px) - float(self.position_entry_price)
        if position < 0:
            return float(self.position_entry_price) - float(mark_px)
        return None

    def post_entry_move_ticks(self, mark_px: Optional[float]) -> Optional[float]:
        if mark_px is None or self.position_entry_mid is None:
            return None
        position = self.current_position
        if position > 0:
            return float(mark_px) - float(self.position_entry_mid)
        if position < 0:
            return float(self.position_entry_mid) - float(mark_px)
        return None

    def marked_pnl_ticks(self, mark_px: Optional[float]) -> float:
        unrealized = self.unrealized_ticks(mark_px)
        return float(self.realized_pnl_ticks + (0.0 if unrealized is None else unrealized))

    def note_existing_position(self, now: float) -> None:
        position = self.current_position
        if position != 0 and self.position_opened_at is None:
            self.position_opened_at = now
            self.logger.warning(
                "Observed inherited/unknown %s position=%s; starting hold timer now.",
                self.symbol,
                position,
            )
        elif position == 0:
            self.position_opened_at = None
            self.position_entry_price = None
            self.position_entry_mid = None
            self.position_entry_lag = None
            self.cycle_realized_ticks = 0.0

    async def step(self, action: Optional[StrategyAction], *, now: Optional[float] = None) -> None:
        now = time.monotonic() if now is None else now
        async with self._decision_lock:
            self.note_existing_position(now)
            await self._manage_stale_order(now)
            if action is None or action.kind == ActionType.HOLD:
                return
            if action.symbol != self.symbol:
                raise ValueError(f"Executor for {self.symbol} received action for {action.symbol}")
            if action.kind == ActionType.CANCEL_ALL:
                await self.cancel_all()
                return
            if self._in_flight():
                return
            if action.kind in (ActionType.ENTER_LONG, ActionType.ENTER_SHORT):
                await self._submit_entry(action, now)
                return
            if action.kind == ActionType.EXIT:
                await self._submit_exit(action, now)
                return
            raise ValueError(f"Unsupported action kind: {action.kind}")

    def _in_flight(self) -> bool:
        return self._pending_submit or self.active_order_id is not None

    async def _submit_entry(self, action: StrategyAction, now: float) -> None:
        if now - self.last_trade_time < self.config.min_trade_cooldown_seconds:
            return
        current_position = self.current_position
        side = Side.BUY if action.kind == ActionType.ENTER_LONG else Side.SELL
        desired_direction = 1 if side == Side.BUY else -1
        if current_position * desired_direction < 0:
            return
        remaining_capacity = self.config.max_position - abs(current_position)
        requested_qty = self.config.order_size if action.qty is None else int(action.qty)
        qty = min(max(requested_qty, 0), remaining_capacity)
        if qty <= 0:
            return

        order_style = self._resolve_order_style(action, purpose="entry")
        px = self._price_for_style(side, order_style)
        if order_style != "market" and px is None:
            return
        await self._submit_order(
            side=side,
            qty=qty,
            px=px,
            purpose="entry",
            action=action,
            order_style=order_style,
        )

    async def _submit_exit(self, action: StrategyAction, now: float) -> None:
        position = self.current_position
        if position == 0:
            return
        side = Side.SELL if position > 0 else Side.BUY
        if action.qty is not None:
            qty = min(int(action.qty), abs(position))
        elif self.config.flatten_full_exit:
            qty = abs(position)
        else:
            qty = min(abs(position), self.config.order_size)
        if qty <= 0:
            return
        order_style = self._resolve_order_style(action, purpose="exit")
        px = self._price_for_style(side, order_style)
        if order_style != "market" and px is None:
            return
        await self._submit_order(
            side=side,
            qty=qty,
            px=px,
            purpose="exit",
            action=action,
            order_style=order_style,
        )

    def _marketable_price(self, side: Side) -> Optional[int]:
        tob = self.client._top_of_book(self.symbol)
        if side == Side.BUY:
            return tob.get("best_ask_px")
        return tob.get("best_bid_px")

    def _passive_price(self, side: Side) -> Optional[int]:
        tob = self.client._top_of_book(self.symbol)
        if side == Side.BUY:
            return tob.get("best_bid_px")
        return tob.get("best_ask_px")

    def _price_for_style(self, side: Side, order_style: str) -> Optional[int]:
        if order_style == "market":
            return None
        if order_style == "marketable_limit":
            return self._marketable_price(side)
        if order_style == "passive_limit":
            return self._passive_price(side)
        raise ValueError(f"Unknown order_style={order_style}")

    def _resolve_order_style(self, action: StrategyAction, *, purpose: str) -> str:
        metadata = action.metadata if isinstance(action.metadata, dict) else {}

        if purpose == "entry" and self._escalate_next_entry_market:
            self._escalate_next_entry_market = False
            return "market"
        if purpose == "exit" and self._escalate_next_exit_market:
            self._escalate_next_exit_market = False
            return "market"

        override = metadata.get("execution_order_style")
        if isinstance(override, str):
            override = override.strip().lower()
            if override in {"market", "marketable_limit", "passive_limit"}:
                return override

        if self.config.force_market_orders:
            return "market"
        return "marketable_limit"

    async def _submit_order(
        self,
        *,
        side: Side,
        qty: int,
        px: Optional[int],
        purpose: str,
        action: StrategyAction,
        order_style: str,
    ) -> Optional[str]:
        side_name = "buy" if side == Side.BUY else "sell"
        metadata = dict(action.metadata)
        if purpose == "entry":
            metadata.setdefault("entry_mid_px", self.client._top_of_book(self.symbol).get("mid_px"))
        metadata["order_style"] = order_style
        self._pending_submit = True
        order_id: Optional[str] = None
        try:
            if self.dry_run:
                order_id = f"dryrun-{int(time.time() * 1000)}"
            else:
                order_id = await self.client.place_order(self.symbol, qty, side, px)
        finally:
            self._pending_submit = False

        if order_id is None:
            return None

        self._known_orders[order_id] = {
            "purpose": purpose,
            "reason": action.reason,
            "side": side_name,
            "qty": qty,
            "px": px,
            "metadata": metadata,
        }
        self._no_such_order_cancel_logged.discard(order_id)

        if self.dry_run:
            self.active_order_id = order_id
            self.active_order_side = side
            self.active_order_px = px
            self.active_order_qty = qty
            self.active_order_sent_at = time.monotonic()
            self.active_order_purpose = purpose
            self.active_order_reason = action.reason
            self.active_order_metadata = metadata
            self._cancel_requested_order_id = None
            self.client._write_event(
                "strategy_dry_run_order",
                symbol=self.symbol,
                order_id=order_id,
                purpose=purpose,
                reason=action.reason,
                side=side_name,
                price=px,
                qty=qty,
                metadata=metadata,
            )
        else:
            if order_id in self.client.open_orders:
                self.active_order_id = order_id
                self.active_order_side = side
                self.active_order_px = px
                self.active_order_qty = qty
                self.active_order_sent_at = time.monotonic()
                self.active_order_purpose = purpose
                self.active_order_reason = action.reason
                self.active_order_metadata = metadata
                self._cancel_requested_order_id = None
            else:
                self._clear_active_order()

        self.logger.info(
            "submit order_id=%s purpose=%s reason=%s side=%s px=%s qty=%s %s_pos=%s metadata=%s",
            order_id,
            purpose,
            action.reason,
            side_name,
            "MKT" if px is None else px,
            qty,
            self.symbol.lower(),
            self.current_position,
            metadata,
        )
        return order_id

    async def _manage_stale_order(self, now: float) -> None:
        if self.active_order_id is None:
            return
        stale_after = self.config.stale_order_seconds
        override = self.active_order_metadata.get("stale_after_seconds")
        if isinstance(override, (int, float)) and override > 0:
            stale_after = float(override)
        if now - self.active_order_sent_at < stale_after:
            return
        if bool(self.active_order_metadata.get("stale_escalate_to_market")):
            self._escalate_after_cancel_order_id = self.active_order_id
            self._escalate_after_cancel_purpose = self.active_order_purpose
        await self.cancel_active_order()

    async def cancel_active_order(self) -> None:
        if self.active_order_id is None:
            return
        if self.dry_run:
            self._clear_active_order()
            return
        order_id = self.active_order_id
        if self._cancel_requested_order_id == order_id:
            return
        self._cancel_requested_order_id = order_id
        try:
            await self.client.cancel_order(order_id)
        except Exception:
            if self._cancel_requested_order_id == order_id:
                self._cancel_requested_order_id = None

    async def cancel_all(self) -> None:
        with contextlib.suppress(Exception):
            await self.client.cancel_all_open_orders()

    def on_fill(self, order_id: str, qty: int, price: int) -> None:
        if order_id == self._escalate_after_cancel_order_id:
            self._escalate_after_cancel_order_id = None
            self._escalate_after_cancel_purpose = None
        order_context = self._known_orders.get(order_id, {})
        purpose = order_context.get("purpose", "unknown")
        reason = order_context.get("reason", "")
        if order_id == self.active_order_id and order_id not in self.client.open_orders:
            self._known_orders.pop(order_id, None)
            self._clear_active_order()
            self.last_trade_time = time.monotonic()
        position = self.current_position
        fill_side = order_context.get("side")
        signed_fill_qty = qty if fill_side == "buy" else -qty if fill_side == "sell" else 0
        prev_position = position - signed_fill_qty
        now = time.monotonic()
        realized_delta = 0.0
        close_qty = 0
        entry_price_before = self.position_entry_price
        if (
            prev_position != 0
            and signed_fill_qty != 0
            and prev_position * signed_fill_qty < 0
            and entry_price_before is not None
        ):
            close_qty = min(abs(prev_position), abs(signed_fill_qty))
            if prev_position > 0:
                realized_delta = (float(price) - float(entry_price_before)) * close_qty
            else:
                realized_delta = (float(entry_price_before) - float(price)) * close_qty
            self.realized_pnl_ticks += realized_delta
            self.cycle_realized_ticks += realized_delta
            self.client._write_event(
                "strategy_close_fill",
                symbol=self.symbol,
                order_id=order_id,
                purpose=purpose,
                reason=reason,
                close_qty=close_qty,
                fill_price=price,
                realized_ticks=realized_delta,
                cycle_realized_ticks=self.cycle_realized_ticks,
                cumulative_realized_ticks=self.realized_pnl_ticks,
                remaining_position=position,
            )
        if position != 0 and self.position_opened_at is None:
            self.position_opened_at = now
        if position != 0 and purpose == "entry":
            entry_mid: Optional[float] = None
            metadata = order_context.get("metadata")
            if isinstance(metadata, dict):
                raw_mid = metadata.get("entry_mid_px")
                if isinstance(raw_mid, (int, float)):
                    entry_mid = float(raw_mid)
            if entry_mid is None:
                entry_mid = self.client._top_of_book(self.symbol).get("mid_px")
                if entry_mid is not None:
                    entry_mid = float(entry_mid)
            self.position_entry_mid = entry_mid
            lag_value: Optional[float] = None
            if isinstance(metadata, dict):
                raw_lag = metadata.get("lag")
                if isinstance(raw_lag, (int, float)):
                    lag_value = float(raw_lag)
            if prev_position == 0 or prev_position * position <= 0 or signed_fill_qty == 0:
                self.position_opened_at = now
                self.position_entry_price = float(price)
                self.position_entry_mid = entry_mid
                self.position_entry_lag = lag_value
            else:
                prev_abs = abs(prev_position)
                fill_abs = abs(signed_fill_qty)
                new_abs = abs(position)
                if new_abs > 0:
                    old_entry_price = float(price) if self.position_entry_price is None else float(self.position_entry_price)
                    self.position_entry_price = ((prev_abs * old_entry_price) + (fill_abs * float(price))) / new_abs
                    if entry_mid is not None:
                        old_entry_mid = entry_mid if self.position_entry_mid is None else float(self.position_entry_mid)
                        self.position_entry_mid = ((prev_abs * old_entry_mid) + (fill_abs * entry_mid)) / new_abs
                    if lag_value is not None:
                        old_entry_lag = lag_value if self.position_entry_lag is None else float(self.position_entry_lag)
                        self.position_entry_lag = ((prev_abs * old_entry_lag) + (fill_abs * lag_value)) / new_abs
        cycle_closed = prev_position != 0 and position * prev_position <= 0
        if cycle_closed:
            hold_time = None if self.position_opened_at is None else now - self.position_opened_at
            self.closed_trade_count += 1
            self.last_closed_trade_realized_ticks = self.cycle_realized_ticks
            self.last_closed_trade_at = now
            self.client._write_event(
                "strategy_trade_closed",
                symbol=self.symbol,
                order_id=order_id,
                purpose=purpose,
                reason=reason,
                realized_ticks=self.cycle_realized_ticks,
                hold_seconds=hold_time,
                closed_trade_count=self.closed_trade_count,
                cumulative_realized_ticks=self.realized_pnl_ticks,
            )
            self.logger.info(
                "trade_closed symbol=%s order_id=%s reason=%s realized_ticks=%.2f hold=%s closed_trades=%s cumulative_realized=%.2f",
                self.symbol,
                order_id,
                reason,
                self.cycle_realized_ticks,
                None if hold_time is None else round(hold_time, 3),
                self.closed_trade_count,
                self.realized_pnl_ticks,
            )
            self.cycle_realized_ticks = 0.0
        if position == 0:
            self.position_opened_at = None
            self.position_entry_price = None
            self.position_entry_mid = None
            self.position_entry_lag = None
        snap = self.client.snapshot()
        self.logger.info(
            "fill order_id=%s purpose=%s reason=%s qty=%s px=%s %s_pos=%s cash=%s pnl=%.2f realized_delta=%.2f realized_total=%.2f open_orders=%d",
            order_id,
            purpose,
            reason,
            qty,
            price,
            self.symbol.lower(),
            position,
            snap["cash"],
            snap["estimated_pnl"],
            realized_delta,
            self.realized_pnl_ticks,
            len(snap["open_orders"]),
        )

    def on_cancel_response(self, order_id: str, success: bool, error: Optional[str]) -> None:
        if order_id == self._escalate_after_cancel_order_id:
            if success:
                if self._escalate_after_cancel_purpose == "entry":
                    self._escalate_next_entry_market = True
                elif self._escalate_after_cancel_purpose == "exit":
                    self._escalate_next_exit_market = True
            self._escalate_after_cancel_order_id = None
            self._escalate_after_cancel_purpose = None
        if order_id == self._cancel_requested_order_id:
            self._cancel_requested_order_id = None
        if order_id == self.active_order_id:
            self._known_orders.pop(order_id, None)
            self._clear_active_order()
        if not success and error and "No such order" in error:
            if order_id in self._no_such_order_cancel_logged:
                return
            self._no_such_order_cancel_logged.add(order_id)
        self.logger.info("cancel_response order_id=%s success=%s error=%s", order_id, success, error)

    def on_order_rejected(self, order_id: str, reason: str) -> None:
        if order_id == self._cancel_requested_order_id:
            self._cancel_requested_order_id = None
        if order_id == self.active_order_id:
            self._known_orders.pop(order_id, None)
            self._clear_active_order()
            self.last_trade_time = time.monotonic()
        self.logger.warning("order_rejected order_id=%s reason=%s", order_id, reason)

    def _clear_active_order(self) -> None:
        self.active_order_id = None
        self.active_order_side = None
        self.active_order_px = None
        self.active_order_qty = 0
        self.active_order_sent_at = 0.0
        self.active_order_purpose = None
        self.active_order_reason = ""
        self.active_order_metadata = {}
        self._cancel_requested_order_id = None


def aggregate_executor_pnl(
    executors: dict[str, SingleSymbolTakerExecutor],
    mark_prices: dict[str, Optional[float]],
) -> dict[str, float]:
    realized = 0.0
    marked = 0.0
    for symbol, executor in executors.items():
        realized += executor.realized_pnl_ticks
        marked += executor.marked_pnl_ticks(mark_prices.get(symbol))
    return {
        "realized_pnl_ticks": realized,
        "marked_pnl_ticks": marked,
    }
