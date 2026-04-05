from __future__ import annotations

import json
import math
import os
import shutil
import socket
import statistics
import subprocess
import sys
import textwrap
import venv
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = ROOT / "bench"
RESULTS_DIR = ROOT / "results"
RAW_DIR = RESULTS_DIR / "raw"
VENV_DIR = ROOT / ".bench-venv"
TARGET_DIR = ROOT / "target" / "release"
CARGO_BIN = Path.home() / ".cargo" / "bin" / "cargo"

PYTHON_DEPS = [
    "pip>=25.0",
    "grpcio==1.78.0",
    "protobuf==6.31.1",
    "ipython>=9.0.0",
]

CLIENTS = [
    ("rust", "rust"),
    ("python_minimal", "python_minimal"),
    ("python_notebook", "python_notebook"),
]


def main() -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    RAW_DIR.mkdir(parents=True, exist_ok=True)

    ensure_rust_toolchain()
    ensure_python_env()
    build_rust_binaries()

    scenarios = build_scenarios()
    aggregate: dict[str, Any] = {"scenarios": {}, "environment": environment_summary()}

    for scenario in scenarios:
        print(f"\n== Scenario: {scenario['name']} ==")
        scenario_result: dict[str, Any] = {"runs": {}, "summary": {}}
        for client_key, client_kind in CLIENTS:
            report = run_single_benchmark(client_key, client_kind, scenario)
            scenario_result["runs"][client_key] = report
            scenario_result["summary"][client_key] = summarize_report(report)
            print(compact_summary_line(client_key, scenario_result["summary"][client_key]))
        aggregate["scenarios"][scenario["name"]] = scenario_result

    benchmark_json = RESULTS_DIR / "benchmark_report.json"
    benchmark_md = RESULTS_DIR / "benchmark_report.md"
    benchmark_json.write_text(json.dumps(aggregate, indent=2), encoding="utf-8")
    benchmark_md.write_text(render_markdown_report(aggregate), encoding="utf-8")

    print(f"\nWrote {benchmark_json}")
    print(f"Wrote {benchmark_md}")


def ensure_rust_toolchain() -> None:
    if not CARGO_BIN.exists():
        raise SystemExit(f"cargo not found at {CARGO_BIN}")


def ensure_python_env() -> None:
    python_bin = venv_python()
    if not python_bin.exists():
        print("Creating benchmark venv...")
        venv.EnvBuilder(with_pip=True).create(VENV_DIR)
    subprocess.run([str(python_bin), "-m", "pip", "install", "--upgrade", *PYTHON_DEPS], check=True)


def build_rust_binaries() -> None:
    print("Building Rust benchmark binaries...")
    subprocess.run(
        [str(CARGO_BIN), "build", "--release", "--bin", "mock_exchange", "--bin", "bench_client"],
        cwd=ROOT,
        check=True,
    )


def build_scenarios() -> list[dict[str, Any]]:
    return [
        {
            "name": "submit_fill",
            "plan": {
                "name": "submit_fill",
                "post_wait_ms": 400,
                "actions": [
                    {
                        "type": "limit",
                        "at_ms": i * 2,
                        "order_ref": f"order_{i:03d}",
                        "symbol": "C",
                        "qty": 1,
                        "side": "buy",
                        "px": 1000,
                    }
                    for i in range(200)
                ],
            },
            "server_args": [
                "--response-delay-us",
                "500",
                "--order-behavior",
                "fill",
            ],
        },
        {
            "name": "cancel_open",
            "plan": {
                "name": "cancel_open",
                "post_wait_ms": 500,
                "actions": build_cancel_actions(order_count=150, spacing_ms=4, cancel_delay_ms=1),
            },
            "server_args": [
                "--response-delay-us",
                "500",
                "--order-behavior",
                "open",
            ],
        },
        {
            "name": "book_flood",
            "plan": {
                "name": "book_flood",
                "post_wait_ms": 1200,
                "actions": [],
            },
            "server_args": [
                "--response-delay-us",
                "500",
                "--order-behavior",
                "open",
                "--book-updates",
                "50000",
                "--book-symbol",
                "C",
            ],
        },
        {
            "name": "mixed_load",
            "plan": {
                "name": "mixed_load",
                "post_wait_ms": 1200,
                "actions": [
                    {
                        "type": "limit",
                        "at_ms": i * 3,
                        "order_ref": f"order_{i:03d}",
                        "symbol": "C",
                        "qty": 1,
                        "side": "buy",
                        "px": 1000,
                    }
                    for i in range(150)
                ],
            },
            "server_args": [
                "--response-delay-us",
                "500",
                "--order-behavior",
                "fill",
                "--book-updates",
                "50000",
                "--book-symbol",
                "C",
            ],
        },
    ]


