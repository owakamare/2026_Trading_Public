from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import math
import os
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from case1_action_engine import (
    ActionType,
    SingleSymbolTakerExecutor,
    StrategyAction,
    TakerExecutionConfig,
    aggregate_executor_pnl,
)
from case1_live_tools import NotebookXChangeClient, load_env_file
from case1_logging import configure_strategy_logging, write_run_metadata
from utcxchangelib import Side

LOG = logging.getLogger("etf_o_triangle")


@dataclass
class BotConfig:
    min_arb_profit: float = 5.0
    max_arb_size: int = 5
    max_total_position: int = 50
    
    max_leg_spread: int = 15
    max_component_age_seconds: float = 1.0
    entry_spread_cost_mult: float = 0.35
    entry_edge_per_extra_unit: float = 4.0
    
    # Strikes to monitor for B
    strikes: tuple[int, ...] = (950, 1000, 1050)
    execution_mode: str = "full_triangle"  # full_triangle | b_proxy
    min_edge_to_spread_ratio: float = 0.0
    
    force_market_orders: bool = False
    stale_order_seconds: float = 0.75
    min_trade_cooldown_seconds: float = 1.0
    
    status_interval_seconds: float = 5.0
    process_interval_seconds: float = 0.25
    post_swap_settle_seconds: float = 0.05
    
    # Exit threshold: profit convergence
    exit_profit_threshold: float = 1.0
    flip_exit_edge: float = 10.0
    max_hold_seconds: float = 10.0
    use_swap_exit: bool = True

    def execution_config(self) -> TakerExecutionConfig:
        return TakerExecutionConfig(
            order_size=self.max_arb_size,  # Max per trade
            max_position=self.max_total_position,  # Total cap
            stale_order_seconds=self.stale_order_seconds,
            min_trade_cooldown_seconds=self.min_trade_cooldown_seconds,
            flatten_full_exit=False,
            force_market_orders=self.force_market_orders,
        )


