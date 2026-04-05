from __future__ import annotations

import argparse
import json
import statistics
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path
from typing import Any, Optional

from run_alpha_lab import (  # type: ignore
    EvalRow,
    TimeSeries,
    build_candidates,
    build_grid,
    evaluate_candidate,
    load_events,
    parse_wall_time,
    sample_series_on_grid,
)


def corr(x: list[float], y: list[float]) -> float:
    n = min(len(x), len(y))
    if n < 2:
        return 0.0
    x = x[:n]
    y = y[:n]
    mx = statistics.mean(x)
    my = statistics.mean(y)
    vx = sum((v - mx) ** 2 for v in x) / n
    vy = sum((v - my) ** 2 for v in y) / n
    if vx <= 0.0 or vy <= 0.0:
        return 0.0
    cov = sum((a - mx) * (b - my) for a, b in zip(x, y)) / n
    return cov / (vx * vy) ** 0.5


def median(xs: list[float]) -> float:
    if not xs:
        return 0.0
    xs2 = sorted(xs)
    m = len(xs2) // 2
    if len(xs2) % 2 == 1:
        return xs2[m]
    return 0.5 * (xs2[m - 1] + xs2[m])


def choose_event_logs(logs_root: Path, min_mb: float, include_smoke: bool) -> list[Path]:
    picks: list[Path] = []
    for p in sorted(logs_root.glob("*/events.jsonl")):
        parent = p.parent.name.lower()
        if not include_smoke and any(tok in parent for tok in ("smoke", "dryrun", "fix-smoketest")):
            continue
        size_mb = p.stat().st_size / 1_000_000.0
        if size_mb >= min_mb:
            picks.append(p)
    return picks


def _samples_with_index(
    signal: list[Optional[float]],
    target_level: list[Optional[float]],
    step_count: int,
) -> list[tuple[int, float, float]]:
    n = len(signal)
    out: list[tuple[int, float, float]] = []
    for i in range(n - step_count):
        s = signal[i]
        y0 = target_level[i]
        y1 = target_level[i + step_count]
        if s is None or y0 is None or y1 is None:
            continue
        out.append((i, float(s), float(y1) - float(y0)))
    return out


def candidate_test_pnl_map(
    signal: list[Optional[float]],
    target_level: list[Optional[float]],
    horizon_seconds: float,
    grid_seconds: float,
    train_frac: float,
    min_samples: int,
) -> dict[int, float]:
    step_count = max(1, int(round(horizon_seconds / grid_seconds)))
    samples = _samples_with_index(signal, target_level, step_count)
    if len(samples) < min_samples:
        return {}

    train_cut = max(20, int(len(samples) * train_frac))
    if len(samples) - train_cut < 20:
        return {}

    s_train = [s for _, s, _ in samples[:train_cut]]
    y_train = [y for _, _, y in samples[:train_cut]]
    mu = statistics.mean(s_train)
    sigma = statistics.pstdev(s_train)
    if sigma <= 1e-12:
        return {}

    corr_train = corr(s_train, y_train)
    direction = -1.0 if corr_train < 0.0 else 1.0

    out: dict[int, float] = {}
    for i, s, y in samples[train_cut:]:
        z = (s - mu) / sigma
        out[i] = direction * z * y
    return out


def overlap_corr(a: dict[int, float], b: dict[int, float]) -> float:
    keys = sorted(set(a.keys()) & set(b.keys()))
    if len(keys) < 30:
        return 0.0
    xa = [a[k] for k in keys]
    xb = [b[k] for k in keys]
    return corr(xa, xb)


