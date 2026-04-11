from __future__ import annotations

import argparse
import json
import sys
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Iterable

CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from backtest.core import EventTape, TopOfBookSeries, load_event_tape, parse_wall_time

SYMBOL_ETF = "ETF"
SYMBOL_A = "A"
SYMBOL_B = "B"
SYMBOL_C = "C"
COMPONENTS = ("A", "B", "C")
HORIZONS = (0.5, 1.0, 2.0, 5.0)
DEFAULT_THRESHOLDS = (0.0, 5.0, 10.0, 15.0, 20.0)
DEFAULT_MIN_SPREADS = (2.0, 4.0, 6.0, 8.0, 10.0)
DEFAULT_NEWS_COOLDOWNS = (0.0, 2.0, 6.0)


@dataclass(slots=True)
class FillObs:
    session: str
    side: str  # buy or sell from our passive perspective
    ts: float
    spread: float
    residual: float
    entry_px: float
    future_mid: dict[float, float]
    seconds_since_news: float | None


def last_news_before(news_times: list[float], t: float) -> float | None:
    idx = bisect_right(news_times, t) - 1
    if idx < 0:
        return None
    return news_times[idx]


def summarize(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"n": 0, "mean": None, "median": None, "win_rate": None}
    n = len(values)
    return {
        "n": n,
        "mean": sum(values) / n,
        "median": median(values),
        "win_rate": sum(v > 0 for v in values) / n,
    }


def session_stats(values_by_session: dict[str, list[float]]) -> dict[str, float | int | None]:
    if not values_by_session:
        return {"n_sessions": 0, "positive_sessions": None, "session_mean": None, "session_median": None}
    totals = [sum(vs) for vs in values_by_session.values() if vs]
    if not totals:
        return {"n_sessions": 0, "positive_sessions": None, "session_mean": None, "session_median": None}
    return {
        "n_sessions": len(totals),
        "positive_sessions": sum(v > 0 for v in totals),
        "session_mean": sum(totals) / len(totals),
        "session_median": median(totals),
    }


