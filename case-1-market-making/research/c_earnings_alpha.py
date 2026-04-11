"""
C Earnings Alpha Scan
=====================
Scans 3 sessions for structured 'earnings' news events for stock C and analyzes the price reaction.
"""

import json
import glob
from pathlib import Path
from datetime import datetime

def parse_ts(wt: str) -> float:
    wt = wt.replace("+00:00", "+0000").replace("Z", "+0000")
    try:
        return datetime.strptime(wt[:28], "%Y-%m-%dT%H:%M:%S.%f%z").timestamp()
    except ValueError:
        return datetime.strptime(wt[:24], "%Y-%m-%dT%H:%M:%S%z").timestamp()

def analyze_c_earnings(sessions: list[str]):
    print(f"Scanning {len(sessions)} sessions for C earnings events...")
    
    for session_path in sessions:
        c_prices = []
        news_events = []
        
        with open(session_path) as f:
            for line in f:
                if not line.strip(): continue
                try:
                    ev = json.loads(line)
                except:
                    continue
                
                wt = ev.get("wall_time")
                if not wt: continue
                
                etype = ev.get("event")
                
                if etype == "top_of_book" and ev.get("symbol") == "C":
                    ts = parse_ts(wt)
                    mid = ev.get("mid_px")
                    if mid is not None:
                        c_prices.append((ts, mid))
                
                elif etype == "news":
                    nr = ev.get("news_release", {})
                    if nr.get("kind") == "structured" and nr.get("symbol") == "C":
                        nd = nr.get("new_data", {})
                        if nd.get("structured_subtype") == "earnings":
                            news_events.append((parse_ts(wt), nd))
                            
        for ts, nd in news_events:
            print(f"\n[{Path(session_path).parent.name}] C Earnings: {nd}")
            
            if not c_prices: continue
            
            pre_px = None
            post_05s = None
            post_2s = None
            post_5s = None
            post_30s = None
            
            for (pt, ppx) in c_prices:
                if pt <= ts:
                    pre_px = ppx
                elif post_05s is None and pt > ts + 0.5:
                    post_05s = ppx
                elif post_2s is None and pt > ts + 2.0:
                    post_2s = ppx
                elif post_5s is None and pt > ts + 5.0:
                    post_5s = ppx
                elif post_30s is None and pt > ts + 30.0:
                    post_30s = ppx
            
            print(f"  Pre-News : {pre_px}")
            print(f"  T+0.5s   : {post_05s} (move: {post_05s - pre_px if post_05s and pre_px else 'N/A'})")
            print(f"  T+2.0s   : {post_2s} (move: {post_2s - pre_px if post_2s and pre_px else 'N/A'})")
            print(f"  T+5.0s   : {post_5s} (move: {post_5s - pre_px if post_5s and pre_px else 'N/A'})")
            print(f"  T+30s    : {post_30s} (move: {post_30s - pre_px if post_30s and pre_px else 'N/A'})")

if __name__ == "__main__":
    files = sorted(glob.glob("logs/obs-long-12h/session-*/events.jsonl"))
    analyze_c_earnings(files[:3])
