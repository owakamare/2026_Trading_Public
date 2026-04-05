from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import grpc

NATIVE_DIR = Path(__file__).resolve().parents[1]
CASE1_DIR = NATIVE_DIR.parent
PYTHON_VENDOR = NATIVE_DIR / "bench" / "python_vendor"

if str(PYTHON_VENDOR) not in sys.path:
    sys.path.insert(0, str(PYTHON_VENDOR))
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from case1_live_tools import NotebookXChangeClient  # noqa: E402
from utcxchangelib import XChangeClient  # noqa: E402


class Recorder:
    def __init__(self, client_kind: str, scenario: str) -> None:
        self.client_kind = client_kind
        self.scenario = scenario
        self.auth_success = False
        self.auth_response_wall_ns: int | None = None
        self.plan_start_wall_ns: int | None = None
        self.plan_end_wall_ns: int | None = None
        self.first_message_wall_ns: int | None = None
        self.last_message_wall_ns: int | None = None
        self.first_book_update_wall_ns: int | None = None
        self.last_book_update_wall_ns: int | None = None
        self.last_index = 0
        self.message_counts: defaultdict[str, int] = defaultdict(int)
        self.order_ref_to_id: dict[str, str] = {}
        self.order_reports: dict[str, dict[str, Any]] = {}
        self.cancel_reports: dict[str, dict[str, Any]] = {}
        self.errors: list[str] = []
        self.auth_event = asyncio.Event()

    def record_message(self, msg_type: str, index: int) -> None:
        now = time.time_ns()
        if self.first_message_wall_ns is None:
            self.first_message_wall_ns = now
        self.last_message_wall_ns = now
        self.last_index = max(self.last_index, index)
        self.message_counts[msg_type] += 1
        if msg_type == "book_update":
            if self.first_book_update_wall_ns is None:
                self.first_book_update_wall_ns = now
            self.last_book_update_wall_ns = now

    def record_auth(self, success: bool) -> None:
        self.auth_success = success
        self.auth_response_wall_ns = time.time_ns()
        self.auth_event.set()

    def record_order_send(
        self,
        order_ref: str,
        order_id: str,
        send_start_wall_ns: int,
        send_end_wall_ns: int,
    ) -> None:
        self.order_ref_to_id[order_ref] = order_id
        self.order_reports[order_id] = {
            "order_ref": order_ref,
            "order_id": order_id,
            "send_start_wall_ns": send_start_wall_ns,
            "send_end_wall_ns": send_end_wall_ns,
            "response_wall_ns": None,
            "response_kind": None,
        }

    def record_cancel_send(
        self,
        order_ref: str,
        order_id: str,
        send_start_wall_ns: int,
        send_end_wall_ns: int,
    ) -> None:
        self.cancel_reports[order_id] = {
            "order_ref": order_ref,
            "order_id": order_id,
            "send_start_wall_ns": send_start_wall_ns,
            "send_end_wall_ns": send_end_wall_ns,
            "response_wall_ns": None,
            "response_kind": None,
        }

    def record_order_response(self, order_id: str, kind: str) -> None:
        report = self.order_reports.get(order_id)
        if report is not None and report["response_wall_ns"] is None:
            report["response_wall_ns"] = time.time_ns()
            report["response_kind"] = kind

    def record_cancel_response(self, order_id: str, kind: str) -> None:
        report = self.cancel_reports.get(order_id)
        if report is not None and report["response_wall_ns"] is None:
            report["response_wall_ns"] = time.time_ns()
            report["response_kind"] = kind

    def add_error(self, error: str) -> None:
        self.errors.append(error)

    def to_payload(self) -> dict[str, Any]:
        orders = sorted(self.order_reports.values(), key=lambda item: item["order_ref"])
        cancels = sorted(self.cancel_reports.values(), key=lambda item: item["order_ref"])
        return {
            "client_kind": self.client_kind,
            "scenario": self.scenario,
            "auth_success": self.auth_success,
            "auth_response_wall_ns": self.auth_response_wall_ns,
            "plan_start_wall_ns": self.plan_start_wall_ns,
            "plan_end_wall_ns": self.plan_end_wall_ns,
            "first_message_wall_ns": self.first_message_wall_ns,
            "last_message_wall_ns": self.last_message_wall_ns,
            "first_book_update_wall_ns": self.first_book_update_wall_ns,
            "last_book_update_wall_ns": self.last_book_update_wall_ns,
            "last_index": self.last_index,
            "message_counts": dict(sorted(self.message_counts.items())),
            "orders": orders,
            "cancels": cancels,
            "errors": self.errors,
        }


class MinimalBenchClient(XChangeClient):
    def __init__(self, host: str, username: str, password: str, recorder: Recorder) -> None:
        super().__init__(host, username, password, silent=True)
        self.recorder = recorder

    def handle_authenticate_response(self, msg) -> None:
        super().handle_authenticate_response(msg)
        self.recorder.record_auth(bool(msg.success))

    async def process_message(self, msg) -> None:
        if msg == grpc.aio.EOF:
            self.recorder.record_message("eof", self.recorder.last_index)
            return
        msg_type = msg.WhichOneof("body") or "empty"
        self.recorder.record_message(msg_type, getattr(msg, "index", 0))
        await super().process_message(msg)

    async def bot_handle_trade_msg(self, symbol: str, price: int, qty: int):
        return None

    async def bot_handle_book_update(self, symbol: str) -> None:
        return None

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int):
        self.recorder.record_order_response(order_id, "order_fill")

    async def bot_handle_order_rejected(self, order_id: str, reason: str) -> None:
        self.recorder.record_order_response(order_id, "order_rejected")
        self.recorder.add_error(f"order_rejected {order_id} {reason}")

    async def bot_handle_cancel_response(self, order_id: str, success: bool, error: str | None) -> None:
        if success:
            self.recorder.record_cancel_response(order_id, "cancel_ok")
        else:
            self.recorder.record_cancel_response(order_id, f"cancel_error:{error}")
            self.recorder.add_error(f"cancel_error {order_id} {error}")

    async def bot_handle_swap_response(self, swap: str, qty: int, success: bool):
        return None

    async def bot_handle_news(self, news_release: dict):
        return None

    async def bot_handle_market_resolved(self, market_id: str, winning_symbol: str, tick: int):
        return None

    async def bot_handle_settlement_payout(self, user: str, market_id: str, amount: int, tick: int):
        return None


