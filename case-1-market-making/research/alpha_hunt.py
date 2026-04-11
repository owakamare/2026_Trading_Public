#!/usr/bin/env python3
"""
Alpha Hunter: Deep scan for structural arbitrage opportunities.

Targets:
1. ETF vs Component basket mispricing (swap arb)
2. Post-news overshoot/mean-reversion
3. Rate resolution dynamics
4. Option parity dislocations across ALL strikes
5. Cross-asset momentum persistence after macro events

Reads ALL 48 observation sessions and extracts actionable signals.
"""
from __future__ import annotations

import json
import math
import statistics
import sys
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

CASE1_DIR = Path(__file__).resolve().parents[1]


# ── Data structures ──

@dataclass
class TOBSnap:
    t: float
    bid: Optional[float]
    ask: Optional[float]
    mid: Optional[float]

@dataclass
class TradeSnap:
    t: float
    symbol: str
    price: float
    qty: int

@dataclass
class NewsSnap:
    t: float
    kind: str
    subtype: str
    payload: dict


def load_session(path: Path) -> tuple[
    dict[str, list[TOBSnap]], list[TradeSnap], list[NewsSnap], list[dict]
]:
    """Load a session into memory-efficient structures."""
    books: dict[str, list[TOBSnap]] = defaultdict(list)
    trades: list[TradeSnap] = []
    news: list[NewsSnap] = []
    resolutions: list[dict] = []

    with path.open() as f:
        for line in f:
            r = json.loads(line)
            wt = r.get("wall_time")
            if not wt:
                continue
            # Parse ISO timestamp to epoch
            from datetime import datetime, timezone
            try:
                dt = datetime.fromisoformat(wt.replace("+00:00", "+00:00"))
                t = dt.timestamp()
            except Exception:
                continue

            evt = r.get("event")
            if evt == "top_of_book":
                sym = r.get("symbol")
                bid = r.get("best_bid_px")
                ask = r.get("best_ask_px")
                mid = r.get("mid_px")
                if sym:
                    books[sym].append(TOBSnap(
                        t=t,
                        bid=float(bid) if bid is not None else None,
                        ask=float(ask) if ask is not None else None,
                        mid=float(mid) if mid is not None else None,
                    ))
            elif evt == "trade":
                sym = r.get("symbol")
                px = r.get("price")
                qty = r.get("qty")
                if sym and px is not None and qty is not None:
                    trades.append(TradeSnap(t=t, symbol=sym, price=float(px), qty=int(qty)))
            elif evt == "news":
                nr = r.get("news_release", r)
                kind = str(nr.get("kind", ""))
                nd = nr.get("new_data", {}) or {}
                subtype = ""
                if kind == "structured":
                    subtype = str(nd.get("structured_subtype", ""))
                elif kind == "unstructured":
                    subtype = str(nd.get("type", ""))
                news.append(NewsSnap(t=t, kind=kind, subtype=subtype, payload=nr))
            elif evt == "market_resolved":
                resolutions.append({"t": t, **r})

    return dict(books), trades, news, resolutions


def mid_at(books: dict[str, list[TOBSnap]], symbol: str, t: float) -> Optional[float]:
    """Binary search for mid at or before time t."""
    snaps = books.get(symbol, [])
    if not snaps:
        return None
    lo, hi = 0, len(snaps) - 1
    result = None
    while lo <= hi:
        mid_idx = (lo + hi) // 2
        if snaps[mid_idx].t <= t:
            result = snaps[mid_idx]
            lo = mid_idx + 1
        else:
            hi = mid_idx - 1
    return result.mid if result else None


def tob_at(books: dict[str, list[TOBSnap]], symbol: str, t: float) -> Optional[TOBSnap]:
    snaps = books.get(symbol, [])
    if not snaps:
        return None
    lo, hi = 0, len(snaps) - 1
    result = None
    while lo <= hi:
        mid_idx = (lo + hi) // 2
        if snaps[mid_idx].t <= t:
            result = snaps[mid_idx]
            lo = mid_idx + 1
        else:
            hi = mid_idx - 1
    return result


# ═════════════════════════════════════════════════════════════════
# ALPHA 1: ETF vs Component Basket Mispricing (Swap Arbitrage)
# ═════════════════════════════════════════════════════════════════

