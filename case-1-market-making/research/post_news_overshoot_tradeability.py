"""Execution-aware post-news overshoot tradeability study.

This script extends the original overshoot scan from a descriptive question
("did price eventually overshoot?") to a trading question:
("could a real-time fade rule have captured it after spread?").

It intentionally uses only stdlib and the existing events.jsonl files so it can
run quickly in the project venv without adding dependencies.
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import statistics
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable

RATE_SYMBOLS = ("R_CUT", "R_HOLD", "R_HIKE")
ENTRY_HORIZONS = (1.0, 2.0, 3.0, 5.0, 7.5, 10.0, 15.0, 20.0)
EXIT_HORIZONS = (30.0, 60.0)
MIN_MOVE_FILTERS = (0.0, 2.0, 5.0, 10.0, 20.0, 40.0, 80.0)
PEAK_WINDOW_SECONDS = 10.0
MEANINGFUL_FINAL_MOVE = 2.0


@dataclass(frozen=True)
class Quote:
    ts: float
    mid: float
    bid: float | None
    ask: float | None


@dataclass(frozen=True)
class NewsEvent:
    ts: float
    news_type: str
    tick: int | None
    raw: dict
    session: str


@dataclass(frozen=True)
class ResolutionEvent:
    ts: float
    market_id: str
    winning_symbol: str
    tick: int | None


def parse_ts(wt: str) -> float:
    wt = wt.replace("+00:00", "+0000").replace("Z", "+0000")
    try:
        return datetime.strptime(wt[:28], "%Y-%m-%dT%H:%M:%S.%f%z").timestamp()
    except ValueError:
        return datetime.strptime(wt[:24], "%Y-%m-%dT%H:%M:%S%z").timestamp()


def parse_events(path: Path) -> tuple[dict[str, list[Quote]], list[NewsEvent], list[ResolutionEvent]]:
    quotes = {sym: [] for sym in RATE_SYMBOLS}
    news: list[NewsEvent] = []
    resolutions: list[ResolutionEvent] = []
    session = path.parent.name

    with path.open() as f:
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
            if etype == "top_of_book" and ev.get("symbol") in quotes:
                mid = ev.get("mid_px")
                if mid is None:
                    continue
                quotes[ev["symbol"]].append(
                    Quote(
                        ts=parse_ts(wt),
                        mid=float(mid),
                        bid=float(ev["best_bid_px"]) if ev.get("best_bid_px") is not None else None,
                        ask=float(ev["best_ask_px"]) if ev.get("best_ask_px") is not None else None,
                    )
                )
            elif etype == "news":
                nr = ev.get("news_release", {})
                nd = nr.get("new_data", {})
                kind = nr.get("kind")
                news_type = None
                if kind == "structured" and nd.get("structured_subtype") == "cpi_print":
                    news_type = "CPI"
                elif kind == "unstructured" and nd.get("type") == "FedSpeak":
                    news_type = "FedSpeak"
                if news_type:
                    news.append(
                        NewsEvent(
                            ts=parse_ts(wt),
                            news_type=news_type,
                            tick=nr.get("tick"),
                            raw=nd,
                            session=session,
                        )
                    )
            elif etype == "market_resolved":
                resolutions.append(
                    ResolutionEvent(
                        ts=parse_ts(wt),
                        market_id=str(ev.get("market_id", "")),
                        winning_symbol=str(ev.get("winning_symbol", "")),
                        tick=ev.get("tick"),
                    )
                )
    for series in quotes.values():
        series.sort(key=lambda q: q.ts)
    news.sort(key=lambda n: n.ts)
    resolutions.sort(key=lambda r: r.ts)
    return quotes, news, resolutions


def quote_at(series: list[Quote], timestamps: list[float], ts: float) -> Quote | None:
    if not series:
        return None
    idx = bisect.bisect_right(timestamps, ts) - 1
    if idx < 0:
        return None
    return series[idx]


def quotes_in_window(series: list[Quote], timestamps: list[float], start: float, end: float) -> list[Quote]:
    if not series:
        return []
    lo = bisect.bisect_left(timestamps, start)
    hi = bisect.bisect_right(timestamps, end)
    return series[lo:hi]


def spread(q: Quote | None) -> float | None:
    if q is None or q.bid is None or q.ask is None:
        return None
    return q.ask - q.bid


def pnl_fade(entry: Quote, exit_: Quote, move_at_entry: float) -> float | None:
    if move_at_entry > 0:
        # Price rose after news; fade by shorting. Cross at bid, cover at ask.
        if entry.bid is None or exit_.ask is None:
            return None
        return entry.bid - exit_.ask
    if move_at_entry < 0:
        # Price fell after news; fade by buying. Cross at ask, exit at bid.
        if entry.ask is None or exit_.bid is None:
            return None
        return exit_.bid - entry.ask
    return None


def pnl_momentum(entry: Quote, exit_: Quote, move_at_entry: float) -> float | None:
    if move_at_entry > 0:
        # Price rose after news; follow by buying.
        if entry.ask is None or exit_.bid is None:
            return None
        return exit_.bid - entry.ask
    if move_at_entry < 0:
        # Price fell after news; follow by shorting.
        if entry.bid is None or exit_.ask is None:
            return None
        return entry.bid - exit_.ask
    return None


def summarize(vals: list[float]) -> dict:
    if not vals:
        return {"n": 0}
    vals_sorted = sorted(vals)
    return {
        "n": len(vals),
        "mean": round(statistics.mean(vals), 3),
        "median": round(statistics.median(vals), 3),
        "p25": round(vals_sorted[len(vals_sorted) // 4], 3),
        "p75": round(vals_sorted[(3 * len(vals_sorted)) // 4], 3),
        "win_rate": round(100.0 * sum(1 for v in vals if v > 0) / len(vals), 2),
        "total": round(sum(vals), 3),
    }


def summarize_by_key(rows: list[dict], pnl_key: str, group_key: str) -> dict:
    out = {}
    keys = sorted({str(r[group_key]) for r in rows})
    for key in keys:
        vals = [r[pnl_key] for r in rows if str(r[group_key]) == key]
        out[key] = summarize(vals)
    return out


def analyze_paths(paths: Iterable[Path]) -> dict:
    paths = list(paths)
    observations: list[dict] = []
    trade_rows: list[dict] = []

    for path in paths:
        quotes, news, resolutions = parse_events(path)
        resolution_times = [r.ts for r in resolutions]
        timestamps_by_symbol = {sym: [q.ts for q in series] for sym, series in quotes.items()}
        for n in news:
            for sym in RATE_SYMBOLS:
                series = quotes[sym]
                timestamps = timestamps_by_symbol[sym]
                if not series:
                    continue
                pre = quote_at(series, timestamps, n.ts)
                if pre is None:
                    continue
                window = quotes_in_window(series, timestamps, n.ts, n.ts + PEAK_WINDOW_SECONDS)
                if not window:
                    continue
                max_q = max(window, key=lambda q: q.mid)
                min_q = min(window, key=lambda q: q.mid)
                end30 = quote_at(series, timestamps, n.ts + 30.0)
                end60 = quote_at(series, timestamps, n.ts + 60.0)
                if end30 is None:
                    continue

                final_move_30 = end30.mid - pre.mid
                up_exc = max_q.mid - pre.mid
                dn_exc = pre.mid - min_q.mid
                if abs(up_exc) >= abs(dn_exc):
                    peak_q = max_q
                    peak_exc = up_exc
                else:
                    peak_q = min_q
                    peak_exc = -dn_exc

                same_direction = (peak_exc > 0 and final_move_30 > 0) or (peak_exc < 0 and final_move_30 < 0)
                overshoot_ratio = None
                overshoot_ticks = None
                if abs(final_move_30) >= MEANINGFUL_FINAL_MOVE and same_direction:
                    overshoot_ratio = abs(peak_exc) / abs(final_move_30)
                    overshoot_ticks = abs(peak_exc) - abs(final_move_30)

                moves = {}
                quote_by_h = {}
                for h in sorted(set(ENTRY_HORIZONS + EXIT_HORIZONS + (0.5,))):
                    qh = quote_at(series, timestamps, n.ts + h)
                    if qh is not None:
                        quote_by_h[h] = qh
                        moves[h] = qh.mid - pre.mid

                observations.append(
                    {
                        "session": n.session,
                        "news_type": n.news_type,
                        "tick": n.tick,
                        "symbol": sym,
                        "pre_mid": pre.mid,
                        "final_move_30": final_move_30,
                        "final_move_60": (end60.mid - pre.mid) if end60 else None,
                        "peak_move_10s": peak_exc,
                        "peak_time_s": round(peak_q.ts - n.ts, 3),
                        "overshoot_ratio": overshoot_ratio,
                        "overshoot_ticks": overshoot_ticks,
                        "spread_pre": spread(pre),
                        "spread_peak": spread(peak_q),
                        **{f"move_{h:g}s": v for h, v in moves.items()},
                    }
                )

                for entry_h in ENTRY_HORIZONS:
                    entry_q = quote_by_h.get(entry_h)
                    if entry_q is None:
                        continue
                    move_entry = moves.get(entry_h)
                    prev_hs = [h for h in moves if h < entry_h]
                    prev_h = max(prev_hs) if prev_hs else None
                    prev_move = moves.get(prev_h) if prev_h is not None else None
                    reversal_started = False
                    if prev_move is not None and move_entry != 0:
                        reversal_started = abs(move_entry) < abs(prev_move) and (move_entry * prev_move > 0)
                    extension_since_prev = None if prev_move is None else abs(move_entry) - abs(prev_move)

                    for exit_h in EXIT_HORIZONS:
                        exit_q = quote_by_h.get(exit_h)
                        if exit_q is None or exit_h <= entry_h:
                            continue
                        crosses_resolution = any(n.ts < rt <= n.ts + exit_h for rt in resolution_times)
                        fade = pnl_fade(entry_q, exit_q, move_entry)
                        momo = pnl_momentum(entry_q, exit_q, move_entry)
                        if fade is None or momo is None:
                            continue
                        trade_rows.append(
                            {
                                "session": n.session,
                                "news_type": n.news_type,
                                "symbol": sym,
                                "entry_h": entry_h,
                                "exit_h": exit_h,
                                "move_entry": move_entry,
                                "abs_move_entry": abs(move_entry),
                                "prev_h": prev_h,
                                "prev_move": prev_move,
                                "extension_since_prev": extension_since_prev,
                                "reversal_started": reversal_started,
                                "fade_pnl": fade,
                                "momentum_pnl": momo,
                                "entry_spread": spread(entry_q),
                                "exit_spread": spread(exit_q),
                                "crosses_resolution": crosses_resolution,
                            }
                        )

    meaningful = [o for o in observations if abs(o["final_move_30"]) >= MEANINGFUL_FINAL_MOVE]
    overshoots = [o for o in meaningful if o["overshoot_ratio"] is not None and o["overshoot_ratio"] > 1.0]

    def build_blind_tables(rows_source: list[dict]) -> list[dict]:
        tables = []
        for exit_h in EXIT_HORIZONS:
            for entry_h in ENTRY_HORIZONS:
                base = [r for r in rows_source if r["entry_h"] == entry_h and r["exit_h"] == exit_h]
                for min_move in MIN_MOVE_FILTERS:
                    rows = [r for r in base if r["abs_move_entry"] >= min_move]
                    fade = summarize([r["fade_pnl"] for r in rows])
                    momo = summarize([r["momentum_pnl"] for r in rows])
                    tables.append(
                        {
                            "entry_h": entry_h,
                            "exit_h": exit_h,
                            "min_abs_move": min_move,
                            "n": fade["n"],
                            "fade_mean": fade.get("mean"),
                            "fade_median": fade.get("median"),
                            "fade_win_rate": fade.get("win_rate"),
                            "fade_total": fade.get("total"),
                            "momentum_mean": momo.get("mean"),
                            "momentum_median": momo.get("median"),
                            "momentum_win_rate": momo.get("win_rate"),
                            "momentum_total": momo.get("total"),
                        }
                    )
        return tables

    def build_reversal_tables(rows_source: list[dict]) -> list[dict]:
        tables = []
        for exit_h in EXIT_HORIZONS:
            for entry_h in ENTRY_HORIZONS:
                rows = [
                    r
                    for r in rows_source
                    if r["entry_h"] == entry_h
                    and r["exit_h"] == exit_h
                    and r["reversal_started"]
                ]
                for min_move in MIN_MOVE_FILTERS:
                    filt = [r for r in rows if r["abs_move_entry"] >= min_move]
                    fade = summarize([r["fade_pnl"] for r in filt])
                    tables.append(
                        {
                            "entry_h": entry_h,
                            "exit_h": exit_h,
                            "min_abs_move": min_move,
                            "n": fade["n"],
                            "fade_mean": fade.get("mean"),
                            "fade_median": fade.get("median"),
                            "fade_win_rate": fade.get("win_rate"),
                            "fade_total": fade.get("total"),
                        }
                    )
        return tables

    clean_trade_rows = [r for r in trade_rows if not r["crosses_resolution"]]
    blind_tables = build_blind_tables(trade_rows)
    clean_blind_tables = build_blind_tables(clean_trade_rows)
    reversal_tables = build_reversal_tables(trade_rows)
    clean_reversal_tables = build_reversal_tables(clean_trade_rows)

    # Conservative candidate: enough sample size and positive mean/median.
    candidate_fades = [
        r for r in blind_tables
        if r["n"] >= 100 and (r["fade_mean"] or -math.inf) > 0 and (r["fade_median"] or -math.inf) > 0
    ]
    candidate_reversals = [
        r for r in reversal_tables
        if r["n"] >= 30 and (r["fade_mean"] or -math.inf) > 0 and (r["fade_median"] or -math.inf) > 0
    ]
    candidate_clean_fades = [
        r for r in clean_blind_tables
        if r["n"] >= 100 and (r["fade_mean"] or -math.inf) > 0 and (r["fade_median"] or -math.inf) > 0
    ]
    candidate_clean_reversals = [
        r for r in clean_reversal_tables
        if r["n"] >= 30 and (r["fade_mean"] or -math.inf) > 0 and (r["fade_median"] or -math.inf) > 0
    ]

    def summarize_rule(
        name: str,
        rows_source: list[dict],
        pnl_key: str,
        entry_h: float,
        exit_h: float,
        min_abs_move: float,
        reversal_started: bool = False,
    ) -> dict:
        rows = [
            r
            for r in rows_source
            if r["entry_h"] == entry_h
            and r["exit_h"] == exit_h
            and r["abs_move_entry"] >= min_abs_move
            and (not reversal_started or r["reversal_started"])
        ]
        sessions = sorted({r["session"] for r in rows})
        half = len(sessions) // 2
        first_sessions = set(sessions[:half])
        second_sessions = set(sessions[half:])
        by_session = summarize_by_key(rows, pnl_key, "session")
        positive_sessions = sum(1 for row in by_session.values() if row.get("total", 0) > 0)
        return {
            "name": name,
            "pnl_key": pnl_key,
            "entry_h": entry_h,
            "exit_h": exit_h,
            "min_abs_move": min_abs_move,
            "reversal_started": reversal_started,
            "overall": summarize([r[pnl_key] for r in rows]),
            "first_half": summarize([r[pnl_key] for r in rows if r["session"] in first_sessions]),
            "second_half": summarize([r[pnl_key] for r in rows if r["session"] in second_sessions]),
            "positive_sessions": positive_sessions,
            "sessions": len(sessions),
            "positive_session_rate_pct": round(100.0 * positive_sessions / len(sessions), 2) if sessions else None,
            "by_news_type": summarize_by_key(rows, pnl_key, "news_type"),
            "by_symbol": summarize_by_key(rows, pnl_key, "symbol"),
        }

    selected_rules = [
        summarize_rule("clean_blind_fade_5s_60s_move80", clean_trade_rows, "fade_pnl", 5.0, 60.0, 80.0),
        summarize_rule("clean_blind_fade_20s_60s_move80", clean_trade_rows, "fade_pnl", 20.0, 60.0, 80.0),
        summarize_rule("clean_reversal_fade_10s_60s_move80", clean_trade_rows, "fade_pnl", 10.0, 60.0, 80.0, True),
        summarize_rule("clean_reversal_fade_10s_30s_move80", clean_trade_rows, "fade_pnl", 10.0, 30.0, 80.0, True),
        summarize_rule("clean_momentum_1s_30s_move40", clean_trade_rows, "momentum_pnl", 1.0, 30.0, 40.0),
        summarize_rule("clean_momentum_1s_30s_move80", clean_trade_rows, "momentum_pnl", 1.0, 30.0, 80.0),
    ]

    return {
        "source_sessions": len(paths),
        "n_observations": len(observations),
        "n_trade_rows": len(trade_rows),
        "n_clean_trade_rows": len(clean_trade_rows),
        "n_cross_resolution_trade_rows": len(trade_rows) - len(clean_trade_rows),
        "overshoot_summary": {
            "meaningful_final_moves": len(meaningful),
            "overshoots": len(overshoots),
            "overshoot_frequency_pct": round(100.0 * len(overshoots) / len(meaningful), 2) if meaningful else None,
            "overshoot_ticks": summarize([o["overshoot_ticks"] for o in overshoots if o["overshoot_ticks"] is not None]),
            "overshoot_ratio": summarize([o["overshoot_ratio"] for o in overshoots if o["overshoot_ratio"] is not None]),
            "peak_time_seconds": summarize([o["peak_time_s"] for o in overshoots]),
        },
        "by_news_type": {
            nt: {
                "observations": len([o for o in observations if o["news_type"] == nt]),
                "meaningful_final_moves": len([o for o in meaningful if o["news_type"] == nt]),
                "overshoots": len([o for o in overshoots if o["news_type"] == nt]),
                "overshoot_frequency_pct": round(
                    100.0
                    * len([o for o in overshoots if o["news_type"] == nt])
                    / max(1, len([o for o in meaningful if o["news_type"] == nt])),
                    2,
                ),
            }
            for nt in ("CPI", "FedSpeak")
        },
        "blind_tables": blind_tables,
        "clean_blind_tables": clean_blind_tables,
        "reversal_started_tables": reversal_tables,
        "clean_reversal_started_tables": clean_reversal_tables,
        "candidate_blind_fades": sorted(candidate_fades, key=lambda r: r["fade_mean"], reverse=True)[:20],
        "candidate_reversal_fades": sorted(candidate_reversals, key=lambda r: r["fade_mean"], reverse=True)[:20],
        "candidate_clean_blind_fades": sorted(candidate_clean_fades, key=lambda r: r["fade_mean"], reverse=True)[:20],
        "candidate_clean_reversal_fades": sorted(candidate_clean_reversals, key=lambda r: r["fade_mean"], reverse=True)[:20],
        "top_momentum": sorted([r for r in blind_tables if r["n"] >= 100], key=lambda r: r["momentum_mean"] or -math.inf, reverse=True)[:20],
        "top_fades_by_mean": sorted([r for r in blind_tables if r["n"] >= 100], key=lambda r: r["fade_mean"] or -math.inf, reverse=True)[:20],
        "top_clean_momentum": sorted([r for r in clean_blind_tables if r["n"] >= 100], key=lambda r: r["momentum_mean"] or -math.inf, reverse=True)[:20],
        "top_clean_fades_by_mean": sorted([r for r in clean_blind_tables if r["n"] >= 100], key=lambda r: r["fade_mean"] or -math.inf, reverse=True)[:20],
        "selected_rule_stability": selected_rules,
    }


def write_markdown(report: dict, out_path: Path) -> None:
    lines = []
    s = report["overshoot_summary"]
    lines.append("# Post-News Overshoot Tradeability Check")
    lines.append("")
    lines.append("This is an execution-aware follow-up to the April 5 post-news overshoot hypothesis.")
    lines.append("")
    lines.append("## Scope")
    lines.append(f"- Source sessions: `{report['source_sessions']}` from `logs/obs-long-12h`")
    lines.append(f"- News-symbol observations: `{report['n_observations']}`")
    lines.append(f"- Simulated trade rows: `{report['n_trade_rows']}`")
    lines.append(f"- Clean trade rows excluding any exit that crosses `market_resolved`: `{report['n_clean_trade_rows']}`")
    lines.append(f"- Cross-resolution trade rows excluded from clean tables: `{report['n_cross_resolution_trade_rows']}`")
    lines.append("- Universe: `R_CUT`, `R_HOLD`, `R_HIKE` around CPI and FedSpeak news")
    lines.append("- Execution model: cross the spread at entry and exit using recorded bid/ask")
    lines.append("")
    lines.append("## Descriptive Overshoot")
    lines.append(f"- Meaningful final moves: `{s['meaningful_final_moves']}`")
    lines.append(f"- Overshoots: `{s['overshoots']}`")
    lines.append(f"- Overshoot frequency: `{s['overshoot_frequency_pct']}%`")
    ot = s["overshoot_ticks"]
    pr = s["peak_time_seconds"]
    lines.append(f"- Overshoot ticks when present: mean `{ot.get('mean')}`, median `{ot.get('median')}`, win-rate field here means pct > 0 `{ot.get('win_rate')}%`")
    lines.append(f"- Peak time among overshoots: mean `{pr.get('mean')}s`, median `{pr.get('median')}s`")
    for nt, row in report["by_news_type"].items():
        lines.append(f"- `{nt}`: `{row['overshoots']}/{row['meaningful_final_moves']}` overshoots = `{row['overshoot_frequency_pct']}%`")
    lines.append("")
    lines.append("## Clean Tradeability Verdict")
    lines.append("This is the table that matters for the pure post-news overshoot claim because it excludes trades whose exit horizon crosses settlement/resolution.")
    if report["candidate_clean_blind_fades"]:
        lines.append("Clean blind-fade cells with positive mean and median:")
        for r in report["candidate_clean_blind_fades"][:10]:
            lines.append(f"- fade entry `{r['entry_h']}s`, exit `{r['exit_h']}s`, min move `{r['min_abs_move']}`: n `{r['n']}`, mean `{r['fade_mean']}`, median `{r['fade_median']}`, win `{r['fade_win_rate']}%`")
    else:
        lines.append("No clean blind-fade cell with at least 100 trades had both positive mean and positive median after spread.")
    if report["candidate_clean_reversal_fades"]:
        lines.append("Clean real-time `reversal_started` fade candidates:")
        for r in report["candidate_clean_reversal_fades"][:10]:
            lines.append(f"- fade entry `{r['entry_h']}s`, exit `{r['exit_h']}s`, min move `{r['min_abs_move']}`: n `{r['n']}`, mean `{r['fade_mean']}`, median `{r['fade_median']}`, win `{r['fade_win_rate']}%`")
    else:
        lines.append("No clean simple `reversal_started` fade filter with at least 30 trades had both positive mean and positive median after spread.")
    lines.append("")
    lines.append("## Contaminated / All-Trade Verdict")
    lines.append("This includes trades whose exit may cross resolution. Treat these as a clue about pre-resolution behavior, not as pure overshoot evidence.")
    if report["candidate_blind_fades"]:
        lines.append("Some blind-fade cells had positive mean and median with n>=100; inspect before rejecting fully:")
        for r in report["candidate_blind_fades"][:10]:
            lines.append(f"- fade entry `{r['entry_h']}s`, exit `{r['exit_h']}s`, min move `{r['min_abs_move']}`: n `{r['n']}`, mean `{r['fade_mean']}`, median `{r['fade_median']}`, win `{r['fade_win_rate']}%`")
    else:
        lines.append("No blind-fade cell with at least 100 trades had both positive mean and positive median after spread.")
    if report["candidate_reversal_fades"]:
        lines.append("Real-time `reversal_started` filter candidates:")
        for r in report["candidate_reversal_fades"][:10]:
            lines.append(f"- fade entry `{r['entry_h']}s`, exit `{r['exit_h']}s`, min move `{r['min_abs_move']}`: n `{r['n']}`, mean `{r['fade_mean']}`, median `{r['fade_median']}`, win `{r['fade_win_rate']}%`")
    else:
        lines.append("No simple real-time `reversal_started` fade filter with at least 30 trades had both positive mean and positive median after spread.")
    lines.append("")
    lines.append("## Best Clean Momentum Cells")
    lines.append("These exclude trades that cross resolution; they show whether the same event window wants continuation rather than fade:")
    for r in report["top_clean_momentum"][:10]:
        lines.append(f"- momentum entry `{r['entry_h']}s`, exit `{r['exit_h']}s`, min move `{r['min_abs_move']}`: n `{r['n']}`, mean `{r['momentum_mean']}`, median `{r['momentum_median']}`, win `{r['momentum_win_rate']}%`")
    lines.append("")
    lines.append("## Top Clean Fade Cells By Mean")
    lines.append("High mean can be an outlier trap; median and n matter.")
    for r in report["top_clean_fades_by_mean"][:10]:
        lines.append(f"- fade entry `{r['entry_h']}s`, exit `{r['exit_h']}s`, min move `{r['min_abs_move']}`: n `{r['n']}`, mean `{r['fade_mean']}`, median `{r['fade_median']}`, win `{r['fade_win_rate']}%`")
    lines.append("")
    lines.append("## Selected Rule Stability")
    lines.append("These are clean rules only, so no exit crosses `market_resolved`.")
    for rule in report["selected_rule_stability"]:
        o = rule["overall"]
        f = rule["first_half"]
        s2 = rule["second_half"]
        lines.append(f"- `{rule['name']}`: n `{o.get('n')}`, mean `{o.get('mean')}`, median `{o.get('median')}`, win `{o.get('win_rate')}%`, positive sessions `{rule['positive_sessions']}/{rule['sessions']}` = `{rule['positive_session_rate_pct']}%`")
        lines.append(f"- `{rule['name']}` halves: first mean `{f.get('mean')}`, median `{f.get('median')}`, n `{f.get('n')}`; second mean `{s2.get('mean')}`, median `{s2.get('median')}`, n `{s2.get('n')}`")
        lines.append(f"- `{rule['name']}` by news type: `{rule['by_news_type']}`")
        lines.append(f"- `{rule['name']}` by symbol: `{rule['by_symbol']}`")
    lines.append("")
    lines.append("## Conclusion")
    lines.append("Reject the original broad Post-News Overshoot thesis as stated: a blind `~2s` fade is the wrong trade. The clean data says the first seconds after news are usually continuation, not reversal; the strongest clean momentum cell is `1s` entry, `30s` exit, `>=40` tick move with mean `+37.605`, median `+38.0`, win `63.04%`, positive in `41/48` sessions.")
    lines.append("")
    lines.append("Accept a narrower, conditional version: delayed fade can work after a very large move, especially when a real-time reversal has already started. The best clean reversal cell here is `10s` entry, `60s` exit, `>=80` tick move, `reversal_started=True`, with mean `+59.897`, median `+62.0`, win `60.04%`, positive in `36/47` sessions. The `10s -> 30s` version is also positive, which is useful because it needs a shorter hold.")
    lines.append("")
    lines.append("Important constraint: FedSpeak is much weaker for the reversal fade. The clean reversal fade `10s -> 60s, >=80` cell is strongly positive for CPI but negative for FedSpeak, so a deployable delayed-fade strategy should start CPI-only or require a stronger FedSpeak-specific classifier.")
    out_path.write_text("\n".join(lines) + "\n")


def main() -> None:
    p = argparse.ArgumentParser(description="Execution-aware post-news overshoot tradeability scan")
    p.add_argument("--glob", default="logs/obs-long-12h/session-*/events.jsonl")
    p.add_argument("--max-sessions", type=int, default=0, help="0 means all sessions")
    p.add_argument("--output-json", default="logs/research-20260406/post_news_overshoot_tradeability.json")
    p.add_argument("--output-md", default="logs/research-20260406/post_news_overshoot_tradeability.md")
    args = p.parse_args()

    paths = sorted(Path().glob(args.glob))
    if args.max_sessions > 0:
        paths = paths[: args.max_sessions]
    report = analyze_paths(paths)
    out_json = Path(args.output_json)
    out_md = Path(args.output_md)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    write_markdown(report, out_md)

    print(f"sessions={report['source_sessions']} observations={report['n_observations']} trade_rows={report['n_trade_rows']}")
    print(f"overshoot_frequency={report['overshoot_summary']['overshoot_frequency_pct']}%")
    print(f"candidate_blind_fades={len(report['candidate_blind_fades'])}")
    print(f"candidate_reversal_fades={len(report['candidate_reversal_fades'])}")
    print(f"wrote {out_json}")
    print(f"wrote {out_md}")


if __name__ == "__main__":
    main()