def analyze_one_log(
    event_path: Path,
    grid_seconds: float,
    flow_lookback_seconds: float,
    train_frac: float,
    horizons: list[float],
    min_samples: int,
) -> dict[str, Any]:
    data = load_events(event_path)
    grid = build_grid(data.first_t, data.last_t, grid_seconds)
    mids_grid = {symbol: sample_series_on_grid(series, grid) for symbol, series in data.mids.items()}
    candidates, warnings = build_candidates(
        data=data,
        grid=grid,
        mids_grid=mids_grid,
        train_frac=train_frac,
        flow_lookback_seconds=flow_lookback_seconds,
    )

    rows: list[EvalRow] = []
    for c in candidates:
        for h in horizons:
            row = evaluate_candidate(
                candidate=c,
                horizon_seconds=h,
                grid_step_seconds=grid_seconds,
                train_frac=train_frac,
                min_samples=min_samples,
            )
            if row is not None:
                rows.append(row)

    by_name: dict[str, list[EvalRow]] = defaultdict(list)
    for row in rows:
        by_name[row.candidate].append(row)
    best_by_candidate: dict[str, EvalRow] = {
        name: max(crows, key=lambda r: r.score) for name, crows in by_name.items()
    }

    cand_by_name = {c.name: c for c in candidates}
    pnl_map_by_candidate: dict[str, dict[int, float]] = {}
    for name, row in best_by_candidate.items():
        cand = cand_by_name.get(name)
        if cand is None:
            continue
        pnl_map_by_candidate[name] = candidate_test_pnl_map(
            signal=cand.signal,
            target_level=cand.target_level,
            horizon_seconds=row.horizon_seconds,
            grid_seconds=grid_seconds,
            train_frac=train_frac,
            min_samples=min_samples,
        )

    baseline = pnl_map_by_candidate.get("etf_basket_residual", {})
    overlap_by_candidate: dict[str, float] = {}
    for name, pmap in pnl_map_by_candidate.items():
        if name == "etf_basket_residual":
            continue
        overlap_by_candidate[name] = overlap_corr(pmap, baseline)

    return {
        "event_path": str(event_path),
        "warnings": warnings,
        "best_by_candidate": {k: asdict(v) for k, v in best_by_candidate.items()},
        "overlap_vs_etf_basket": overlap_by_candidate,
        "n_grid": len(grid),
        "n_candidates": len(candidates),
        "symbols_seen": sorted(mids_grid.keys()),
    }


def label_news(news_release: dict[str, Any]) -> str:
    kind = news_release.get("kind")
    data = news_release.get("new_data", {}) or {}
    if kind == "structured":
        subtype = str(data.get("structured_subtype", "structured")).lower()
        if subtype == "earnings":
            return f"earnings_{str(data.get('asset', 'unknown')).lower()}"
        return subtype
    if kind == "unstructured":
        return str(data.get("type", "unstructured")).lower()
    return "unknown"