class ETFOptTriangleBot(NotebookXChangeClient):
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

        # Leg definition
        self.basket_symbols = ("ETF", "A", "C")
        self.opt_strike = self.config.strikes[1]  # Use 1000 strike for execution
        self.b_symbol = "B"
        self.call_sym = f"B_C_{self.opt_strike}"
        self.put_sym = f"B_P_{self.opt_strike}"
        self.full_entry_symbols = (*self.basket_symbols, self.call_sym, self.put_sym)
        self.proxy_entry_symbols = (self.b_symbol, self.call_sym, self.put_sym)
        self.entry_symbols = (
            self.proxy_entry_symbols
            if self.config.execution_mode == "b_proxy"
            else self.full_entry_symbols
        )
        # Always keep full executor coverage so we can safely flatten inherited/stray inventory.
        self.exec_symbols = (*self.full_entry_symbols, self.b_symbol)
        
        # All watched symbols (including multiple strikes for pricing)
        watched = [*self.basket_symbols, self.b_symbol]
        for k in self.config.strikes:
            watched.append(f"B_C_{k}")
            watched.append(f"B_P_{k}")
        self.watched_symbols = tuple(watched)
            
        self.latest_mids: dict[str, Optional[float]] = {s: None for s in self.watched_symbols}
        self.mid_update_time: dict[str, float] = {s: float("-inf") for s in self.watched_symbols}

        exec_cfg = config.execution_config()
        self.executors: dict[str, SingleSymbolTakerExecutor] = {
            s: SingleSymbolTakerExecutor(self, s, exec_cfg, LOG, dry_run=dry_run) for s in self.exec_symbols
        }
        self._step_lock = asyncio.Lock()
        self.position_opened_at: Optional[float] = None
        self.pending_flatten_reason: Optional[str] = None
        self.last_edge: Optional[float] = None
        self.last_required_edge: Optional[float] = None
        self.last_edge_to_spread_ratio: Optional[float] = None
        self.last_b_etf: Optional[float] = None
        self.last_b_opt: Optional[float] = None

    def _current_units(self) -> int:
        if self.config.execution_mode == "b_proxy":
            return int(self.executors[self.b_symbol].current_position)
        return int(self.executors["ETF"].current_position)

    def _cap_qty_for_position_limits(self, desired_qty: int, symbols: tuple[str, ...]) -> int:
        """Cap incremental quantity so no tracked leg breaches max_total_position."""
        capped = int(desired_qty)
        for symbol in symbols:
            headroom = int(self.config.max_total_position) - abs(int(self.positions.get(symbol, 0)))
            capped = min(capped, max(0, headroom))
        return max(0, capped)

    def _watched_state(self, now: float) -> Optional[dict[str, Any]]:
        mids: dict[str, float] = {}
        depths: dict[str, dict[Side, int]] = {}
        
        # Hard requirements:
        # 1) basket symbols for signal computation
        # 2) execution symbols for selected mode
        critical_symbols = set(self.basket_symbols) | set(self.entry_symbols)
        
        for symbol in self.watched_symbols:
            mid = self.latest_mids.get(symbol)
            is_stale = (now - self.mid_update_time.get(symbol, float("-inf"))) > self.config.max_component_age_seconds
            tob = self._top_of_book(symbol)
            bid = tob.get("best_bid_px")
            ask = tob.get("best_ask_px")
            
            # If critical leg is missing/stale/illiquid, we cannot trade
            if symbol in critical_symbols:
                if mid is None or is_stale:
                    return None
                if None in (bid, ask) or ask <= bid:
                    return None
                if (ask - bid) > self.config.max_leg_spread:
                    return None
            
            # If auxiliary leg (other strikes) is valid, include it in pricing
            if mid is not None and not is_stale and bid is not None and ask is not None:
                mids[symbol] = float(mid)
                depths[symbol] = {
                    Side.BUY: tob.get("best_ask_qty", 0),
                    Side.SELL: tob.get("best_bid_qty", 0)
                }
        
        return {"mids": mids, "depths": depths}

    def _entry_threshold(self, units_abs: int, spread_sum: float) -> float:
        per_unit = max(1, int(self.config.max_arb_size))
        extra_units = max(0, units_abs // per_unit)
        return (
            self.config.min_arb_profit
            + self.config.entry_spread_cost_mult * spread_sum
            + self.config.entry_edge_per_extra_unit * extra_units
        )

    def _leg_spread_sum(self) -> float:
        total = 0.0
        for symbol in self.entry_symbols:
            tob = self._top_of_book(symbol)
            bid = tob.get("best_bid_px")
            ask = tob.get("best_ask_px")
            if not isinstance(bid, (int, float)) or not isinstance(ask, (int, float)) or ask <= bid:
                return float("inf")
            total += float(ask - bid)
        return total

    async def _flatten_exec_inventory(self, reason: str, now: float) -> None:
        for symbol in self.exec_symbols:
            pos = int(self.positions.get(symbol, 0))
            if pos == 0:
                continue
            await self.executors[symbol].step(
                StrategyAction(
                    ActionType.EXIT,
                    symbol,
                    qty=abs(pos),
                    reason=reason,
                    metadata={"flatten_reason": reason},
                ),
                now=now,
            )

    def _has_exec_inventory(self) -> bool:
        return any(int(self.positions.get(symbol, 0)) != 0 for symbol in self.exec_symbols)

    async def _step(self, now: Optional[float] = None) -> None:
        if self.shutting_down:
            return
        if self._step_lock.locked():
            return
        async with self._step_lock:
            now = time.monotonic() if now is None else now
            state = self._watched_state(now)
            if state is None:
                return
                
            mids = state["mids"]
            depths = state["depths"]
            
            # Signal: B_etf vs B_opt_avg
            b_etf = mids["ETF"] - mids["A"] - mids["C"]
            b_opts = []
            for k in self.config.strikes:
                c_sym, p_sym = f"B_C_{k}", f"B_P_{k}"
                if c_sym in mids and p_sym in mids:
                    b_opts.append(mids[c_sym] - mids[p_sym] + k)
            
            if not b_opts:
                return  # No valid pricing strikes found

            b_opt_avg = sum(b_opts) / len(b_opts)
            edge = b_etf - b_opt_avg
            current_units = self._current_units()
            self.last_edge = edge
            self.last_b_etf = b_etf
            self.last_b_opt = b_opt_avg

            if current_units != 0 and self.position_opened_at is None:
                self.position_opened_at = now
            if current_units == 0:
                self.position_opened_at = None

            # Coordination lock: skip while any leg is busy.
            if any(ex._in_flight() for ex in self.executors.values()):
                return

            # Pending flatten mode: keep pressing inventory to flat before new entries.
            if self.pending_flatten_reason is not None:
                await self._flatten_exec_inventory(self.pending_flatten_reason, now)
                if not self._has_exec_inventory():
                    LOG.info("flatten_complete reason=%s", self.pending_flatten_reason)
                    self.pending_flatten_reason = None
                return

            # Cooldown: minimum time between trades
            if any((now - ex.last_trade_time) < self.config.min_trade_cooldown_seconds for ex in self.executors.values()):
                return

            # --- EXIT LOGIC ---
            if abs(current_units) > 0 and abs(edge) < self.config.exit_profit_threshold:
                LOG.info("convergence_exit_trigger edge=%.2f units=%d mode=%s", edge, current_units, self.config.execution_mode)
                if self.config.use_swap_exit and self.config.execution_mode == "full_triangle":
                    await self._execute_swap_squeeze(current_units, reason="convergence", now=now)
                else:
                    self.pending_flatten_reason = "convergence"
                    await self._flatten_exec_inventory(self.pending_flatten_reason, now)
                return

            if (
                current_units > 0 and edge > self.config.flip_exit_edge
            ) or (
                current_units < 0 and edge < -self.config.flip_exit_edge
            ):
                LOG.info("flip_exit_trigger edge=%.2f units=%d mode=%s", edge, current_units, self.config.execution_mode)
                if self.config.use_swap_exit and self.config.execution_mode == "full_triangle":
                    await self._execute_swap_squeeze(current_units, reason="flip_exit", now=now)
                else:
                    self.pending_flatten_reason = "flip_exit"
                    await self._flatten_exec_inventory(self.pending_flatten_reason, now)
                return

            if (
                abs(current_units) > 0
                and self.position_opened_at is not None
                and (now - self.position_opened_at) >= self.config.max_hold_seconds
            ):
                LOG.info(
                    "time_exit_trigger hold=%.2f limit=%.2f edge=%.2f units=%d mode=%s",
                    now - self.position_opened_at,
                    self.config.max_hold_seconds,
                    edge,
                    current_units,
                    self.config.execution_mode,
                )
                if self.config.use_swap_exit and self.config.execution_mode == "full_triangle":
                    await self._execute_swap_squeeze(current_units, reason="time_stop", now=now)
                else:
                    self.pending_flatten_reason = "time_stop"
                    await self._flatten_exec_inventory(self.pending_flatten_reason, now)
                return

            # Do not add opposite-direction inventory; wait for explicit exit paths above.
            if (current_units > 0 and edge > 0) or (current_units < 0 and edge < 0):
                return

            # --- ENTRY LOGIC ---
            entry_spread_sum = self._leg_spread_sum()
            if not math.isfinite(entry_spread_sum):
                return
            required_edge = self._entry_threshold(abs(current_units), float(entry_spread_sum))
            self.last_required_edge = required_edge
            if abs(edge) < required_edge:
                return
            if entry_spread_sum > 0:
                self.last_edge_to_spread_ratio = abs(edge) / entry_spread_sum
            else:
                self.last_edge_to_spread_ratio = None
            if (
                self.config.min_edge_to_spread_ratio > 0
                and self.last_edge_to_spread_ratio is not None
                and self.last_edge_to_spread_ratio < self.config.min_edge_to_spread_ratio
            ):
                return

            qty = self.config.max_arb_size
            if self.config.execution_mode == "b_proxy":
                if edge > 0:
                    # edge>0 => B_etf rich => short B proxy, long synthetic B.
                    min_liq = min(
                        depths[self.b_symbol][Side.SELL],
                        depths[self.call_sym][Side.BUY],
                        depths[self.put_sym][Side.SELL],
                    )
                    basket_qty = min(qty, min_liq)
                    if basket_qty <= 0:
                        return
                    basket_qty = self._cap_qty_for_position_limits(
                        basket_qty,
                        (self.b_symbol, self.call_sym, self.put_sym),
                    )
                    if basket_qty <= 0:
                        return
                    LOG.info(
                        "proxy_trigger side=short_b_long_synth edge=%.2f req=%.2f spread_sum=%.2f edge_to_spread=%s qty=%d liq=%d",
                        edge,
                        required_edge,
                        entry_spread_sum,
                        None if self.last_edge_to_spread_ratio is None else round(self.last_edge_to_spread_ratio, 3),
                        basket_qty,
                        min_liq,
                    )
                    actions = {
                        self.b_symbol: StrategyAction(ActionType.ENTER_SHORT, self.b_symbol, qty=basket_qty),
                        self.call_sym: StrategyAction(ActionType.ENTER_LONG, self.call_sym, qty=basket_qty),
                        self.put_sym: StrategyAction(ActionType.ENTER_SHORT, self.put_sym, qty=basket_qty),
                    }
                else:
                    # edge<0 => B_etf cheap => long B proxy, short synthetic B.
                    min_liq = min(
                        depths[self.b_symbol][Side.BUY],
                        depths[self.call_sym][Side.SELL],
                        depths[self.put_sym][Side.BUY],
                    )
                    basket_qty = min(qty, min_liq)
                    if basket_qty <= 0:
                        return
                    basket_qty = self._cap_qty_for_position_limits(
                        basket_qty,
                        (self.b_symbol, self.call_sym, self.put_sym),
                    )
                    if basket_qty <= 0:
                        return
                    LOG.info(
                        "proxy_trigger side=long_b_short_synth edge=%.2f req=%.2f spread_sum=%.2f edge_to_spread=%s qty=%d liq=%d",
                        edge,
                        required_edge,
                        entry_spread_sum,
                        None if self.last_edge_to_spread_ratio is None else round(self.last_edge_to_spread_ratio, 3),
                        basket_qty,
                        min_liq,
                    )
                    actions = {
                        self.b_symbol: StrategyAction(ActionType.ENTER_LONG, self.b_symbol, qty=basket_qty),
                        self.call_sym: StrategyAction(ActionType.ENTER_SHORT, self.call_sym, qty=basket_qty),
                        self.put_sym: StrategyAction(ActionType.ENTER_LONG, self.put_sym, qty=basket_qty),
                    }
            elif edge > 0:
                # Short ETF (Sell ETF, Buy A, Buy C)
                # Long Synthetic B (Buy Call, Sell Put)
                min_liq = min(
                    depths["ETF"][Side.SELL],
                    depths["A"][Side.BUY],
                    depths["C"][Side.BUY],
                    depths[self.call_sym][Side.BUY],
                    depths[self.put_sym][Side.SELL],
                )
                basket_qty = min(qty, min_liq)
                
                # Check Global Position Cap
                if (current_units - basket_qty) < -self.config.max_total_position:
                    basket_qty = max(0, current_units + self.config.max_total_position)
                
                if basket_qty <= 0:
                    return

                basket_qty = self._cap_qty_for_position_limits(
                    basket_qty,
                    ("ETF", "A", "C", self.call_sym, self.put_sym),
                )
                if basket_qty <= 0:
                    return
                
                LOG.info(
                    "basket_trigger side=buy_synthetic edge=%.2f req=%.2f spread_sum=%.2f edge_to_spread=%s qty=%d liq=%d",
                    edge,
                    required_edge,
                    entry_spread_sum,
                    None if self.last_edge_to_spread_ratio is None else round(self.last_edge_to_spread_ratio, 3),
                    basket_qty,
                    min_liq,
                )
                actions = {
                    "ETF": StrategyAction(ActionType.ENTER_SHORT, "ETF", qty=basket_qty),
                    "A": StrategyAction(ActionType.ENTER_LONG, "A", qty=basket_qty),
                    "C": StrategyAction(ActionType.ENTER_LONG, "C", qty=basket_qty),
                    self.call_sym: StrategyAction(ActionType.ENTER_LONG, self.call_sym, qty=basket_qty),
                    self.put_sym: StrategyAction(ActionType.ENTER_SHORT, self.put_sym, qty=basket_qty),
                }
            else:
                # Long ETF (Buy ETF, Sell A, Sell C)
                # Short Synthetic B (Sell Call, Buy Put)
                min_liq = min(
                    depths["ETF"][Side.BUY],
                    depths["A"][Side.SELL],
                    depths["C"][Side.SELL],
                    depths[self.call_sym][Side.SELL],
                    depths[self.put_sym][Side.BUY],
                )
                basket_qty = min(qty, min_liq)
                
                # Check Global Position Cap
                if (current_units + basket_qty) > self.config.max_total_position:
                    basket_qty = max(0, self.config.max_total_position - current_units)
                
                if basket_qty <= 0:
                    return

                basket_qty = self._cap_qty_for_position_limits(
                    basket_qty,
                    ("ETF", "A", "C", self.call_sym, self.put_sym),
                )
                if basket_qty <= 0:
                    return

                LOG.info(
                    "basket_trigger side=sell_synthetic edge=%.2f req=%.2f spread_sum=%.2f edge_to_spread=%s qty=%d liq=%d",
                    edge,
                    required_edge,
                    entry_spread_sum,
                    None if self.last_edge_to_spread_ratio is None else round(self.last_edge_to_spread_ratio, 3),
                    basket_qty,
                    min_liq,
                )
                actions = {
                    "ETF": StrategyAction(ActionType.ENTER_LONG, "ETF", qty=basket_qty),
                    "A": StrategyAction(ActionType.ENTER_SHORT, "A", qty=basket_qty),
                    "C": StrategyAction(ActionType.ENTER_SHORT, "C", qty=basket_qty),
                    self.call_sym: StrategyAction(ActionType.ENTER_SHORT, self.call_sym, qty=basket_qty),
                    self.put_sym: StrategyAction(ActionType.ENTER_LONG, self.put_sym, qty=basket_qty),
                }

            for sym, action in actions.items():
                await self.executors[sym].step(action, now=now)

    def _find_executor_for_order(self, order_id: str) -> Optional[SingleSymbolTakerExecutor]:
        for ex in self.executors.values():
            if ex.active_order_id == order_id:
                return ex
            if order_id in ex._known_orders:  # noqa: SLF001 - executor-private routing aid.
                return ex
        return None

    async def bot_handle_book_update(self, symbol: str) -> None:
        await super().bot_handle_book_update(symbol)
        if symbol in self.latest_mids:
            now = time.monotonic()
            mid = self._top_of_book(symbol).get("mid_px")
            if mid is not None:
                self.latest_mids[symbol] = float(mid)
                self.mid_update_time[symbol] = now
            await self._step(now)

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int) -> None:
        await super().bot_handle_order_fill(order_id, qty, price)
        ex = self._find_executor_for_order(order_id)
        if ex is not None:
            ex.on_fill(order_id, qty, price)
        else:
            LOG.warning("fill routing failed order_id=%s qty=%s px=%s (unrouted)", order_id, qty, price)
        await self._step()

    async def bot_handle_cancel_response(self, order_id: str, success: bool, error: Optional[str]) -> None:
        await super().bot_handle_cancel_response(order_id, success, error)
        ex = self._find_executor_for_order(order_id)
        if ex is not None:
            ex.on_cancel_response(order_id, success, error)
        else:
            LOG.info("cancel_response order_id=%s success=%s error=%s (unrouted)", order_id, success, error)

    async def bot_handle_order_rejected(self, order_id: str, reason: str) -> None:
        await super().bot_handle_order_rejected(order_id, reason)
        ex = self._find_executor_for_order(order_id)
        if ex is not None:
            ex.on_order_rejected(order_id, reason)
        else:
            LOG.warning("order_rejected order_id=%s reason=%s (unrouted)", order_id, reason)

    async def status_loop(self) -> None:
        while not self.shutting_down:
            snap = self.snapshot()
            marks = {s: self.latest_mids.get(s) for s in self.exec_symbols}
            pnl = aggregate_executor_pnl(self.executors, marks)
            pos_summary = {k: v for k, v in self.positions.items() if v != 0 and k != "cash"}
            LOG.info(
                "status pnl=%.2f bot_pnl=%.2f bot_realized=%.2f cash=%s mode=%s units=%s edge=%s req=%s edge_to_spread=%s b_etf=%s b_opt=%s hold=%s flatten=%s positions=%s open_orders=%d",
                snap["estimated_pnl"],
                pnl["marked_pnl_ticks"],
                pnl["realized_pnl_ticks"],
                snap["cash"],
                self.config.execution_mode,
                self._current_units(),
                None if self.last_edge is None else round(self.last_edge, 2),
                None if self.last_required_edge is None else round(self.last_required_edge, 2),
                None if self.last_edge_to_spread_ratio is None else round(self.last_edge_to_spread_ratio, 3),
                None if self.last_b_etf is None else round(self.last_b_etf, 2),
                None if self.last_b_opt is None else round(self.last_b_opt, 2),
                None if self.position_opened_at is None else round(time.monotonic() - self.position_opened_at, 2),
                self.pending_flatten_reason,
                pos_summary,
                len(snap["open_orders"]),
            )
            await asyncio.sleep(self.config.status_interval_seconds)

    async def _execute_swap_squeeze(self, etf_pos: int, *, reason: str, now: float) -> None:
        """
        The Swap-Squeeze: replaces expensive ETF/A/C spreads with one liquid B hit + atomic swap.
        
        Step 1: Use the atomic swap to collapse the ETF/A/C tripod into a single B position.
        Step 2: Exit the residual B position in the liquid B market.
        Step 3: Unwind the options.
        """
        qty = abs(etf_pos)
        if qty <= 0:
            return
        if etf_pos > 0:
            # Current: +ETF, -A, -C. (Long Basket)
            # Step 1: Atomic Swap (ETF -> A,B,C). Consumes +ETF, gives +A, +B, +C.
            LOG.info("swap_squeeze_step_1 reason=%s swap=fromETF qty=%d", reason, qty)
            await self.place_swap_order("fromETF", qty)
            await asyncio.sleep(self.config.post_swap_settle_seconds)
        else:
            # Current: -ETF, +A, +C. (Short Basket)
            # toETF requires +A,+B,+C; we only use it if we already have enough B.
            a_pos = max(0, int(self.positions.get("A", 0)))
            c_pos = max(0, int(self.positions.get("C", 0)))
            b_pos = max(0, int(self.positions.get("B", 0)))
            swap_qty = min(qty, a_pos, b_pos, c_pos)
            if swap_qty > 0:
                LOG.info("swap_squeeze_step_1 reason=%s swap=toETF qty=%d", reason, swap_qty)
                await self.place_swap_order("toETF", swap_qty)
                await asyncio.sleep(self.config.post_swap_settle_seconds)
            else:
                LOG.info(
                    "swap_squeeze_fallback reason=%s etf_pos=%d a_pos=%d b_pos=%d c_pos=%d",
                    reason,
                    etf_pos,
                    int(self.positions.get("A", 0)),
                    int(self.positions.get("B", 0)),
                    int(self.positions.get("C", 0)),
                )

        self.pending_flatten_reason = f"swap_squeeze_{reason}"
        await self._flatten_exec_inventory(self.pending_flatten_reason, now)

    async def refresh_loop(self) -> None:
        while not self.shutting_down:
            await self._step()
            await asyncio.sleep(self.config.process_interval_seconds)

    async def process_loop(self) -> None:
        # Backwards-compatible alias used by older tooling/scripts.
        await self.refresh_loop()

    async def shutdown(self) -> None:
        self.shutting_down = True
        for ex in self.executors.values():
            with contextlib.suppress(Exception):
                await ex.cancel_all()


