from __future__ import annotations

import argparse
import os
import time
from datetime import datetime
from pathlib import Path
import sys

CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from case1_live_tools import LiveNotebookSession, load_env_file


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Collect observe-only UTC Case 1 beta feed data")
    parser.add_argument("--duration", type=int, default=300, help="Collection duration in seconds")
    parser.add_argument("--snapshot-every", type=int, default=5, help="Progress print interval in seconds")
    parser.add_argument("--log-dir", type=str, default=None, help="Output directory for JSONL event logs")
    parser.add_argument("--env-file", type=str, default=".env", help="Path to Case 1 .env file")
    parser.add_argument("--host", type=str, default=None, help="Override UTC host")
    parser.add_argument("--username", type=str, default=None, help="Override UTC username")
    parser.add_argument("--password", type=str, default=None, help="Override UTC password")
    return parser.parse_args()


def resolve_log_dir(raw: str | None) -> Path:
    if raw:
        return Path(raw).expanduser().resolve()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return CASE1_DIR / "logs" / f"obs-{stamp}"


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

    log_dir = resolve_log_dir(args.log_dir)
    session = LiveNotebookSession(host, username, password, log_dir=log_dir)

    print(f"Connecting to {host} ...")
    connected = session.start(wait_timeout=10)
    print(f"Connected: {connected}")
    if not connected:
        raise SystemExit("Failed to authenticate or connect to the beta exchange.")

    print(f"Writing logs to: {log_dir}")
    print("Mode: observe-only (no orders will be sent)")

    started = time.time()
    next_report = started + args.snapshot_every

    try:
        while True:
            now = time.time()
            elapsed = now - started
            if elapsed >= args.duration:
                break
            if now >= next_report:
                snap = session.snapshot()
                print(
                    f"t={int(elapsed):4d}s | pnl={snap['estimated_pnl']:8.2f} | cash={snap['cash']:8.2f} | "
                    f"open_orders={len(snap['open_orders'])} | recent_events={len(snap['recent_events'])}"
                )
                next_report += args.snapshot_every
            time.sleep(0.25)
    except KeyboardInterrupt:
        print("Interrupted by user; stopping collection early.")

    final = session.snapshot()
    print("Done.")
    print(f"Final estimated pnl: {final['estimated_pnl']:.2f}")
    print(f"Log file: {log_dir / 'events.jsonl'}")


if __name__ == "__main__":
    main()