def scan_etf_basket_arb(books: dict[str, list[TOBSnap]]) -> dict:
    """
    ETF fair value = 0.5*A + 0.25*B + 0.25*C
    Scan for deviations between ETF market price and computed fair value.
    
    If ETF_mid < fair_value - threshold → buy ETF, swap to components, sell components
    If ETF_mid > fair_value + threshold → sell ETF, buy components, swap to ETF
    """
    etf_snaps = books.get("ETF", [])
    if not etf_snaps:
        return {"status": "no_etf_data"}

    deviations = []
    large_devs = []  # deviations > 5 ticks
    huge_devs = []   # deviations > 10 ticks

    for snap in etf_snaps:
        a_mid = mid_at(books, "A", snap.t)
        b_mid = mid_at(books, "B", snap.t)
        c_mid = mid_at(books, "C", snap.t)
        if a_mid is None or b_mid is None or c_mid is None or snap.mid is None:
            continue

        fair_value = 0.5 * a_mid + 0.25 * b_mid + 0.25 * c_mid
        dev = snap.mid - fair_value

        deviations.append(dev)
        if abs(dev) > 5:
            large_devs.append({"t": snap.t, "dev": dev, "etf": snap.mid, "fv": fair_value,
                               "a": a_mid, "b": b_mid, "c": c_mid})
        if abs(dev) > 10:
            huge_devs.append({"t": snap.t, "dev": dev, "etf": snap.mid, "fv": fair_value})

    if not deviations:
        return {"status": "no_data"}

    abs_devs = [abs(d) for d in deviations]
    return {
        "n_samples": len(deviations),
        "mean_dev": round(statistics.mean(deviations), 3),
        "std_dev": round(statistics.pstdev(deviations), 3),
        "mean_abs_dev": round(statistics.mean(abs_devs), 3),
        "median_abs_dev": round(statistics.median(abs_devs), 3),
        "max_abs_dev": round(max(abs_devs), 3),
        "pct_above_5": round(sum(1 for d in abs_devs if d > 5) / len(abs_devs) * 100, 2),
        "pct_above_10": round(sum(1 for d in abs_devs if d > 10) / len(abs_devs) * 100, 2),
        "pct_above_15": round(sum(1 for d in abs_devs if d > 15) / len(abs_devs) * 100, 2),
        "pct_above_20": round(sum(1 for d in abs_devs if d > 20) / len(abs_devs) * 100, 2),
        "n_large_devs": len(large_devs),
        "n_huge_devs": len(huge_devs),
        "large_dev_examples": large_devs[:5],
    }


# ═════════════════════════════════════════════════════════════════
# ALPHA 2: ETF Basket Arb WITH Spread Costs (Can we actually profit?)
# ═════════════════════════════════════════════════════════════════

def scan_etf_basket_arb_with_spread(books: dict[str, list[TOBSnap]]) -> dict:
    """
    More realistic: can we actually execute the arb?
    
    Buy-side arb (ETF cheap): Buy ETF at ask, swap, sell A/B/C at bids
    Sell-side arb (ETF rich): Sell ETF at bid, buy A/B/C at asks, swap
    
    Net profit = fair_value - etf_price - total_spread_cost
    """
    etf_snaps = books.get("ETF", [])
    if not etf_snaps:
        return {"status": "no_etf_data"}

    buy_arb_profits = []  # ETF cheap → buy ETF
    sell_arb_profits = []  # ETF rich → sell ETF
    profitable_buy = 0
    profitable_sell = 0

    for snap in etf_snaps:
        a = tob_at(books, "A", snap.t)
        b = tob_at(books, "B", snap.t)
        c = tob_at(books, "C", snap.t)
        if not all([a, b, c, snap.bid, snap.ask]):
            continue
        if a.bid is None or a.ask is None or b.bid is None or b.ask is None or c.bid is None or c.ask is None:
            continue

        # Buy-side arb: buy ETF at ask, sell components at bids
        etf_cost = snap.ask  # we pay ask
        component_revenue = 0.5 * a.bid + 0.25 * b.bid + 0.25 * c.bid  # we receive bids
        buy_profit = component_revenue - etf_cost

        # Sell-side arb: sell ETF at bid, buy components at asks
        etf_revenue = snap.bid  # we receive bid
        component_cost = 0.5 * a.ask + 0.25 * b.ask + 0.25 * c.ask  # we pay asks
        sell_profit = etf_revenue - component_cost

        buy_arb_profits.append(buy_profit)
        sell_arb_profits.append(sell_profit)
        if buy_profit > 0:
            profitable_buy += 1
        if sell_profit > 0:
            profitable_sell += 1

    if not buy_arb_profits:
        return {"status": "no_data"}

    return {
        "n_samples": len(buy_arb_profits),
        "buy_arb_mean": round(statistics.mean(buy_arb_profits), 2),
        "buy_arb_median": round(statistics.median(buy_arb_profits), 2),
        "buy_arb_max": round(max(buy_arb_profits), 2),
        "buy_arb_pct_profitable": round(profitable_buy / len(buy_arb_profits) * 100, 2),
        "sell_arb_mean": round(statistics.mean(sell_arb_profits), 2),
        "sell_arb_median": round(statistics.median(sell_arb_profits), 2),
        "sell_arb_max": round(max(sell_arb_profits), 2),
        "sell_arb_pct_profitable": round(profitable_sell / len(sell_arb_profits) * 100, 2),
        "either_pct_profitable": round(
            sum(1 for b, s in zip(buy_arb_profits, sell_arb_profits) if b > 0 or s > 0)
            / len(buy_arb_profits) * 100, 2
        ),
    }


