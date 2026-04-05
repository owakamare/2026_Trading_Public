from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time
from pathlib import Path
from typing import Any, Optional

from case1_action_engine import SingleSymbolTakerExecutor, StrategyAction
from case1_live_tools import NotebookXChangeClient


class SingleSymbolStrategyBase:
    symbol: str
    watched_symbols: frozenset[str]

    def __init__(self, config) -> None:
        self.config = config
        self.client: Optional[NotebookXChangeClient] = None
        self.executor: Optional[SingleSymbolTakerExecutor] = None
        self.logger: Optional[logging.Logger] = None

    def execution_config(self):
        return self.config.execution_config()

    def bind(
        self,
        client: NotebookXChangeClient,
        executor: SingleSymbolTakerExecutor,
        logger: logging.Logger,
    ) -> None:
        self.client = client
        self.executor = executor
        self.logger = logger

    def on_book_update(self, symbol: str, now: float) -> None:
        return None

    def on_news(self, news_release: dict, now: float) -> None:
        return None

    def on_fill(self, order_id: str, qty: int, price: int, now: float) -> None:
        return None

    def on_cancel_response(self, order_id: str, success: bool, error: Optional[str], now: float) -> None:
        return None

    def on_order_rejected(self, order_id: str, reason: str, now: float) -> None:
        return None

    def build_action(self, now: float) -> Optional[StrategyAction]:
        raise NotImplementedError

    def status_fields(self, now: float) -> dict[str, Any]:
        return {}


class SingleSymbolStrategyBot(NotebookXChangeClient):
    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        log_dir: Path,
        strategy: SingleSymbolStrategyBase,
        logger: logging.Logger,
        *,
        dry_run: bool = False,
    ) -> None:
        super().__init__(host, username, password, log_dir)
        self.strategy = strategy
        self.logger = logger
        self.dry_run = dry_run
        self.shutting_down = False
        self.executor = SingleSymbolTakerExecutor(
            self,
            strategy.symbol,
            strategy.execution_config(),
            logger,
            dry_run=dry_run,
        )
        self.strategy.bind(self, self.executor, logger)

    async def _step(self, now: Optional[float] = None) -> None:
        if self.shutting_down:
            return
        now = time.monotonic() if now is None else now
        await self.executor.step(self.strategy.build_action(now), now=now)

    async def bot_handle_book_update(self, symbol: str) -> None:
        await super().bot_handle_book_update(symbol)
        now = time.monotonic()
        self.strategy.on_book_update(symbol, now)
        if symbol in self.strategy.watched_symbols:
            await self._step(now)

    async def bot_handle_news(self, news_release: dict):
        await super().bot_handle_news(news_release)
        self.strategy.on_news(news_release, time.monotonic())

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int):
        await super().bot_handle_order_fill(order_id, qty, price)
        self.executor.on_fill(order_id, qty, price)
        self.strategy.on_fill(order_id, qty, price, time.monotonic())
        await self._step()

    async def bot_handle_cancel_response(self, order_id: str, success: bool, error: Optional[str]) -> None:
        await super().bot_handle_cancel_response(order_id, success, error)
        self.executor.on_cancel_response(order_id, success, error)
        self.strategy.on_cancel_response(order_id, success, error, time.monotonic())

    async def bot_handle_order_rejected(self, order_id: str, reason: str) -> None:
        await super().bot_handle_order_rejected(order_id, reason)
        self.executor.on_order_rejected(order_id, reason)
        self.strategy.on_order_rejected(order_id, reason, time.monotonic())

    async def status_loop(self) -> None:
        while True:
            now = time.monotonic()
            snap = self.snapshot()
            fields = self.strategy.status_fields(now)
            parts = [
                f"pnl={snap['estimated_pnl']:.2f}",
                f"cash={snap['cash']}",
                f"{self.strategy.symbol.lower()}_pos={self.executor.current_position}",
            ]
            parts.extend(f"{key}={value}" for key, value in fields.items())
            parts.append(f"open_orders={len(snap['open_orders'])}")
            self.logger.info("status %s", " ".join(parts))
            await asyncio.sleep(self.strategy.config.status_interval_seconds)

    async def refresh_loop(self) -> None:
        while True:
            await self._step()
            await asyncio.sleep(self.strategy.config.refresh_interval_seconds)

    async def shutdown(self) -> None:
        self.shutting_down = True
        with contextlib.suppress(Exception):
            await self.executor.cancel_all()
        await asyncio.sleep(0.25)
        with contextlib.suppress(Exception):
            await self.executor.cancel_all()


async def run_single_symbol_strategy(args, strategy: SingleSymbolStrategyBase, logger: logging.Logger) -> None:
    bot = SingleSymbolStrategyBot(
        host=args.host,
        username=args.username,
        password=args.password,
        log_dir=Path(args.log_dir),
        strategy=strategy,
        logger=logger,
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
        order_id for order_id, order_info in bot.open_orders.items() if order_info[0].symbol == strategy.symbol
    ]
    if inherited_orders:
        logger.warning("Starting with inherited %s open orders=%s", strategy.symbol, inherited_orders)

    logger.info("Connected. dry_run=%s", args.dry_run)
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
