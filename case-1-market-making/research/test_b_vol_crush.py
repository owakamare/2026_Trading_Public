"""
B Options Volatility Crush Alpha
================================
Tests whether the implied straddle price on B (at the money) crushes (decreases)
after CPI or FedSpeak events.
"""

import json
import glob
from pathlib import Path
from datetime import datetime
import statistics

def parse_ts(wt: str) -> float:
    wt = wt.replace("+00:00", "+0000").replace("Z", "+0000")
    try: return datetime.strptime(wt[:28], "%Y-%m-%dT%H:%M:%S.%f%z").timestamp()
    except: return datetime.strptime(wt[:24], "%Y-%m-%dT%H:%M:%S%z").timestamp()

def test_vol_crush(sessions: list[str]):
    print(f"Scanning {len(sessions)} sessions for Vol Crush on B options...")
    
    crushes = []
    
    for session_path in sessions:
        tob = {"B": [], "B_C_1000": [], "B_P_1000": []}
        macro_events = []
        
        with open(session_path) as f:
            for line in f:
                if not line.strip(): continue
                try: ev = json.loads(line)
                except: continue
                
                wt = ev.get("wall_time")
                if not wt: continue
                etype = ev.get("event")
                
                if etype == "top_of_book" and ev.get("symbol") in tob:
                    if ev.get("best_bid_px") and ev.get("best_ask_px"):
                        tob[ev["symbol"]].append((parse_ts(wt), ev.get("best_bid_px"), ev.get("best_ask_px")))
                        
                elif etype == "news":
                    nr = ev.get("news_release", {})
                    kind = nr.get("kind")
                    nd = nr.get("new_data", {})
                    if kind == "structured" and nd.get("structured_subtype") == "cpi_print":
                        macro_events.append((parse_ts(wt), "CPI"))
                    elif kind == "unstructured" and nd.get("type") == "FedSpeak":
                        macro_events.append((parse_ts(wt), "FedSpeak"))
                        
        for ts, ev_type in macro_events:
            # We want to price the ATM straddle at T-1s and T+10s
            def get_straddle(target_ts):
                c_bid, c_ask, p_bid, p_ask = None, None, None, None
                for pt, b, a in tob["B_C_1000"]:
                    if pt <= target_ts: c_bid, c_ask = b, a
                for pt, b, a in tob["B_P_1000"]:
                    if pt <= target_ts: p_bid, p_ask = b, a
                if c_bid and c_ask and p_bid and p_ask:
                    return (c_ask + p_ask) # cost to buy straddle
                return None
                
            pre_cost = get_straddle(ts - 1.0)
            post_cost = get_straddle(ts + 10.0)
            
            if pre_cost and post_cost:
                crush = pre_cost - post_cost
                crushes.append((ev_type, crush))
                print(f"[{Path(session_path).parent.name}] {ev_type}: Pre-straddle={pre_cost:.1f}, Post-straddle={post_cost:.1f} -> Crush={crush:+.1f} ticks")

    if crushes:
        print(f"\nTotal Macro Events: {len(crushes)}")
        pos = [c for e, c in crushes if c > 0]
        print(f"Straddle Value Dropped (Vol Crush): {len(pos)}/{len(crushes)} = {len(pos)/len(crushes)*100:.1f}%")
        print(f"Mean Crush: {statistics.mean([c for e, c in crushes]):.1f} ticks")

if __name__ == "__main__":
    files = sorted(glob.glob("logs/obs-long-12h/session-*/events.jsonl"))
    test_vol_crush(files[:3])