# ═════════════════════════════════════════════════════════════════
# ALPHA 3: Post-News Overshoot (Fade the overreaction)
# ═════════════════════════════════════════════════════════════════

def scan_post_news_dynamics(books: dict[str, list[TOBSnap]], news: list[NewsSnap]) -> dict:
    """
    After CPI/FedSpeak events, do rate symbols overshoot and revert?
    For each news event, measure:
    - Price at event
    - Price at +2s, +5s, +10s, +30s
    - Max excursion vs final price (overshoot)
    """
    rate_syms = ["R_HIKE", "R_CUT", "R_HOLD"]
    macro_news = [n for n in news if n.subtype in ("cpi_print", "FedSpeak")]
    
    if not macro_news:
        return {"status": "no_macro_news"}

    results = []
    for n in macro_news:
        t0 = n.t
        for sym in rate_syms:
            mid0 = mid_at(books, sym, t0)
            if mid0 is None:
                continue

            # Sample prices at different horizons
            horizons = [0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 30.0]
            moves = {}
            for h in horizons:
                mid_h = mid_at(books, sym, t0 + h)
                if mid_h is not None:
                    moves[f"move_{h}s"] = mid_h - mid0

            if not moves:
                continue

            # Compute overshoot: max absolute move vs final move
            move_values = list(moves.values())
            max_abs_move = max(abs(m) for m in move_values)
            final_move = move_values[-1]  # last measured horizon

            overshoot = 0
            if abs(final_move) > 1:
                # Overshoot = (max_excursion - final) / final
                # Positive = price went too far and came back
                overshoot = (max_abs_move - abs(final_move)) / abs(final_move)

            results.append({
                "t": t0,
                "symbol": sym,
                "news_type": n.subtype,
                "mid0": mid0,
                "overshoot_ratio": overshoot,
                "max_abs_move": max_abs_move,
                "final_move": final_move,
                **moves,
            })

    if not results:
        return {"status": "no_results"}

    overshoots = [r["overshoot_ratio"] for r in results]
    max_moves = [r["max_abs_move"] for r in results]
    final_moves = [abs(r["final_move"]) for r in results if r["final_move"] != 0]

    return {
        "n_events": len(results),
        "mean_overshoot_ratio": round(statistics.mean(overshoots), 3),
        "median_overshoot_ratio": round(statistics.median(overshoots), 3),
        "pct_with_overshoot": round(sum(1 for o in overshoots if o > 0.1) / len(overshoots) * 100, 1),
        "mean_max_abs_move": round(statistics.mean(max_moves), 1),
        "median_max_abs_move": round(statistics.median(max_moves), 1),
        "mean_final_abs_move": round(statistics.mean(final_moves), 1) if final_moves else 0,
        "top_overshoots": sorted(results, key=lambda r: r["overshoot_ratio"], reverse=True)[:5],
    }


# ═════════════════════════════════════════════════════════════════
# ALPHA 4: Rate Resolution Dynamics
# ═════════════════════════════════════════════════════════════════

