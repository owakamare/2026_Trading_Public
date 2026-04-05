from __future__ import annotations

import argparse
import json
import statistics
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Optional


def parse_wall_time(raw: str) -> float:
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()


class TimeSeries:
    def __init__(self) -> None:
        self.times: list[float] = []
        self.values: list[float] = []

    def append(self, t: float, v: float) -> None:
        self.times.append(t)
        self.values.append(v)

    def at_or_before(self, t: float) -> Optional[float]:
        i = bisect_right(self.times, t) - 1
        if i < 0:
            return None
        return self.values[i]


@dataclass(slots=True)
class NewsEvent:
    t: float
    label: str
    content: str


@dataclass(slots=True)
class TemplateObservation:
    template: str
    delta: float
    has_macro_overlap: bool
    log_name: str
    wall_time: float


def delta(ts: Optional[TimeSeries], t: float, horizon_s: float) -> Optional[float]:
    if ts is None:
        return None
    v0 = ts.at_or_before(t)
    v1 = ts.at_or_before(t + horizon_s)
    if v0 is None or v1 is None:
        return None
    return float(v1 - v0)


def build_label(kind: str, new_data: dict) -> str:
    if kind == "structured":
        return f"structured:{new_data.get('structured_subtype', 'structured')}"
    if kind == "unstructured":
        return f"unstructured:{new_data.get('type', 'unstructured')}"
    return kind


def choose_logs(
    *,
    logs_root: Path,
    min_log_size_mb: float,
    include_obs_logs: bool,
) -> list[Path]:
    selected: list[Path] = []
    for path in sorted(logs_root.glob("*/events.jsonl")):
        name = path.parent.name.lower()
        size_mb = path.stat().st_size / 1_000_000.0
        is_obs = name.startswith("obs-") or name in {"first-5min-sample", "notebook"}
        if any(tok in name for tok in ("smoke", "dryrun", "order-smoke-test")):
            continue
        if size_mb >= min_log_size_mb or (include_obs_logs and is_obs):
            selected.append(path)
    return selected


def summarize(values: list[float]) -> dict[str, float]:
    if not values:
        return {
            "n": 0.0,
            "mean": 0.0,
            "hit_up": 0.5,
            "mean_abs": 0.0,
        }
    n = float(len(values))
    return {
        "n": n,
        "mean": float(statistics.mean(values)),
        "hit_up": float(sum(1 for x in values if x > 0.0) / len(values)),
        "mean_abs": float(statistics.mean(abs(x) for x in values)),
    }


def shrink(mean: float, n: float, k: float) -> float:
    if n <= 0.0:
        return 0.0
    return float(mean) * float(n) / float(n + k)


def parse_args() -> argparse.Namespace:
    case1_dir = Path(__file__).resolve().parents[1]
    p = argparse.ArgumentParser(description="Learn company News template map for short-horizon A response.")
    p.add_argument("--logs-root", type=Path, default=case1_dir / "logs")
    p.add_argument(
        "--out-json",
        type=Path,
        default=Path(__file__).resolve().parent / "artifacts" / "company_news_template_map.json",
    )
    p.add_argument("--target-symbol", default="A")
    p.add_argument("--horizon-seconds", type=float, default=2.0)
    p.add_argument("--overlap-window-seconds", type=float, default=2.0)
    p.add_argument("--shrinkage-k", type=float, default=5.0)
    p.add_argument("--min-clean-samples", type=int, default=2)
    p.add_argument("--min-log-size-mb", type=float, default=8.0)
    p.add_argument("--include-obs-logs", action="store_true")
    p.add_argument("--print-top-k", type=int, default=20)
    return p.parse_args()


