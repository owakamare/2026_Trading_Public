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
from typing import Optional

CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from case1_action_engine import ActionType, SingleSymbolTakerExecutor, StrategyAction, TakerExecutionConfig
from case1_logging import configure_strategy_logging, write_run_metadata
from case1_live_tools import NotebookXChangeClient, load_env_file


LOG = logging.getLogger("rates_led_c")


@dataclass
class BotConfig:
    order_size: int = 1
    max_position: int = 1
    force_market_orders: bool = False
    shock_lookback_seconds: float = 2.0
    news_window_seconds: float = 4.0
    earnings_cooldown_seconds: float = 6.0
    min_rate_change_with_news_bps: float = 0.5
    min_rate_change_without_news_bps: float = 1.25
    c_beta_per_rate_bps: float = -3.3
    entry_lag_with_news: float = 6.0
    entry_lag_without_news: float = 10.0
    entry_lag_per_extra_unit: float = 4.0
    exit_lag_abs: float = 2.5
    min_hold_seconds: float = 0.75
    base_hold_seconds: float = 2.0
    hold_seconds_per_entry_lag: float = 0.35
    hold_lag_cap: float = 20.0
    max_hold_seconds: float = 6.0
    adverse_move_ticks: float = 4.0
    take_profit_ticks: float = 10.0
    min_trade_cooldown_seconds: float = 1.5
    max_c_spread: int = 14
    stale_order_seconds: float = 1.0
    refresh_interval_seconds: float = 0.5
    status_interval_seconds: float = 5.0

    def execution_config(self) -> TakerExecutionConfig:
        return TakerExecutionConfig(
            order_size=self.order_size,
            max_position=self.max_position,
            stale_order_seconds=self.stale_order_seconds,
            min_trade_cooldown_seconds=self.min_trade_cooldown_seconds,
            flatten_full_exit=True,
            force_market_orders=self.force_market_orders,
        )


