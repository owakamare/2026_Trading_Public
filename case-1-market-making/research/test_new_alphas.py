"""
C-Led Rates and A Momentum Edge Tester
======================================
Tests two very simple alpha signals:
1. Pure Momentum on A: If A moved > 3 ticks in last 1s, keep betting in that direction. 
2. C leads Rates: If C moved > 3 ticks in last 1s, bet that Rates (R_CUT or R_HIKE) will follow.
"""

import json
import glob
from pathlib import Path
from collections import defaultdict

def test_new_alphas():
    sessions = sorted(glob.glob("logs/obs-long-12h/session-*/events.jsonl"))[:3]
    
    a_mom_pnl = []
    c_rates_pnl = []
    
    for session_path in sessions:
        prices = defaultdict(list)
        
        with open(session_path) as f:
            for line in f:
                if not line.strip(): continue
                try: ev = json.loads(line)
                except: continue
                
                if ev.get("event") == "top_of_book":
                    sym = ev.get("symbol")
                    wt = ev.get("wall_time", "").replace("+00:00", "Z")
                    try:
                        import datetime
                        dt = datetime.datetime.fromisoformat(wt.replace('Z', '+00:00'))
                        ts = dt.timestamp()
                        mid = ev.get("mid_px")
                        
                        if mid is not None:
                            prices[sym].append((ts, mid, ev.get("best_bid_px"), ev.get("best_ask_px")))
                    except: pass
                    
        # Strategy 1: A Momentum
        for pt, mid, bid, ask in prices["A"]:
            # lookback 1s
            past_mids = [m for t, m, b, a in prices["A"] if pt - 1.0 <= t < pt]
            if not past_mids: continue
            old_mid = past_mids[0]
            move = mid - old_mid
            
            if abs(move) >= 3.0:
                # bet we continue
                dir = 1 if move > 0 else -1
                
                # Check hold for 5s
                fut_mids = [(t,b,a) for t, m, b, a in prices["A"] if t >= pt and t <= pt + 5.0]
                if not fut_mids: continue
                exit_b, exit_a = fut_mids[-1][1], fut_mids[-1][2]
                
                if dir == 1 and ask and exit_b:
                    pnl = exit_b - ask
                    a_mom_pnl.append(pnl)
                elif dir == -1 and bid and exit_a:
                    pnl = bid - exit_a
                    a_mom_pnl.append(pnl)
                    
        # Strategy 2: C leads Rates
        # If C drops, it means Hawkish (rates up). R_HIKE should go up.
        # If C drops -> bet R_HIKE up.
        for pt, mid, bid, ask in prices["C"]:
            past_mids = [m for t, m, b, a in prices["C"] if pt - 1.0 <= t < pt]
            if not past_mids: continue
            
            old_mid = past_mids[0]
            move = mid - old_mid
            
            if abs(move) >= 5.0:
                # Big move in C. Check Rates at same time.
                dir = 1 if move > 0 else -1
                
                # If C went up (dovish), R_CUT goes up, R_HIKE goes down.
                # So let's buy R_CUT if C went up. Buy R_HIKE if C went down.
                target_sym = "R_CUT" if dir == 1 else "R_HIKE"
                
                # Find target's current ask and future bid
                t_curr = [a for t,m,b,a in prices[target_sym] if t <= pt]
                if not t_curr or not t_curr[-1]: continue
                entry_ask = t_curr[-1]
                
                t_fut = [(t,b,a) for t,m,b,a in prices[target_sym] if t >= pt and t <= pt + 5.0]
                if not t_fut: continue
                exit_bid = t_fut[-1][1]
                
                if entry_ask and exit_bid:
                    pnl = exit_bid - entry_ask
                    c_rates_pnl.append(pnl)
                    
    print(f"--- A Momentum ---")
    pos = [p for p in a_mom_pnl if p > 0]
    print(f"Trades: {len(a_mom_pnl)}, Win Rate: {len(pos)/len(a_mom_pnl)*100 if a_mom_pnl else 0:.1f}%, Mean PnL: {sum(a_mom_pnl)/len(a_mom_pnl) if a_mom_pnl else 0:.2f}")

    print(f"\n--- C leads Rates (Buy R_CUT on C up, Buy R_HIKE on C down) ---")
    pos_c = [p for p in c_rates_pnl if p > 0]
    print(f"Trades: {len(c_rates_pnl)}, Win Rate: {len(pos_c)/len(c_rates_pnl)*100 if c_rates_pnl else 0:.1f}%, Mean PnL: {sum(c_rates_pnl)/len(c_rates_pnl) if c_rates_pnl else 0:.2f}")

if __name__ == "__main__":
    test_new_alphas()
