"""
Fast Test: C leads Rates
========================
"""

import json
import glob
import numpy as np

def test_fast():
    sessions = sorted(glob.glob("logs/obs-long-12h/session-*/events.jsonl"))[:3]
    
    pnl = []
    
    for session_path in sessions:
        # Load C, R_CUT, R_HIKE into 0.1s buckets
        c_px, r_cut_ask, r_hike_ask, r_cut_bid, r_hike_bid = {}, {}, {}, {}, {}
        
        with open(session_path) as f:
            for line in f:
                if not line.strip(): continue
                try: ev = json.loads(line)
                except: continue
                if ev.get("event") == "top_of_book":
                    sym = ev.get("symbol")
                    if sym in ["C", "R_CUT", "R_HIKE"]:
                        wt = ev.get("wall_time", "").replace("+00:00", "Z")
                        try:
                            import datetime
                            dt = datetime.datetime.fromisoformat(wt.replace('Z', '+00:00'))
                            ts = dt.timestamp()
                            bucket = int(ts * 10) / 10.0
                            
                            if sym == "C" and ev.get("mid_px"): c_px[bucket] = ev.get("mid_px")
                            elif sym == "R_CUT":
                                if ev.get("best_ask_px"): r_cut_ask[bucket] = ev.get("best_ask_px")
                                if ev.get("best_bid_px"): r_cut_bid[bucket] = ev.get("best_bid_px")
                            elif sym == "R_HIKE":
                                if ev.get("best_ask_px"): r_hike_ask[bucket] = ev.get("best_ask_px")
                                if ev.get("best_bid_px"): r_hike_bid[bucket] = ev.get("best_bid_px")
                        except: pass
                        
        if not c_px: continue
        min_b = min(c_px.keys())
        max_b = max(c_px.keys())
        
        c = np.full(int((max_b - min_b)*10)+1, np.nan)
        rc_a = np.full(int((max_b - min_b)*10)+1, np.nan)
        rh_a = np.full(int((max_b - min_b)*10)+1, np.nan)
        rc_b = np.full(int((max_b - min_b)*10)+1, np.nan)
        rh_b = np.full(int((max_b - min_b)*10)+1, np.nan)
        
        last_c, last_rc_a, last_rh_a, last_rc_b, last_rh_b = np.nan, np.nan, np.nan, np.nan, np.nan
        for i, b in enumerate(np.arange(min_b, max_b + 0.05, 0.1)):
            b = round(b, 1)
            if b in c_px: last_c = c_px[b]
            if b in r_cut_ask: last_rc_a = r_cut_ask[b]
            if b in r_hike_ask: last_rh_a = r_hike_ask[b]
            if b in r_cut_bid: last_rc_b = r_cut_bid[b]
            if b in r_hike_bid: last_rh_b = r_hike_bid[b]
            
            c[i], rc_a[i], rh_a[i], rc_b[i], rh_b[i] = last_c, last_rc_a, last_rh_a, last_rc_b, last_rh_b

        # Detect C drops
        for i in range(10, len(c)-50):
            move = c[i] - c[i-10]
            if abs(move) >= 5.0:
                if move > 0: # C up -> Buy R_CUT
                    entry = rc_a[i]
                    exit = rc_b[i+50] # 5s later
                else: # C down -> Buy R_HIKE
                    entry = rh_a[i]
                    exit = rh_b[i+50]
                
                if not np.isnan(entry) and not np.isnan(exit):
                    pnl.append(exit - entry)
                    
    pos = [p for p in pnl if p > 0]
    print(f"Trades: {len(pnl)}, Win Rate: {len(pos)/max(1,len(pnl))*100:.1f}%, Mean PnL: {np.nanmean(pnl):.2f}")

if __name__ == "__main__":
    test_fast()