class RatesLedCBot(NotebookXChangeClient):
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

        self.latest_rates: dict[str, Optional[float]] = {"R_CUT": None, "R_HOLD": None, "R_HIKE": None}
        self.state_history: deque[tuple[float, float, float]] = deque(maxlen=5000)
        self.last_macro_news_time: float = float("-inf")
        self.suspend_until: float = float("-inf")
        self.executor = SingleSymbolTakerExecutor(
            self,
            "C",
            config.execution_config(),
            LOG,
            dry_run=dry_run,
        )

    def _rate_state_bps(self) -> Optional[float]:
        cut = self.latest_rates["R_CUT"]
        hike = self.latest_rates["R_HIKE"]
        if cut is None or hike is None:
            return None
        return 25.0 * ((hike - cut) / 1000.0)

    def _c_best_prices(self) -> tuple[Optional[int], Optional[int], Optional[float]]:
        tob = self._top_of_book("C")
        return tob["best_bid_px"], tob["best_ask_px"], tob["mid_px"]

    def _append_state_sample(self, now: float) -> None:
        rate_bps = self._rate_state_bps()
        _bid, _ask, c_mid = self._c_best_prices()
        if rate_bps is None or c_mid is None:
            return
        if self.state_history and now - self.state_history[-1][0] < 0.05:
            self.state_history[-1] = (now, rate_bps, c_mid)
        else:
            self.state_history.append((now, rate_bps, c_mid))

    def _state_at_or_before(self, target_t: float) -> Optional[tuple[float, float, float]]:
        for sample in reversed(self.state_history):
            if sample[0] <= target_t:
                return sample
        return None

    def _current_signal(self, now: float) -> Optional[dict[str, float | str]]:
        current_rate = self._rate_state_bps()
        bid, ask, c_mid = self._c_best_prices()
        if current_rate is None or c_mid is None or bid is None or ask is None:
            return None
        if ask <= bid or (ask - bid) > self.config.max_c_spread:
            return None

        anchor = self._state_at_or_before(now - self.config.shock_lookback_seconds)
        if anchor is None:
            return None

        _t0, rate0, c0 = anchor
        rate_change = current_rate - rate0
        c_change = c_mid - c0
        predicted_c_change = self.config.c_beta_per_rate_bps * rate_change
        lag = predicted_c_change - c_change
        recent_macro_news = (now - self.last_macro_news_time) <= self.config.news_window_seconds
        min_rate_change = (
            self.config.min_rate_change_with_news_bps if recent_macro_news else self.config.min_rate_change_without_news_bps
        )
        entry_lag = self.config.entry_lag_with_news if recent_macro_news else self.config.entry_lag_without_news

        if abs(rate_change) < min_rate_change:
            return None

        if lag >= entry_lag:
            return {
                "side": "buy",
                "rate_change": rate_change,
                "c_change": c_change,
                "predicted_c_change": predicted_c_change,
                "lag": lag,
                "recent_macro_news": float(recent_macro_news),
                "c_mid": c_mid,
            }
        if lag <= -entry_lag:
            return {
                "side": "sell",
                "rate_change": rate_change,
                "c_change": c_change,
                "predicted_c_change": predicted_c_change,
                "lag": lag,
                "recent_macro_news": float(recent_macro_news),
                "c_mid": c_mid,
            }
        return None

    def _position_hold_limit(self) -> float:
        entry_lag = self.executor.entry_lag
        if entry_lag is None:
            return self.config.max_hold_seconds
        lag_for_sizing = min(abs(entry_lag), self.config.hold_lag_cap)
        hold_limit = self.config.base_hold_seconds + self.config.hold_seconds_per_entry_lag * lag_for_sizing
        return max(self.config.min_hold_seconds, min(self.config.max_hold_seconds, hold_limit))

    def _signal_target_position(self, signal: dict[str, float | str]) -> int:
        if signal["side"] not in {"buy", "sell"}:
            return 0
        recent_macro_news = bool(signal.get("recent_macro_news", 0.0))
        entry_lag = self.config.entry_lag_with_news if recent_macro_news else self.config.entry_lag_without_news
        extra_step = self.config.entry_lag_per_extra_unit
        lag_abs = abs(float(signal["lag"]))
        target_abs = 1
        if self.config.max_position > 1 and extra_step > 0:
            target_abs += int(max(0.0, lag_abs - entry_lag) // extra_step)
        target_abs = min(self.config.max_position, target_abs)
        return target_abs if signal["side"] == "buy" else -target_abs

    def _strategy_action(self, now: float) -> Optional[StrategyAction]:
        position = self.executor.current_position
        signal = self._current_signal(now)
        hold_time = self.executor.hold_time(now)
        _bid, _ask, c_mid = self._c_best_prices()
        net_unrealized_ticks = self.executor.unrealized_ticks(c_mid)
        post_entry_move_ticks = self.executor.post_entry_move_ticks(c_mid)
        hold_limit = self._position_hold_limit()

        target_position = 0
        if now >= self.suspend_until and signal is not None:
            target_position = self._signal_target_position(signal)

        if position == 0:
            if target_position == 0:
                return None
            target_qty = abs(target_position)
            metadata = dict(signal)
            metadata["target_position"] = target_position
            metadata["target_qty"] = target_qty
            return StrategyAction(
                kind=ActionType.ENTER_LONG if signal["side"] == "buy" else ActionType.ENTER_SHORT,
                symbol="C",
                reason="rates_lag",
                qty=target_qty,
                metadata=metadata,
            )

        should_exit = False
        reason = ""
        lag_value = 0.0
        meta: dict[str, float | str] = {
            "hold_time": -1.0 if hold_time is None else hold_time,
            "hold_limit": hold_limit,
        }
        if net_unrealized_ticks is not None:
            meta["net_unrealized_ticks"] = net_unrealized_ticks
        if post_entry_move_ticks is not None:
            meta["post_entry_move_ticks"] = post_entry_move_ticks
        if signal is not None:
            lag_value = float(signal["lag"])
            meta.update(dict(signal))
            if position > 0 and lag_value <= self.config.exit_lag_abs:
                should_exit = True
                reason = f"lag_closed lag={lag_value:.2f}"
            elif position < 0 and lag_value >= -self.config.exit_lag_abs:
                should_exit = True
                reason = f"lag_closed lag={lag_value:.2f}"
        if (
            not should_exit
            and hold_time is not None
            and hold_time >= self.config.min_hold_seconds
            and post_entry_move_ticks is not None
            and post_entry_move_ticks <= -self.config.adverse_move_ticks
        ):
            should_exit = True
            reason = f"adverse_stop move={post_entry_move_ticks:.2f}"
        if (
            not should_exit
            and hold_time is not None
            and hold_time >= self.config.min_hold_seconds
            and net_unrealized_ticks is not None
            and net_unrealized_ticks >= self.config.take_profit_ticks
        ):
            should_exit = True
            reason = f"take_profit net={net_unrealized_ticks:.2f}"
        if not should_exit and hold_time is not None and hold_time >= hold_limit:
            should_exit = True
            reason = f"time_stop hold={hold_time:.2f} limit={hold_limit:.2f}"
        if not should_exit:
            if target_position != 0 and position * target_position > 0 and abs(target_position) > abs(position):
                add_qty = abs(target_position) - abs(position)
                metadata = dict(signal) if signal is not None else {}
                metadata["target_position"] = target_position
                metadata["target_qty"] = add_qty
                return StrategyAction(
                    kind=ActionType.ENTER_LONG if target_position > 0 else ActionType.ENTER_SHORT,
                    symbol="C",
                    reason="rates_lag_scale_in",
                    qty=add_qty,
                    metadata=metadata,
                )
            return None
        meta["lag"] = lag_value
        return StrategyAction(
            kind=ActionType.EXIT,
            symbol="C",
            reason=reason,
            metadata=meta,
        )

    async def _step(self, now: Optional[float] = None) -> None:
        if self.shutting_down:
            return
        now = time.monotonic() if now is None else now
        self._append_state_sample(now)
        await self.executor.step(self._strategy_action(now), now=now)

    async def bot_handle_book_update(self, symbol: str) -> None:
        await super().bot_handle_book_update(symbol)
        if symbol in self.latest_rates:
            mid = self._top_of_book(symbol).get("mid_px")
            if mid is not None:
                self.latest_rates[symbol] = float(mid)
        if symbol in {"C", "R_CUT", "R_HIKE", "R_HOLD"}:
            await self._step()

    async def bot_handle_news(self, news_release: dict):
        await super().bot_handle_news(news_release)
        now = time.monotonic()
        if news_release.get("kind") == "structured":
            subtype = news_release.get("new_data", {}).get("structured_subtype")
            if subtype == "cpi_print":
                self.last_macro_news_time = now
            elif subtype == "earnings":
                self.suspend_until = max(self.suspend_until, now + self.config.earnings_cooldown_seconds)
        else:
            msg_type = news_release.get("new_data", {}).get("type")
            content = (news_release.get("new_data", {}).get("content") or "").lower()
            if msg_type == "FedSpeak" or "fed" in content:
                self.last_macro_news_time = now

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int):
        await super().bot_handle_order_fill(order_id, qty, price)
        self.executor.on_fill(order_id, qty, price)
        await self._step()

    async def bot_handle_cancel_response(self, order_id: str, success: bool, error: Optional[str]) -> None:
        await super().bot_handle_cancel_response(order_id, success, error)
        self.executor.on_cancel_response(order_id, success, error)

    async def bot_handle_order_rejected(self, order_id: str, reason: str) -> None:
        await super().bot_handle_order_rejected(order_id, reason)
        self.executor.on_order_rejected(order_id, reason)

    async def status_loop(self) -> None:
        while True:
            _bid, _ask, mid = self._c_best_prices()
            rate_bps = self._rate_state_bps()
            signal = self._current_signal(time.monotonic())
            action = self._strategy_action(time.monotonic())
            snap = self.snapshot()
            bot_realized = self.executor.realized_pnl_ticks
            bot_pnl = self.executor.marked_pnl_ticks(mid)
            LOG.info(
                "status pnl=%.2f bot_pnl=%.2f bot_realized=%.2f cash=%s c_pos=%s c_mid=%s rate_bps=%s signal=%s action=%s open_orders=%d",
                snap["estimated_pnl"],
                bot_pnl,
                bot_realized,
                snap["cash"],
                self.executor.current_position,
                mid,
                None if rate_bps is None else round(rate_bps, 3),
                None if signal is None else {
                    "side": signal["side"],
                    "lag": round(float(signal["lag"]), 2),
                    "rate_change": round(float(signal["rate_change"]), 2),
                },
                None if action is None else {
                    "kind": action.kind.value,
                    "reason": action.reason,
                },
                len(snap["open_orders"]),
            )
            await asyncio.sleep(self.config.status_interval_seconds)

    async def refresh_loop(self) -> None:
        while True:
            await self._step()
            await asyncio.sleep(self.config.refresh_interval_seconds)

    async def shutdown(self) -> None:
        self.shutting_down = True
        with contextlib.suppress(Exception):
            await self.executor.cancel_all()
        await asyncio.sleep(0.25)
        with contextlib.suppress(Exception):
            await self.executor.cancel_all()


