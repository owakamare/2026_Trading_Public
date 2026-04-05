from __future__ import annotations

import argparse
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
import sys
from typing import Any

CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from case1_live_tools import LiveNotebookSession, load_env_file


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Long observation collector that auto-reconnects across period boundaries."
    )
    parser.add_argument(
        "--total-duration",
        type=int,
        default=6 * 60 * 60,
        help="Total wall-clock runtime in seconds for the supervisor loop (default: 6h).",
    )
    parser.add_argument(
        "--snapshot-every",
        type=int,
        default=5,
        help="Progress print interval in seconds while a session is connected.",
    )
    parser.add_argument(
        "--reconnect-delay-seconds",
        type=float,
        default=2.0,
        help="Base delay before reconnecting after a session ends.",
    )
    parser.add_argument(
        "--max-backoff-seconds",
        type=float,
        default=30.0,
        help="Maximum reconnect backoff when connection/auth attempts fail.",
    )
    parser.add_argument(
        "--connect-timeout-seconds",
        type=float,
        default=10.0,
        help="Per-session connection timeout.",
    )
    parser.add_argument(
        "--parent-log-dir",
        type=str,
        default=None,
        help="Parent directory for session subfolders.",
    )
    parser.add_argument("--env-file", type=str, default=".env", help="Path to Case 1 .env file.")
    parser.add_argument("--host", type=str, default=None, help="Override UTC host.")
    parser.add_argument("--username", type=str, default=None, help="Override UTC username.")
    parser.add_argument("--password", type=str, default=None, help="Override UTC password.")
    return parser.parse_args()


def utc_now() -> datetime:
    return datetime.now(UTC)


def utc_now_str() -> str:
    return utc_now().isoformat(timespec="seconds")


def resolve_parent_log_dir(raw: str | None) -> Path:
    if raw:
        return Path(raw).expanduser().resolve()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return CASE1_DIR / "logs" / f"obs-long-{stamp}"


def safe_snapshot(session: LiveNotebookSession) -> dict[str, Any]:
    try:
        return session.snapshot()
    except Exception:
        return {
            "estimated_pnl": None,
            "cash": None,
            "open_orders": {},
            "recent_events": [],
        }


def count_lines(path: Path) -> int:
    if not path.exists():
        return 0
    with path.open("r", encoding="utf-8") as handle:
        return sum(1 for _ in handle)