async def run_bot(args: argparse.Namespace) -> None:
    load_env_file(args.env_file)
    host = args.host
    username = args.username
    password = args.password

    if not (host and username and password):
        raise SystemExit("Missing host/username/password. Use .env or CLI flags.")

    config = BotConfig(
        min_arb_profit=args.min_arb_profit,
        max_arb_size=args.max_arb_size,
        max_total_position=args.max_total_position,
        max_leg_spread=args.max_leg_spread,
        max_component_age_seconds=args.max_component_age_seconds,
        entry_spread_cost_mult=args.entry_spread_cost_mult,
        entry_edge_per_extra_unit=args.entry_edge_per_extra_unit,
        execution_mode=args.execution_mode,
        min_edge_to_spread_ratio=args.min_edge_to_spread_ratio,
        stale_order_seconds=args.stale_order_seconds,
        min_trade_cooldown_seconds=args.min_trade_cooldown_seconds,
        force_market_orders=args.force_market_orders,
        status_interval_seconds=args.status_interval_seconds,
        process_interval_seconds=args.process_interval_seconds,
        post_swap_settle_seconds=args.post_swap_settle_seconds,
        exit_profit_threshold=args.exit_profit_threshold,
        flip_exit_edge=args.flip_exit_edge,
        max_hold_seconds=args.max_hold_seconds,
        use_swap_exit=args.use_swap_exit,
    )

    bot = ETFOptTriangleBot(
        host=host,
        username=username,
        password=password,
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
    deadline = time.monotonic() + args.duration if args.duration > 0 else None

    # Wait for auth
    while not bot.connected and not stop_event.is_set():
        if connect_task.done():
            connect_task.result()
        if deadline and time.monotonic() >= deadline:
            stop_event.set()
        await asyncio.sleep(0.1)

    if not bot.connected:
        raise SystemExit("Bot failed to authenticate.")

    for ex in bot.executors.values():
        ex.note_existing_position(time.monotonic())

    inherited_orders = [
        order_id
        for order_id, order_info in bot.open_orders.items()
        if order_info[0].symbol in bot.exec_symbols
    ]
    if inherited_orders:
        LOG.warning("Starting with inherited open orders=%s", inherited_orders)

    LOG.info("Connected. dry_run=%s max_total_pos=%s arb_size=%s", args.dry_run, config.max_total_position, config.max_arb_size)
    status_task = asyncio.create_task(bot.status_loop())
    refresh_task = asyncio.create_task(bot.refresh_loop())

    try:
        while not stop_event.is_set():
            if connect_task.done():
                connect_task.result()
            if deadline and time.monotonic() >= deadline:
                stop_event.set()
                break
            await asyncio.sleep(0.25)
    finally:
        status_task.cancel()
        refresh_task.cancel()
        with contextlib.suppress(Exception):
            await bot.shutdown()
        for task in (status_task, refresh_task, connect_task):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


def _coalesce_arg(value: Optional[str], env_key: str) -> Optional[str]:
    return value if value is not None else os.environ.get(env_key)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ETF-Option Triangle Arbitrage Bot")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--host", default=None)
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--log-dir", default="logs/etf-o-triangle")
    parser.add_argument("--duration", type=float, default=0.0, help="0 means run until Ctrl+C")
    parser.add_argument("--dry-run", action="store_true")

    parser.add_argument("--min-arb-profit", type=float, default=5.0)
    parser.add_argument("--max-arb-size", type=int, default=5)
    parser.add_argument("--max-total-position", type=int, default=50)
    parser.add_argument("--max-leg-spread", type=int, default=15)
    parser.add_argument("--max-component-age-seconds", type=float, default=1.0)
    parser.add_argument("--entry-spread-cost-mult", type=float, default=0.35)
    parser.add_argument("--entry-edge-per-extra-unit", type=float, default=4.0)
    parser.add_argument("--execution-mode", choices=("full_triangle", "b_proxy"), default="full_triangle")
    parser.add_argument("--min-edge-to-spread-ratio", type=float, default=0.0)
    parser.add_argument("--stale-order-seconds", type=float, default=0.75)
    parser.add_argument("--min-trade-cooldown-seconds", type=float, default=1.0)
    parser.add_argument("--force-market-orders", action="store_true")
    
    parser.add_argument("--process-interval-seconds", type=float, default=0.25)
    parser.add_argument("--post-swap-settle-seconds", type=float, default=0.05)
    parser.add_argument("--exit-profit-threshold", type=float, default=1.0)
    parser.add_argument("--flip-exit-edge", type=float, default=10.0)
    parser.add_argument("--max-hold-seconds", type=float, default=10.0)
    parser.add_argument("--no-swap-exit", dest="use_swap_exit", action="store_false")
    parser.add_argument("--status-interval-seconds", type=float, default=5.0)
    return parser.parse_args()


def main():
    args = parse_args()
    load_env_file(args.env_file)
    args.host = _coalesce_arg(args.host, "UTC_HOST")
    args.username = _coalesce_arg(args.username, "UTC_USERNAME")
    args.password = _coalesce_arg(args.password, "UTC_PASSWORD")

    configure_strategy_logging(Path(args.log_dir), logger=LOG)
    write_run_metadata(Path(args.log_dir), args=vars(args), logger=LOG)
    
    try:
        asyncio.run(run_bot(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
