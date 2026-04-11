"""
Find Delta P/E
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

def find_delta_pe():
    sessions = sorted(glob.glob("logs/obs-long-12h/session-*/events.jsonl"))[:3]
    
    for session_path in sessions:
        sym_prices = {"A": [], "C": []}
        news_events = []
        
        with open(session_path) as f:
            for line in f:
                if not line.strip(): continue
                try: ev = json.loads(line)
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
                    if nr.get("kind") == "structured" and nr.get("new_data", {}).get("structured_subtype") == "earnings":
                        asset = nr.get("new_data", {}).get("asset") or nr.get("symbol")
                        val = nr.get("new_data", {}).get("value")
                        if asset in sym_prices and val:
                            news_events.append((parse_ts(wt), asset, float(val)))
                                
        prev_eps = {"A": None, "C": None}
        for ts, asset, eps in news_events:
            series = sym_prices[asset]
            pre_px = None
            post_px = None
            for pt, ppx in series:
                if pt <= ts: pre_px = ppx
                elif post_px is None and pt > ts + 2.0: post_px = ppx
            
            if pre_px and post_px:
                old_eps = prev_eps[asset]
                if old_eps is not None:
                    delta_eps = eps - old_eps
                    delta_px = post_px - pre_px
                    if abs(delta_eps) > 0.001:
                        implied_pe = delta_px / delta_eps
                        print(f"[{asset}] dEPS: {delta_eps:+.4f} dPx: {delta_px:+.1f} -> Implied P/E: {implied_pe:.1f}")
                prev_eps[asset] = eps

if __name__ == "__main__":
    find_delta_pe()
