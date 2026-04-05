from __future__ import annotations

import argparse
import json
import statistics
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional


TARGET_SYMBOLS = ["A", "C", "ETF", "R_CUT", "R_HOLD", "R_HIKE", "B"]
TRADE_SYMBOLS = ["A", "C", "ETF"]
DEFAULT_HORIZONS = [1.0, 2.0, 5.0, 10.0, 30.0]


@dataclass
class Point:
    t: float
    mid: float


@dataclass
class Shock:
    t: float
    delta_bps: float
    old_bps: float
    new_bps: float


@dataclass
class NewsEvent:
    t: float
    payload: dict


class TimeSeries:
    def __init__(self) -> None:
        self.times: list[float] = []
        self.values: list[float] = []

    def append(self, t: float, value: float) -> None:
        self.times.append(t)
        self.values.append(value)

    def at_or_before(self, t: float) -> Optional[float]:
        idx = bisect_right(self.times, t) - 1
        if idx < 0:
            return None
        return self.values[idx]

    def at_or_after(self, t: float) -> Optional[float]:
        idx = bisect_left(self.times, t)
        if idx >= len(self.times):
            return None
        return self.values[idx]


@dataclass
class AnalysisData:
    mids: dict[str, TimeSeries]
    expected_rate_bps: TimeSeries
    news: list[NewsEvent]


def parse_wall_time(raw: str) -> float:
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()


