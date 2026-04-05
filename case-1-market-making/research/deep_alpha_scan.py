#!/usr/bin/env python3
"""
Deep alpha scan across 12h observation logs.
Streams events.jsonl files efficiently, builds structured time-series,
and computes novel signal candidates.

Output: JSON report + printed summary.
"""
import json, os, sys, glob, math, time
from collections import defaultdict, deque
from pathlib import Path
import argparse

# ── CONFIG ──────────────────────────────────────────────────────────────
SYMBOLS = ["A", "B", "C", "ETF", "R_CUT", "R_HOLD", "R_HIKE"]
OPTION_SYMBOLS = ["B_C_950", "B_P_950", "B_C_1000", "B_P_1000", "B_C_1050", "B_P_1050"]
ALL_SYMBOLS = SYMBOLS + OPTION_SYMBOLS
RATE_SYMBOLS = ["R_CUT", "R_HOLD", "R_HIKE"]

def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("log_dir", help="Path to obs-long-12h directory")
    p.add_argument("--max-sessions", type=int, default=48)
    p.add_argument("--out", default=None, help="JSON output path")
    return p.parse_args()

# ── DATA STRUCTURES ─────────────────────────────────────────────────────

class SessionData:
    def __init__(self, session_id):
        self.session_id = session_id
        self.tob_updates = []     # (t, symbol, bid, ask, mid)
        self.trades = []          # (t, symbol, price, qty)
        self.news = []            # (t, news_dict)
        self.resolutions = []     # (t, market_id, winning_symbol, tick)
        self.t_start = None
        self.t_end = None

def parse_wall_time(wt_str):
    """Parse wall_time string to float seconds (relative)."""
    # Format: "2026-04-05T02:06:57.394+00:00"
    from datetime import datetime, timezone
    try:
        # strip timezone for simplicity, all are +00:00
        dt = datetime.fromisoformat(wt_str)
        return dt.timestamp()
    except:
        return 0

def process_session(events_path, session_id):
    """Process one session's events into structured data."""
    sd = SessionData(session_id)
    
    with open(events_path) as f:
        for line in f:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            
            event_type = ev.get("event", "")
            wt = ev.get("wall_time", "")
            t = parse_wall_time(wt) if wt else 0
            
            if sd.t_start is None or (t > 0 and t < sd.t_start):
                sd.t_start = t
            if t > 0:
                sd.t_end = t
            
            if event_type == "top_of_book":
                sym = ev.get("symbol", "")
                bid = ev.get("best_bid_px")
                ask = ev.get("best_ask_px")
                mid = ev.get("mid_px")
                if bid is not None and ask is not None and mid is not None:
                    sd.tob_updates.append((t, sym, float(bid), float(ask), float(mid)))
            
            elif event_type == "trade":
                sym = ev.get("symbol", "")
                px = ev.get("price", 0)
                qty = ev.get("qty", 0)
                sd.trades.append((t, sym, float(px), int(qty)))
            
            elif event_type == "news":
                sd.news.append((t, ev.get("news_release", {})))
            
            elif event_type == "market_resolved":
                sd.resolutions.append((
                    t,
                    ev.get("market_id", ""),
                    ev.get("winning_symbol", ""),
                    ev.get("tick", 0),
                ))
    
    return sd

# ── ANALYSIS FUNCTIONS ──────────────────────────────────────────────────

def build_time_grid(tob_updates, symbols, grid_sec=0.5):
    """Build aligned time-series grids from raw TOB updates."""
    if not tob_updates:
        return {}, []
    
    t_min = tob_updates[0][0]
    t_max = tob_updates[-1][0]
    
    grid_times = []
    t = t_min
    while t <= t_max:
        grid_times.append(t)
        t += grid_sec
    
    grids = {}
    latest = {}
    
    update_idx = 0
    for gt in grid_times:
        while update_idx < len(tob_updates) and tob_updates[update_idx][0] <= gt:
            _, sym, bid, ask, mid = tob_updates[update_idx]
            latest[sym] = (bid, ask, mid)
            update_idx += 1
        
        for sym in symbols:
            if sym in latest:
                if sym not in grids:
                    grids[sym] = []
                b, a, m = latest[sym]
                grids[sym].append((gt, b, a, m))
    
    return grids, grid_times

def analyze_cross_asset_leadlag(grids, grid_times):
    """Compute lead-lag correlations between all symbol pairs."""
    results = []
    
    returns = {}
    for sym, data in grids.items():
        if len(data) < 20:
            continue
        mids = [d[3] for d in data]
        rets = []
        for i in range(1, len(mids)):
            if mids[i-1] > 0:
                rets.append(mids[i] - mids[i-1])  # tick changes, not pct
            else:
                rets.append(0)
        returns[sym] = rets
    
    syms = sorted(returns.keys())
    
    for i, s1 in enumerate(syms):
        for s2 in syms[i+1:]:
            r1 = returns[s1]
            r2 = returns[s2]
            n = min(len(r1), len(r2))
            if n < 20:
                continue
            
            corr_0 = _corr(r1[:n], r2[:n])
            
            # Test both directions at multiple lags
            for lag in [1, 2, 3, 5, 10]:
                if n > lag + 5:
                    # s1 leads s2
                    c = _corr(r1[:n-lag], r2[lag:n])
                    if abs(c) > 0.03:
                        results.append({
                            "leader": s1, "follower": s2,
                            "lag_steps": lag,
                            "lag_sec": lag * 0.5,
                            "corr": round(c, 4),
                            "contemp_corr": round(corr_0, 4),
                            "n": n - lag,
                        })
                    # s2 leads s1
                    c2 = _corr(r2[:n-lag], r1[lag:n])
                    if abs(c2) > 0.03:
                        results.append({
                            "leader": s2, "follower": s1,
                            "lag_steps": lag,
                            "lag_sec": lag * 0.5,
                            "corr": round(c2, 4),
                            "contemp_corr": round(corr_0, 4),
                            "n": n - lag,
                        })
    
    results.sort(key=lambda x: abs(x["corr"]), reverse=True)
    return results