def scan_pre_resolution_dynamics(
    books: dict[str, list[TOBSnap]], 
    resolutions: list[dict],
) -> dict:
    """
    How do R_HIKE/R_CUT/R_HOLD behave 30-60s before resolution?
    Resolution: winner → 1000, losers → 0.
    If we can predict the winner even slightly before resolution, massive edge.
    """
    if not resolutions:
        return {"status": "no_resolutions"}

    rate_syms = ["R_HIKE", "R_CUT", "R_HOLD"]
    results = []

    for res in resolutions:
        t_res = res["t"]
        winner = res.get("winning_symbol")
        if not winner:
            continue

        # Snapshot prices at various lead times before resolution
        for lead in [60, 30, 15, 10, 5, 2, 1]:
            t_check = t_res - lead
            prices = {}
            for sym in rate_syms:
                m = mid_at(books, sym, t_check)
                if m is not None:
                    prices[sym] = m

            if len(prices) == 3:
                # What was the winner's price at this lead time?
                total = sum(prices.values())
                winner_price = prices.get(winner, 0)
                winner_implied_prob = winner_price / 1000 if winner_price else 0

                results.append({
                    "t_res": t_res,
                    "winner": winner,
                    "lead_seconds": lead,
                    "winner_price": winner_price,
                    "winner_implied_prob": round(winner_implied_prob, 3),
                    "prices": prices,
                    "total": total,
                })

    if not results:
        return {"status": "no_results"}

    # Group by lead time
    by_lead = defaultdict(list)
    for r in results:
        by_lead[r["lead_seconds"]].append(r)

    summary = {}
    for lead in sorted(by_lead.keys()):
        items = by_lead[lead]
        probs = [r["winner_implied_prob"] for r in items]
        totals = [r["total"] for r in items]
        summary[f"lead_{lead}s"] = {
            "n": len(items),
            "mean_winner_prob": round(statistics.mean(probs), 3),
            "median_winner_prob": round(statistics.median(probs), 3),
            "min_winner_prob": round(min(probs), 3),
            "max_winner_prob": round(max(probs), 3),
            "mean_total": round(statistics.mean(totals), 1),
            # Key: how often is winner NOT the highest-priced?
            "pct_winner_not_highest": round(
                sum(1 for r in items if r["winner_price"] < max(r["prices"].values())) / len(items) * 100, 1
            ),
        }

    return {
        "n_resolutions": len(resolutions),
        "by_lead_time": summary,
    }


# ═════════════════════════════════════════════════════════════════
# ALPHA 5: Option Parity Across ALL Strikes (not just K=1050)
# ═════════════════════════════════════════════════════════════════

def scan_option_parity_all_strikes(books: dict[str, list[TOBSnap]]) -> dict:
    """
    Put-Call Parity: C - P = S - K (adjusted for rates)
    For each strike, track parity error over time.
    
    Use B as the underlying (B ≈ A for options purposes based on case packet).
    Actually, the case packet says options are on the underlying stock.
    Let me check: "Equity Options: CALLS / PUTS on A at strikes 950, 1000, 1050"
    
    Parity: Call_K - Put_K = A_mid - K  (simplified, no rates in sim)
    Error = (Call_K - Put_K) - (A_mid - K)
    """
    strikes = [950, 1000, 1050]
    # Option naming convention: need to figure out from data
    # Let's check what symbols exist in the books
    all_syms = set(books.keys())
    
    # Try different naming conventions
    results = {}
    for K in strikes:
        # Try to find call/put symbols
        call_candidates = [s for s in all_syms if "C" in s.upper() and str(K) in s]
        put_candidates = [s for s in all_syms if "P" in s.upper() and str(K) in s]
        
        results[f"K{K}"] = {
            "call_candidates": call_candidates,
            "put_candidates": put_candidates,
        }

    return {
        "all_symbols": sorted(all_syms),
        "strike_matches": results,
    }


# ═════════════════════════════════════════════════════════════════
# ALPHA 6: B-Stock Mean Reversion
# ═════════════════════════════════════════════════════════════════

