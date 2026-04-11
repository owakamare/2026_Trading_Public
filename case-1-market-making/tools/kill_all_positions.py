import argparse
import sys
import time
from pathlib import Path

# Adjust path so we can import case1_live_tools from the parent directory
sys.path.append(str(Path(__file__).parent.parent))
from case1_live_tools import LiveNotebookSession, load_env_file


def main():
    parser = argparse.ArgumentParser(description="Kill switch: Cancel all open orders and flatten all inventory with market orders.")
    parser.add_argument("--env", type=str, default=".env", help="Path to .env file")
    args = parser.parse_args()

    env = load_env_file(args.env)
    
    host = env.get("UCTC_HOST")
    username = env.get("UCTC_USERNAME")
    password = env.get("UCTC_PASSWORD")
    
    if not all([host, username, password]):
        print("Missing credentials in .env. Ensure UCTC_HOST, UCTC_USERNAME, UCTC_PASSWORD are set.")
        sys.exit(1)

    print(f"Connecting to {host} as {username}...")
    ts = time.strftime("%Y%m%d-%H%M%S")
    session = LiveNotebookSession(host, username, password, log_dir=Path(f"logs/kill-{ts}"))
    
    if not session.start():
        print("Failed to authenticate with the exchange.")
        sys.exit(1)

    print("Connected. Canceling ALL open orders...")
    canceled = session.cancel_all()
    print(f"Canceled {len(canceled)} open orders: {canceled}")

    # Give the exchange a second to process the cancellations and free up position caps
    # Just in case we were at the position limit 
    time.sleep(1.0)
    
    snap = session.snapshot()
    positions = snap.get("positions", {})
    
    print("\nCurrent Positions:")
    flattened = 0
    for symbol, qty in positions.items():
        if symbol == "cash" or qty == 0:
            continue
            
        side = "sell" if qty > 0 else "buy"
        abs_qty = abs(qty)
        
        print(f"  {symbol}: {qty} -> submitting MKT {side.upper()} {abs_qty}...")
        try:
            order_id = session.place_market(symbol=symbol, qty=abs_qty, side=side)
            print(f"    -> order placed: {order_id}")
            flattened += 1
        except Exception as e:
            print(f"  ! Failed to flatten {symbol}: {e}")
            
    if flattened == 0:
        print("  All flat. No positions to kill.")
    else:
        print("\nKill orders submitted. Sleeping for 2 seconds to await fills...")
        time.sleep(2.0)
        snap_final = session.snapshot()
        print("\nFinal Positions:")
        for symbol, qty in snap_final.get("positions", {}).items():
            if qty != 0:
                print(f"  {symbol}: {qty}")
                
    print("\nKill protocol complete.")
    # Exit gracefully, cleaning up the asyncio loop running in the thread
    sys.exit(0)


if __name__ == "__main__":
    main()
