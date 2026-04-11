"""
Post-News Overshoot Analysis (Fast - 8 session sample)
======================================================
Analyzes 8 evenly spaced sessions for news overshoot patterns.
"""

import json
import glob
import statistics
from pathlib import Path
from datetime import datetime

RATE_SYMBOLS = {"R_HIKE", "R_CUT", "R_HOLD"}
PEAK_WINDOW_S = 10.0

def parse_ts(wt: str) -> float:
    wt = wt.replace("+00:00", "+0000").replace("Z", "+0000")
    try:
        return datetime.strptime(wt[:28], "%Y-%m-%dT%H:%M:%S.%f%z").timestamp()
    except ValueError:
        return datetime.strptime(wt[:24], "%Y-%m-%dT%H:%M:%S%z").timestamp()

def analyze_session(filepath: str) -> list[dict]:
    news_list = []
    sym_prices = {sym: [] for sym in RATE_SYMBOLS}
    
    with open(filepath) as f:
        for line in f:
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            wt = ev.get("wall_time")
            if not wt:
                continue
            
            etype = ev.get("event")
            
            if etype == "top_of_book" and ev.get("symbol") in RATE_SYMBOLS:
                ts = parse_ts(wt)
                mid = ev.get("mid_px")
                bid = ev.get("best_bid_px")
                ask = ev.get("best_ask_px")
                if mid is not None:
                    spread = (ask - bid) if (bid is not None and ask is not None) else None
                    sym_prices[ev["symbol"]].append((ts, mid, spread))
            
            elif etype == "news":
                nr = ev.get("news_release", {})
                kind = nr.get("kind")
                nd = nr.get("new_data", {})
                tick = nr.get("tick")
                
                news_type = None
                if kind == "structured" and nd.get("structured_subtype") == "cpi_print":
                    news_type = "CPI"
                elif kind == "unstructured" and nd.get("type") == "FedSpeak":
                    news_type = "FedSpeak"
                
                if news_type:
                    news_list.append((parse_ts(wt), news_type, tick, nd))
    
    if not news_list:
        return []
    
    results = []
    
    for (news_ts, news_type, tick, nd) in news_list:
        for sym in RATE_SYMBOLS:
            series = sym_prices[sym]
            if not series:
                continue
            
            # Find pre-news price via binary search
            pre_price = None
            pre_spread = None
            lo, hi = 0, len(series) - 1
            while lo <= hi:
                m = (lo + hi) // 2
                if series[m][0] <= news_ts:
                    pre_price = series[m][1]
                    pre_spread = series[m][2]
                    lo = m + 1
                else:
                    hi = m - 1
            
            if pre_price is None:
                continue
            
            start_idx = lo
            max_mid = pre_price
            min_mid = pre_price
            peak_spreads = []
            settled = {}
            
            for i in range(start_idx, len(series)):
                ts_i, mid_i, sp_i = series[i]
                dt = ts_i - news_ts
                
                if dt <= PEAK_WINDOW_S:
                    max_mid = max(max_mid, mid_i)
                    min_mid = min(min_mid, mid_i)
                    if sp_i is not None:
                        peak_spreads.append(sp_i)
                
                for h in [5, 10, 20, 30]:
                    if h not in settled and dt >= h:
                        prev = series[i-1] if i > 0 else series[i]
                        settled[h] = (prev[1], prev[2])
                
                if dt > 35:
                    break
            
            for h in [5, 10, 20, 30]:
                if h not in settled:
                    settled[h] = (series[-1][1], series[-1][2])
            
            s30 = settled[30][0]
            final_move = s30 - pre_price
            
            up_exc = max_mid - pre_price
            dn_exc = pre_price - min_mid
            
            if abs(up_exc) >= abs(dn_exc):
                peak_exc = up_exc
                peak_p = max_mid
            else:
                peak_exc = -dn_exc
                peak_p = min_mid
            
            ov_ratio = None
            ov_ticks = None
            if abs(final_move) >= 2:
                if (peak_exc > 0 and final_move > 0) or (peak_exc < 0 and final_move < 0):
                    ov_ratio = abs(peak_exc) / abs(final_move)
                    ov_ticks = abs(peak_exc) - abs(final_move)
            
            avg_sp = statistics.mean(peak_spreads) if peak_spreads else None
            
            results.append({
                "session": Path(filepath).parent.name[:12],
                "news_type": news_type,
                "tick": tick,
                "symbol": sym,
                "pre_price": pre_price,
                "peak_price": peak_p,
                "peak_excursion": peak_exc,
                "settled_5s": settled[5][0],
                "settled_10s": settled[10][0],
                "settled_20s": settled[20][0],
                "settled_30s": s30,
                "final_move": final_move,
                "overshoot_ratio": ov_ratio,
                "overshoot_ticks": ov_ticks,
                "avg_spread_peak": avg_sp,
                "spread_at_settle": settled[30][1],
            })
    
    return results