def scan_b_stock_dynamics(books: dict[str, list[TOBSnap]], news: list[NewsSnap]) -> dict:
    """
    B is the "stable" component. After shocks, does B mean-revert faster?
    Also: B is part of the ETF basket but may not get much attention from other traders.
    """
    b_snaps = books.get("B", [])
    if len(b_snaps) < 100:
        return {"status": "insufficient_data"}

    # Compute B returns at different horizons
    returns_1s = []
    returns_5s = []
    returns_10s = []
    autocorrs = []

    for i in range(len(b_snaps)):
        if b_snaps[i].mid is None:
            continue
        # 1-second forward return
        mid_fwd_1 = mid_at(books, "B", b_snaps[i].t + 1.0)
        mid_fwd_5 = mid_at(books, "B", b_snaps[i].t + 5.0)
        mid_fwd_10 = mid_at(books, "B", b_snaps[i].t + 10.0)
        if mid_fwd_1 is not None:
            returns_1s.append(mid_fwd_1 - b_snaps[i].mid)
        if mid_fwd_5 is not None:
            returns_5s.append(mid_fwd_5 - b_snaps[i].mid)
        if mid_fwd_10 is not None:
            returns_10s.append(mid_fwd_10 - b_snaps[i].mid)

        if i > 0 and i < len(b_snaps) - 1:
            # B: does it mean-revert?
            if b_snaps[i-1].mid is not None and b_snaps[i].mid is not None:
                past_ret = b_snaps[i].mid - b_snaps[i-1].mid
                if mid_fwd_1 is not None:
                    fwd_ret = mid_fwd_1 - b_snaps[i].mid
                    autocorrs.append((past_ret, fwd_ret))

    # Compute autocorrelation
    if len(autocorrs) > 10:
        past = [a[0] for a in autocorrs]
        fwd = [a[1] for a in autocorrs]
        n = len(past)
        mean_past = sum(past) / n
        mean_fwd = sum(fwd) / n
        cov = sum((p - mean_past) * (f - mean_fwd) for p, f in zip(past, fwd)) / n
        std_past = (sum((p - mean_past)**2 for p in past) / n) ** 0.5
        std_fwd = (sum((f - mean_fwd)**2 for f in fwd) / n) ** 0.5
        autocorr = cov / (std_past * std_fwd) if std_past > 0 and std_fwd > 0 else 0
    else:
        autocorr = None

    # B spread analysis
    b_spreads = [s.ask - s.bid for s in b_snaps if s.bid is not None and s.ask is not None]

    return {
        "n_snaps": len(b_snaps),
        "return_1s_mean": round(statistics.mean(returns_1s), 3) if returns_1s else None,
        "return_1s_std": round(statistics.pstdev(returns_1s), 3) if returns_1s else None,
        "return_5s_mean": round(statistics.mean(returns_5s), 3) if returns_5s else None,
        "return_10s_mean": round(statistics.mean(returns_10s), 3) if returns_10s else None,
        "autocorrelation_1s": round(autocorr, 4) if autocorr is not None else None,
        "mean_spread": round(statistics.mean(b_spreads), 2) if b_spreads else None,
        "median_spread": round(statistics.median(b_spreads), 2) if b_spreads else None,
    }


# ═════════════════════════════════════════════════════════════════
# ALPHA 7: Cross-Asset Rate Shock Propagation Timing
# ═════════════════════════════════════════════════════════════════