def load_data(path: Path) -> AnalysisData:
    mids = defaultdict(TimeSeries)
    news: list[NewsEvent] = []
    last_mid: dict[str, float] = {}
    expected_rate_bps = TimeSeries()

    with path.open(encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            evt = rec.get("event")
            t = parse_wall_time(rec["wall_time"])

            if evt == "top_of_book":
                symbol = rec["symbol"]
                mid = rec.get("mid_px")
                if mid is None:
                    continue
                mids[symbol].append(t, float(mid))
                last_mid[symbol] = float(mid)
                if all(k in last_mid for k in ("R_CUT", "R_HIKE")):
                    exp_bps = 25.0 * ((last_mid["R_HIKE"] - last_mid["R_CUT"]) / 1000.0)
                    expected_rate_bps.append(t, exp_bps)
            elif evt == "news":
                news.append(NewsEvent(t=t, payload=rec["news_release"]))

    return AnalysisData(mids=dict(mids), expected_rate_bps=expected_rate_bps, news=news)


def format_stats(values: Iterable[float]) -> str:
    vals = list(values)
    if not vals:
        return "n=0"
    return (
        f"n={len(vals)} avg={statistics.mean(vals):.3f} med={statistics.median(vals):.3f} "
        f"min={min(vals):.3f} max={max(vals):.3f}"
    )


def detect_rate_shocks(series: TimeSeries, move_threshold_bps: float, cooldown_seconds: float) -> list[Shock]:
    shocks: list[Shock] = []
    last_shock_t = float("-inf")
    prev: Optional[float] = None
    for t, value in zip(series.times, series.values):
        if prev is None:
            prev = value
            continue
        delta = value - prev
        if abs(delta) >= move_threshold_bps and t - last_shock_t >= cooldown_seconds:
            shocks.append(Shock(t=t, delta_bps=delta, old_bps=prev, new_bps=value))
            last_shock_t = t
        prev = value
    return shocks


def signed_move_for_shock(shock_delta_bps: float, asset_move: float, *, positive_when_aligned: bool) -> float:
    direction = 1.0 if shock_delta_bps > 0 else -1.0
    return direction * asset_move if positive_when_aligned else -direction * asset_move


def analyze_rate_shocks(
    data: AnalysisData,
    horizons: list[float],
    move_threshold_bps: float,
    cooldown_seconds: float,
) -> str:
    lines: list[str] = []
    shocks = detect_rate_shocks(data.expected_rate_bps, move_threshold_bps, cooldown_seconds)
    lines.append("Rate Shock Summary")
    lines.append(f"Detected shocks: {len(shocks)} with threshold={move_threshold_bps:.1f}bps cooldown={cooldown_seconds:.1f}s")
    if not shocks:
        return "\n".join(lines)

    for sym in TRADE_SYMBOLS:
        lines.append(f"\n{sym}")
        series = data.mids.get(sym)
        if series is None:
            lines.append("  no series")
            continue
        for horizon in horizons:
            aligned: list[float] = []
            raw: list[float] = []
            for shock in shocks:
                before = series.at_or_before(shock.t)
                after = series.at_or_after(shock.t + horizon)
                if before is None or after is None:
                    continue
                move = after - before
                raw.append(move)
                aligned.append(signed_move_for_shock(shock.delta_bps, move, positive_when_aligned=(sym != "C")))
            lines.append(
                f"  horizon={horizon:>4.1f}s raw[{format_stats(raw)}] aligned[{format_stats(aligned)}]"
            )
    return "\n".join(lines)


def describe_news(news: dict) -> str:
    if news.get("kind") == "structured":
        subtype = news.get("new_data", {}).get("structured_subtype")
        if subtype == "earnings":
            return f"earnings {news.get('symbol')} value={news['new_data'].get('value'):.6f}"
        if subtype == "cpi_print":
            actual = news["new_data"].get("actual")
            forecast = news["new_data"].get("forecast")
            return f"cpi actual={actual:.6f} forecast={forecast:.6f} surprise={actual - forecast:+.6f}"
    content = news.get("new_data", {}).get("content")
    msg_type = news.get("new_data", {}).get("type")
    if content:
        return f"{msg_type}: {content}"
    return str(news)


def analyze_news(data: AnalysisData, horizons: list[float]) -> str:
    lines = ["News Reaction Summary", f"News count: {len(data.news)}"]
    if not data.news:
        return "\n".join(lines)

    for news_event in data.news[:20]:
        lines.append(f"\n- {describe_news(news_event.payload)}")
        for sym in ["A", "C", "ETF", "R_CUT", "R_HOLD", "R_HIKE"]:
            series = data.mids.get(sym)
            if series is None:
                continue
            before = series.at_or_before(news_event.t)
            if before is None:
                continue
            horizon_parts = []
            for horizon in horizons[:3]:
                after = series.at_or_after(news_event.t + horizon)
                if after is None:
                    continue
                horizon_parts.append(f"{horizon:.0f}s:{after - before:+.1f}")
            if horizon_parts:
                lines.append(f"  {sym:6s} {' '.join(horizon_parts)}")
    return "\n".join(lines)


def analyze_rate_state_vs_symbols(data: AnalysisData, horizons: list[float]) -> str:
    lines = ["Rate State vs Symbol Move Summary"]
    rate_series = data.expected_rate_bps
    if not rate_series.times:
        lines.append("No rate-state series available.")
        return "\n".join(lines)

    sample_times = rate_series.times[:: max(1, len(rate_series.times) // 2000)]
    for sym in TRADE_SYMBOLS:
        series = data.mids.get(sym)
        if series is None:
            continue
        lines.append(f"\n{sym}")
        for horizon in horizons:
            deltas_rate: list[float] = []
            deltas_sym: list[float] = []
            for t in sample_times:
                r0 = rate_series.at_or_before(t)
                r1 = rate_series.at_or_after(t + horizon)
                s0 = series.at_or_before(t)
                s1 = series.at_or_after(t + horizon)
                if None in (r0, r1, s0, s1):
                    continue
                deltas_rate.append(r1 - r0)
                deltas_sym.append(s1 - s0)
            if len(deltas_rate) < 3:
                lines.append(f"  horizon={horizon:>4.1f}s n=0")
                continue
            mean_r = statistics.mean(deltas_rate)
            mean_s = statistics.mean(deltas_sym)
            cov = sum((r - mean_r) * (s - mean_s) for r, s in zip(deltas_rate, deltas_sym)) / len(deltas_rate)
            var_r = sum((r - mean_r) ** 2 for r in deltas_rate) / len(deltas_rate)
            var_s = sum((s - mean_s) ** 2 for s in deltas_sym) / len(deltas_sym)
            corr = cov / ((var_r * var_s) ** 0.5) if var_r > 0 and var_s > 0 else 0.0
            beta = cov / var_r if var_r > 0 else 0.0
            lines.append(f"  horizon={horizon:>4.1f}s n={len(deltas_rate)} corr={corr:+.3f} beta={beta:+.3f}")
    return "\n".join(lines)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Analyze rates-led lead/lag relationships in UTC Case 1 event logs")
    parser.add_argument("log_path", help="Path to an events.jsonl file")
    parser.add_argument("--shock-threshold-bps", type=float, default=0.5)
    parser.add_argument("--shock-cooldown-seconds", type=float, default=2.0)
    parser.add_argument("--horizons", type=float, nargs="*", default=DEFAULT_HORIZONS)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    path = Path(args.log_path)
    data = load_data(path)

    print(f"Log: {path}")
    print()
    print(analyze_rate_shocks(data, args.horizons, args.shock_threshold_bps, args.shock_cooldown_seconds))
    print("\n" + "=" * 80 + "\n")
    print(analyze_rate_state_vs_symbols(data, args.horizons))
    print("\n" + "=" * 80 + "\n")
    print(analyze_news(data, args.horizons))


if __name__ == "__main__":
    main()
