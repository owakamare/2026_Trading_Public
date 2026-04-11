from __future__ import annotations

import argparse
import json
import sys
from bisect import bisect_right
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Iterable

CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from backtest.core import EventTape, TopOfBookSeries, load_event_tape, parse_wall_time

SYMBOLS = ("R_HIKE", "R_CUT", "R_HOLD")
HORIZONS = (0.5, 1.0, 2.0, 5.0)
DEFAULT_IMBALANCE_THRESHOLDS = (0.0, 0.2, 0.4, 0.6)
DEFAULT_MIN_SPREADS = (2.0, 4.0, 6.0, 8.0)
DEFAULT_NEWS_COOLDOWNS = (0.0, 2.0, 6.0)


@dataclass(slots=True)
class FillObs:
    session: str
    symbol: str
    side: str  # buy or sell from our passive perspective
    ts: float
    spread: float
    entry_px: float
    flow_imbalance: float | None
    future_mid: dict[float, float]
    seconds_since_news: float | None


@dataclass(slots=True)
class TradeBufItem:
    ts: float
    qty: int
    is_buy: bool
    is_large: bool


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
    totals = [sum(vs) for vs in values_by_session.values() if vs]
    if not totals:
        return {"n_sessions": 0, "positive_sessions": None, "session_mean": None, "session_median": None}
    return {
        "n_sessions": len(totals),
        "positive_sessions": sum(v > 0 for v in totals),
        "session_mean": sum(totals) / len(totals),
        "session_median": median(totals),
    }


