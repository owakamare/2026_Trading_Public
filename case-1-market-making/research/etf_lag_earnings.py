"""
ETF Lag on A Earnings
=====================
Tests whether ETF lags A's jump after A earnings events.
"""

import json
import glob
from pathlib import Path
from datetime import datetime

def parse_ts(wt: str) -> float:
    wt = wt.replace("+00:00", "+0000").replace("Z", "+0000")
    try: return datetime.strptime(wt[:28], "%Y-%m-%dT%H:%M:%S.%f%z").timestamp()
    except: return datetime.strptime(wt[:24], "%Y-%m-%dT%H:%M:%S%z").timestamp()

def check_etf_lag():
    sessions = sorted(glob.glob("logs/obs-long-12h/session-*/events.jsonl"))[:3]
    
    delays = []
    
    for session_path in sessions:
        sym_prices = {"A": [], "ETF": []}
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
                    sym_prices[ev["symbol"]].append((parse_ts(wt), ev.get("mid_px")))
                        
                elif etype == "news":
                    nr = ev.get("news_release", {})
                    if nr.get("kind") == "structured" and nr.get("new_data", {}).get("structured_subtype") == "earnings":
                        if nr.get("new_data", {}).get("asset") == "A":
                            news_events.append((parse_ts(wt), "A", float(nr["new_data"]["value"])))
                                
        for ts, asset, eps in news_events:
            a_series = sym_prices["A"]
            etf_series = sym_prices["ETF"]
            
            a_pre = None
            for pt, ppx in a_series:
                if pt <= ts: a_pre = ppx
            
            etf_pre = None
            for pt, ppx in etf_series:
                if pt <= ts: etf_pre = ppx
                
            if a_pre is None or etf_pre is None: continue
            
            # Find when A moves by at least 5 ticks
            a_move_time = None
            a_move_px = None
            for pt, ppx in a_series:
                if pt > ts and abs(ppx - a_pre) >= 5.0:
                    a_move_time = pt
                    a_move_px = ppx
                    break
                    
            if not a_move_time: continue
            
            # Find when ETF moves by at least 1.5 ticks in the same direction
            etf_move_time = None
            etf_move_px = None
            direction = 1 if a_move_px > a_pre else -1
            
            for pt, ppx in etf_series:
                if pt > ts and (ppx - etf_pre) * direction >= 1.5:
                    etf_move_time = pt
                    etf_move_px = ppx
                    break
            
            if etf_move_time:
                lag = etf_move_time - a_move_time
                print(f"[A Earnings] A jumped at T+{a_move_time-ts:.3f}s. ETF jumped at T+{etf_move_time-ts:.3f}s. Lag = {lag:+.3f}s")
                delays.append((a_move_time-ts, etf_move_time-ts, lag))

if __name__ == "__main__":
    check_etf_lag()