def analyze_trade_flow_impact(trades, tob_updates, symbols):
    """Analyze trade flow imbalance -> future price move using trades that have aggressor side info."""
    # Infer aggressor side by comparing trade price to last known mid
    results = {}
    
    # Build mid lookup per symbol
    sym_mids = defaultdict(list)
    for t, sym, bid, ask, mid in tob_updates:
        sym_mids[sym].append((t, mid))
    
    for sym in symbols:
        sym_trades = [(t, px, qty) for t, s, px, qty in trades if s == sym]
        mids = sym_mids.get(sym, [])
        
        if len(sym_trades) < 20 or len(mids) < 20:
            continue
        
        t_min = mids[0][0]
        t_max = mids[-1][0]
        bucket_size = 2.0
        n_buckets = int((t_max - t_min) / bucket_size) + 1
        if n_buckets < 10:
            continue
        
        buy_flow = [0.0] * n_buckets
        sell_flow = [0.0] * n_buckets
        
        # Infer side: trade price > last mid = buy aggressor, < = sell
        mid_idx = 0
        last_mid = mids[0][1]
        for t, px, qty in sym_trades:
            while mid_idx < len(mids) - 1 and mids[mid_idx + 1][0] <= t:
                mid_idx += 1
                last_mid = mids[mid_idx][1]
            
            idx = int((t - t_min) / bucket_size)
            if 0 <= idx < n_buckets:
                if px >= last_mid:
                    buy_flow[idx] += qty
                else:
                    sell_flow[idx] += qty
        
        # Get mid at bucket start
        bucket_mids = [None] * n_buckets
        mid_idx = 0
        for i in range(n_buckets):
            bt = t_min + i * bucket_size
            while mid_idx < len(mids) - 1 and mids[mid_idx + 1][0] <= bt:
                mid_idx += 1
            bucket_mids[i] = mids[mid_idx][1]
        
        for horizon in [1, 2, 5, 10]:
            flow_ret_pairs = []
            for i in range(n_buckets - horizon):
                if bucket_mids[i] is None or bucket_mids[i + horizon] is None:
                    continue
                if bucket_mids[i] == 0:
                    continue
                
                total = buy_flow[i] + sell_flow[i]
                if total == 0:
                    continue
                imbalance = (buy_flow[i] - sell_flow[i]) / total
                future_ret = (bucket_mids[i + horizon] - bucket_mids[i]) / bucket_mids[i]
                flow_ret_pairs.append((imbalance, future_ret))
            
            if len(flow_ret_pairs) < 20:
                continue
            
            imb = [x[0] for x in flow_ret_pairs]
            ret = [x[1] for x in flow_ret_pairs]
            c = _corr(imb, ret)
            
            strong_buy = [r for i, r in flow_ret_pairs if i > 0.5]
            strong_sell = [r for i, r in flow_ret_pairs if i < -0.5]
            
            key = f"{sym}_h{horizon}"
            results[key] = {
                "symbol": sym, "horizon_sec": horizon * bucket_size,
                "flow_ret_corr": round(c, 4), "n_samples": len(flow_ret_pairs),
                "strong_buy_mean_bps": round(_mean(strong_buy) * 10000, 2) if strong_buy else None,
                "strong_sell_mean_bps": round(_mean(strong_sell) * 10000, 2) if strong_sell else None,
                "n_strong_buy": len(strong_buy), "n_strong_sell": len(strong_sell),
            }
    
    return results

def classify_news(news_release):
    """Classify a news release into category + extract key data."""
    kind = news_release.get("kind", "")
    new_data = news_release.get("new_data", {})
    symbol = news_release.get("symbol")
    tick = news_release.get("tick", 0)
    
    if kind == "structured":
        subtype = new_data.get("structured_subtype", "")
        if subtype == "cpi_print":
            actual = new_data.get("actual", 0)
            forecast = new_data.get("forecast", 0)
            return "CPI", {"surprise": actual - forecast, "actual": actual, "forecast": forecast, "tick": tick}
        elif subtype == "earnings":
            return "EARNINGS", {"eps_actual": new_data.get("actual"), "eps_forecast": new_data.get("forecast"), 
                               "quarter": new_data.get("quarter"), "symbol": symbol, "tick": tick}
        else:
            return "STRUCTURED_OTHER", {"subtype": subtype, "symbol": symbol, "tick": tick}
    else:
        headline = new_data.get("headline", news_release.get("headline", ""))
        return "UNSTRUCTURED", {"headline": headline, "symbol": symbol, "tick": tick}