def compute_news_dispersion(events_path: Path, horizon_seconds: float = 2.0) -> dict[str, Any]:
    mids = {s: TimeSeries() for s in ("A", "B", "C", "ETF")}
    news_rows: list[tuple[float, str]] = []

    with events_path.open(encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            evt = rec.get("event")
            t = parse_wall_time(rec["wall_time"])
            if evt == "top_of_book":
                sym = rec.get("symbol")
                mid = rec.get("mid_px")
                if sym in mids and mid is not None:
                    mids[sym].append(t, float(mid))
            elif evt == "news":
                news_release = rec.get("news_release", {}) or {}
                news_rows.append((t, label_news(news_release)))

    by_label: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for t0, label in news_rows:
        r: dict[str, float] = {}
        ok = True
        for sym, ts in mids.items():
            m0 = ts.at_or_before(t0)
            m1 = ts.at_or_before(t0 + horizon_seconds)
            if m0 is None or m1 is None:
                ok = False
                break
            r[sym] = m1 - m0
        if not ok:
            continue
        for sym in ("A", "B", "C", "ETF"):
            by_label[label][sym].append(abs(r[sym]))
        # ETF vs synthetic dispersion proxy
        syn = 0.995 * r["A"] + 1.033 * r["B"] + 0.933 * r["C"]
        by_label[label]["etf_vs_syn_abs"].append(abs(r["ETF"] - syn))

    summary: dict[str, Any] = {}
    for label, vals in by_label.items():
        n = len(vals.get("ETF", []))
        if n < 5:
            continue
        summary[label] = {
            "n": n,
            "A_abs_r_h2": float(statistics.mean(vals["A"])),
            "B_abs_r_h2": float(statistics.mean(vals["B"])),
            "C_abs_r_h2": float(statistics.mean(vals["C"])),
            "ETF_abs_r_h2": float(statistics.mean(vals["ETF"])),
            "ETF_vs_syn_abs_h2": float(statistics.mean(vals["etf_vs_syn_abs"])),
        }
    return summary


def classify_bucket(candidate: str, overlap_med: float) -> str:
    if candidate.startswith("parity_err_") or candidate.startswith("option_skew_"):
        return "orthogonal"
    if "flow_imbalance_b" in candidate or "flow_imbalance_c" in candidate:
        return "orthogonal"
    if "etf_" in candidate or "flow_imbalance_etf" in candidate or "flow_imbalance_a" in candidate:
        return "related"
    if abs(overlap_med) <= 0.20:
        return "orthogonal"
    return "related"


def aggregate_report(per_log: list[dict[str, Any]]) -> dict[str, Any]:
    agg: dict[str, dict[str, Any]] = {}
    for run in per_log:
        best = run.get("best_by_candidate", {})
        overlap = run.get("overlap_vs_etf_basket", {})
        for cand, row in best.items():
            item = agg.setdefault(
                cand,
                {
                    "n_logs": 0,
                    "scores": [],
                    "ir_tests": [],
                    "corr_tests": [],
                    "hit_rates": [],
                    "grades": [],
                    "overlaps": [],
                    "modes": [],
                },
            )
            item["n_logs"] += 1
            item["scores"].append(float(row["score"]))
            item["ir_tests"].append(float(row["ir_test"]))
            item["corr_tests"].append(float(row["corr_test"]))
            item["hit_rates"].append(float(row["hit_rate_test"]))
            item["grades"].append(str(row["quality_grade"]))
            item["modes"].append(str(row["mode"]))
            if cand in overlap:
                item["overlaps"].append(float(overlap[cand]))

    out_rows: list[dict[str, Any]] = []
    for cand, v in agg.items():
        overlaps = v["overlaps"]
        overlap_med = median(overlaps) if overlaps else 0.0
        row = {
            "candidate": cand,
            "n_logs": v["n_logs"],
            "score_med": median(v["scores"]),
            "ir_med": median(v["ir_tests"]),
            "corr_med": median(v["corr_tests"]),
            "hit_med": median(v["hit_rates"]),
            "ir_positive_frac": sum(1 for x in v["ir_tests"] if x > 0) / len(v["ir_tests"]),
            "overlap_corr_med": overlap_med,
            "overlap_abs_med": abs(overlap_med),
            "mode_majority": max(set(v["modes"]), key=v["modes"].count),
            "grade_counts": {g: v["grades"].count(g) for g in sorted(set(v["grades"]))},
            "bucket": classify_bucket(cand, overlap_med),
        }
        out_rows.append(row)

    out_rows.sort(key=lambda r: (r["score_med"], r["ir_med"]), reverse=True)
    return {"candidates": out_rows}


def build_markdown(
    logs: list[Path],
    agg_rows: list[dict[str, Any]],
    news_summary: dict[str, Any],
) -> str:
    lines: list[str] = []
    lines.append("# Complementary Alpha Report")
    lines.append("")
    lines.append("## Scope")
    lines.append("")
    lines.append(f"- Logs analyzed: **{len(logs)}** event files (excluding smoke/dry-run).")
    lines.append("- Goal: identify ideas that complement `etf_basket_residual` in two buckets:")
    lines.append("  - orthogonal alpha")
    lines.append("  - related alpha with a different thesis")
    lines.append("")

    lines.append("## Candidate Robustness Across Logs")
    lines.append("")
    lines.append("| candidate | bucket | n_logs | score_med | ir_med | corr_med | hit_med | ir_pos_frac | overlap_vs_etf_med |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for r in agg_rows:
        lines.append(
            f"| {r['candidate']} | {r['bucket']} | {r['n_logs']} | {r['score_med']:+.3f} | "
            f"{r['ir_med']:+.3f} | {r['corr_med']:+.3f} | {r['hit_med']:.3f} | {r['ir_positive_frac']:.2f} | "
            f"{r['overlap_corr_med']:+.3f} |"
        )
    lines.append("")

    orth = [r for r in agg_rows if r["bucket"] == "orthogonal" and r["candidate"] != "etf_basket_residual"]
    rel = [r for r in agg_rows if r["bucket"] == "related" and r["candidate"] != "etf_basket_residual"]
    orth.sort(key=lambda r: (r["ir_med"], r["score_med"]), reverse=True)
    rel.sort(key=lambda r: (r["ir_med"], r["score_med"]), reverse=True)

    lines.append("## Recommended Orthogonal Ideas")
    lines.append("")
    for r in orth[:4]:
        lines.append(
            f"- **{r['candidate']}**: IR_med={r['ir_med']:+.3f}, score_med={r['score_med']:+.3f}, "
            f"overlap_vs_etf={r['overlap_corr_med']:+.3f}"
        )
    lines.append("")

    lines.append("## Recommended Related-But-Different Ideas")
    lines.append("")
    for r in rel[:4]:
        lines.append(
            f"- **{r['candidate']}**: IR_med={r['ir_med']:+.3f}, score_med={r['score_med']:+.3f}, "
            f"overlap_vs_etf={r['overlap_corr_med']:+.3f}"
        )
    lines.append("")

    if news_summary:
        lines.append("## News/Event Dispersion (2s abs returns, obs logs)")
        lines.append("")
        lines.append("| event_label | n | |dA| | |dB| | |dC| | |dETF| | |d(ETF-syn)| |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|")
        for label, row in sorted(news_summary.items(), key=lambda kv: kv[1]["n"], reverse=True):
            lines.append(
                f"| {label} | {row['n']} | {row['A_abs_r_h2']:.2f} | {row['B_abs_r_h2']:.2f} | "
                f"{row['C_abs_r_h2']:.2f} | {row['ETF_abs_r_h2']:.2f} | {row['ETF_vs_syn_abs_h2']:.2f} |"
            )
        lines.append("")

    lines.append("## Proposed Next Bots")
    lines.append("")
    lines.append("1. `b_parity_k1000_rv_bot` (orthogonal): trade contrarian put-call parity error around K=1000 with strict inventory/time caps.")
    lines.append("2. `option_skew_gap_bot` (orthogonal): trade temporary skew-shape dislocations, only on high-confidence deviations.")
    lines.append("3. `etf_a_pair_residual_bot` (related): ETF-vs-A residual mean reversion as a lower-dimensional fallback/ensemble leg.")
    lines.append("4. `etf_residual_plus_flow_gate_bot` (related): ETF basket RV entries only when short-horizon flow does not oppose the reversion thesis.")
    lines.append("")

    lines.append("## Notes")
    lines.append("")
    lines.append("- Overlap metric is correlation of out-of-sample candidate PnL vs out-of-sample ETF basket residual PnL within each log (median across logs).")
    lines.append("- Positive IR and score medians indicate repeated, not one-off, signal quality.")
    lines.append("")
    return "\n".join(lines)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Cross-log complementary alpha report")
    p.add_argument("--logs-root", type=Path, default=Path("logs"))
    p.add_argument("--min-log-size-mb", type=float, default=8.0)
    p.add_argument("--include-smoke", action="store_true")
    p.add_argument("--grid-seconds", type=float, default=0.5)
    p.add_argument("--flow-lookback-seconds", type=float, default=2.0)
    p.add_argument("--train-frac", type=float, default=0.60)
    p.add_argument("--horizons", type=float, nargs="*", default=[1.0, 2.0, 5.0])
    p.add_argument("--min-samples", type=int, default=120)
    p.add_argument("--out-md", type=Path, required=True)
    p.add_argument("--out-json", type=Path, required=True)
    return p.parse_args()


def main() -> None:
    args = parse_args()
    logs = choose_event_logs(args.logs_root, args.min_log_size_mb, include_smoke=args.include_smoke)
    if not logs:
        raise SystemExit("No eligible logs found.")

    per_log: list[dict[str, Any]] = []
    for p in logs:
        per_log.append(
            analyze_one_log(
                event_path=p,
                grid_seconds=args.grid_seconds,
                flow_lookback_seconds=args.flow_lookback_seconds,
                train_frac=args.train_frac,
                horizons=[float(h) for h in args.horizons],
                min_samples=args.min_samples,
            )
        )

    agg = aggregate_report(per_log)

    # News dispersion on observation logs only (less likely to be strategy-contaminated)
    obs_logs = [p for p in logs if p.parent.name.startswith("obs-") or p.parent.name == "first-5min-sample"]
    news_joined: dict[str, dict[str, Any]] = {}
    if obs_logs:
        tmp: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for p in obs_logs:
            out = compute_news_dispersion(p, horizon_seconds=2.0)
            for label, row in out.items():
                tmp[label].append(row)
        for label, rows in tmp.items():
            n = sum(r["n"] for r in rows)
            if n <= 0:
                continue
            news_joined[label] = {
                "n": int(n),
                "A_abs_r_h2": float(sum(r["A_abs_r_h2"] * r["n"] for r in rows) / n),
                "B_abs_r_h2": float(sum(r["B_abs_r_h2"] * r["n"] for r in rows) / n),
                "C_abs_r_h2": float(sum(r["C_abs_r_h2"] * r["n"] for r in rows) / n),
                "ETF_abs_r_h2": float(sum(r["ETF_abs_r_h2"] * r["n"] for r in rows) / n),
                "ETF_vs_syn_abs_h2": float(sum(r["ETF_vs_syn_abs_h2"] * r["n"] for r in rows) / n),
            }

    out_json = {
        "config": {
            "logs_root": str(args.logs_root),
            "min_log_size_mb": args.min_log_size_mb,
            "grid_seconds": args.grid_seconds,
            "flow_lookback_seconds": args.flow_lookback_seconds,
            "train_frac": args.train_frac,
            "horizons": [float(h) for h in args.horizons],
            "min_samples": args.min_samples,
        },
        "logs": [str(p) for p in logs],
        "per_log": per_log,
        "aggregate": agg,
        "news_dispersion": news_joined,
    }

    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    with args.out_json.open("w", encoding="utf-8") as f:
        json.dump(out_json, f, indent=2, sort_keys=True)

    md = build_markdown(logs, agg["candidates"], news_joined)
    args.out_md.parent.mkdir(parents=True, exist_ok=True)
    args.out_md.write_text(md, encoding="utf-8")

    print(f"Logs analyzed: {len(logs)}")
    print(f"Saved markdown: {args.out_md}")
    print(f"Saved json:     {args.out_json}")


if __name__ == "__main__":
    main()
