from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import statistics
import subprocess
import sys
import textwrap
import time
import venv
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CASE1_DIR = ROOT.parent
BENCH_DIR = ROOT / "bench"
RESULTS_DIR = ROOT / "results"
RAW_DIR = RESULTS_DIR / "live_raw"
VENV_DIR = ROOT / ".bench-venv"
TARGET_DIR = ROOT / "target" / "release"
CARGO_BIN = Path.home() / ".cargo" / "bin" / "cargo"

CLIENTS = [
    ("rust", "rust"),
    ("python_minimal", "python_minimal"),
    ("python_notebook", "python_notebook"),
]

PYTHON_DEPS = [
    "pip>=25.0",
    "grpcio==1.78.0",
    "protobuf==6.31.1",
    "ipython>=9.0.0",
]


def main() -> None:
    args = parse_args()
    creds = resolve_live_credentials(args)

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    RAW_DIR.mkdir(parents=True, exist_ok=True)

    ensure_python_env()
    build_rust_bench_client()

    scenarios = build_scenarios(args.observe_seconds, args.order_count)
    aggregate: dict[str, Any] = {
        "environment": environment_summary(),
        "host": creds["host"],
        "scenarios": {},
    }

    for scenario in scenarios:
        print(f"\n== Live Scenario: {scenario['name']} ==")
        scenario_result: dict[str, Any] = {"runs": {}, "summary": {}}
        for client_key, client_kind in CLIENTS:
            report = run_single_client(
                client_key=client_key,
                client_kind=client_kind,
                scenario=scenario,
                creds=creds,
            )
            scenario_result["runs"][client_key] = report
            scenario_result["summary"][client_key] = summarize_report(report)
            print(compact_summary_line(client_key, scenario_result["summary"][client_key]))
            time.sleep(2.0)
        aggregate["scenarios"][scenario["name"]] = scenario_result

    benchmark_json = RESULTS_DIR / "live_benchmark_report.json"
    benchmark_md = RESULTS_DIR / "live_benchmark_report.md"
    benchmark_json.write_text(json.dumps(aggregate, indent=2), encoding="utf-8")
    benchmark_md.write_text(render_markdown_report(aggregate), encoding="utf-8")

    print(f"\nWrote {benchmark_json}")
    print(f"Wrote {benchmark_md}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run live UTC benchmark comparisons")
    parser.add_argument("--env-file", type=Path, default=CASE1_DIR / ".env")
    parser.add_argument("--host", type=str, default=None)
    parser.add_argument("--username", type=str, default=None)
    parser.add_argument("--password", type=str, default=None)
    parser.add_argument("--observe-seconds", type=int, default=30)
    parser.add_argument("--order-count", type=int, default=20)
    return parser.parse_args()


def resolve_live_credentials(args: argparse.Namespace) -> dict[str, str]:
    env = parse_env_file(args.env_file)
    host = args.host or env.get("UTC_HOST") or os.environ.get("UTC_HOST")
    username = args.username or env.get("UTC_USERNAME") or os.environ.get("UTC_USERNAME")
    password = args.password or env.get("UTC_PASSWORD") or os.environ.get("UTC_PASSWORD")
    if not host or not username or not password:
        raise SystemExit("Missing UTC host/username/password for live benchmark.")
    return {"host": host, "username": username, "password": password}


def parse_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def ensure_python_env() -> None:
    python_bin = venv_python()
    if not python_bin.exists():
        print("Creating benchmark venv...")
        venv.EnvBuilder(with_pip=True).create(VENV_DIR)
    subprocess.run([str(python_bin), "-m", "pip", "install", "--upgrade", *PYTHON_DEPS], check=True)


def build_rust_bench_client() -> None:
    print("Building Rust live benchmark client...")
    subprocess.run(
        [str(CARGO_BIN), "build", "--release", "--bin", "bench_client"],
        cwd=ROOT,
        check=True,
    )


def build_scenarios(observe_seconds: int, order_count: int) -> list[dict[str, Any]]:
    cancel_actions: list[dict[str, Any]] = []
    for i in range(order_count):
        at_ms = i * 500
        order_ref = f"order_{i:03d}"
        cancel_actions.append(
            {
                "type": "limit",
                "at_ms": at_ms,
                "order_ref": order_ref,
                "symbol": "C",
                "qty": 1,
                "side": "buy",
                "px": 1,
            }
        )
        cancel_actions.append(
            {
                "type": "cancel",
                "at_ms": at_ms + 150,
                "order_ref": order_ref,
            }
        )

    return [
        {
            "name": "observe_live",
            "plan": {
                "name": "observe_live",
                "post_wait_ms": observe_seconds * 1000,
                "actions": [],
            },
        },
        {
            "name": "far_limit_cancel_live",
            "plan": {
                "name": "far_limit_cancel_live",
                "post_wait_ms": 1500,
                "actions": cancel_actions,
            },
        },
    ]