def collect_fill_opportunities(
    path: Path,
    tape: EventTape,
    session_name: str,
    *,
    basket_intercept: float,
    basket_weight_a: float,
    basket_weight_b: float,
    basket_weight_c: float,
    max_component_age_seconds: float,
) -> list[FillObs]:
    obs: list[FillObs] = []
    last_valid_quote: dict[str, tuple[float, float, float, float]] = {}
    last_news_t: float | None = None
    etf_series: TopOfBookSeries | None = tape.books.get(SYMBOL_ETF)
    if etf_series is None:
        return obs

    with path.open(encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            wt = rec.get("wall_time")
            if not wt:
                continue
            t = parse_wall_time(wt)
            evt = rec.get("event")
            if evt == "news":
                last_news_t = t
                continue
            if evt == "top_of_book":
                symbol = rec.get("symbol")
                if symbol not in {SYMBOL_ETF, *COMPONENTS}:
                    continue
                bid_raw = rec.get("best_bid_px")
                ask_raw = rec.get("best_ask_px")
                mid_raw = rec.get("mid_px")
                if not isinstance(bid_raw, (int, float)) or not isinstance(ask_raw, (int, float)) or not isinstance(mid_raw, (int, float)):
                    continue
                bid = float(bid_raw)
                ask = float(ask_raw)
                mid = float(mid_raw)
                if bid > ask:
                    continue
                last_valid_quote[str(symbol)] = (bid, ask, mid, t)
                continue
            if evt != "trade" or rec.get("symbol") != SYMBOL_ETF:
                continue
            if any(symbol not in last_valid_quote for symbol in {SYMBOL_ETF, *COMPONENTS}):
                continue

            etf_bid, etf_ask, etf_mid, etf_t = last_valid_quote[SYMBOL_ETF]
            a_bid, a_ask, a_mid, a_t = last_valid_quote[SYMBOL_A]
            b_bid, b_ask, b_mid, b_t = last_valid_quote[SYMBOL_B]
            c_bid, c_ask, c_mid, c_t = last_valid_quote[SYMBOL_C]

            if max(t - etf_t, t - a_t, t - b_t, t - c_t) > max_component_age_seconds:
                continue
            spread = etf_ask - etf_bid
            if spread <= 0:
                continue

            fair = (
                basket_intercept
                + basket_weight_a * a_mid
                + basket_weight_b * b_mid
                + basket_weight_c * c_mid
            )
            residual = etf_mid - fair

            trade_px = float(rec["price"])
            side = "buy" if trade_px <= etf_mid else "sell"
            entry_px = etf_bid if side == "buy" else etf_ask

            future_mid: dict[float, float] = {}
            for h in HORIZONS:
                future = etf_series.at_or_before(t + h)
                if future is not None and future.mid is not None:
                    future_mid[h] = future.mid
            if not future_mid:
                continue

            seconds_since_news = None if last_news_t is None else t - last_news_t
            obs.append(
                FillObs(
                    session=session_name,
                    side=side,
                    ts=t,
                    spread=spread,
                    residual=residual,
                    entry_px=entry_px,
                    future_mid=future_mid,
                    seconds_since_news=seconds_since_news,
                )
            )
    return obs


def markout(fill: FillObs, horizon: float) -> float | None:
    mid = fill.future_mid.get(horizon)
    if mid is None:
        return None
    if fill.side == "buy":
        return mid - fill.entry_px
    return fill.entry_px - mid


def passes(fill: FillObs, *, threshold: float, min_spread: float, news_cooldown: float) -> bool:
    if fill.spread < min_spread:
        return False
    if news_cooldown > 0.0 and fill.seconds_since_news is not None and fill.seconds_since_news <= news_cooldown:
        return False
    if fill.side == "buy":
        return fill.residual <= -threshold
    return fill.residual >= threshold


def build_summary(obs: list[FillObs], thresholds: Iterable[float], min_spreads: Iterable[float], news_cooldowns: Iterable[float]) -> dict:
    result: dict[str, dict] = {}
    all_obs = list(obs)
    result["sample"] = {
        "n_fills": len(all_obs),
        "n_buy": sum(o.side == "buy" for o in all_obs),
        "n_sell": sum(o.side == "sell" for o in all_obs),
    }
    by_cfg: dict[str, dict] = {}
    for threshold in thresholds:
        for min_spread in min_spreads:
            for news_cooldown in news_cooldowns:
                key = f"thr={threshold:.1f}|spread>={min_spread:.1f}|news>{news_cooldown:.1f}"
                filt = [o for o in all_obs if passes(o, threshold=threshold, min_spread=min_spread, news_cooldown=news_cooldown)]
                cfg = {
                    "n_fills": len(filt),
                    "n_buy": sum(o.side == "buy" for o in filt),
                    "n_sell": sum(o.side == "sell" for o in filt),
                }
                for horizon in HORIZONS:
                    vals = [m for o in filt if (m := markout(o, horizon)) is not None]
                    sess: dict[str, list[float]] = defaultdict(list)
                    for o in filt:
                        m = markout(o, horizon)
                        if m is not None:
                            sess[o.session].append(m)
                    cfg[f"h{horizon}"] = summarize(vals) | session_stats(sess)
                by_cfg[key] = cfg
    result["configs"] = by_cfg
    return result


def top_configs(summary: dict, horizon: float, min_n: int) -> list[tuple[str, dict]]:
    out = []
    for key, cfg in summary["configs"].items():
        stats = cfg.get(f"h{horizon}", {})
        if stats.get("n", 0) < min_n or stats.get("mean") is None:
            continue
        out.append((key, cfg))
    out.sort(key=lambda kv: (kv[1][f"h{horizon}"]["mean"], kv[1][f"h{horizon}"]["positive_sessions"] or -1), reverse=True)
    return out[:10]


def main() -> None:
    p = argparse.ArgumentParser(description="Study passive ETF market-making markouts from observation logs.")
    p.add_argument("--glob", default="logs/obs-long-12h/session-*/events.jsonl")
    p.add_argument("--basket-intercept", type=float, default=37.04)
    p.add_argument("--basket-weight-a", type=float, default=0.992)
    p.add_argument("--basket-weight-b", type=float, default=1.041)
    p.add_argument("--basket-weight-c", type=float, default=0.933)
    p.add_argument("--max-component-age-seconds", type=float, default=1.25)
    p.add_argument("--out-json", default="logs/research-20260410/passive_etf_mm_study.json")
    p.add_argument("--out-md", default="logs/research-20260410/passive_etf_mm_study.md")
    p.add_argument("--min-n", type=int, default=200)
    args = p.parse_args()

    base = Path.cwd()
    files = sorted(base.glob(args.glob))
    if not files:
        raise SystemExit(f"No files matched {args.glob}")

    all_obs: list[FillObs] = []
    for path in files:
        tape = load_event_tape(path)
        all_obs.extend(
            collect_fill_opportunities(
                path,
                tape,
                path.parent.name,
                basket_intercept=args.basket_intercept,
                basket_weight_a=args.basket_weight_a,
                basket_weight_b=args.basket_weight_b,
                basket_weight_c=args.basket_weight_c,
                max_component_age_seconds=args.max_component_age_seconds,
            )
        )

    summary = build_summary(all_obs, DEFAULT_THRESHOLDS, DEFAULT_MIN_SPREADS, DEFAULT_NEWS_COOLDOWNS)
    summary["meta"] = {
        "glob": args.glob,
        "n_files": len(files),
        "basket": {
            "intercept": args.basket_intercept,
            "weight_a": args.basket_weight_a,
            "weight_b": args.basket_weight_b,
            "weight_c": args.basket_weight_c,
        },
        "max_component_age_seconds": args.max_component_age_seconds,
    }
    summary["top_h1"] = [(k, v["h1.0"]) for k, v in top_configs(summary, 1.0, args.min_n)]
    summary["top_h2"] = [(k, v["h2.0"]) for k, v in top_configs(summary, 2.0, args.min_n)]
    summary["top_h5"] = [(k, v["h5.0"]) for k, v in top_configs(summary, 5.0, args.min_n)]

    out_json = Path(args.out_json)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    def render_top(title: str, rows: list[tuple[str, dict]]) -> str:
        lines = [f"## {title}", "", "| config | n | mean | median | win_rate | positive_sessions / n_sessions |", "|---|---:|---:|---:|---:|---:|"]
        for key, stats in rows:
            lines.append(
                f"| `{key}` | {stats['n']} | {stats['mean']:.3f} | {stats['median']:.3f} | {stats['win_rate']:.3f} | {stats['positive_sessions']} / {stats['n_sessions']} |"
            )
        lines.append("")
        return "\n".join(lines)

    md = [
        "# Passive ETF MM Study",
        "",
        "This study treats ETF trades at the touch as hypothetical passive fills and marks them to future ETF mid.",
        "A buy fill means a seller hit our joined bid; a sell fill means a buyer lifted our joined ask.",
        "",
        f"- sessions analyzed: `{len(files)}`",
        f"- passive fill opportunities: `{summary['sample']['n_fills']}`",
        f"- buy opportunities: `{summary['sample']['n_buy']}`",
        f"- sell opportunities: `{summary['sample']['n_sell']}`",
        f"- basket fair: `ETF = {args.basket_intercept:.2f} + {args.basket_weight_a:.3f}*A + {args.basket_weight_b:.3f}*B + {args.basket_weight_c:.3f}*C`",
        f"- freshness filter: `{args.max_component_age_seconds:.2f}s`",
        "",
        render_top("Best 1s Markouts", summary["top_h1"]),
        render_top("Best 2s Markouts", summary["top_h2"]),
        render_top("Best 5s Markouts", summary["top_h5"]),
        "## Interpretation",
        "",
        "Read `mean` as expected spread-plus-markout in ticks if we were filled at the touch and marked to future mid.",
        "Positive values mean passive quoting on that side/filter had favorable adverse-selection-adjusted markout.",
        "",
    ]
    out_md = Path(args.out_md)
    out_md.write_text("\n".join(md), encoding="utf-8")
    print(f"Wrote {out_json}")
    print(f"Wrote {out_md}")
    print(json.dumps({
        'sample': summary['sample'],
        'top_h1': summary['top_h1'][:3],
        'top_h2': summary['top_h2'][:3],
        'top_h5': summary['top_h5'][:3],
    }, indent=2))


if __name__ == "__main__":
    main()