def main() -> None:
    args = parse_args()
    logs_root = args.logs_root.resolve()
    target_symbol = str(args.target_symbol).upper()
    macro_labels = {
        "structured:cpi_print",
        "structured:earnings",
        "unstructured:FedSpeak",
    }

    log_paths = choose_logs(
        logs_root=logs_root,
        min_log_size_mb=float(args.min_log_size_mb),
        include_obs_logs=bool(args.include_obs_logs),
    )
    if not log_paths:
        raise SystemExit(f"No logs selected from {logs_root}")

    observations: list[TemplateObservation] = []

    for path in log_paths:
        log_name = path.parent.name
        target_ts = TimeSeries()
        news_events: list[NewsEvent] = []

        with path.open(encoding="utf-8") as fh:
            for line in fh:
                rec = json.loads(line)
                evt = rec.get("event")
                if evt == "top_of_book":
                    symbol = str(rec.get("symbol", ""))
                    if symbol != target_symbol:
                        continue
                    mid = rec.get("mid_px")
                    wall = rec.get("wall_time")
                    if mid is None or not isinstance(wall, str):
                        continue
                    target_ts.append(parse_wall_time(wall), float(mid))
                    continue

                if evt != "news":
                    continue
                wall = rec.get("wall_time")
                if not isinstance(wall, str):
                    continue
                nr = rec.get("news_release", {}) or {}
                kind = str(nr.get("kind", ""))
                nd = nr.get("new_data", {}) or {}
                label = build_label(kind, nd)
                content = str(nd.get("content", "")) if label == "unstructured:News" else ""
                news_events.append(
                    NewsEvent(
                        t=parse_wall_time(wall),
                        label=label,
                        content=content.strip(),
                    )
                )

        for i, event in enumerate(news_events):
            if event.label != "unstructured:News" or not event.content:
                continue
            d = delta(target_ts, event.t, float(args.horizon_seconds))
            if d is None:
                continue

            has_macro_overlap = False
            for j, other in enumerate(news_events):
                if i == j:
                    continue
                if abs(other.t - event.t) > float(args.overlap_window_seconds):
                    continue
                if other.label in macro_labels:
                    has_macro_overlap = True
                    break

            observations.append(
                TemplateObservation(
                    template=event.content,
                    delta=float(d),
                    has_macro_overlap=has_macro_overlap,
                    log_name=log_name,
                    wall_time=event.t,
                )
            )

    by_template: dict[str, list[TemplateObservation]] = defaultdict(list)
    for obs in observations:
        by_template[obs.template].append(obs)

    templates_payload: dict[str, dict[str, float | int | str | None]] = {}
    scores: dict[str, float] = {}
    top_rows: list[tuple[str, float, int, float, str]] = []

    for template, rows in by_template.items():
        values_all = [r.delta for r in rows]
        values_clean = [r.delta for r in rows if not r.has_macro_overlap]

        s_all = summarize(values_all)
        s_clean = summarize(values_clean)
        score_all = shrink(s_all["mean"], s_all["n"], float(args.shrinkage_k))
        score_clean = shrink(s_clean["mean"], s_clean["n"], float(args.shrinkage_k))

        use_clean = int(s_clean["n"]) >= int(args.min_clean_samples)
        score = score_clean if use_clean else score_all
        hit_rate = s_clean["hit_up"] if use_clean else s_all["hit_up"]
        mean = s_clean["mean"] if use_clean else s_all["mean"]
        n_preferred = s_clean["n"] if use_clean else s_all["n"]

        overlap_frac = float(sum(1 for r in rows if r.has_macro_overlap) / len(rows))
        source = "clean" if use_clean else "all"
        templates_payload[template] = {
            "score": float(score),
            "score_source": source,
            "score_all": float(score_all),
            "score_clean": float(score_clean),
            "n_preferred": int(n_preferred),
            "n_all": int(s_all["n"]),
            "n_clean": int(s_clean["n"]),
            "mean_delta_preferred": float(mean),
            "mean_delta_all": float(s_all["mean"]),
            "mean_delta_clean": float(s_clean["mean"]),
            "hit_rate_preferred": float(hit_rate),
            "hit_rate_all": float(s_all["hit_up"]),
            "hit_rate_clean": float(s_clean["hit_up"]),
            "mean_abs_all": float(s_all["mean_abs"]),
            "mean_abs_clean": float(s_clean["mean_abs"]),
            "macro_overlap_frac": overlap_frac,
        }
        scores[template] = float(score)
        top_rows.append((template, float(score), int(n_preferred), float(hit_rate), source))

    top_rows.sort(key=lambda x: (abs(x[1]), x[2]), reverse=True)

    payload = {
        "generated_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "target_symbol": target_symbol,
        "horizon_seconds": float(args.horizon_seconds),
        "overlap_window_seconds": float(args.overlap_window_seconds),
        "macro_overlap_labels": sorted(macro_labels),
        "shrinkage_k": float(args.shrinkage_k),
        "min_clean_samples": int(args.min_clean_samples),
        "min_log_size_mb": float(args.min_log_size_mb),
        "include_obs_logs": bool(args.include_obs_logs),
        "n_logs": len(log_paths),
        "n_samples": len(observations),
        "n_templates": len(templates_payload),
        "scores": scores,
        "templates": templates_payload,
        "log_paths": [str(p) for p in log_paths],
    }

    out_json = args.out_json.resolve()
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    print(f"Saved template map: {out_json}")
    print(f"logs={len(log_paths)} samples={len(observations)} templates={len(templates_payload)}")
    print("Top templates by |score|:")
    for template, score, n_pref, hit_rate, source in top_rows[: int(args.print_top_k)]:
        print(
            f"  n={n_pref:>3} hit={hit_rate:>5.3f} source={source:<5} score={score:>8.3f} | {template}"
        )


if __name__ == "__main__":
    main()