def analyze_news_impact(all_news, tob_updates):
    """Analyze price impact of each news type across all occurrences."""
    sym_tob = defaultdict(list)
    for t, sym, bid, ask, mid in tob_updates:
        sym_tob[sym].append((t, mid))
    
    def get_mid_at(sym, target_t):
        data = sym_tob.get(sym, [])
        if not data:
            return None
        lo, hi = 0, len(data) - 1
        while lo < hi:
            mid_idx = (lo + hi + 1) // 2
            if data[mid_idx][0] <= target_t:
                lo = mid_idx
            else:
                hi = mid_idx - 1
        return data[lo][1] if lo < len(data) and data[lo][0] <= target_t else None
    
    cpi_impacts = []
    earnings_impacts = []
    unstructured_impacts = []
    
    for t, news_release in all_news:
        category, meta = classify_news(news_release)
        
        impact = {"t": t, "category": category, **meta}
        
        for sym in SYMBOLS:
            mid_before = get_mid_at(sym, t - 0.2)
            if mid_before is None or mid_before == 0:
                continue
            for horizon in [1, 2, 5, 10, 30, 60]:
                mid_after = get_mid_at(sym, t + horizon)
                if mid_after is not None:
                    impact[f"{sym}_{horizon}s"] = round((mid_after - mid_before) / mid_before * 10000, 2)
            # Also raw tick change
            for horizon in [1, 2, 5, 10]:
                mid_after = get_mid_at(sym, t + horizon)
                if mid_after is not None:
                    impact[f"{sym}_{horizon}s_ticks"] = round(mid_after - mid_before, 2)
        
        if category == "CPI":
            cpi_impacts.append(impact)
        elif category == "EARNINGS":
            earnings_impacts.append(impact)
        else:
            unstructured_impacts.append(impact)
    
    return {"CPI": cpi_impacts, "EARNINGS": earnings_impacts, "UNSTRUCTURED": unstructured_impacts}