def scan_rate_shock_propagation(books: dict[str, list[TOBSnap]]) -> dict:
    """
    When rates move, which assets react first and which lag?
    Key: if C reacts slower than ETF to the same rate move,
    we can use ETF's reaction to predict C's (our existing strategy).
    But ALSO: does B lag behind A? Does the ETF lag behind components?
    """
    # Compute rate level: hike - cut proxy
    rate_syms = ["R_HIKE", "R_CUT"]
    
    # Find rate change events (>5 tick move in ≤2 seconds)
    hike_snaps = books.get("R_HIKE", [])
    events = []
    
    for i in range(1, len(hike_snaps)):
        if hike_snaps[i].mid is None or hike_snaps[i-1].mid is None:
            continue
        dt = hike_snaps[i].t - hike_snaps[i-1].t
        if dt > 2.0 or dt < 0.01:
            continue
        dmid = hike_snaps[i].mid - hike_snaps[i-1].mid
        if abs(dmid) >= 5:
            events.append({
                "t": hike_snaps[i].t,
                "hike_move": dmid,
                "dt": dt,
            })

    if not events:
        return {"status": "no_rate_shocks"}

    # For each rate shock, measure response in all assets
    target_syms = ["A", "B", "C", "ETF"]
    horizons = [0.25, 0.5, 1.0, 2.0, 5.0, 10.0]
    
    propagation = {sym: {h: [] for h in horizons} for sym in target_syms}
    
    for evt in events[:200]:  # cap at 200 events per session
        t0 = evt["t"]
        rate_dir = 1 if evt["hike_move"] > 0 else -1
        
        for sym in target_syms:
            mid0 = mid_at(books, sym, t0)
            if mid0 is None:
                continue
            for h in horizons:
                mid_h = mid_at(books, sym, t0 + h)
                if mid_h is not None:
                    # Normalize by rate direction
                    move = (mid_h - mid0) * rate_dir
                    propagation[sym][h].append(move)

    result = {}
    for sym in target_syms:
        sym_data = {}
        for h in horizons:
            vals = propagation[sym][h]
            if vals:
                sym_data[f"{h}s"] = {
                    "mean": round(statistics.mean(vals), 2),
                    "std": round(statistics.pstdev(vals), 2),
                    "n": len(vals),
                }
        result[sym] = sym_data

    return {
        "n_rate_shocks": len(events),
        "propagation": result,
    }


# ═════════════════════════════════════════════════════════════════
# MAIN: Run all scans across sessions
# ═════════════════════════════════════════════════════════════════

def find_sessions(log_dir: str, max_sessions: int = 48) -> list[Path]:
    sessions = []
    base = Path(log_dir)
    for d in sorted(base.iterdir()):
        if not d.is_dir() or not d.name.startswith("session-"):
            continue
        ef = d / "events.jsonl"
        if not ef.exists() or ef.stat().st_size < 10000:
            continue
        sessions.append(ef)
        if len(sessions) >= max_sessions:
            break
    return sessions


