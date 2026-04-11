import argparse
import asyncio
import logging
import os
import signal
from pathlib import Path
from typing import Optional
import sys
import time
CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from case1_live_tools import load_env_file, LiveNotebookSession

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
LOG = logging.getLogger("emergency_liquidator")

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Kill Switch: Flatten all positions in fixed-size chunks.")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--order-size", type=int, default=30, help="Maximum units per market order chunk")
    parser.add_argument("--chunk-delay", type=float, default=0.25, help="Seconds to wait between chunks")
    return parser.parse_args()

def main():
    args = parse_args()
    env = load_env_file(args.env_file)
    
    host = env.get("UTC_HOST")
    username = env.get("UTC_USERNAME")
    password = env.get("UTC_PASSWORD")
    
    if not all([host, username, password]):
        LOG.error("Missing credentials. Expected UTC_HOST, UTC_USERNAME, UTC_PASSWORD in .env")
        sys.exit(1)
        
    LOG.info(f"Connecting to {host} for EMERGENCY LIQUIDATION...")
    session = LiveNotebookSession(host, username, password, log_dir=Path("logs/liquidation"))
    
    if not session.start():
        LOG.error("Failed to authenticate.")
        sys.exit(1)
        
    LOG.info("Step 1: Canceling all open orders...")
    session.cancel_all()
    time.sleep(1.0) # Wait for cancels to propagate
    
    snap = session.snapshot()
    positions = snap.get("positions", {})
    active_pos = {k: v for k, v in positions.items() if k != "cash" and v != 0}
    
    if not active_pos:
        LOG.info("Portfolio is already flat. No actions needed.")
        sys.exit(0)
        
    LOG.info(f"Step 2: Liquidating {len(active_pos)} symbols in chunks of {args.order_size}...")
    
    for symbol, qty in active_pos.items():
        side = "sell" if qty > 0 else "buy"
        remaining = abs(int(qty))
        
        LOG.info(f"Targeting {symbol} (Current Pos: {qty})")
        
        while remaining > 0:
            current_chunk = min(remaining, args.order_size)
            try:
                LOG.info(f"  --> Placing {side} {current_chunk} units on {symbol}...")
                session.place_market(symbol, current_chunk, side)
                remaining -= current_chunk
                if remaining > 0:
                    time.sleep(args.chunk_delay)
            except Exception as e:
                LOG.error(f"  [!] Failed to liquidate chunk for {symbol}: {e}")
                break
                
    LOG.info("Verifying final state...")
    time.sleep(1.0)
    final_snap = session.snapshot()
    final_pos = {k: v for k, v in final_snap.get("positions", {}).items() if k != "cash" and v != 0}
    
    if final_pos:
        LOG.warning(f"Liquidation incomplete. Remaining positions: {final_pos}")
    else:
        LOG.info("SUCCESS: All positions liquidated.")
        
    sys.exit(0)

if __name__ == "__main__":
    main()