def build_cancel_actions(order_count: int, spacing_ms: int, cancel_delay_ms: int) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for i in range(order_count):
        at_ms = i * spacing_ms
        order_ref = f"order_{i:03d}"
        actions.append(
            {
                "type": "limit",
                "at_ms": at_ms,
                "order_ref": order_ref,
                "symbol": "C",
                "qty": 1,
                "side": "buy",
                "px": 1000,
            }
        )
        actions.append(
            {
                "type": "cancel",
                "at_ms": at_ms + cancel_delay_ms,
                "order_ref": order_ref,
            }
        )
    return actions


def run_single_benchmark(client_key: str, client_kind: str, scenario: dict[str, Any]) -> dict[str, Any]:
    scenario_dir = RAW_DIR / scenario["name"] / client_key
    if scenario_dir.exists():
        shutil.rmtree(scenario_dir)
    scenario_dir.mkdir(parents=True, exist_ok=True)

    plan_path = scenario_dir / "plan.json"
    client_report_path = scenario_dir / "client_report.json"
    server_report_path = scenario_dir / "server_report.json"
    server_log_path = scenario_dir / "server.log"
    client_log_path = scenario_dir / "client.log"
    plan_path.write_text(json.dumps(scenario["plan"], indent=2), encoding="utf-8")

    port = allocate_port()
    host = f"127.0.0.1:{port}"
    server_cmd = [
        str(TARGET_DIR / "mock_exchange"),
        "--addr",
        host,
        "--report",
        str(server_report_path),
        *scenario["server_args"],
    ]

    with server_log_path.open("w", encoding="utf-8") as server_log:
        server_proc = subprocess.Popen(
            server_cmd,
            cwd=ROOT,
            stdout=server_log,
            stderr=subprocess.STDOUT,
        )

    wait_for_server_ready(server_log_path)

    client_cmd, env = build_client_command(
        client_kind=client_kind,
        host=host,
        plan_path=plan_path,
        report_path=client_report_path,
        scenario_dir=scenario_dir,
    )

    with client_log_path.open("w", encoding="utf-8") as client_log:
        client_proc = subprocess.run(
            client_cmd,
            cwd=ROOT,
            stdout=client_log,
            stderr=subprocess.STDOUT,
            env=env,
            check=False,
        )

    if client_proc.returncode != 0:
        raise RuntimeError(
            f"{client_key} failed for {scenario['name']} with code {client_proc.returncode}; "
            f"see {client_log_path}"
        )

    try:
        server_proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        server_proc.terminate()
        try:
            server_proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            server_proc.kill()
            server_proc.wait(timeout=2)

    if not client_report_path.exists():
        raise RuntimeError(f"missing client report {client_report_path}")
    report = json.loads(client_report_path.read_text(encoding="utf-8"))
    if server_report_path.exists():
        report["server_report"] = json.loads(server_report_path.read_text(encoding="utf-8"))
    report["artifacts"] = {
        "plan": str(plan_path),
        "client_report": str(client_report_path),
        "server_report": str(server_report_path),
        "client_log": str(client_log_path),
        "server_log": str(server_log_path),
    }
    return report


def build_client_command(
    client_kind: str,
    host: str,
    plan_path: Path,
    report_path: Path,
    scenario_dir: Path,
) -> tuple[list[str], dict[str, str]]:
    env = os.environ.copy()
    env["UTC_HOST"] = host
    env["UTC_USERNAME"] = "bench-user"
    env["UTC_PASSWORD"] = "bench-pass"

    if client_kind == "rust":
        return (
            [
                str(TARGET_DIR / "bench_client"),
                "--host",
                host,
                "--username",
                env["UTC_USERNAME"],
                "--password",
                env["UTC_PASSWORD"],
                "--plan",
                str(plan_path),
                "--report",
                str(report_path),
                "--client-kind",
                "rust",
            ],
            env,
        )

    log_dir = scenario_dir / "notebook_logs"
    return (
        [
            str(venv_python()),
            str(BENCH_DIR / "bench_python_client.py"),
            "--client-kind",
            client_kind,
            "--host",
            host,
            "--username",
            env["UTC_USERNAME"],
            "--password",
            env["UTC_PASSWORD"],
            "--plan",
            str(plan_path),
            "--report",
            str(report_path),
            "--log-dir",
            str(log_dir),
        ],
        env,
    )


def wait_for_server_ready(server_log_path: Path, timeout_seconds: float = 5.0) -> None:
    deadline = time_monotonic() + timeout_seconds
    while time_monotonic() < deadline:
        if server_log_path.exists():
            text = server_log_path.read_text(encoding="utf-8")
            if "mock_exchange_listening" in text:
                return
        sleep_seconds(0.05)
    raise TimeoutError(f"server did not start in time; see {server_log_path}")