def run_single_client(
    client_key: str,
    client_kind: str,
    scenario: dict[str, Any],
    creds: dict[str, str],
) -> dict[str, Any]:
    scenario_dir = RAW_DIR / scenario["name"] / client_key
    if scenario_dir.exists():
        shutil.rmtree(scenario_dir)
    scenario_dir.mkdir(parents=True, exist_ok=True)

    plan_path = scenario_dir / "plan.json"
    report_path = scenario_dir / "client_report.json"
    log_path = scenario_dir / "client.log"
    plan_path.write_text(json.dumps(scenario["plan"], indent=2), encoding="utf-8")

    cmd, env = build_client_command(
        client_kind=client_kind,
        host=creds["host"],
        username=creds["username"],
        password=creds["password"],
        plan_path=plan_path,
        report_path=report_path,
        scenario_dir=scenario_dir,
    )

    with log_path.open("w", encoding="utf-8") as log_file:
        proc = subprocess.run(
            cmd,
            cwd=ROOT,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            env=env,
            check=False,
        )

    if proc.returncode != 0:
        raise RuntimeError(
            f"{client_key} failed for {scenario['name']} with code {proc.returncode}; see {log_path}"
        )

    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["artifacts"] = {
        "plan": str(plan_path),
        "client_report": str(report_path),
        "client_log": str(log_path),
    }
    return report


def build_client_command(
    client_kind: str,
    host: str,
    username: str,
    password: str,
    plan_path: Path,
    report_path: Path,
    scenario_dir: Path,
) -> tuple[list[str], dict[str, str]]:
    env = os.environ.copy()
    env["UTC_HOST"] = host
    env["UTC_USERNAME"] = username
    env["UTC_PASSWORD"] = password

    if client_kind == "rust":
        return (
            [
                str(TARGET_DIR / "bench_client"),
                "--host",
                host,
                "--username",
                username,
                "--password",
                password,
                "--plan",
                str(plan_path),
                "--report",
                str(report_path),
                "--client-kind",
                "rust",
            ],
            env,
        )

    return (
        [
            str(venv_python()),
            str(BENCH_DIR / "bench_python_client.py"),
            "--client-kind",
            client_kind,
            "--host",
            host,
            "--username",
            username,
            "--password",
            password,
            "--plan",
            str(plan_path),
            "--report",
            str(report_path),
            "--log-dir",
            str(scenario_dir / "notebook_logs"),
        ],
        env,
    )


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
    parts = [f"{client_key:16s}", f"auth={summary['auth_success']}"]
    if summary["order_rtt_us"].get("count"):
        parts.append(f"order_p95={summary['order_rtt_us']['p95']}us")
    if summary["cancel_rtt_us"].get("count"):
        parts.append(f"cancel_p95={summary['cancel_rtt_us']['p95']}us")
    if summary["book_update_throughput_per_sec"] is not None:
        parts.append(f"book_tp={summary['book_update_throughput_per_sec']}/s")
    if summary["errors"]:
        parts.append(f"errors={len(summary['errors'])}")
    return " | ".join(parts)


def render_markdown_report(payload: dict[str, Any]) -> str:
    lines = ["# Live Native Client Benchmark Report", ""]
    lines.append(f"- Host: `{payload['host']}`")
    lines.append(f"- Rust: `{payload['environment']['rust']}`")
    lines.append(f"- Python: `{payload['environment']['python']}`")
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

    lines.append("## Notes")
    lines.append("")
    lines.append(textwrap.dedent(
        """
        - `observe_live` is observe-only and measures how many live `book_update` messages each client processed during the fixed window.
        - `far_limit_cancel_live` sends very passive live buy orders on `C` at price `1`, then cancels them shortly after; this is intended to stress submit/cancel path while minimizing fill risk.
        - These measurements include real exchange/network latency, so differences smaller than the network jitter may not be meaningful.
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


if __name__ == "__main__":
    main()