def main():
    files = sorted(glob.glob("logs/obs-long-12h/session-*/events.jsonl"))
    # Sample 8 evenly spaced sessions
    step = max(1, len(files) // 8)
    sampled = files[::step][:8]
    print(f"Analyzing {len(sampled)} sessions (sampled from {len(files)} total)...")
    
    all_results = []
    for i, f in enumerate(sampled):
        sess = Path(f).parent.name
        results = analyze_session(f)
        all_results.extend(results)
        print(f"  [{i+1}/{len(sampled)}] {sess}: {len(results)} news-symbol obs")
    
    print(f"\nTotal news-symbol observations: {len(all_results)}")
    
    meaningful = [r for r in all_results if abs(r["final_move"]) >= 2]
    overshoots = [r for r in meaningful if r["overshoot_ratio"] is not None and r["overshoot_ratio"] > 1.0]
    no_move = [r for r in all_results if abs(r["final_move"]) < 2]
    
    print(f"No meaningful move (|move| < 2 ticks): {len(no_move)}")
    print(f"Meaningful moves (|move| >= 2 ticks): {len(meaningful)}")
    print(f"Of those, overshoots (ratio > 1.0): {len(overshoots)}")
    if meaningful:
        print(f"Overshoot frequency: {len(overshoots)}/{len(meaningful)} = {len(overshoots)/len(meaningful)*100:.1f}%")
    
    for news_type in ["CPI", "FedSpeak"]:
        sub_all = [r for r in all_results if r["news_type"] == news_type]
        sub_m = [r for r in meaningful if r["news_type"] == news_type]
        sub_o = [r for r in overshoots if r["news_type"] == news_type]
        print(f"\n{'='*50}")
        print(f"  {news_type}")
        print(f"{'='*50}")
        print(f"  Total obs: {len(sub_all)}")
        print(f"  With meaningful move: {len(sub_m)}")
        print(f"  With overshoot: {len(sub_o)}")
        if sub_m:
            print(f"  Overshoot freq (of meaningful): {len(sub_o)/len(sub_m)*100:.1f}%")
        if sub_o:
            ratios = sorted([r["overshoot_ratio"] for r in sub_o])
            ticks = sorted([r["overshoot_ticks"] for r in sub_o])
            spreads = [r["avg_spread_peak"] for r in sub_o if r["avg_spread_peak"] is not None]
            print(f"  Overshoot ratio: mean={statistics.mean(ratios):.2f} median={statistics.median(ratios):.2f} p25={ratios[len(ratios)//4]:.2f} p75={ratios[3*len(ratios)//4]:.2f}")
            print(f"  Overshoot ticks: mean={statistics.mean(ticks):.1f} median={statistics.median(ticks):.1f} max={max(ticks):.1f}")
            if spreads:
                print(f"  Avg spread during peak window: mean={statistics.mean(spreads):.1f} median={statistics.median(spreads):.1f}")
            
            # Theoretical P&L: fade at peak, exit at T+30
            net_pnls = []
            for r in sub_o:
                gross = r["overshoot_ticks"]
                cost = (r["avg_spread_peak"] or 6) + (r["spread_at_settle"] or 6)
                net_pnls.append(gross - cost)
            profitable = [p for p in net_pnls if p > 0]
            print(f"  Theoretical net PnL/unit (fade peak, exit T+30): mean={statistics.mean(net_pnls):.1f} median={statistics.median(net_pnls):.1f}")
            print(f"  % profitable after spread: {len(profitable)}/{len(net_pnls)} = {len(profitable)/len(net_pnls)*100:.1f}%")
        
        # Also show what happens if you DON'T filter for overshoot — just blindly fade every move
        if sub_m:
            print(f"\n  --- BLIND FADE (all meaningful {news_type} events) ---")
            blind_pnls = []
            for r in sub_m:
                # If you faded at T+5s and exited at T+30s
                move_at_5 = r["settled_5s"] - r["pre_price"]
                move_at_30 = r["settled_30s"] - r["pre_price"]
                reversion = move_at_5 - move_at_30  # positive if price reverted
                cost = (r["avg_spread_peak"] or 6) * 2
                blind_pnls.append(reversion - cost)
            blind_prof = [p for p in blind_pnls if p > 0]
            print(f"  Blind fade PnL/unit (enter T+5, exit T+30): mean={statistics.mean(blind_pnls):.1f} median={statistics.median(blind_pnls):.1f}")
            print(f"  % profitable: {len(blind_prof)}/{len(blind_pnls)} = {len(blind_prof)/len(blind_pnls)*100:.1f}%")
    
    # Move magnitude distribution
    print(f"\n{'='*50}")
    print(f"  MOVE MAGNITUDE DISTRIBUTION (|move|>=2)")
    print(f"{'='*50}")
    if meaningful:
        moves = sorted([abs(r["final_move"]) for r in meaningful])
        for label, idx in [("p10", int(len(moves)*0.1)), ("p25", len(moves)//4), ("p50", len(moves)//2), ("p75", 3*len(moves)//4), ("p90", int(len(moves)*0.9)), ("max", -1)]:
            print(f"  {label}: {moves[idx]:.1f} ticks")
    
    # Top 15 biggest overshoots
    print(f"\n{'='*50}")
    print(f"  TOP 15 BIGGEST OVERSHOOTS")
    print(f"{'='*50}")
    top = sorted(overshoots, key=lambda r: abs(r["overshoot_ticks"]), reverse=True)[:15]
    print(f"{'Session':>12} {'Type':>8} {'Tick':>5} {'Sym':>6} {'Pre':>6} {'Peak':>6} {'Set30':>6} {'Move':>6} {'OvTk':>6} {'Ratio':>5} {'Sprd':>5}")
    for r in top:
        print(f"{r['session']:>12} {r['news_type']:>8} {r['tick']:>5} {r['symbol']:>6} {r['pre_price']:>6.0f} {r['peak_price']:>6.0f} {r['settled_30s']:>6.0f} {r['final_move']:>6.0f} {r['overshoot_ticks']:>6.0f} {r['overshoot_ratio']:>5.1f} {(r['avg_spread_peak'] or 0):>5.0f}")
    
    # Reversion speed
    print(f"\n{'='*50}")
    print(f"  REVERSION SPEED (overshoots only)")
    print(f"{'='*50}")
    for h in [5, 10, 20, 30]:
        key = f"settled_{h}s"
        rev_pcts = []
        for r in overshoots:
            sh = r.get(key)
            if sh is None:
                continue
            excess_at_peak = r["peak_excursion"] - r["final_move"]
            if abs(excess_at_peak) < 1:
                continue
            excess_remaining = (sh - r["pre_price"]) - r["final_move"]
            rev_pct = 1.0 - abs(excess_remaining) / abs(excess_at_peak)
            rev_pcts.append(rev_pct)
        if rev_pcts:
            print(f"  T+{h:>2}s: mean {statistics.mean(rev_pcts)*100:.0f}% reverted | median {statistics.median(rev_pcts)*100:.0f}% (n={len(rev_pcts)})")

if __name__ == "__main__":
    main()
