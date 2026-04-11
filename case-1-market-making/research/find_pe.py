"""
Find P/E Ratio for A and C
==========================
Calculates the exact P_E ratio for A by dividing pre-news price by the earnings value.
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

def find_pe_ratio():
    sessions = sorted(glob.glob("logs/obs-long-12h/session-*/events.jsonl"))[:3]
    
    for session_path in sessions:
        sym_prices = {"A": [], "C": []}
        news_events = []
        
        with open(session_path) as f:
            for line in f:
                if not line.strip(): continue
                try:
                    ev = json.loads(line)
                except: continue
                
                wt = ev.get("wall_time")
                if not wt: continue
                
                etype = ev.get("event")
                if etype == "top_of_book" and ev.get("symbol") in sym_prices:
                    ts = parse_ts(wt)
                    mid = ev.get("mid_px")
                    if mid is not None:
                        sym_prices[ev["symbol"]].append((ts, mid))
                        
                elif etype == "news":
                    nr = ev.get("news_release", {})
                    if nr.get("kind") == "structured":
                        nd = nr.get("new_data", {})
                        if nd.get("structured_subtype") == "earnings":
                            asset = nd.get("asset") or nr.get("symbol")
                            val = nd.get("value")
                            if asset in sym_prices and val:
                                news_events.append((parse_ts(wt), asset, float(val)))
                                
        for ts, asset, eps in news_events:
            series = sym_prices[asset]
            pre_px = None
            post_2s = None
            for pt, ppx in series:
                if pt <= ts: pre_px = ppx
                elif post_2s is None and pt > ts + 2.0: post_2s = ppx
            
            if pre_px and post_2s:
                if asset == "A":
                    implied_pe = post_2s / eps
                    print(f"[{asset}] EPS: {eps:.4f} -> Post-2s Px: {post_2s:.1f} | Implied P/E: {implied_pe:.2f} (Pre Px: {pre_px:.1f})")
                elif asset == "C":
                    implied_pe = post_2s / eps
                    print(f"[{asset}] EPS: {eps:.4f} -> Post-2s Px: {post_2s:.1f} | Implied P/E (ignoring bonds): {implied_pe:.2f}")

if __name__ == "__main__":
    find_pe_ratio()
