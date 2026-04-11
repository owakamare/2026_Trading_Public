"""
Aggressively Empirical Alpha Miner
==================================
Scans 3 sessions and broadly searches for:
1. Lead-Lag cross-correlations between EVERY pair of assets (A, B, C, ETF, R_CUT, R_HOLD, R_HIKE) across 1-sec to 5-sec horizons.
2. Short-term auto-correlation (Momentum vs Reversion) on 1s, 5s, 10s horizons.
"""

import json
import glob
from pathlib import Path
import numpy as np

def analyze_dataset():
    sessions = sorted(glob.glob("logs/obs-long-12h/session-*/events.jsonl"))[:3]
    assets = ["A", "B", "C", "ETF", "R_CUT", "R_HOLD", "R_HIKE"]
    
    # We will sample prices every 0.5 seconds
    # Then compute returns, and check cross-correlations
    
    returns_by_asset = {a: [] for a in assets}
    
    for session_path in sessions:
        # Build 0.5s price series
        prices = {a: {} for a in assets} 
        
        with open(session_path) as f:
            for line in f:
                if not line.strip(): continue
                try: ev = json.loads(line)
                except: continue
                
                if ev.get("event") == "top_of_book":
                    sym = ev.get("symbol")
                    if sym in assets:
                        wt = ev.get("wall_time", "").replace("+00:00", "Z")
                        try:
                            # Parse ISO 8601 string to timestamp
                            import datetime
                            dt = datetime.datetime.fromisoformat(wt.replace('Z', '+00:00'))
                            ts = dt.timestamp()
                            
                            mid = ev.get("mid_px")
                            if mid is not None:
                                # Bucket into 0.5s intervals
                                bucket = int(ts * 2) / 2.0
                                prices[sym][bucket] = mid
                        except: pass
        
        # Align all assets
        if not prices["A"]: continue
        
        min_b = min(prices["A"].keys())
        max_b = max(prices["A"].keys())
        
        # Forward fill
        filled = {a: [] for a in assets}
        last_px = {a: None for a in assets}
        
        time_grid = np.arange(min_b, max_b, 0.5)
        for b in time_grid:
            for a in assets:
                if b in prices[a]:
                    last_px[a] = prices[a][b]
                filled[a].append(last_px[a])
                
        # Compute 1s returns (lag = 2 buckets)
        lag_buckets = 2
        for i in range(lag_buckets, len(time_grid)):
            valid = True
            for a in assets:
                if filled[a][i] is None or filled[a][i-lag_buckets] is None:
                    valid = False
            
            if valid:
                for a in assets:
                    ret = filled[a][i] - filled[a][i-lag_buckets]
                    returns_by_asset[a].append(ret)

    print("--- 1-Second Return Cross-Correlations ---")
    print(f"{'':>8} " + " ".join([f"{a:>8}" for a in assets]))
    for a1 in assets:
        row = f"{a1:>8} "
        for a2 in assets:
            if not returns_by_asset[a1] or not returns_by_asset[a2]:
                row += f"{'N/A':>8} "
                continue
            corr = np.corrcoef(returns_by_asset[a1], returns_by_asset[a2])[0, 1]
            row += f"{corr:>8.3f} "
        print(row)
        
    print("\n--- Auto-Correlation (Momentum/Reversion) ---")
    print(f"{'Asset':>8} {'Lag 1s':>8} {'Lag 2s':>8} {'Lag 5s':>8}")
    
    for a in assets:
        rets = returns_by_asset[a]
        if not rets: continue
        
        row = f"{a:>8} "
        for lag in [2, 4, 10]: # 1s, 2s, 5s (since data is 1s returns, lagging them means correlation of T return vs T+lag return)
            if len(rets) <= lag:
                row += f"{'N/A':>8} "
                continue
            r1 = rets[:-lag]
            r2 = rets[lag:]
            corr = np.corrcoef(r1, r2)[0, 1]
            row += f"{corr:>8.3f} "
        print(row)
        
    print("\n--- Lead-Lag Analysis (Does A1 lead A2 by 1s?) ---")
    print("Values are Correlation of A1(t) with A2(t+1s). High value means A1 predicts A2.")
    print(f"{'A1\A2':>8} " + " ".join([f"{a:>8}" for a in assets]))
    for a1 in assets:
        row = f"{a1:>8} "
        for a2 in assets:
            r1 = returns_by_asset[a1][:-2] # t
            r2 = returns_by_asset[a2][2:]  # t+1s
            corr = np.corrcoef(r1, r2)[0, 1]
            row += f"{corr:>8.3f} "
        print(row)

if __name__ == "__main__":
    analyze_dataset()