def summarize_report(report: dict[str, Any]) -> dict[str, Any]:
    orders = report.get("orders", [])
    cancels = report.get("cancels", [])
    order_send_ns = [item["send_end_wall_ns"] - item["send_start_wall_ns"] for item in orders]
    order_rtt_ns = [
        item["response_wall_ns"] - item["send_start_wall_ns"]
        for item in orders
        if item.get("response_wall_ns") is not None
    ]
    cancel_send_ns = [item["send_end_wall_ns"] - item["send_start_wall_ns"] for item in cancels]
    cancel_rtt_ns = [
        item["response_wall_ns"] - item["send_start_wall_ns"]
        for item in cancels
        if item.get("response_wall_ns") is not None
    ]
    message_counts = report.get("message_counts", {})
    book_updates = int(message_counts.get("book_update", 0))
    book_throughput = None
    first_book = report.get("first_book_update_wall_ns")
    last_book = report.get("last_book_update_wall_ns")
    if first_book and last_book and last_book > first_book and book_updates > 0:
        book_throughput = book_updates / ((last_book - first_book) / 1e9)

    return {
        "auth_success": report.get("auth_success", False),
        "errors": report.get("errors", []),
        "order_send_us": summarize_ns(order_send_ns),
        "order_rtt_us": summarize_ns(order_rtt_ns),
        "cancel_send_us": summarize_ns(cancel_send_ns),
        "cancel_rtt_us": summarize_ns(cancel_rtt_ns),
        "book_updates": book_updates,
        "book_update_throughput_per_sec": None if book_throughput is None else round(book_throughput, 2),
        "last_index": report.get("last_index", 0),
    }


def summarize_ns(values_ns: list[int]) -> dict[str, Any]:
    if not values_ns:
        return {"count": 0}
    values_us = [value / 1_000.0 for value in values_ns]
    return {
        "count": len(values_us),
        "mean": round(statistics.fmean(values_us), 2),
        "p50": round(percentile(values_us, 50), 2),
        "p95": round(percentile(values_us, 95), 2),
        "p99": round(percentile(values_us, 99), 2),
    }


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return math.nan
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * (pct / 100.0)
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return ordered[low]
    weight = position - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def compact_summary_line(client_key: str, summary: dict[str, Any]) -> str:
    order_rtt = summary["order_rtt_us"]
    cancel_rtt = summary["cancel_rtt_us"]
    book_tp = summary["book_update_throughput_per_sec"]
    parts = [f"{client_key:16s}", f"auth={summary['auth_success']}"]
    if order_rtt.get("count"):
        parts.append(f"order_p95={order_rtt['p95']}us")
    if cancel_rtt.get("count"):
        parts.append(f"cancel_p95={cancel_rtt['p95']}us")
    if book_tp is not None:
        parts.append(f"book_tp={book_tp}/s")
    if summary["errors"]:
        parts.append(f"errors={len(summary['errors'])}")
    return " | ".join(parts)


def render_markdown_report(payload: dict[str, Any]) -> str:
    lines = ["# Native Client Benchmark Report", ""]
    env = payload["environment"]
    lines.append(f"- Rust: `{env['rust']}`")
    lines.append(f"- Python: `{env['python']}`")
    lines.append("")

    for scenario_name, scenario in payload["scenarios"].items():
        lines.append(f"## {scenario_name}")
        lines.append("")
        lines.append("| Client | Order RTT p95 (us) | Cancel RTT p95 (us) | Book Throughput (/s) | Errors |")
        lines.append("| --- | ---: | ---: | ---: | ---: |")
        for client_key in ["rust", "python_minimal", "python_notebook"]:
            summary = scenario["summary"][client_key]
            order_p95 = summary["order_rtt_us"].get("p95", "-")
            cancel_p95 = summary["cancel_rtt_us"].get("p95", "-")
            book_tp = summary["book_update_throughput_per_sec"]
            lines.append(
                f"| {client_key} | {order_p95} | {cancel_p95} | "
                f"{book_tp if book_tp is not None else '-'} | {len(summary['errors'])} |"
            )
        lines.append("")

    lines.append("## Interpretation")
    lines.append("")
    lines.append(textwrap.dedent(
        """
        - `order_rtt_us` and `cancel_rtt_us` are measured from the client-side send start timestamp to the corresponding response receipt timestamp.
        - `book_update_throughput_per_sec` is measured from the first to last received `book_update` timestamp within the client report.
        - These results come from a local mock exchange that speaks the UTC protocol, so they isolate client/runtime overhead rather than internet latency.
        """
    ).strip())
    lines.append("")
    return "\n".join(lines)


def environment_summary() -> dict[str, str]:
    rust = subprocess.check_output([str(CARGO_BIN), "--version"], cwd=ROOT, text=True).strip()
    python = subprocess.check_output([str(venv_python()), "--version"], cwd=ROOT, text=True).strip()
    return {"rust": rust, "python": python}


def venv_python() -> Path:
    return VENV_DIR / "bin" / "python"


def allocate_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def time_monotonic() -> float:
    import time

    return time.monotonic()


def sleep_seconds(value: float) -> None:
    import time

    time.sleep(value)


if __name__ == "__main__":
    main()