def _median_size(sizes: deque[int]) -> float:
    if not sizes:
        return 40.0
    s = sorted(sizes)
    return float(s[len(s) // 2])


def _compute_imbalance(buf: deque[TradeBufItem], now: float, *, flow_window_seconds: float, min_flow_volume: int, large_trade_weight: float) -> float | None:
    cutoff = now - flow_window_seconds
    while buf and buf[0].ts < cutoff:
        buf.popleft()
    if not buf:
        return None
    wb = ws = 0.0
    raw_total = 0
    for item in buf:
        w = float(item.qty) * (large_trade_weight if item.is_large else 1.0)
        if item.is_buy:
            wb += w
        else:
            ws += w
        raw_total += item.qty
    if raw_total < min_flow_volume:
        return None
    total = wb + ws
    return (wb - ws) / total if total > 0 else None


def collect_fill_opportunities(
    path: Path,
    tape: EventTape,
    session_name: str,
    *,
    symbols: tuple[str, ...],
    flow_window_seconds: float,
    min_flow_volume: int,
    large_trade_multiplier: float,
    large_trade_weight: float,
) -> list[FillObs]:
    obs: list[FillObs] = []
    last_valid_quote: dict[str, tuple[float, float, float, float]] = {}
    last_news_t: float | None = None
    series_by_symbol: dict[str, TopOfBookSeries] = {sym: tape.books[sym] for sym in symbols if sym in tape.books}
    trade_buf: dict[str, deque[TradeBufItem]] = {sym: deque(maxlen=10000) for sym in symbols}
    recent_sizes: dict[str, deque[int]] = {sym: deque(maxlen=500) for sym in symbols}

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
                if symbol not in symbols:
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
            if evt != "trade":
                continue
            symbol = rec.get("symbol")
            if symbol not in symbols or symbol not in last_valid_quote or symbol not in series_by_symbol:
                continue

            bid, ask, mid, quote_t = last_valid_quote[symbol]
            if t - quote_t > 1.0:
                continue
            spread = ask - bid
            if spread <= 0:
                continue

            imbalance = _compute_imbalance(
                trade_buf[symbol],
                t,
                flow_window_seconds=flow_window_seconds,
                min_flow_volume=min_flow_volume,
                large_trade_weight=large_trade_weight,
            )

            trade_px = float(rec["price"])
            passive_side = "sell" if trade_px >= mid else "buy"
            entry_px = ask if passive_side == "sell" else bid

            future_mid: dict[float, float] = {}
            series = series_by_symbol[symbol]
            for h in HORIZONS:
                future = series.at_or_before(t + h)
                if future is not None and future.mid is not None:
                    future_mid[h] = float(future.mid)
            if future_mid:
                seconds_since_news = None if last_news_t is None else t - last_news_t
                obs.append(
                    FillObs(
                        session=session_name,
                        symbol=symbol,
                        side=passive_side,
                        ts=t,
                        spread=spread,
                        entry_px=entry_px,
                        flow_imbalance=imbalance,
                        future_mid=future_mid,
                        seconds_since_news=seconds_since_news,
                    )
                )

            is_buy = trade_px >= mid
            med = _median_size(recent_sizes[symbol])
            is_large = float(rec.get("qty", 0)) >= med * large_trade_multiplier
            qty = int(rec.get("qty", 0))
            trade_buf[symbol].append(TradeBufItem(ts=t, qty=qty, is_buy=is_buy, is_large=is_large))
            recent_sizes[symbol].append(qty)

    return obs


def markout(fill: FillObs, horizon: float) -> float | None:
    mid = fill.future_mid.get(horizon)
    if mid is None:
        return None
    if fill.side == "buy":
        return mid - fill.entry_px
    return fill.entry_px - mid


def passes(fill: FillObs, *, mode: str, threshold: float, min_spread: float, news_cooldown: float) -> bool:
    if fill.spread < min_spread:
        return False
    if news_cooldown > 0.0 and fill.seconds_since_news is not None and fill.seconds_since_news <= news_cooldown:
        return False
    imb = fill.flow_imbalance
    if mode == "all":
        return True
    if imb is None:
        return False
    if mode == "neutral":
        return abs(imb) < threshold
    if mode == "fade":
        return (fill.side == "sell" and imb >= threshold) or (fill.side == "buy" and imb <= -threshold)
    if mode == "with_flow":
        return (fill.side == "buy" and imb >= threshold) or (fill.side == "sell" and imb <= -threshold)
    raise ValueError(f"unknown mode {mode}")


def build_summary(
    obs: list[FillObs],
    symbols: Iterable[str],
    imbalance_thresholds: Iterable[float],
    min_spreads: Iterable[float],
    news_cooldowns: Iterable[float],
) -> dict:
    result: dict[str, dict] = {
        "sample": {
            "n_fills": len(obs),
            "n_sessions": len({o.session for o in obs}),
        },
        "symbols": {},
    }
    for symbol in symbols:
        sym_obs = [o for o in obs if o.symbol == symbol]
        by_cfg: dict[str, dict] = {}
        for mode in ("all", "neutral", "fade", "with_flow"):
            thresholds = [0.0] if mode == "all" else imbalance_thresholds
            for threshold in thresholds:
                for min_spread in min_spreads:
                    for news_cooldown in news_cooldowns:
                        key = f"mode={mode}|imb={threshold:.1f}|spread>={min_spread:.1f}|news>{news_cooldown:.1f}"
                        filt = [
                            o for o in sym_obs if passes(
                                o,
                                mode=mode,
                                threshold=threshold,
                                min_spread=min_spread,
                                news_cooldown=news_cooldown,
                            )
                        ]
                        cfg = {
                            "n_fills": len(filt),
                            "n_buy": sum(o.side == "buy" for o in filt),
                            "n_sell": sum(o.side == "sell" for o in filt),
                            "mean_spread": (sum(o.spread for o in filt) / len(filt)) if filt else None,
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
        result["symbols"][symbol] = {
            "sample": {
                "n_fills": len(sym_obs),
                "n_buy": sum(o.side == "buy" for o in sym_obs),
                "n_sell": sum(o.side == "sell" for o in sym_obs),
            },
            "configs": by_cfg,
        }
    return result


def best_configs(summary: dict, *, horizon: float = 2.0, top_n: int = 8) -> list[str]:
    out: list[str] = []
    for symbol, payload in summary.get("symbols", {}).items():
        configs = payload.get("configs", {})
        ranked = []
        for key, val in configs.items():
            stats = val.get(f"h{horizon}", {})
            mean = stats.get("mean")
            n = stats.get("n") or 0
            pos_sessions = stats.get("positive_sessions")
            sess_n = stats.get("n_sessions") or 0
            if mean is None or n < 100 or sess_n < 10:
                continue
            sess_rate = (pos_sessions / sess_n) if (pos_sessions is not None and sess_n) else 0.0
            ranked.append((float(mean), sess_rate, int(n), key))
        ranked.sort(reverse=True)
        out.append(f"## {symbol}")
        for mean, sess_rate, n, key in ranked[:top_n]:
            out.append(f"- {key}: mean@{horizon}s={mean:.2f}, n={n}, positive_sessions={sess_rate:.1%}")
        out.append("")
    return out


def render_markdown(summary: dict, *, flow_window_seconds: float, min_flow_volume: int, large_trade_weight: float, large_trade_multiplier: float) -> str:
    lines = [
        "# Passive Rates Market-Making Study",
        "",
        "## Setup",
        "",
        f"- symbols: `{', '.join(SYMBOLS)}`",
        f"- flow window: `{flow_window_seconds:.1f}s`",
        f"- min flow volume: `{min_flow_volume}`",
        f"- large trade multiplier: `{large_trade_multiplier:.2f}x median`",
        f"- large trade weight: `{large_trade_weight:.2f}x`",
        "- fill model: assume we were resting at the touch before the trade and mark to future mid.",
        "- `fade` means we were filled on the side that fades prior flow (sell into prior buy pressure, buy into prior sell pressure).",
        "- `with_flow` means we were filled on the side that would have been most vulnerable to continuation.",
        "",
        "## Sample",
        "",
        f"- total passive-fill opportunities: `{summary['sample']['n_fills']}`",
        f"- sessions: `{summary['sample']['n_sessions']}`",
        "",
        "## Best Configs By Symbol (2s markout)",
        "",
        *best_configs(summary, horizon=2.0),
    ]
    return "\n".join(lines).strip() + "\n"


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Study passive market-making markouts in rate symbols.")
    p.add_argument("obs_dir", nargs="?", default="logs/obs-long-12h", help="Directory containing session-*/events.jsonl")
    p.add_argument("--max-sessions", type=int, default=48)
    p.add_argument("--flow-window-seconds", type=float, default=2.0)
    p.add_argument("--min-flow-volume", type=int, default=40)
    p.add_argument("--large-trade-multiplier", type=float, default=2.0)
    p.add_argument("--large-trade-weight", type=float, default=3.0)
    p.add_argument("--out-json", default="logs/research-20260410/passive_rates_mm_study.json")
    p.add_argument("--out-md", default="logs/research-20260410/passive_rates_mm_study.md")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    base = (CASE1_DIR / args.obs_dir).resolve() if not Path(args.obs_dir).is_absolute() else Path(args.obs_dir)
    sessions = sorted(base.glob("session-*/events.jsonl"))[: args.max_sessions]
    if not sessions:
        raise SystemExit(f"No sessions found under {base}")

    obs: list[FillObs] = []
    for path in sessions:
        tape = load_event_tape(path)
        obs.extend(
            collect_fill_opportunities(
                path,
                tape,
                path.parent.name,
                symbols=SYMBOLS,
                flow_window_seconds=args.flow_window_seconds,
                min_flow_volume=args.min_flow_volume,
                large_trade_multiplier=args.large_trade_multiplier,
                large_trade_weight=args.large_trade_weight,
            )
        )

    summary = build_summary(
        obs,
        symbols=SYMBOLS,
        imbalance_thresholds=DEFAULT_IMBALANCE_THRESHOLDS,
        min_spreads=DEFAULT_MIN_SPREADS,
        news_cooldowns=DEFAULT_NEWS_COOLDOWNS,
    )
    summary["params"] = {
        "obs_dir": str(base),
        "max_sessions": args.max_sessions,
        "flow_window_seconds": args.flow_window_seconds,
        "min_flow_volume": args.min_flow_volume,
        "large_trade_multiplier": args.large_trade_multiplier,
        "large_trade_weight": args.large_trade_weight,
    }

    out_json = (CASE1_DIR / args.out_json).resolve() if not Path(args.out_json).is_absolute() else Path(args.out_json)
    out_md = (CASE1_DIR / args.out_md).resolve() if not Path(args.out_md).is_absolute() else Path(args.out_md)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_md.parent.mkdir(parents=True, exist_ok=True)

    out_json.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    out_md.write_text(
        render_markdown(
            summary,
            flow_window_seconds=args.flow_window_seconds,
            min_flow_volume=args.min_flow_volume,
            large_trade_weight=args.large_trade_weight,
            large_trade_multiplier=args.large_trade_multiplier,
        ),
        encoding="utf-8",
    )
    print(f"wrote {out_json}")
    print(f"wrote {out_md}")


if __name__ == "__main__":
    main()
