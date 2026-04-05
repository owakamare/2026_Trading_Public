from __future__ import annotations

import argparse
import json
import statistics
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional


def parse_wall_time(raw: str) -> float:
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()


@dataclass
class TimeSeries:
    times: list[float]
    values: list[float]

    def __init__(self) -> None:
        self.times = []
        self.values = []

    def append(self, t: float, v: float) -> None:
        self.times.append(t)
        self.values.append(v)

    def at_or_before(self, t: float) -> Optional[float]:
        i = bisect_right(self.times, t) - 1
        if i < 0:
            return None
        return self.values[i]

    def first_change_after(self, t: float) -> Optional[float]:
        base = self.at_or_before(t)
        if base is None:
            return None
        i = bisect_right(self.times, t)
        while i < len(self.times):
            if self.values[i] != base:
                return self.times[i]
            i += 1
        return None


@dataclass
class NewsEvent:
    t: float
    log_name: str
    kind: str
    subtype: str
    data: dict[str, Any]


@dataclass
class ResolutionEvent:
    t: float
    log_name: str
    market_id: str
    winner: str


@dataclass
class ParsedLog:
    mids: dict[str, TimeSeries]
    news: list[NewsEvent]
    resolutions: list[ResolutionEvent]


def load_log(path: Path) -> ParsedLog:
    mids: dict[str, TimeSeries] = {}
    news: list[NewsEvent] = []
    resolutions: list[ResolutionEvent] = []
    log_name = path.parent.name

    with path.open(encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            evt = rec.get("event")
            t = parse_wall_time(rec["wall_time"])

            if evt == "top_of_book":
                symbol = rec.get("symbol")
                mid = rec.get("mid_px")
                if symbol is None or mid is None:
                    continue
                ts = mids.setdefault(symbol, TimeSeries())
                ts.append(t, float(mid))
            elif evt == "news":
                nr = rec.get("news_release", {}) or {}
                kind = str(nr.get("kind", "unknown"))
                nd = nr.get("new_data", {}) or {}
                subtype = "unknown"
                if kind == "structured":
                    subtype = str(nd.get("structured_subtype", "structured"))
                elif kind == "unstructured":
                    subtype = str(nd.get("type", "unstructured"))
                news.append(NewsEvent(t=t, log_name=log_name, kind=kind, subtype=subtype, data=nd))
            elif evt == "market_resolved":
                resolutions.append(
                    ResolutionEvent(
                        t=t,
                        log_name=log_name,
                        market_id=str(rec.get("market_id", "")),
                        winner=str(rec.get("winning_symbol", "")),
                    )
                )

    return ParsedLog(mids=mids, news=news, resolutions=resolutions)


def pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    ys = sorted(xs)
    k = (len(ys) - 1) * p
    i = int(k)
    if i >= len(ys) - 1:
        return ys[-1]
    frac = k - i
    return ys[i] * (1.0 - frac) + ys[i + 1] * frac


def sign(x: float) -> int:
    if x > 0:
        return 1
    if x < 0:
        return -1
    return 0


def safe_corr(x: list[float], y: list[float]) -> float:
    if len(x) < 3 or len(y) < 3:
        return 0.0
    n = min(len(x), len(y))
    x2 = x[:n]
    y2 = y[:n]
    mx = statistics.mean(x2)
    my = statistics.mean(y2)
    vx = sum((v - mx) ** 2 for v in x2) / n
    vy = sum((v - my) ** 2 for v in y2) / n
    if vx <= 0.0 or vy <= 0.0:
        return 0.0
    cov = sum((a - mx) * (b - my) for a, b in zip(x2, y2)) / n
    return cov / ((vx * vy) ** 0.5)


def fedspeak_score(text: str) -> float:
    s = text.lower()
    hawkish = [
        "sticky prices",
        "strong demand",
        "inflation",
        "hot labor",
        "pressure on the fed",
        "higher for longer",
        "overheating",
    ]
    dovish = [
        "balanced risks",
        "slowdown",
        "softer demand",
        "disinflation",
        "downside risks",
        "easing",
        "cooling",
    ]
    score = 0.0
    for token in hawkish:
        if token in s:
            score += 1.0
    for token in dovish:
        if token in s:
            score -= 1.0
    return score


def company_news_score(text: str) -> float:
    s = text.lower()
    positive = [
        "strong",
        "surge",
        "improvement",
        "leading",
        "growth",
        "innovative",
        "all-time high",
        "awarded",
        "partnership",
        "recognition",
        "acquires significant stake",
    ]
    negative = [
        "shrink",
        "delayed",
        "setback",
        "unsuccessful",
        "fail",
        "debt",
        "sours",
        "decline",
        "termination",
        "criticism",
        "violations",
        "hamper",
        "flat",
    ]
    score = 0.0
    for token in positive:
        if token in s:
            score += 1.0
    for token in negative:
        if token in s:
            score -= 1.0
    return score


def delta(ts: Optional[TimeSeries], t: float, horizon_s: float) -> Optional[float]:
    if ts is None:
        return None
    v0 = ts.at_or_before(t)
    v1 = ts.at_or_before(t + horizon_s)
    if v0 is None or v1 is None:
        return None
    return float(v1 - v0)


def analyze_group(log_paths: list[Path], horizons: list[float]) -> dict[str, Any]:
    parsed = [load_log(p) for p in log_paths]
    news_events = [n for pl in parsed for n in pl.news]
    resolutions = [r for pl in parsed for r in pl.resolutions]

    subtype_counts: dict[str, int] = {}
    fedspeak_texts: set[str] = set()
    company_news_texts: set[str] = set()
    for n in news_events:
        subtype_counts[n.subtype] = subtype_counts.get(n.subtype, 0) + 1
        if n.kind == "unstructured" and n.subtype.lower() == "fedspeak":
            fedspeak_texts.add(str(n.data.get("content", "")))
        if n.kind == "unstructured" and n.subtype == "News":
            company_news_texts.add(str(n.data.get("content", "")))

    # Latency to first rates/book move after news
    latency_by_symbol: dict[str, list[float]] = {"R_HIKE": [], "R_HOLD": [], "R_CUT": [], "C": [], "ETF": []}
    for pl in parsed:
        for n in pl.news:
            for sym in latency_by_symbol:
                tsc = pl.mids.get(sym)
                if tsc is None:
                    continue
                tchg = tsc.first_change_after(n.t)
                if tchg is not None:
                    latency_by_symbol[sym].append(tchg - n.t)

    latency_summary: dict[str, Any] = {}
    for sym, xs in latency_by_symbol.items():
        if not xs:
            continue
        latency_summary[sym] = {
            "n": len(xs),
            "p50_ms": 1000.0 * pct(xs, 0.50),
            "p90_ms": 1000.0 * pct(xs, 0.90),
            "p99_ms": 1000.0 * pct(xs, 0.99),
        }

    # FedSpeak text score viability
    fed_rows: list[dict[str, float]] = []
    for pl in parsed:
        hike = pl.mids.get("R_HIKE")
        cut = pl.mids.get("R_CUT")
        c_ts = pl.mids.get("C")
        for n in pl.news:
            if n.kind != "unstructured" or n.subtype.lower() != "fedspeak":
                continue
            text = str(n.data.get("content", ""))
            sc = fedspeak_score(text)
            if sc == 0.0:
                continue
            for h in horizons:
                dh = delta(hike, n.t, h)
                dc = delta(cut, n.t, h)
                d_c = delta(c_ts, n.t, h)
                if dh is None or dc is None or d_c is None:
                    continue
                d_tilt = dh - dc
                fed_rows.append({"score": sc, "h": h, "d_tilt": d_tilt, "d_c": d_c})

    fed_summary: dict[str, Any] = {}
    for h in horizons:
        rows = [r for r in fed_rows if r["h"] == h]
        if len(rows) < 5:
            continue
        score = [r["score"] for r in rows]
        d_tilt = [r["d_tilt"] for r in rows]
        d_c = [r["d_c"] for r in rows]
        hit_tilt = sum(1 for r in rows if sign(r["score"]) == sign(r["d_tilt"])) / len(rows)
        # hawkish (score>0) should generally push C down, so compare score vs -d_c
        hit_c = sum(1 for r in rows if sign(r["score"]) == sign(-r["d_c"])) / len(rows)
        fed_summary[str(h)] = {
            "n": len(rows),
            "corr_score_vs_d_tilt": safe_corr(score, d_tilt),
            "corr_score_vs_minus_d_c": safe_corr(score, [-x for x in d_c]),
            "hit_rate_tilt": hit_tilt,
            "hit_rate_c": hit_c,
            "mean_abs_d_tilt": statistics.mean(abs(x) for x in d_tilt),
            "mean_abs_d_c": statistics.mean(abs(x) for x in d_c),
        }

    # CPI surprise viability
    cpi_rows: list[dict[str, float]] = []
    for pl in parsed:
        hike = pl.mids.get("R_HIKE")
        cut = pl.mids.get("R_CUT")
        c_ts = pl.mids.get("C")
        for n in pl.news:
            if n.kind != "structured" or n.subtype != "cpi_print":
                continue
            actual = n.data.get("actual")
            forecast = n.data.get("forecast")
            if not isinstance(actual, (int, float)) or not isinstance(forecast, (int, float)):
                continue
            surprise = float(actual) - float(forecast)
            for h in horizons:
                dh = delta(hike, n.t, h)
                dc = delta(cut, n.t, h)
                d_c = delta(c_ts, n.t, h)
                if dh is None or dc is None or d_c is None:
                    continue
                cpi_rows.append({"surprise": surprise, "h": h, "d_tilt": dh - dc, "d_c": d_c})

    cpi_summary: dict[str, Any] = {}
    for h in horizons:
        rows = [r for r in cpi_rows if r["h"] == h]
        if len(rows) < 5:
            continue
        s = [r["surprise"] for r in rows]
        d_tilt = [r["d_tilt"] for r in rows]
        d_c = [r["d_c"] for r in rows]
        cpi_summary[str(h)] = {
            "n": len(rows),
            "corr_surprise_vs_d_tilt": safe_corr(s, d_tilt),
            "corr_surprise_vs_minus_d_c": safe_corr(s, [-x for x in d_c]),
            "hit_rate_tilt": sum(1 for r in rows if sign(r["surprise"]) == sign(r["d_tilt"])) / len(rows),
            "hit_rate_c": sum(1 for r in rows if sign(r["surprise"]) == sign(-r["d_c"])) / len(rows),
        }

    # Earnings surprise viability
    earn_rows: list[dict[str, float]] = []
    for pl in parsed:
        for n in pl.news:
            if n.kind != "structured" or n.subtype != "earnings":
                continue
            asset = str(n.data.get("asset", ""))
            val = n.data.get("value")
            if asset not in {"A", "B", "C", "ETF"} or not isinstance(val, (int, float)):
                continue
            ts = pl.mids.get(asset)
            if ts is None:
                continue
            surprise = float(val) - 1.0
            for h in horizons:
                d_asset = delta(ts, n.t, h)
                if d_asset is None:
                    continue
                earn_rows.append({"surprise": surprise, "h": h, "d_asset": d_asset})

    earn_summary: dict[str, Any] = {}
    for h in horizons:
        rows = [r for r in earn_rows if r["h"] == h]
        if len(rows) < 5:
            continue
        s = [r["surprise"] for r in rows]
        d_asset = [r["d_asset"] for r in rows]
        earn_summary[str(h)] = {
            "n": len(rows),
            "corr_surprise_vs_d_asset": safe_corr(s, d_asset),
            "hit_rate": sum(1 for r in rows if sign(r["surprise"]) == sign(r["d_asset"])) / len(rows),
            "mean_abs_d_asset": statistics.mean(abs(x) for x in d_asset),
        }

    # Company-news (unstructured type=News) viability for A
    company_rows: list[dict[str, float]] = []
    for pl in parsed:
        a_ts = pl.mids.get("A")
        if a_ts is None:
            continue
        for n in pl.news:
            if n.kind != "unstructured" or n.subtype != "News":
                continue
            text = str(n.data.get("content", ""))
            sc = company_news_score(text)
            if sc == 0.0:
                continue
            for h in horizons:
                d_a = delta(a_ts, n.t, h)
                if d_a is None:
                    continue
                company_rows.append({"score": sc, "h": h, "d_a": d_a})

    company_summary: dict[str, Any] = {}
    for h in horizons:
        rows = [r for r in company_rows if r["h"] == h]
        if len(rows) < 5:
            continue
        s = [r["score"] for r in rows]
        d_a = [r["d_a"] for r in rows]
        company_summary[str(h)] = {
            "n": len(rows),
            "corr_score_vs_d_a": safe_corr(s, d_a),
            "hit_rate": sum(1 for r in rows if sign(r["score"]) == sign(r["d_a"])) / len(rows),
            "mean_abs_d_a": statistics.mean(abs(x) for x in d_a),
        }

    # Resolution behavior: was winner already obvious pre-resolution?
    res_rows: list[dict[str, Any]] = []
    for pl in parsed:
        hike = pl.mids.get("R_HIKE")
        hold = pl.mids.get("R_HOLD")
        cut = pl.mids.get("R_CUT")
        if hike is None or hold is None or cut is None:
            continue
        for r in pl.resolutions:
            for b in (30.0, 10.0, 5.0, 2.0, 1.0):
                vals = {
                    "R_HIKE": hike.at_or_before(r.t - b),
                    "R_HOLD": hold.at_or_before(r.t - b),
                    "R_CUT": cut.at_or_before(r.t - b),
                }
                if any(v is None for v in vals.values()):
                    continue
                ranked = sorted(((k, float(v)) for k, v in vals.items()), key=lambda kv: kv[1], reverse=True)
                top_sym, top_v = ranked[0]
                second_v = ranked[1][1]
                res_rows.append(
                    {
                        "before_s": b,
                        "winner_known": int(top_sym == r.winner),
                        "gap_top_second": top_v - second_v,
                    }
                )

    res_summary: dict[str, Any] = {}
    for b in (30.0, 10.0, 5.0, 2.0, 1.0):
        rows = [x for x in res_rows if x["before_s"] == b]
        if not rows:
            continue
        res_summary[str(b)] = {
            "n": len(rows),
            "winner_already_top_frac": sum(x["winner_known"] for x in rows) / len(rows),
            "median_gap_top_second": statistics.median(x["gap_top_second"] for x in rows),
        }

    return {
        "n_logs": len(log_paths),
        "n_news_events": len(news_events),
        "n_resolution_events": len(resolutions),
        "news_subtype_counts": dict(sorted(subtype_counts.items(), key=lambda kv: kv[1], reverse=True)),
        "text_template_counts": {
            "fedspeak_unique_texts": len(fedspeak_texts),
            "company_news_unique_texts": len(company_news_texts),
        },
        "latency_ms": latency_summary,
        "fedspeak": fed_summary,
        "cpi": cpi_summary,
        "earnings": earn_summary,
        "company_news": company_summary,
        "resolution": res_summary,
    }


def build_markdown(obs: dict[str, Any], all_logs: dict[str, Any], out_json: Path) -> str:
    def one_line_eval(group: dict[str, Any]) -> str:
        fed_2 = group.get("fedspeak", {}).get("2.0")
        cpi_2 = group.get("cpi", {}).get("2.0")
        earn_2 = group.get("earnings", {}).get("2.0")
        if not fed_2 or not cpi_2 or not earn_2:
            return "Insufficient 2s samples for full viability judgment."
        score = 0
        if fed_2["hit_rate_tilt"] >= 0.55:
            score += 1
        if cpi_2["hit_rate_tilt"] >= 0.60:
            score += 1
        if earn_2["hit_rate"] >= 0.55:
            score += 1
        if score >= 2:
            return "Viable as event-window alpha with strict risk gating; not yet a pure low-latency NLP race."
        return "Weak standalone viability from text alone; better as gated overlay on existing rates/rv strategies."

    lines: list[str] = []
    lines.append("# News/Resolution Window Viability")
    lines.append("")
    lines.append("## Scope")
    lines.append("")
    lines.append("- Question: can we trade news/resolution windows, potentially with fast language processing?")
    lines.append("- This report compares two datasets:")
    lines.append(f"  - observation-only logs (cleaner): news={obs['n_news_events']}, resolutions={obs['n_resolution_events']}")
    lines.append(f"  - all substantial logs: news={all_logs['n_news_events']}, resolutions={all_logs['n_resolution_events']}")
    lines.append("")
    lines.append("## Bottom Line")
    lines.append("")
    lines.append(f"- Observation-only verdict: **{one_line_eval(obs)}**")
    lines.append(f"- All-log verdict: **{one_line_eval(all_logs)}**")
    lines.append("- Practical recommendation: prioritize structured-news parsing and event gates first; treat NLP text model as secondary.")
    lines.append("")
    lines.append("## Text Diversity")
    lines.append("")
    lines.append("| dataset | fedspeak_unique_texts | company_news_unique_texts |")
    lines.append("|---|---:|---:|")
    lines.append(
        f"| obs | {obs['text_template_counts']['fedspeak_unique_texts']} | {obs['text_template_counts']['company_news_unique_texts']} |"
    )
    lines.append(
        f"| all | {all_logs['text_template_counts']['fedspeak_unique_texts']} | {all_logs['text_template_counts']['company_news_unique_texts']} |"
    )
    lines.append("")

    lines.append("## Reaction Latency After News (ms)")
    lines.append("")
    lines.append("| dataset | symbol | n | p50_ms | p90_ms | p99_ms |")
    lines.append("|---|---|---:|---:|---:|---:|")
    for tag, grp in (("obs", obs), ("all", all_logs)):
        for sym in ("R_HIKE", "R_HOLD", "R_CUT", "C", "ETF"):
            row = grp.get("latency_ms", {}).get(sym)
            if not row:
                continue
            lines.append(
                f"| {tag} | {sym} | {row['n']} | {row['p50_ms']:.1f} | {row['p90_ms']:.1f} | {row['p99_ms']:.1f} |"
            )
    lines.append("")

    lines.append("## Predictive Signal Quality (2s Horizon)")
    lines.append("")
    lines.append("| dataset | signal | n | corr vs target | hit_rate |")
    lines.append("|---|---|---:|---:|---:|")
    for tag, grp in (("obs", obs), ("all", all_logs)):
        f2 = grp.get("fedspeak", {}).get("2.0")
        if f2:
            lines.append(
                f"| {tag} | fedspeak_score -> d(R_HIKE-R_CUT) | {f2['n']} | {f2['corr_score_vs_d_tilt']:+.3f} | {f2['hit_rate_tilt']:.3f} |"
            )
        c2 = grp.get("cpi", {}).get("2.0")
        if c2:
            lines.append(
                f"| {tag} | cpi_surprise -> d(R_HIKE-R_CUT) | {c2['n']} | {c2['corr_surprise_vs_d_tilt']:+.3f} | {c2['hit_rate_tilt']:.3f} |"
            )
        e2 = grp.get("earnings", {}).get("2.0")
        if e2:
            lines.append(
                f"| {tag} | earnings(value-1) -> d(asset) | {e2['n']} | {e2['corr_surprise_vs_d_asset']:+.3f} | {e2['hit_rate']:.3f} |"
            )
        n2 = grp.get("company_news", {}).get("2.0")
        if n2:
            lines.append(
                f"| {tag} | company_news_score -> dA | {n2['n']} | {n2['corr_score_vs_d_a']:+.3f} | {n2['hit_rate']:.3f} |"
            )
    lines.append("")

    lines.append("## Resolution Window Readiness")
    lines.append("")
    lines.append("| dataset | seconds_before | n | winner_already_top_frac | median_top_minus_second |")
    lines.append("|---|---:|---:|---:|---:|")
    for tag, grp in (("obs", obs), ("all", all_logs)):
        for b in ("30.0", "10.0", "5.0", "2.0", "1.0"):
            row = grp.get("resolution", {}).get(b)
            if not row:
                continue
            lines.append(
                f"| {tag} | {float(b):.0f} | {row['n']} | {row['winner_already_top_frac']:.3f} | {row['median_gap_top_second']:.2f} |"
            )
    lines.append("")

    lines.append("## Recommended Build Order")
    lines.append("")
    lines.append("1. Structured event micro-bot: CPI + earnings parser, 0.5-2s gated entries in rates/C/ETF.")
    lines.append("2. FedSpeak-lite overlay: dictionary score only when confidence is high and liquidity is present.")
    lines.append("3. Resolution bot only if pre-resolution uncertainty persists; otherwise, avoid paying spread into resolved outcomes.")
    lines.append("")
    lines.append(f"Raw metrics JSON: `{out_json}`")
    lines.append("")
    return "\n".join(lines)


def choose_logs(root: Path) -> tuple[list[Path], list[Path]]:
    all_logs = sorted(root.glob("*/events.jsonl"))
    obs_logs: list[Path] = []
    substantial: list[Path] = []
    for p in all_logs:
        name = p.parent.name
        size_mb = p.stat().st_size / 1_000_000.0
        if name.startswith("obs-") or name in {"first-5min-sample", "notebook"}:
            obs_logs.append(p)
        if size_mb >= 8.0 and not any(tok in name.lower() for tok in ("smoke", "dryrun", "order-smoke-test")):
            substantial.append(p)
    return obs_logs, substantial


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Assess viability of news/resolution-window trading")
    p.add_argument("--logs-root", type=Path, default=Path("logs"))
    p.add_argument("--out-md", type=Path, required=True)
    p.add_argument("--out-json", type=Path, required=True)
    p.add_argument("--horizons", type=float, nargs="*", default=[0.5, 1.0, 2.0, 5.0])
    return p.parse_args()


def main() -> None:
    args = parse_args()
    obs_logs, substantial_logs = choose_logs(args.logs_root)
    if not obs_logs or not substantial_logs:
        raise SystemExit("Need both observation and substantial logs.")

    obs = analyze_group(obs_logs, [float(h) for h in args.horizons])
    all_logs = analyze_group(substantial_logs, [float(h) for h in args.horizons])

    out = {
        "config": {
            "logs_root": str(args.logs_root),
            "horizons": [float(h) for h in args.horizons],
            "obs_logs": [str(p) for p in obs_logs],
            "substantial_logs": [str(p) for p in substantial_logs],
        },
        "obs": obs,
        "all_substantial": all_logs,
    }

    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_md.parent.mkdir(parents=True, exist_ok=True)
    with args.out_json.open("w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=2, sort_keys=True)
    args.out_md.write_text(build_markdown(obs, all_logs, args.out_json), encoding="utf-8")

    print(f"Saved markdown: {args.out_md}")
    print(f"Saved json:     {args.out_json}")


if __name__ == "__main__":
    main()