class NotebookBenchClient(NotebookXChangeClient):
    def __init__(self, host: str, username: str, password: str, recorder: Recorder, log_dir: Path) -> None:
        super().__init__(host, username, password, log_dir=log_dir)
        self.recorder = recorder

    def handle_authenticate_response(self, msg) -> None:
        super().handle_authenticate_response(msg)
        self.recorder.record_auth(bool(msg.success))

    async def process_message(self, msg) -> None:
        if msg == grpc.aio.EOF:
            self.recorder.record_message("eof", self.recorder.last_index)
            self.connected_event.set()
            return
        msg_type = msg.WhichOneof("body") or "empty"
        self.recorder.record_message(msg_type, getattr(msg, "index", 0))
        await super().process_message(msg)

    async def bot_handle_order_fill(self, order_id: str, qty: int, price: int):
        await super().bot_handle_order_fill(order_id, qty, price)
        self.recorder.record_order_response(order_id, "order_fill")

    async def bot_handle_order_rejected(self, order_id: str, reason: str) -> None:
        await super().bot_handle_order_rejected(order_id, reason)
        self.recorder.record_order_response(order_id, "order_rejected")
        self.recorder.add_error(f"order_rejected {order_id} {reason}")

    async def bot_handle_cancel_response(self, order_id: str, success: bool, error: str | None) -> None:
        await super().bot_handle_cancel_response(order_id, success, error)
        if success:
            self.recorder.record_cancel_response(order_id, "cancel_ok")
        else:
            self.recorder.record_cancel_response(order_id, f"cancel_error:{error}")
            self.recorder.add_error(f"cancel_error {order_id} {error}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Python UTC benchmark client")
    parser.add_argument("--client-kind", choices=["python_minimal", "python_notebook"], required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--username", required=True)
    parser.add_argument("--password", required=True)
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--log-dir", default=None, type=Path)
    return parser.parse_args()


async def run_plan(client, recorder: Recorder, plan: dict[str, Any]) -> None:
    recorder.plan_start_wall_ns = time.time_ns()
    start = asyncio.get_running_loop().time()

    for action in plan["actions"]:
        target = start + (action["at_ms"] / 1000.0)
        delay = target - asyncio.get_running_loop().time()
        if delay > 0:
            await asyncio.sleep(delay)

        if action["type"] == "limit":
            start_ns = time.time_ns()
            order_id = await client.place_order(
                action["symbol"],
                action["qty"],
                action["side"],
                action["px"],
            )
            end_ns = time.time_ns()
            recorder.record_order_send(action["order_ref"], order_id, start_ns, end_ns)
        elif action["type"] == "market":
            start_ns = time.time_ns()
            order_id = await client.place_order(
                action["symbol"],
                action["qty"],
                action["side"],
                None,
            )
            end_ns = time.time_ns()
            recorder.record_order_send(action["order_ref"], order_id, start_ns, end_ns)
        elif action["type"] == "cancel":
            order_id = recorder.order_ref_to_id.get(action["order_ref"])
            if order_id is None:
                recorder.add_error(f"missing order_ref {action['order_ref']} for cancel")
                continue
            start_ns = time.time_ns()
            await client.cancel_order(order_id)
            end_ns = time.time_ns()
            recorder.record_cancel_send(action["order_ref"], order_id, start_ns, end_ns)
        else:
            recorder.add_error(f"unknown action type {action['type']}")


async def main_async(args: argparse.Namespace) -> None:
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    recorder = Recorder(args.client_kind, plan["name"])

    if args.client_kind == "python_minimal":
        client = MinimalBenchClient(args.host, args.username, args.password, recorder)
    else:
        log_dir = args.log_dir or (NATIVE_DIR / "results" / f"{plan['name']}-notebook-logs")
        client = NotebookBenchClient(args.host, args.username, args.password, recorder, log_dir=log_dir)

    connect_task = asyncio.create_task(client.connect())

    try:
        await asyncio.wait_for(recorder.auth_event.wait(), timeout=5.0)
        await run_plan(client, recorder, plan)
        await asyncio.sleep(plan["post_wait_ms"] / 1000.0)
    except Exception as exc:
        recorder.add_error(repr(exc))
    finally:
        recorder.plan_end_wall_ns = time.time_ns()
        await cleanup_open_orders(client, recorder)
        await asyncio.sleep(0.3)
        connect_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await connect_task
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(recorder.to_payload(), indent=2), encoding="utf-8")


async def cleanup_open_orders(client, recorder: Recorder) -> None:
    cleanup_ids = [
        order_id
        for order_id in list(client.open_orders.keys())
        if order_id not in recorder.cancel_reports
    ]
    for order_id in cleanup_ids:
        with contextlib.suppress(Exception):
            await client.cancel_order(order_id)


def main() -> None:
    args = parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
