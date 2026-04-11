"""
ETF-led A stock predictor bot.

Alpha: ETF price-discovers faster than A (corr=0.63 at 0.5s lag).
When ETF moves and A hasn't caught up, take directional A position.

Signal:
    etf_change  = etf_mid(now) - etf_mid(now - lookback)
    predicted_a = a_beta_to_etf * etf_change
    actual_a    = a_mid(now) - a_mid(now - lookback)
    lag         = predicted_a - actual_a

    lag > threshold  →  BUY A  (ETF went up, A will follow)
    lag < -threshold →  SELL A (ETF went down, A will follow)

Exit: lag converges, adverse stop, take profit, time stop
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
from typing import Optional

CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from case1_action_engine import ActionType, SingleSymbolTakerExecutor, StrategyAction, TakerExecutionConfig
from case1_logging import configure_strategy_logging, write_run_metadata
from case1_live_tools import NotebookXChangeClient, load_env_file


LOG = logging.getLogger("etf_led_a")


@dataclass
class BotConfig:
    order_size: int = 1
    max_position: int = 10
    force_market_orders: bool = False

    # ETF-to-A signal parameters
    lookback_seconds: float = 3.0          # how far back to measure ETF change
    a_beta_to_etf: float = 0.334           # A ≈ 1/3 of ETF
    entry_lag_threshold: float = 25.0      # min |lag| in ticks to enter
    exit_lag_threshold: float = 5.0        # |lag| to exit (lag closed)
    lag_per_extra_unit: float = 5.0        # extra ticks per additional unit

    # Hold/exit parameters
    min_hold_seconds: float = 0.30
    base_hold_seconds: float = 2.0
    hold_seconds_per_lag_tick: float = 0.15
    hold_lag_cap: float = 50.0
    max_hold_seconds: float = 8.0
    adverse_move_ticks: float = 15.0
    take_profit_ticks: float = 25.0

    # Quality gates
    max_a_spread: int = 8
    max_etf_spread: int = 12
    max_a_age_seconds: float = 1.0
    max_etf_age_seconds: float = 1.0

    # Execution
    stale_order_seconds: float = 0.75
    min_trade_cooldown_seconds: float = 0.40
    refresh_interval_seconds: float = 0.20
    status_interval_seconds: float = 5.0

    # Cooldowns
    earnings_cooldown_seconds: float = 2.0
    news_cooldown_seconds: float = 1.5
    resolution_cooldown_seconds: float = 5.0

    def execution_config(self) -> TakerExecutionConfig:
        return TakerExecutionConfig(
            order_size=self.order_size,
            max_position=self.max_position,
            stale_order_seconds=self.stale_order_seconds,
            min_trade_cooldown_seconds=self.min_trade_cooldown_seconds,
            flatten_full_exit=True,
            force_market_orders=self.force_market_orders,
        )


class EtfLedABot(NotebookXChangeClient):
    SYMBOL_A = "A"
    SYMBOL_ETF = "ETF"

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

        self.executor = SingleSymbolTakerExecutor(
            self, self.SYMBOL_A, config.execution_config(), LOG, dry_run=dry_run
        )

        # State history: deque of (mono_time, etf_mid, a_mid)
        self.state_history: deque[tuple[float, float, float]] = deque(maxlen=5000)
        self.latest_mids: dict[str, Optional[float]] = {
            self.SYMBOL_A: None,
            self.SYMBOL_ETF: None,
        }
        self.latest_bids: dict[str, Optional[float]] = {
            self.SYMBOL_A: None,
            self.SYMBOL_ETF: None,
        }
        self.latest_asks: dict[str, Optional[float]] = {
            self.SYMBOL_A: None,
            self.SYMBOL_ETF: None,
        }
        self.mid_update_time: dict[str, float] = {s: float("-inf") for s in self.latest_mids}

        # Cooldown
        self.suspend_until: float = float("-inf")

        # Tracking
        self.entry_lag: Optional[float] = None
        self.entry_a_mid: Optional[float] = None

    def _update_tob(self, symbol: str, bid: Optional[float], ask: Optional[float], mid: Optional[float]) -> None:
        now = time.monotonic()
        if symbol in self.latest_mids:
            self.latest_bids[symbol] = bid
            self.latest_asks[symbol] = ask
            self.latest_mids[symbol] = mid
            self.mid_update_time[symbol] = now

        if symbol in (self.SYMBOL_A, self.SYMBOL_ETF):
            etf_mid = self.latest_mids.get(self.SYMBOL_ETF)
            a_mid = self.latest_mids.get(self.SYMBOL_A)
            if etf_mid is not None and a_mid is not None:
                if self.state_history and now - self.state_history[-1][0] < 0.05:
                    self.state_history[-1] = (now, float(etf_mid), float(a_mid))
                else:
                    self.state_history.append((now, float(etf_mid), float(a_mid)))

    def _state_at_or_before(self, target_t: float) -> Optional[tuple[float, float, float]]:
        for sample in reversed(self.state_history):
            if sample[0] <= target_t:
                return sample
        return None

    def _compute_signal(self) -> Optional[dict[str, float]]:
        now = time.monotonic()

        a_mid = self.latest_mids.get(self.SYMBOL_A)
        etf_mid = self.latest_mids.get(self.SYMBOL_ETF)
        a_bid = self.latest_bids.get(self.SYMBOL_A)
        a_ask = self.latest_asks.get(self.SYMBOL_A)

        if a_mid is None or etf_mid is None or a_bid is None or a_ask is None:
            return None

        # Spread gate
        a_spread = float(a_ask) - float(a_bid)
        if a_spread > self.config.max_a_spread:
            return None

        etf_bid = self.latest_bids.get(self.SYMBOL_ETF)
        etf_ask = self.latest_asks.get(self.SYMBOL_ETF)
        if etf_bid is not None and etf_ask is not None:
            etf_spread = float(etf_ask) - float(etf_bid)
            if etf_spread > self.config.max_etf_spread:
                return None

        # Freshness gate
        a_age = now - self.mid_update_time.get(self.SYMBOL_A, float("-inf"))
        etf_age = now - self.mid_update_time.get(self.SYMBOL_ETF, float("-inf"))
        if a_age > self.config.max_a_age_seconds or etf_age > self.config.max_etf_age_seconds:
            return None

        # Get anchor state
        anchor = self._state_at_or_before(now - self.config.lookback_seconds)
        if anchor is None:
            return None

        _t0, etf0, a0 = anchor
        etf_change = float(etf_mid) - etf0
        a_change = float(a_mid) - a0
        predicted_a_change = self.config.a_beta_to_etf * etf_change
        lag = predicted_a_change - a_change

        return {
            "etf_change": etf_change,
            "a_change": a_change,
            "predicted_a_change": predicted_a_change,
            "lag": lag,
            "a_mid": float(a_mid),
            "etf_mid": float(etf_mid),
            "a_spread": a_spread,
        }

    def _target_position(self, signal: dict[str, float]) -> int:
        lag = signal["lag"]
        abs_lag = abs(lag)
        if abs_lag < self.config.entry_lag_threshold:
            return 0

        units = 1
        if self.config.max_position > 1 and self.config.lag_per_extra_unit > 0:
            extra = abs_lag - self.config.entry_lag_threshold
            units += int(max(0.0, extra) // self.config.lag_per_extra_unit)
        units = min(self.config.max_position, units)
        return units if lag > 0 else -units

    def _hold_limit(self) -> float:
        if self.entry_lag is None:
            return self.config.max_hold_seconds
        lag_for_sizing = min(abs(self.entry_lag), self.config.hold_lag_cap)
        hold = self.config.base_hold_seconds + self.config.hold_seconds_per_lag_tick * lag_for_sizing
        return max(self.config.min_hold_seconds, min(self.config.max_hold_seconds, hold))

    def _decide(self) -> StrategyAction:
        now = time.monotonic()
        position = self.executor.effective_position()
        signal = self._compute_signal()

        if now < self.suspend_until:
            if position != 0:
                return StrategyAction(kind=ActionType.HOLD, symbol=self.SYMBOL_A, reason="suspended")
            return StrategyAction(kind=ActionType.HOLD, symbol=self.SYMBOL_A, reason="suspended_flat")

        # ── Position open: check exits ──
        if position != 0:
            hold_time = self.executor.position_opened_at
            hold_elapsed = (now - hold_time) if hold_time is not None else 0
            hold_limit = self._hold_limit()

            a_mid = self.latest_mids.get(self.SYMBOL_A)
            post_entry_move = None
            if a_mid is not None and self.entry_a_mid is not None:
                if position > 0:
                    post_entry_move = float(a_mid) - self.entry_a_mid
                else:
                    post_entry_move = self.entry_a_mid - float(a_mid)

            # 1. Lag closed
            if signal is not None:
                current_lag = signal["lag"]
                if position > 0 and current_lag <= self.config.exit_lag_threshold:
                    return StrategyAction(
                        kind=ActionType.EXIT, symbol=self.SYMBOL_A,
                        reason=f"lag_closed lag={current_lag:.1f}",
                        metadata=signal,
                    )
                if position < 0 and current_lag >= -self.config.exit_lag_threshold:
                    return StrategyAction(
                        kind=ActionType.EXIT, symbol=self.SYMBOL_A,
                        reason=f"lag_closed lag={current_lag:.1f}",
                        metadata=signal,
                    )

            # 2. Adverse stop
            if (
                hold_elapsed >= self.config.min_hold_seconds
                and post_entry_move is not None
                and post_entry_move <= -self.config.adverse_move_ticks
            ):
                return StrategyAction(
                    kind=ActionType.EXIT, symbol=self.SYMBOL_A,
                    reason=f"adverse_stop move={post_entry_move:.1f}",
                )

            # 3. Take profit
            if (
                hold_elapsed >= self.config.min_hold_seconds
                and post_entry_move is not None
                and post_entry_move >= self.config.take_profit_ticks
            ):
                return StrategyAction(
                    kind=ActionType.EXIT, symbol=self.SYMBOL_A,
                    reason=f"take_profit move={post_entry_move:.1f}",
                )

            # 4. Time stop
            if hold_elapsed >= hold_limit:
                return StrategyAction(
                    kind=ActionType.EXIT, symbol=self.SYMBOL_A,
                    reason=f"time_stop hold={hold_elapsed:.1f}s limit={hold_limit:.1f}s",
                )

            return StrategyAction(kind=ActionType.HOLD, symbol=self.SYMBOL_A, reason="hold")

        # ── Flat: consider entry ──
        if signal is None:
            return StrategyAction(kind=ActionType.HOLD, symbol=self.SYMBOL_A, reason="no_signal")

        target = self._target_position(signal)
        if target == 0:
            return StrategyAction(kind=ActionType.HOLD, symbol=self.SYMBOL_A, reason="lag_too_small")

        # Record entry state
        self.entry_lag = signal["lag"]
        self.entry_a_mid = signal["a_mid"]

        if target > 0:
            return StrategyAction(
                kind=ActionType.ENTER_LONG, symbol=self.SYMBOL_A,
                reason=f"etf_lag lag={signal['lag']:.1f}",
                qty=abs(target),
                metadata=signal,
            )
        return StrategyAction(
            kind=ActionType.ENTER_SHORT, symbol=self.SYMBOL_A,
            reason=f"etf_lag lag={signal['lag']:.1f}",
            qty=abs(target),
            metadata=signal,
        )

    async def run(self) -> None:
        LOG.info("EtfLedABot starting (lookback=%.1fs, entry_lag=%.1f, beta=%.3f, dry=%s)",
                 self.config.lookback_seconds, self.config.entry_lag_threshold,
                 self.config.a_beta_to_etf, self.dry_run)

        await self.connect()
        LOG.info("Connected")

        last_status = time.monotonic()

        async for event_type, event_data in self.stream_events():
            if self.shutting_down:
                break

            now = time.monotonic()

            if event_type == "top_of_book":
                sym = event_data.get("symbol", "")
                bid = event_data.get("best_bid_px")
                ask = event_data.get("best_ask_px")
                mid = event_data.get("mid_px")
                self._update_tob(sym, bid, ask, mid)

            elif event_type == "news":
                nr = event_data.get("news_release", {})
                kind = nr.get("kind", "")
                nd = nr.get("new_data", {}) or {}
                if kind == "structured":
                    subtype = nd.get("structured_subtype", "")
                    if subtype == "earnings":
                        sym = nr.get("symbol")
                        if sym in (self.SYMBOL_A, None):
                            self.suspend_until = max(self.suspend_until, now + self.config.earnings_cooldown_seconds)
                            LOG.info("Earnings cooldown for A: suspend until +%.1fs", self.config.earnings_cooldown_seconds)
                    elif subtype == "cpi_print":
                        self.suspend_until = max(self.suspend_until, now + self.config.news_cooldown_seconds)
                elif kind == "unstructured":
                    self.suspend_until = max(self.suspend_until, now + self.config.news_cooldown_seconds)

            elif event_type == "market_resolved":
                self.suspend_until = max(self.suspend_until, now + self.config.resolution_cooldown_seconds)
                LOG.info("Market resolved, suspend until +%.1fs", self.config.resolution_cooldown_seconds)

            # Throttle decision cycle
            if now - getattr(self, "_last_decide", 0) < self.config.refresh_interval_seconds:
                continue
            self._last_decide = now

            action = self._decide()
            await self.executor.apply_action(action, now)

            # Status log
            if now - last_status >= self.config.status_interval_seconds:
                last_status = now
                pos = self.executor.effective_position()
                rpnl = self.executor.realized_pnl_ticks
                signal = self._compute_signal()
                lag_str = f"{signal['lag']:+.1f}" if signal else "N/A"
                LOG.info(
                    "STATUS pos=%d rpnl=%.0f lag=%s closed=%d",
                    pos, rpnl, lag_str, self.executor.closed_trade_count,
                )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ETF-led A stock predictor bot")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--host", default=None)
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--log-dir", default="logs/etf-led-a")
    parser.add_argument("--duration", type=float, default=0.0)
    parser.add_argument("--dry-run", action="store_true")

    parser.add_argument("--force-market-orders", action="store_true")
    parser.add_argument("--order-size", type=int, default=1)
    parser.add_argument("--max-position", type=int, default=10)
    parser.add_argument("--lookback-seconds", type=float, default=3.0)
    parser.add_argument("--a-beta-to-etf", type=float, default=0.334)
    parser.add_argument("--entry-lag-threshold", type=float, default=25.0)
    parser.add_argument("--exit-lag-threshold", type=float, default=5.0)
    parser.add_argument("--lag-per-extra-unit", type=float, default=5.0)
    parser.add_argument("--min-hold-seconds", type=float, default=0.30)
    parser.add_argument("--base-hold-seconds", type=float, default=2.0)
    parser.add_argument("--hold-seconds-per-lag-tick", type=float, default=0.15)
    parser.add_argument("--max-hold-seconds", type=float, default=8.0)
    parser.add_argument("--adverse-move-ticks", type=float, default=15.0)
    parser.add_argument("--take-profit-ticks", type=float, default=25.0)
    parser.add_argument("--max-a-spread", type=int, default=8)
    parser.add_argument("--max-etf-spread", type=int, default=12)
    parser.add_argument("--refresh-interval-seconds", type=float, default=0.20)
    parser.add_argument("--status-interval-seconds", type=float, default=5.0)

    return parser.parse_args()

def _coalesce_arg(value: Optional[str], env_key: str) -> Optional[str]:
    if value is not None:
        return value
    import os

    return os.environ.get(env_key)
    
async def run_bot(args: argparse.Namespace) -> None:
    log_dir = Path(args.log_dir)
    config = BotConfig(
        order_size=args.order_size,
        max_position=args.max_position,
        force_market_orders=args.force_market_orders,
        lookback_seconds=args.lookback_seconds,
        a_beta_to_etf=args.a_beta_to_etf,
        entry_lag_threshold=args.entry_lag_threshold,
        exit_lag_threshold=args.exit_lag_threshold,
        lag_per_extra_unit=args.lag_per_extra_unit,
        min_hold_seconds=args.min_hold_seconds,
        base_hold_seconds=args.base_hold_seconds,
        hold_seconds_per_lag_tick=args.hold_seconds_per_lag_tick,
        max_hold_seconds=args.max_hold_seconds,
        adverse_move_ticks=args.adverse_move_ticks,
        take_profit_ticks=args.take_profit_ticks,
        max_a_spread=args.max_a_spread,
        max_etf_spread=args.max_etf_spread,
        refresh_interval_seconds=args.refresh_interval_seconds,
        status_interval_seconds=args.status_interval_seconds,
    )

    bot = EtfLedABot(args.host, args.username, args.password, log_dir, config, dry_run=args.dry_run)

    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, lambda: setattr(bot, "shutting_down", True))

    try:
        await bot.run()
    finally:
        LOG.info("Shutting down. Final PnL: %.0f ticks, %d closed trades",
                 bot.executor.realized_pnl_ticks, bot.executor.closed_trade_count)


def main() -> None:
    args = parse_args()
    load_env_file(args.env_file)
    args.host = _coalesce_arg(args.host, "UTC_HOST")
    args.username = _coalesce_arg(args.username, "UTC_USERNAME")
    args.password = _coalesce_arg(args.password, "UTC_PASSWORD")

    if not (args.host and args.username and args.password):
        print("Missing connectivity params (host/username/password). Set in .env or use CLI flags.")
        sys.exit(1)

    configure_strategy_logging(Path(args.log_dir), logger=LOG)
    write_run_metadata(Path(args.log_dir), argv=sys.argv, args=vars(args), logger=LOG)

    try:
        asyncio.run(run_bot(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
