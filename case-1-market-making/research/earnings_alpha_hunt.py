"""
Earnings Alpha Hunt
===================
Tests the First Principles memo hypothesis:
1. Online rolling baseline of earnings (per asset A and C)
2. Surprise = value - baseline
3. Evaluate if sign(surprise) correctly predicts sign(Δ Price) at T+2s
"""

import json
import glob
from pathlib import Path
from datetime import datetime
import statistics

def parse_ts(wt: str) -> float:
    wt = wt.replace("+00:00", "+0000").replace("Z", "+0000")
    try:
        return datetime.strptime(wt[:28], "%Y-%m-%dT%H:%M:%S.%f%z").timestamp()
    except ValueError:
        return datetime.strptime(wt[:24], "%Y-%m-%dT%H:%M:%S%z").timestamp()

def analyze_earnings_surprise(sessions: list[str]):
    print(f"Scanning {len(sessions)} sessions...")
    
    total_obs = 0
    correct_dir = 0
    moves = []
    
    for session_path in sessions:
        sym_prices = {"A": [], "C": []}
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
                            if asset in sym_prices and val is not None:
                                news_events.append((parse_ts(wt), asset, float(val)))
        
        # Calculate Rolling Baseline per asset
        baselines = {"A": [], "C": []}
        
        for ts, asset, val in news_events:
            series = sym_prices[asset]
            if not series: continue
            
            # Find pre-news and post_2s
            pre_px = None
            post_2s = None
            
            for (pt, ppx) in series:
                if pt <= ts:
                    pre_px = ppx
                elif post_2s is None and pt > ts + 2.0:
                    post_2s = ppx
                    break
            
            if pre_px is None or post_2s is None:
                continue
                
            move = post_2s - pre_px
            if abs(move) < 2.0:
                # Need a meaningful move to test dir
                baselines[asset].append(val)
                continue
            
            # Calculate surprise
            if len(baselines[asset]) >= 3:
                baseline = statistics.mean(baselines[asset][-10:]) # EWMA-ish
                surprise = val - baseline
                
                # Check directional alignment
                if (surprise > 0 and move > 0) or (surprise < 0 and move < 0):
                    correct_dir += 1
                total_obs += 1
                moves.append(abs(move))
            
            # Add to baseline for next time
            baselines[asset].append(val)

    print(f"\nTotal testable earnings shocks: {total_obs}")
    if total_obs > 0:
        print(f"Correct Direction Prediction: {correct_dir}/{total_obs} = {correct_dir/total_obs*100:.1f}%")
        print(f"Mean Abs Move: {statistics.mean(moves):.1f} ticks")

if __name__ == "__main__":
    files = sorted(glob.glob("logs/obs-long-12h/session-*/events.jsonl"))
    # Run on 10 sessions for a reliable sample
    analyze_earnings_surprise(files[:10])