def main():
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("log_dir")
    p.add_argument("--max-sessions", type=int, default=12)
    args = p.parse_args()

    sessions = find_sessions(args.log_dir, args.max_sessions)
    print(f"Scanning {len(sessions)} sessions...")

    # Aggregate results
    agg = {
        "etf_basket_arb": [],
        "etf_basket_arb_with_spread": [],
        "post_news": [],
        "resolution": [],
        "b_dynamics": [],
        "rate_propagation": [],
    }

    for i, path in enumerate(sessions):
        print(f"\n  Session {i+1}/{len(sessions)}: {path.parent.name}")
        books, trades, news, resolutions = load_session(path)
        print(f"    Symbols: {sorted(books.keys())}")
        print(f"    TOB updates: {sum(len(v) for v in books.values())}")
        print(f"    Trades: {len(trades)}")
        print(f"    News: {len(news)}")
        print(f"    Resolutions: {len(resolutions)}")

        # Run scans
        r1 = scan_etf_basket_arb(books)
        r1s = scan_etf_basket_arb_with_spread(books)
        r2 = scan_post_news_dynamics(books, news)
        r3 = scan_pre_resolution_dynamics(books, resolutions)
        r4 = scan_b_stock_dynamics(books, news)
        r5 = scan_rate_shock_propagation(books)

        agg["etf_basket_arb"].append(r1)
        agg["etf_basket_arb_with_spread"].append(r1s)
        agg["post_news"].append(r2)
        agg["resolution"].append(r3)
        agg["b_dynamics"].append(r4)
        agg["rate_propagation"].append(r5)

        # Print highlights
        print(f"    ETF-basket arb: mean_abs_dev={r1.get('mean_abs_dev', 'N/A')}, "
              f"pct>10={r1.get('pct_above_10', 'N/A')}%, max={r1.get('max_abs_dev', 'N/A')}")
        print(f"    ETF-basket arb w/spread: buy_pct_profitable={r1s.get('buy_arb_pct_profitable', 'N/A')}%, "
              f"sell_pct_profitable={r1s.get('sell_arb_pct_profitable', 'N/A')}%, "
              f"buy_max={r1s.get('buy_arb_max', 'N/A')}")
        if r2.get("n_events"):
            print(f"    Post-news overshoot: pct_with_overshoot={r2.get('pct_with_overshoot', 'N/A')}%, "
                  f"mean_overshoot={r2.get('mean_overshoot_ratio', 'N/A')}")
        if r3.get("by_lead_time"):
            lead_5 = r3["by_lead_time"].get("lead_5s", {})
            print(f"    Pre-resolution 5s: winner_prob={lead_5.get('mean_winner_prob', 'N/A')}, "
                  f"pct_not_highest={lead_5.get('pct_winner_not_highest', 'N/A')}%")
        if r4.get("autocorrelation_1s") is not None:
            print(f"    B dynamics: autocorr={r4.get('autocorrelation_1s')}, "
                  f"spread={r4.get('mean_spread', 'N/A')}")
        if r5.get("propagation"):
            for sym in ["A", "B", "C", "ETF"]:
                h1 = r5["propagation"].get(sym, {}).get("1.0s", {})
                h5 = r5["propagation"].get(sym, {}).get("5.0s", {})
                if h1:
                    print(f"    Rate shock → {sym}: 1s={h1.get('mean', 'N/A'):+.1f}, 5s={h5.get('mean', 'N/A') if h5 else 'N/A'}")

    # Also check option symbols
    print("\n" + "="*80)
    print("OPTION SYMBOL CHECK")
    if sessions:
        books, _, _, _ = load_session(sessions[0])
        opt = scan_option_parity_all_strikes(books)
        print(f"  All symbols: {opt['all_symbols']}")
        for k, v in opt.get("strike_matches", {}).items():
            print(f"  {k}: calls={v['call_candidates']}, puts={v['put_candidates']}")

    # Save full results
    out_path = Path(args.log_dir) / "alpha_hunt_results.json"
    with open(out_path, "w") as f:
        json.dump(agg, f, indent=2, default=str)
    print(f"\nFull results saved to: {out_path}")

    # ── SUMMARY TABLE ──
    print("\n" + "="*80)
    print("  ALPHA HUNT SUMMARY")
    print("="*80)
    
    # ETF basket arb
    if agg["etf_basket_arb"]:
        all_abs = [r.get("mean_abs_dev", 0) for r in agg["etf_basket_arb"] if isinstance(r.get("mean_abs_dev"), (int, float))]
        all_max = [r.get("max_abs_dev", 0) for r in agg["etf_basket_arb"] if isinstance(r.get("max_abs_dev"), (int, float))]
        all_pct10 = [r.get("pct_above_10", 0) for r in agg["etf_basket_arb"] if isinstance(r.get("pct_above_10"), (int, float))]
        if all_abs:
            print(f"\n  ETF BASKET ARB (mid-to-mid):")
            print(f"    Mean abs deviation: {statistics.mean(all_abs):.1f} ticks")
            print(f"    Max deviation:      {max(all_max):.1f} ticks")
            print(f"    Pct > 10 ticks:     {statistics.mean(all_pct10):.1f}%")

    # ETF basket arb with spread
    if agg["etf_basket_arb_with_spread"]:
        buy_pcts = [r.get("buy_arb_pct_profitable", 0) for r in agg["etf_basket_arb_with_spread"] if isinstance(r.get("buy_arb_pct_profitable"), (int, float))]
        sell_pcts = [r.get("sell_arb_pct_profitable", 0) for r in agg["etf_basket_arb_with_spread"] if isinstance(r.get("sell_arb_pct_profitable"), (int, float))]
        buy_maxs = [r.get("buy_arb_max", 0) for r in agg["etf_basket_arb_with_spread"] if isinstance(r.get("buy_arb_max"), (int, float))]
        if buy_pcts:
            print(f"\n  ETF BASKET ARB (with spread costs):")
            print(f"    Buy-side profitable: {statistics.mean(buy_pcts):.1f}%")
            print(f"    Sell-side profitable: {statistics.mean(sell_pcts):.1f}%")
            print(f"    Max buy profit:      {max(buy_maxs):.1f} ticks")

    # Post-news overshoot
    if agg["post_news"]:
        overshoots = [r.get("pct_with_overshoot", 0) for r in agg["post_news"] if isinstance(r.get("pct_with_overshoot"), (int, float))]
        if overshoots:
            print(f"\n  POST-NEWS OVERSHOOT:")
            print(f"    Pct with overshoot: {statistics.mean(overshoots):.1f}%")

    print("\n" + "="*80)


if __name__ == "__main__":
    main()