async def run_bot(args: argparse.Namespace) -> None:
    load_env_file(args.env_file)
    if not (args.host and args.username and args.password):
        raise SystemExit("Missing host/username/password. Use .env or CLI flags.")

    config = BotConfig(
        order_size=args.order_size,
        max_position=args.max_position,
        force_market_orders=args.force_market_orders,
        shock_lookback_seconds=args.shock_lookback_seconds,
        news_window_seconds=args.news_window_seconds,
        earnings_cooldown_seconds=args.earnings_cooldown_seconds,
        min_rate_change_with_news_bps=args.min_rate_change_with_news_bps,
        min_rate_change_without_news_bps=args.min_rate_change_without_news_bps,
        c_beta_per_rate_bps=args.c_beta_per_rate_bps,
        entry_lag_with_news=args.entry_lag_with_news,
        entry_lag_without_news=args.entry_lag_without_news,
        entry_lag_per_extra_unit=args.entry_lag_per_extra_unit,
        exit_lag_abs=args.exit_lag_abs,
        min_hold_seconds=args.min_hold_seconds,
        base_hold_seconds=args.base_hold_seconds,
        hold_seconds_per_entry_lag=args.hold_seconds_per_entry_lag,
        hold_lag_cap=args.hold_lag_cap,
        max_hold_seconds=args.max_hold_seconds,
        adverse_move_ticks=args.adverse_move_ticks,
        take_profit_ticks=args.take_profit_ticks,
        min_trade_cooldown_seconds=args.min_trade_cooldown_seconds,
        max_c_spread=args.max_c_spread,
        stale_order_seconds=args.stale_order_seconds,
        refresh_interval_seconds=args.refresh_interval_seconds,
        status_interval_seconds=args.status_interval_seconds,
    )

    bot = RatesLedCBot(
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

    while not bot.connected and not stop_event.is_set():
        if connect_task.done():
            connect_task.result()
        if deadline and time.monotonic() >= deadline:
            stop_event.set()
            break
        await asyncio.sleep(0.1)

    if not bot.connected:
        raise SystemExit("Bot failed to authenticate.")

    bot.executor.note_existing_position(time.monotonic())
    inherited_orders = [
        order_id for order_id, order_info in bot.open_orders.items() if order_info[0].symbol == "C"
    ]
    if inherited_orders:
        LOG.warning("Starting with inherited C open orders=%s", inherited_orders)

    LOG.info("Connected. dry_run=%s", args.dry_run)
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


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Rates-led C-only bot for UTC Case 1")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--host", default=None)
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--log-dir", default="logs/rates-led-c")
    parser.add_argument("--duration", type=float, default=0.0, help="0 means run until Ctrl+C")
    parser.add_argument("--dry-run", action="store_true")

    parser.add_argument("--order-size", type=int, default=1)
    parser.add_argument("--max-position", type=int, default=1)
    parser.add_argument("--force-market-orders", action="store_true")
    parser.add_argument("--shock-lookback-seconds", type=float, default=2.0)
    parser.add_argument("--news-window-seconds", type=float, default=4.0)
    parser.add_argument("--earnings-cooldown-seconds", type=float, default=6.0)
    parser.add_argument("--min-rate-change-with-news-bps", type=float, default=0.5)
    parser.add_argument("--min-rate-change-without-news-bps", type=float, default=1.25)
    parser.add_argument("--c-beta-per-rate-bps", type=float, default=-3.3)
    parser.add_argument("--entry-lag-with-news", type=float, default=6.0)
    parser.add_argument("--entry-lag-without-news", type=float, default=10.0)
    parser.add_argument("--entry-lag-per-extra-unit", type=float, default=4.0)
    parser.add_argument("--exit-lag-abs", type=float, default=2.5)
    parser.add_argument("--min-hold-seconds", type=float, default=0.75)
    parser.add_argument("--base-hold-seconds", type=float, default=2.0)
    parser.add_argument("--hold-seconds-per-entry-lag", type=float, default=0.35)
    parser.add_argument("--hold-lag-cap", type=float, default=20.0)
    parser.add_argument("--max-hold-seconds", type=float, default=6.0)
    parser.add_argument("--adverse-move-ticks", type=float, default=4.0)
    parser.add_argument("--take-profit-ticks", type=float, default=10.0)
    parser.add_argument("--min-trade-cooldown-seconds", type=float, default=1.5)
    parser.add_argument("--max-c-spread", type=int, default=14)
    parser.add_argument("--stale-order-seconds", type=float, default=1.0)
    parser.add_argument("--refresh-interval-seconds", type=float, default=0.5)
    parser.add_argument("--status-interval-seconds", type=float, default=5.0)
    return parser.parse_args()


def _coalesce_arg(value: Optional[str], env_key: str) -> Optional[str]:
    return value if value is not None else __import__("os").environ.get(env_key)


def main() -> None:
    args = parse_args()
    load_env_file(args.env_file)
    args.host = _coalesce_arg(args.host, "UTC_HOST")
    args.username = _coalesce_arg(args.username, "UTC_USERNAME")
    args.password = _coalesce_arg(args.password, "UTC_PASSWORD")
    configure_strategy_logging(Path(args.log_dir), logger=LOG)
    write_run_metadata(Path(args.log_dir), args=vars(args), logger=LOG)
    asyncio.run(run_bot(args))


if __name__ == "__main__":
    main()