def append_manifest(path: Path, record: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


def main() -> None:
    args = parse_args()
    load_env_file(args.env_file)

    host = args.host or os.getenv("UTC_HOST", "34.197.188.76:3333")
    username = args.username or os.getenv("UTC_USERNAME")
    password = args.password or os.getenv("UTC_PASSWORD")

    if not username or not password:
        raise SystemExit(
            "Missing UTC credentials. Put UTC_USERNAME/UTC_PASSWORD in case-1-market-making/.env "
            "or pass --username/--password explicitly."
        )

    parent_log_dir = resolve_parent_log_dir(args.parent_log_dir)
    parent_log_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = parent_log_dir / "run_manifest.jsonl"
    summary_path = parent_log_dir / "run_summary.json"

    started_at = time.time()
    deadline = started_at + max(1, int(args.total_duration))

    print(f"Starting long observation supervisor.")
    print(f"Parent log dir: {parent_log_dir}")
    print(f"Total duration: {int(args.total_duration)}s")
    print(f"Target host: {host}")
    print("Mode: observe-only (no orders will be sent)")

    session_index = 0
    consecutive_connect_failures = 0
    session_records: list[dict[str, Any]] = []
    interrupted = False

    try:
        while time.time() < deadline:
            session_index += 1
            session_stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            session_name = f"session-{session_index:04d}-{session_stamp}"
            session_dir = parent_log_dir / session_name
            session_dir.mkdir(parents=True, exist_ok=True)

            session_started_utc = utc_now_str()
            print("")
            print(f"[{session_name}] Connecting ...")

            session = LiveNotebookSession(host, username, password, log_dir=session_dir)
            connected = session.start(wait_timeout=args.connect_timeout_seconds)
            session_start_wall = time.time()

            if not connected:
                consecutive_connect_failures += 1
                backoff = min(
                    args.max_backoff_seconds,
                    args.reconnect_delay_seconds * (2 ** (consecutive_connect_failures - 1)),
                )
                print(f"[{session_name}] Connection/auth failed. Backing off {backoff:.1f}s.")

                record = {
                    "session_name": session_name,
                    "session_dir": str(session_dir),
                    "started_utc": session_started_utc,
                    "ended_utc": utc_now_str(),
                    "connected": False,
                    "end_reason": "connect_failed",
                    "duration_seconds": time.time() - session_start_wall,
                    "events_lines": count_lines(session_dir / "events.jsonl"),
                }
                session_records.append(record)
                append_manifest(manifest_path, record)
                time.sleep(backoff)
                continue

            consecutive_connect_failures = 0
            print(f"[{session_name}] Connected.")
            next_report = time.time() + max(1, args.snapshot_every)
            end_reason = "unknown"

            while True:
                now = time.time()
                if now >= deadline:
                    end_reason = "overall_duration_reached"
                    break

                thread_alive = session.thread is not None and session.thread.is_alive()
                if not thread_alive:
                    # Typical case when exchange period ends and stream closes.
                    end_reason = "stream_ended_or_disconnected"
                    break

                if now >= next_report:
                    snap = safe_snapshot(session)
                    elapsed_total = int(now - started_at)
                    elapsed_session = int(now - session_start_wall)
                    print(
                        f"[{session_name}] total_t={elapsed_total:5d}s session_t={elapsed_session:5d}s | "
                        f"pnl={snap['estimated_pnl']} | cash={snap['cash']} | "
                        f"open_orders={len(snap['open_orders'])} | recent_events={len(snap['recent_events'])}"
                    )
                    next_report += max(1, args.snapshot_every)
                time.sleep(0.25)

            final = safe_snapshot(session)
            duration_seconds = time.time() - session_start_wall
            events_lines = count_lines(session_dir / "events.jsonl")

            print(
                f"[{session_name}] Ended ({end_reason}). "
                f"duration={duration_seconds:.1f}s events={events_lines} final_pnl={final['estimated_pnl']}"
            )

            record = {
                "session_name": session_name,
                "session_dir": str(session_dir),
                "started_utc": session_started_utc,
                "ended_utc": utc_now_str(),
                "connected": True,
                "end_reason": end_reason,
                "duration_seconds": duration_seconds,
                "final_estimated_pnl": final["estimated_pnl"],
                "final_cash": final["cash"],
                "final_open_orders": len(final["open_orders"]),
                "events_lines": events_lines,
            }
            session_records.append(record)
            append_manifest(manifest_path, record)

            if end_reason == "overall_duration_reached":
                break

            time.sleep(max(0.0, args.reconnect_delay_seconds))

    except KeyboardInterrupt:
        interrupted = True
        print("Interrupted by user; stopping supervisor.")

    finished_at = time.time()
    summary = {
        "started_utc": datetime.fromtimestamp(started_at, UTC).isoformat(timespec="seconds"),
        "ended_utc": datetime.fromtimestamp(finished_at, UTC).isoformat(timespec="seconds"),
        "requested_total_duration_seconds": int(args.total_duration),
        "actual_duration_seconds": finished_at - started_at,
        "interrupted": interrupted,
        "host": host,
        "parent_log_dir": str(parent_log_dir),
        "manifest_path": str(manifest_path),
        "session_count": len(session_records),
        "connected_session_count": sum(1 for r in session_records if r.get("connected")),
        "failed_connect_session_count": sum(1 for r in session_records if not r.get("connected")),
        "total_events_lines": sum(int(r.get("events_lines", 0)) for r in session_records),
    }
    summary_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    print("")
    print("Supervisor finished.")
    print(f"Manifest: {manifest_path}")
    print(f"Summary:  {summary_path}")
    print(f"Sessions: {summary['session_count']} (connected={summary['connected_session_count']}, failed={summary['failed_connect_session_count']})")
    print(f"Total event lines: {summary['total_events_lines']}")


if __name__ == "__main__":
    main()