def analyze_spread_dynamics(grids):
    results = {}
    for sym, data in grids.items():
        if len(data) < 20:
            continue
        spreads = [d[2] - d[1] for d in data if d[2] > d[1]]
        if not spreads:
            continue
        results[sym] = {
            "mean_spread": round(_mean(spreads), 2),
            "median_spread": round(sorted(spreads)[len(spreads)//2], 2),
            "min_spread": round(min(spreads), 2),
            "max_spread": round(max(spreads), 2),
            "std_spread": round(_std(spreads), 4),
            "n": len(spreads),
        }
    return results

def analyze_volatility_clustering(grids, grid_sec=0.5):
    results = {}
    for sym, data in grids.items():
        if len(data) < 100:
            continue
        mids = [d[3] for d in data]
        abs_rets = [abs(mids[i] - mids[i-1]) for i in range(1, len(mids))]
        if len(abs_rets) < 50:
            continue
        for lag in [1, 2, 5, 10, 20]:
            if len(abs_rets) > lag + 10:
                ac = _corr(abs_rets[:-lag], abs_rets[lag:])
                results[f"{sym}_lag{lag}"] = {
                    "symbol": sym, "lag_steps": lag, "lag_seconds": lag * grid_sec,
                    "vol_autocorr": round(ac, 4), "n": len(abs_rets) - lag,
                }
    return results

def analyze_option_skew_dynamics(grids):
    results = {}
    if "B" not in grids:
        return results
    b_data = grids["B"]
    
    for strike in [950, 1000, 1050]:
        call_sym = f"B_C_{strike}"
        put_sym = f"B_P_{strike}"
        if call_sym not in grids or put_sym not in grids:
            continue
        call_data = grids[call_sym]
        put_data = grids[put_sym]
        n = min(len(b_data), len(call_data), len(put_data))
        if n < 50:
            continue
        
        parity_errors = []
        b_changes = []
        for i in range(n):
            c_mid = call_data[i][3]
            p_mid = put_data[i][3]
            b_mid = b_data[i][3]
            err = c_mid - p_mid - (b_mid - strike)
            parity_errors.append(err)
            if i > 0:
                b_changes.append(b_data[i][3] - b_data[i-1][3])
            else:
                b_changes.append(0)
        
        # Parity error -> future B move (ticks)
        for horizon in [1, 2, 5, 10]:
            if n > horizon + 10:
                nn = n - horizon
                c = _corr(parity_errors[:nn], b_changes[horizon:n][:nn])
                results[f"K{strike}_h{horizon}"] = {
                    "strike": strike, "horizon": horizon,
                    "parity_err_to_b_corr": round(c, 4),
                    "mean_abs_error": round(_mean([abs(e) for e in parity_errors]), 2),
                    "std_error": round(_std(parity_errors), 2),
                    "n": nn,
                }
        
        # NEW: Parity error mean reversion rate
        for lag in [1, 2, 5, 10]:
            if n > lag + 10:
                ac = _corr(parity_errors[:n-lag], parity_errors[lag:n])
                results[f"K{strike}_err_ac_lag{lag}"] = {
                    "strike": strike, "lag": lag,
                    "error_autocorr": round(ac, 4), "n": n - lag,
                }
        
        # NEW: Does option spread asymmetry predict B direction?
        call_spreads = [call_data[i][2] - call_data[i][1] for i in range(n)]
        put_spreads = [put_data[i][2] - put_data[i][1] for i in range(n)]
        spread_diff = [call_spreads[i] - put_spreads[i] for i in range(n)]
        
        for horizon in [1, 2, 5, 10]:
            if n > horizon + 10:
                nn = n - horizon
                c = _corr(spread_diff[:nn], b_changes[horizon:n][:nn])
                results[f"K{strike}_sprdiff_h{horizon}"] = {
                    "strike": strike, "horizon": horizon,
                    "spread_diff_to_b_corr": round(c, 4), "n": nn,
                }
    
    return results

def analyze_etf_components(grids):
    """ETF vs components: fair value, residual behavior, lead-lag."""
    results = {}
    etf_key = "ETF"
    component_keys = ["A", "B", "C"]
    COEFS = {"A": 0.992, "B": 1.041, "C": 0.933}
    INTERCEPT = 37.04
    
    if etf_key not in grids:
        return results
    etf_data = grids[etf_key]
    available = [s for s in component_keys if s in grids]
    if len(available) < 3:
        return results
    
    n = min(len(grids[s]) for s in [etf_key] + available)
    if n < 50:
        return results
    
    residuals = []
    etf_mids = [etf_data[i][3] for i in range(n)]
    
    for i in range(n):
        fv = INTERCEPT
        for s in available:
            fv += COEFS[s] * grids[s][i][3]
        residuals.append(etf_mids[i] - fv)
    
    # Residual autocorrelation (mean reversion check)
    for lag in [1, 2, 5, 10, 20]:
        if n > lag + 10:
            ac = _corr(residuals[:n-lag], residuals[lag:n])
            results[f"residual_ac_lag{lag}"] = round(ac, 4)
    
    # Residual -> future ETF return
    etf_changes = [etf_mids[i] - etf_mids[i-1] for i in range(1, n)]
    for horizon in [1, 2, 5, 10]:
        if n > horizon + 10:
            nn = n - horizon - 1
            c = _corr(residuals[:nn], etf_changes[horizon:nn+horizon][:nn])
            results[f"residual_to_etf_h{horizon}"] = round(c, 4)
    
    # Component return -> ETF return lead-lag
    for comp in available:
        comp_data = grids[comp]
        comp_changes = [comp_data[i][3] - comp_data[i-1][3] for i in range(1, n)]
        for lag in [1, 2, 3, 5]:
            if n > lag + 10:
                nn = n - lag - 1
                c1 = _corr(comp_changes[:nn], etf_changes[lag:nn+lag][:nn])
                c2 = _corr(etf_changes[:nn], comp_changes[lag:nn+lag][:nn])
                results[f"{comp}_leads_ETF_lag{lag}"] = round(c1, 4)
                results[f"ETF_leads_{comp}_lag{lag}"] = round(c2, 4)
    
    # NEW: which component leads which? 
    for c1 in available:
        for c2 in available:
            if c1 >= c2:
                continue
            ch1 = [grids[c1][i][3] - grids[c1][i-1][3] for i in range(1, n)]
            ch2 = [grids[c2][i][3] - grids[c2][i-1][3] for i in range(1, n)]
            for lag in [1, 2, 3]:
                nn = len(ch1) - lag
                if nn > 20:
                    c = _corr(ch1[:nn], ch2[lag:nn+lag][:nn])
                    if abs(c) > 0.02:
                        results[f"{c1}_leads_{c2}_lag{lag}"] = round(c, 4)
                    c = _corr(ch2[:nn], ch1[lag:nn+lag][:nn])
                    if abs(c) > 0.02:
                        results[f"{c2}_leads_{c1}_lag{lag}"] = round(c, 4)
    
    results["mean_residual"] = round(_mean(residuals), 2)
    results["std_residual"] = round(_std(residuals), 2)
    results["n"] = n
    
    return results

def analyze_rate_sum_constraint(grids):
    """R_CUT + R_HOLD + R_HIKE should sum to ~1000. Analyze deviations."""
    if not all(s in grids for s in RATE_SYMBOLS):
        return {}
    n = min(len(grids[s]) for s in RATE_SYMBOLS)
    if n < 20:
        return {}
    
    sums = []
    for i in range(n):
        s = sum(grids[sym][i][3] for sym in RATE_SYMBOLS)
        sums.append(s)
    
    deviations = [s - 1000 for s in sums]
    
    results = {
        "mean_sum": round(_mean(sums), 2),
        "std_sum": round(_std(sums), 2),
        "min_sum": round(min(sums), 2),
        "max_sum": round(max(sums), 2),
        "pctl_5_sum": round(sorted(sums)[int(len(sums)*0.05)], 2),
        "pctl_95_sum": round(sorted(sums)[int(len(sums)*0.95)], 2),
    }
    
    # Deviation autocorrelation
    for lag in [1, 2, 5, 10]:
        if n > lag + 10:
            ac = _corr(deviations[:n-lag], deviations[lag:n])
            results[f"dev_ac_lag{lag}"] = round(ac, 4)
    
    # Which leg corrects when sum deviates?
    for sym in RATE_SYMBOLS:
        changes = [grids[sym][i][3] - grids[sym][i-1][3] for i in range(1, n)]
        for horizon in [1, 2, 5]:
            if n > horizon + 10:
                nn = n - horizon - 1
                c = _corr(deviations[:nn], changes[horizon:nn+horizon][:nn])
                results[f"dev_to_{sym}_h{horizon}"] = round(c, 4)
    
    return results

def analyze_earnings_patterns(all_news, tob_updates):
    """Deep earnings event analysis."""
    sym_tob = defaultdict(list)
    for t, sym, bid, ask, mid in tob_updates:
        sym_tob[sym].append((t, mid))
    
    def get_mid_at(sym, target_t):
        data = sym_tob.get(sym, [])
        if not data:
            return None
        lo, hi = 0, len(data) - 1
        while lo < hi:
            mid_idx = (lo + hi + 1) // 2
            if data[mid_idx][0] <= target_t:
                lo = mid_idx
            else:
                hi = mid_idx - 1
        return data[lo][1] if lo < len(data) and data[lo][0] <= target_t else None
    
    earnings = []
    for t, news_release in all_news:
        cat, meta = classify_news(news_release)
        if cat != "EARNINGS":
            continue
        
        entry = {"t": t, **meta}
        for sym in SYMBOLS:
            mid_pre = get_mid_at(sym, t - 0.2)
            if mid_pre is None or mid_pre == 0:
                continue
            for h in [0.5, 1, 2, 5, 10, 30]:
                mid_post = get_mid_at(sym, t + h)
                if mid_post is not None:
                    entry[f"{sym}_{h}s_bps"] = round((mid_post - mid_pre) / mid_pre * 10000, 2)
                    entry[f"{sym}_{h}s_ticks"] = round(mid_post - mid_pre, 2)
        earnings.append(entry)
    
    return earnings

def analyze_spread_cross_correlation(grids):
    """Spread widening in one symbol → price move in another?"""
    results = {}
    spread_series = {}
    mid_series = {}
    
    for sym, data in grids.items():
        if len(data) < 50:
            continue
        spreads = [d[2] - d[1] for d in data]
        mids = [d[3] for d in data]
        spread_series[sym] = spreads
        mid_series[sym] = mids
    
    syms = sorted(spread_series.keys())
    
    for s1 in syms:
        spreads = spread_series[s1]
        spread_changes = [spreads[i] - spreads[i-1] for i in range(1, len(spreads))]
        
        for s2 in syms:
            mids = mid_series[s2]
            n = min(len(spread_changes), len(mids) - 1)
            if n < 30:
                continue
            mid_changes = [mids[i] - mids[i-1] for i in range(1, len(mids))]
            
            for lag in [0, 1, 2, 5]:
                if n > lag + 10:
                    nn = n - lag
                    c = _corr(spread_changes[:nn], mid_changes[lag:nn+lag][:nn])
                    if abs(c) > 0.03:
                        results[f"{s1}_spr_to_{s2}_ret_lag{lag}"] = {
                            "spread_symbol": s1, "return_symbol": s2,
                            "lag": lag, "corr": round(c, 4), "n": nn,
                        }
    
    return results

def analyze_resolution_patterns(resolutions, tob_updates):
    """Analyze price behavior pre/post market resolution."""
    if not resolutions:
        return {}
    
    sym_tob = defaultdict(list)
    for t, sym, bid, ask, mid in tob_updates:
        sym_tob[sym].append((t, mid))
    
    def get_mid_at(sym, target_t):
        data = sym_tob.get(sym, [])
        if not data:
            return None
        lo, hi = 0, len(data) - 1
        while lo < hi:
            mid_idx = (lo + hi + 1) // 2
            if data[mid_idx][0] <= target_t:
                lo = mid_idx
            else:
                hi = mid_idx - 1
        return data[lo][1] if lo < len(data) and data[lo][0] <= target_t else None
    
    results = []
    for t, market_id, winning_sym, tick in resolutions:
        entry = {"t": t, "market_id": market_id, "winning_symbol": winning_sym, "tick": tick}
        
        # Price levels before and after resolution
        for sym in RATE_SYMBOLS + ["C"]:
            for offset in [-60, -30, -10, -5, -2, -1, 0, 1, 2, 5, 10, 30]:
                mid = get_mid_at(sym, t + offset)
                if mid is not None:
                    entry[f"{sym}_{offset}s"] = round(mid, 1)
        
        results.append(entry)
    
    return results

def analyze_c_rate_dynamics(grids):
    """Deep analysis of C's relationship to rates beyond simple beta."""
    results = {}
    
    if not all(s in grids for s in ["C"] + RATE_SYMBOLS):
        return results
    
    n = min(len(grids[s]) for s in ["C"] + RATE_SYMBOLS)
    if n < 100:
        return results
    
    c_mids = [grids["C"][i][3] for i in range(n)]
    
    # Compute rate tilt in bps: 25 * (R_HIKE - R_CUT) / 1000
    rate_tilts = []
    for i in range(n):
        hike = grids["R_HIKE"][i][3]
        cut = grids["R_CUT"][i][3]
        tilt = 25.0 * (hike - cut) / 1000.0
        rate_tilts.append(tilt)
    
    # Changes
    c_changes = [c_mids[i] - c_mids[i-1] for i in range(1, n)]
    rate_changes = [rate_tilts[i] - rate_tilts[i-1] for i in range(1, n)]
    
    # Beta estimation using rolling windows
    window = 200
    betas = []
    for start in range(0, len(c_changes) - window, window // 2):
        end = start + window
        rc = rate_changes[start:end]
        cc = c_changes[start:end]
        beta = _cov(rc, cc) / max(_var(rc), 1e-10)
        betas.append(beta)
    
    results["beta_estimates"] = [round(b, 2) for b in betas]
    results["beta_mean"] = round(_mean(betas), 2) if betas else 0
    results["beta_std"] = round(_std(betas), 2) if betas else 0
    
    # C response asymmetry: does C respond differently to rate hikes vs cuts?
    pos_rate = [(rc, cc) for rc, cc in zip(rate_changes, c_changes) if rc > 0.01]
    neg_rate = [(rc, cc) for rc, cc in zip(rate_changes, c_changes) if rc < -0.01]
    
    if pos_rate:
        pos_beta = _mean([cc/rc for rc, cc in pos_rate])
        results["beta_when_rates_up"] = round(pos_beta, 2)
        results["n_rates_up"] = len(pos_rate)
    if neg_rate:
        neg_beta = _mean([cc/rc for rc, cc in neg_rate])
        results["beta_when_rates_down"] = round(neg_beta, 2) 
        results["n_rates_down"] = len(neg_rate)
    
    # Rate change at different sizes -> C response
    for thresh_bps in [0.1, 0.5, 1.0, 2.0]:
        big_moves = [(rc, cc) for rc, cc in zip(rate_changes, c_changes) if abs(rc) > thresh_bps]
        if len(big_moves) > 5:
            c_resp = [cc for _, cc in big_moves]
            results[f"mean_c_resp_when_rate_move_gt_{thresh_bps}bps"] = round(_mean(c_resp), 2)
            results[f"n_rate_moves_gt_{thresh_bps}bps"] = len(big_moves)
    
    # Rate tilt to C level: are there nonlinear effects?
    # Bin rate tilts and compute avg C level
    tilt_c_pairs = list(zip(rate_tilts, c_mids))
    tilt_c_pairs.sort(key=lambda x: x[0])
    n_bins = 10
    bin_size = max(len(tilt_c_pairs) // n_bins, 1)
    bins = []
    for i in range(0, len(tilt_c_pairs), bin_size):
        chunk = tilt_c_pairs[i:i+bin_size]
        bins.append({
            "mean_tilt": round(_mean([x[0] for x in chunk]), 3),
            "mean_c": round(_mean([x[1] for x in chunk]), 1),
            "n": len(chunk),
        })
    results["tilt_c_bins"] = bins
    
    return results

def analyze_momentum_reversal(grids, grid_sec=0.5):
    """Short-term momentum/reversal analysis per symbol."""
    results = {}
    
    for sym, data in grids.items():
        if len(data) < 200:
            continue
        
        mids = [d[3] for d in data]
        n = len(mids)
        
        # Returns at different lookbacks
        for lookback in [1, 2, 5, 10, 20, 50]:
            for forward in [1, 2, 5, 10, 20]:
                if n < lookback + forward + 20:
                    continue
                
                pairs = []
                for i in range(lookback, n - forward):
                    past_ret = mids[i] - mids[i - lookback]
                    future_ret = mids[i + forward] - mids[i]
                    pairs.append((past_ret, future_ret))
                
                if len(pairs) < 30:
                    continue
                
                c = _corr([p[0] for p in pairs], [p[1] for p in pairs])
                if abs(c) > 0.02:
                    results[f"{sym}_lb{lookback}_fw{forward}"] = {
                        "symbol": sym,
                        "lookback_steps": lookback, "lookback_sec": lookback * grid_sec,
                        "forward_steps": forward, "forward_sec": forward * grid_sec,
                        "corr": round(c, 4), "n": len(pairs),
                        "type": "momentum" if c > 0 else "reversal",
                    }
    
    return results

def analyze_trade_size_signal(trades, tob_updates):
    """Do large trades predict future price moves differently than small trades?"""
    results = {}
    
    sym_mids = defaultdict(list)
    for t, sym, bid, ask, mid in tob_updates:
        sym_mids[sym].append((t, mid))
    
    sym_trades = defaultdict(list)
    for t, sym, px, qty in trades:
        sym_trades[sym].append((t, px, qty))
    
    for sym in sym_trades:
        trades_list = sym_trades[sym]
        mids = sym_mids.get(sym, [])
        if len(trades_list) < 50 or len(mids) < 50:
            continue
        
        # Compute trade sizes
        sizes = [qty for _, _, qty in trades_list]
        median_size = sorted(sizes)[len(sizes) // 2]
        
        # Get mid closest after trade for each horizon
        def get_future_mid(trade_t, horizon):
            target = trade_t + horizon
            lo, hi = 0, len(mids) - 1
            while lo < hi:
                mid_idx = (lo + hi + 1) // 2
                if mids[mid_idx][0] <= target:
                    lo = mid_idx
                else:
                    hi = mid_idx - 1
            return mids[lo][1] if lo < len(mids) and abs(mids[lo][0] - target) < 5 else None
        
        for horizon in [1, 2, 5, 10]:
            large_impacts = []
            small_impacts = []
            
            mid_idx = 0
            for t, px, qty in trades_list:
                # Find current mid
                while mid_idx < len(mids) - 1 and mids[mid_idx + 1][0] <= t:
                    mid_idx += 1
                current_mid = mids[mid_idx][1]
                
                future_mid = get_future_mid(t, horizon)
                if future_mid is None or current_mid == 0:
                    continue
                
                # Direction: buy if px >= mid, sell otherwise
                direction = 1 if px >= current_mid else -1
                signed_impact = direction * (future_mid - current_mid)
                
                if qty >= median_size * 2:
                    large_impacts.append(signed_impact)
                elif qty <= median_size // 2:
                    small_impacts.append(signed_impact)
            
            if large_impacts and small_impacts:
                results[f"{sym}_h{horizon}"] = {
                    "symbol": sym, "horizon_sec": horizon,
                    "large_trade_mean_impact": round(_mean(large_impacts), 3),
                    "small_trade_mean_impact": round(_mean(small_impacts), 3),
                    "impact_ratio": round(_mean(large_impacts) / max(abs(_mean(small_impacts)), 0.001), 2),
                    "n_large": len(large_impacts),
                    "n_small": len(small_impacts),
                    "median_size": median_size,
                }
    
    return results

# ── UTILITIES ────────────────────────────────────────────────────────────

def _mean(xs):
    return sum(xs) / len(xs) if xs else 0

def _std(xs):
    if len(xs) < 2: return 0
    m = _mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))

def _var(xs):
    if len(xs) < 2: return 0
    m = _mean(xs)
    return sum((x - m) ** 2 for x in xs) / (len(xs) - 1)

def _cov(xs, ys):
    n = min(len(xs), len(ys))
    if n < 2: return 0
    mx, my = _mean(xs[:n]), _mean(ys[:n])
    return sum((xs[i] - mx) * (ys[i] - my) for i in range(n)) / (n - 1)

def _corr(xs, ys):
    n = min(len(xs), len(ys))
    if n < 3: return 0
    xs, ys = xs[:n], ys[:n]
    mx, my = _mean(xs), _mean(ys)
    num = sum((xs[i] - mx) * (ys[i] - my) for i in range(n))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return num / (dx * dy) if dx > 0 and dy > 0 else 0

# ── MAIN ─────────────────────────────────────────────────────────────────

def main():
    args = parse_args()
    base = args.log_dir
    
    sessions = sorted([
        d for d in os.listdir(base)
        if os.path.isdir(os.path.join(base, d)) and d.startswith("session-")
    ])[:args.max_sessions]
    
    print(f"Processing {len(sessions)} sessions from {base}")
    
    all_tob = []
    all_trades = []
    all_news = []
    all_resolutions = []
    
    for i, sess in enumerate(sessions):
        events_path = os.path.join(base, sess, "events.jsonl")
        if not os.path.exists(events_path):
            continue
        sz = os.path.getsize(events_path)
        if sz < 1000:
            continue
        
        t0 = time.time()
        print(f"  [{i+1}/{len(sessions)}] {sess} ({sz/1e6:.1f} MB)...", end="", flush=True)
        
        sd = process_session(events_path, sess)
        elapsed = time.time() - t0
        dur = sd.t_end - sd.t_start if sd.t_start and sd.t_end else 0
        print(f" {len(sd.tob_updates):,} tob, {len(sd.trades):,} trades, {len(sd.news)} news, dur={dur:.0f}s [{elapsed:.1f}s]")
        
        all_tob.extend(sd.tob_updates)
        all_trades.extend(sd.trades)
        all_news.extend(sd.news)
        all_resolutions.extend(sd.resolutions)
    
    print(f"\nTotal: {len(all_tob):,} TOB, {len(all_trades):,} trades, {len(all_news)} news, {len(all_resolutions)} resolutions")
    
    all_tob.sort(key=lambda x: x[0])
    all_trades.sort(key=lambda x: x[0])
    all_news.sort(key=lambda x: x[0])
    
    print("\nBuilding time grids (0.5s)...")
    grids, grid_times = build_time_grid(all_tob, ALL_SYMBOLS, grid_sec=0.5)
    print(f"  Grid: {len(grid_times)} points, {len(grids)} symbols")
    for sym in sorted(grids.keys()):
        print(f"    {sym}: {len(grids[sym])} points, mid range [{grids[sym][0][3]:.0f}, {grids[sym][-1][3]:.0f}]")
    
    report = {}
    
    # 1. LEAD-LAG
    print("\n" + "="*70)
    print("=== 1. CROSS-ASSET LEAD-LAG ===")
    print("="*70)
    ll = analyze_cross_asset_leadlag(grids, grid_times)
    report["lead_lag"] = ll[:60]
    for r in ll[:25]:
        flag = " ★★★" if abs(r["corr"]) > 0.1 else " ★★" if abs(r["corr"]) > 0.06 else ""
        print(f"  {r['leader']:10s} -> {r['follower']:10s}  lag={r['lag_sec']:4.1f}s  corr={r['corr']:+.4f}{flag}")
    
    # 2. TRADE FLOW
    print("\n" + "="*70)
    print("=== 2. TRADE FLOW IMPACT ===")
    print("="*70)
    flow = analyze_trade_flow_impact(all_trades, all_tob, SYMBOLS)
    report["trade_flow"] = flow
    for k in sorted(flow.keys()):
        v = flow[k]
        flag = " ★★★" if abs(v["flow_ret_corr"]) > 0.1 else ""
        print(f"  {k:15s}  corr={v['flow_ret_corr']:+.4f}  buy={v.get('strong_buy_mean_bps','?'):>8}  sell={v.get('strong_sell_mean_bps','?'):>8}  (n={v['n_samples']}){flag}")
    
    # 3. NEWS IMPACT
    print("\n" + "="*70)
    print("=== 3. NEWS IMPACT ANALYSIS ===")
    print("="*70)
    news_data = analyze_news_impact(all_news, all_tob)
    report["news_impact"] = {k: len(v) for k, v in news_data.items()}
    
    for cat in ["CPI", "EARNINGS", "UNSTRUCTURED"]:
        events = news_data.get(cat, [])
        print(f"\n  --- {cat}: {len(events)} events ---")
        for ev in events[:8]:
            line = f"    t={ev['t']:.0f}"
            if "surprise" in ev:
                line += f"  surprise={ev['surprise']:+.6f}"
            if "headline" in ev:
                line += f"  [{ev['headline'][:50]}]"
            
            impacts = [(k, v) for k, v in ev.items() if k.endswith("_ticks") and isinstance(v, (int, float))]
            if impacts:
                impacts.sort(key=lambda x: abs(x[1]), reverse=True)
                line += f"  {dict(impacts[:4])}"
            print(line)
    
    # 4. SPREAD DYNAMICS
    print("\n" + "="*70)
    print("=== 4. SPREAD DYNAMICS ===")
    print("="*70)
    spreads = analyze_spread_dynamics(grids)
    report["spreads"] = spreads
    for sym in sorted(spreads.keys()):
        s = spreads[sym]
        print(f"  {sym:10s}  mean={s['mean_spread']:7.2f}  med={s['median_spread']:7.2f}  std={s['std_spread']:6.4f}  min={s['min_spread']:5.1f}  max={s['max_spread']:7.1f}")
    
    # 5. VOLATILITY CLUSTERING
    print("\n" + "="*70)
    print("=== 5. VOLATILITY CLUSTERING ===")
    print("="*70)
    vc = analyze_volatility_clustering(grids)
    report["vol_clustering"] = vc
    for k in sorted(vc.keys()):
        v = vc[k]
        flag = " ★★★" if abs(v["vol_autocorr"]) > 0.15 else ""
        print(f"  {k:25s}  ac={v['vol_autocorr']:+.4f}  (n={v['n']}){flag}")
    
    # 6. OPTION SKEW
    print("\n" + "="*70)
    print("=== 6. OPTION DYNAMICS ===")
    print("="*70)
    opt = analyze_option_skew_dynamics(grids)
    report["option_dynamics"] = opt
    for k in sorted(opt.keys()):
        v = opt[k]
        for field in ["parity_err_to_b_corr", "spread_diff_to_b_corr", "error_autocorr"]:
            if field in v:
                flag = " ★★★" if abs(v[field]) > 0.1 else ""
                print(f"  {k:30s}  {field}={v[field]:+.4f}  (n={v.get('n',0)}){flag}")
    
    # 7. ETF COMPONENTS
    print("\n" + "="*70)
    print("=== 7. ETF COMPONENT MICROSTRUCTURE ===")
    print("="*70)
    etf = analyze_etf_components(grids)
    report["etf_components"] = etf
    for k in sorted(etf.keys()):
        v = etf[k]
        if isinstance(v, (int, float)):
            print(f"  {k:35s}  {v:+.4f}")
    
    # 8. RATE SUM
    print("\n" + "="*70)
    print("=== 8. RATE SUM CONSTRAINT ===")
    print("="*70)
    rs = analyze_rate_sum_constraint(grids)
    report["rate_sum"] = rs
    for k, v in sorted(rs.items()):
        print(f"  {k:35s}  {v}")
    
    # 9. C-RATE DYNAMICS
    print("\n" + "="*70)
    print("=== 9. C-RATE DEEP DYNAMICS ===")
    print("="*70)
    cr = analyze_c_rate_dynamics(grids)
    report["c_rate_dynamics"] = cr
    for k, v in cr.items():
        if isinstance(v, (int, float)):
            print(f"  {k:40s}  {v}")
        elif isinstance(v, list) and len(v) < 20:
            print(f"  {k:40s}  {v}")
    
    # 10. MOMENTUM/REVERSAL
    print("\n" + "="*70)
    print("=== 10. MOMENTUM / REVERSAL ===")
    print("="*70)
    mr = analyze_momentum_reversal(grids)
    report["momentum_reversal"] = mr
    # Sort by abs correlation
    mr_sorted = sorted(mr.items(), key=lambda x: abs(x[1]["corr"]), reverse=True)
    for k, v in mr_sorted[:30]:
        flag = " ★★★" if abs(v["corr"]) > 0.1 else " ★★" if abs(v["corr"]) > 0.05 else ""
        mtype = v["type"].upper()
        print(f"  {k:30s}  {mtype:10s}  corr={v['corr']:+.4f}  lb={v['lookback_sec']:4.1f}s  fw={v['forward_sec']:4.1f}s{flag}")
    
    # 11. SPREAD CROSS-CORR
    print("\n" + "="*70)
    print("=== 11. SPREAD-RETURN CROSS-CORRELATIONS ===")
    print("="*70)
    sc = analyze_spread_cross_correlation(grids)
    report["spread_cross_corr"] = sc
    sc_sorted = sorted(sc.items(), key=lambda x: abs(x[1]["corr"]), reverse=True)
    for k, v in sc_sorted[:20]:
        print(f"  {k:45s}  corr={v['corr']:+.4f}  (n={v['n']})")
    
    # 12. TRADE SIZE SIGNAL
    print("\n" + "="*70)
    print("=== 12. TRADE SIZE SIGNAL ===")
    print("="*70)
    ts = analyze_trade_size_signal(all_trades, all_tob)
    report["trade_size"] = ts
    for k in sorted(ts.keys()):
        v = ts[k]
        print(f"  {k:15s}  large={v['large_trade_mean_impact']:+.3f}  small={v['small_trade_mean_impact']:+.3f}  ratio={v['impact_ratio']:+.2f}  (n_lg={v['n_large']}, n_sm={v['n_small']})")
    
    # 13. RESOLUTION PATTERNS
    print("\n" + "="*70)
    print("=== 13. RESOLUTION PATTERNS ===")
    print("="*70)
    rp = analyze_resolution_patterns(all_resolutions, all_tob)
    report["resolution_patterns"] = rp
    for r in rp[:10]:
        print(f"  winner={r.get('winning_symbol','?'):8s} tick={r.get('tick',0)}")
        for sym in RATE_SYMBOLS:
            pre = r.get(f"{sym}_-10s")
            post = r.get(f"{sym}_10s")
            if pre and post:
                print(f"    {sym}:  -10s={pre:.0f}  +10s={post:.0f}  Δ={post-pre:+.0f}")
    
    # 14. EARNINGS DEEP DIVE
    print("\n" + "="*70)
    print("=== 14. EARNINGS DEEP DIVE ===")
    print("="*70)
    ep = analyze_earnings_patterns(all_news, all_tob)
    report["earnings_detail"] = ep
    for e in ep[:15]:
        sym = e.get("symbol", "?")
        eps = e.get("eps_actual", "?")
        print(f"  sym={sym} eps={eps}")
        for h in [1, 5, 10]:
            key = f"{sym}_{h}s_ticks" if sym else None
            if key and key in e:
                print(f"    {sym}@{h}s: {e[key]:+.1f} ticks")
        # Cross-asset
        for other in SYMBOLS:
            if other != sym:
                k5 = f"{other}_5s_ticks"
                if k5 in e and e[k5] != 0:
                    print(f"    {other}@5s: {e[k5]:+.1f} ticks (cross)")
    
    # Save
    out_path = args.out or os.path.join(base, "deep_alpha_report.json")
    with open(out_path, "w") as f:
        json.dump(report, f, indent=2, default=str)
    print(f"\n{'='*70}")
    print(f"Report saved to: {out_path}")
    print(f"{'='*70}")

if __name__ == "__main__":
    main()
