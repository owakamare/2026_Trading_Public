from __future__ import annotations

import argparse
import json
import math
import statistics
from bisect import bisect_right
from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Optional


@dataclass(slots=True)
class Trade:
    t: float
    price: float
    qty: float


@dataclass(slots=True)
class TimeSeries:
    times: list[float]
    values: list[float]

    def __init__(self) -> None:
        self.times = []
        self.values = []

    def append(self, t: float, value: float) -> None:
        self.times.append(t)
        self.values.append(value)

    def at_or_before(self, t: float) -> Optional[float]:
        idx = bisect_right(self.times, t) - 1
        if idx < 0:
            return None
        return self.values[idx]


@dataclass(slots=True)
class ParsedData:
    mids: dict[str, TimeSeries]
    trades: dict[str, list[Trade]]
    first_t: float
    last_t: float


@dataclass(slots=True)
class Candidate:
    name: str
    signal: list[Optional[float]]
    target_level: list[Optional[float]]
    note: str


@dataclass(slots=True)
class EvalRow:
    candidate: str
    note: str
    horizon_seconds: float
    mode: str
    n_train: int
    n_test: int
    signal_coverage: float
    corr_train: float
    corr_test: float
    ir_train: float
    ir_test: float
    hit_rate_train: float
    mean_pnl_train: float
    mean_pnl_test: float
    pnl_std_train: float
    pnl_std_test: float
    hit_rate_test: float
    tail_ratio_test: float
    monotonicity_test: float
    sign_consistent: bool
    quality_flags: list[str]
    quality_grade: str
    score: float


@dataclass(slots=True)
class CandidateBestRow:
    candidate: str
    note: str
    best_horizon_seconds: float
    mode: str
    score: float
    ir_test: float
    corr_test: float
    hit_rate_test: float
    monotonicity_test: float
    n_test: int
    quality_grade: str
    quality_flags: list[str]
    horizon_consistency: float


def parse_wall_time(raw: str) -> float:
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()


def load_events(path: Path) -> ParsedData:
    mids: dict[str, TimeSeries] = defaultdict(TimeSeries)
    trades: dict[str, list[Trade]] = defaultdict(list)

    first_t: Optional[float] = None
    last_t: Optional[float] = None

    with path.open(encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            t = parse_wall_time(rec["wall_time"])
            first_t = t if first_t is None else first_t
            last_t = t
            evt = rec.get("event")
            if evt == "top_of_book":
                symbol = rec.get("symbol")
                mid = rec.get("mid_px")
                if symbol is not None and mid is not None:
                    mids[symbol].append(t, float(mid))
            elif evt == "trade":
                symbol = rec.get("symbol")
                px = rec.get("price")
                qty = rec.get("qty")
                if symbol is not None and px is not None and qty is not None:
                    trades[symbol].append(Trade(t=t, price=float(px), qty=float(qty)))

    if first_t is None or last_t is None:
        raise ValueError(f"No events found in {path}")

    for symbol in trades:
        trades[symbol].sort(key=lambda x: x.t)

    return ParsedData(mids=dict(mids), trades=dict(trades), first_t=first_t, last_t=last_t)


def build_grid(start_t: float, end_t: float, step_seconds: float) -> list[float]:
    grid: list[float] = []
    t = start_t
    while t <= end_t:
        grid.append(t)
        t += step_seconds
    return grid


def sample_series_on_grid(series: Optional[TimeSeries], grid: list[float]) -> list[Optional[float]]:
    if series is None or not series.times:
        return [None] * len(grid)

    out: list[Optional[float]] = []
    i = 0
    last_value: Optional[float] = None
    for t in grid:
        while i < len(series.times) and series.times[i] <= t:
            last_value = series.values[i]
            i += 1
        out.append(last_value)
    return out


def signed_trade_flow(trades: list[Trade], mid_series: Optional[TimeSeries]) -> list[tuple[float, float]]:
    if mid_series is None:
        return []
    out: list[tuple[float, float]] = []
    for tr in trades:
        mid = mid_series.at_or_before(tr.t)
        if mid is None:
            continue
        if tr.price > mid:
            sign = 1.0
        elif tr.price < mid:
            sign = -1.0
        else:
            sign = 0.0
        out.append((tr.t, sign * tr.qty))
    return out


def rolling_sum_on_grid(points: list[tuple[float, float]], grid: list[float], lookback_seconds: float) -> list[float]:
    out: list[float] = []
    q: deque[tuple[float, float]] = deque()
    i = 0
    running = 0.0

    for t in grid:
        while i < len(points) and points[i][0] <= t:
            q.append(points[i])
            running += points[i][1]
            i += 1
        cutoff = t - lookback_seconds
        while q and q[0][0] < cutoff:
            old_t, old_v = q.popleft()
            _ = old_t
            running -= old_v
        out.append(running)
    return out


def solve_linear_system(matrix: list[list[float]], rhs: list[float]) -> Optional[list[float]]:
    n = len(matrix)
    aug = [row[:] + [rhs[i]] for i, row in enumerate(matrix)]

    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot][col]) < 1e-12:
            return None
        aug[col], aug[pivot] = aug[pivot], aug[col]
        pivot_val = aug[col][col]
        for j in range(col, n + 1):
            aug[col][j] /= pivot_val
        for r in range(n):
            if r == col:
                continue
            factor = aug[r][col]
            if factor == 0.0:
                continue
            for j in range(col, n + 1):
                aug[r][j] -= factor * aug[col][j]
    return [aug[i][n] for i in range(n)]


def fit_linear_model(features: list[list[float]], target: list[float]) -> Optional[list[float]]:
    if not features or len(features) != len(target):
        return None
    dim = len(features[0]) + 1
    xtx = [[0.0 for _ in range(dim)] for _ in range(dim)]
    xty = [0.0 for _ in range(dim)]

    for x_raw, y in zip(features, target):
        x = [1.0] + x_raw
        for i in range(dim):
            xty[i] += x[i] * y
            for j in range(dim):
                xtx[i][j] += x[i] * x[j]

    for i in range(dim):
        xtx[i][i] += 1e-9

    return solve_linear_system(xtx, xty)


def predict_linear(beta: list[float], x_raw: list[float]) -> float:
    return beta[0] + sum(b * x for b, x in zip(beta[1:], x_raw))


def corr(x: list[float], y: list[float]) -> float:
    if len(x) < 2 or len(y) < 2:
        return 0.0
    n = min(len(x), len(y))
    x = x[:n]
    y = y[:n]
    mx = statistics.mean(x)
    my = statistics.mean(y)
    vx = sum((v - mx) ** 2 for v in x) / n
    vy = sum((v - my) ** 2 for v in y) / n
    if vx <= 0.0 or vy <= 0.0:
        return 0.0
    cov = sum((a - mx) * (b - my) for a, b in zip(x, y)) / n
    return cov / math.sqrt(vx * vy)


def info_ratio(pnl: list[float]) -> float:
    if not pnl:
        return 0.0
    sigma = statistics.pstdev(pnl)
    if sigma <= 1e-12:
        return 0.0
    return statistics.mean(pnl) / sigma


def hit_rate(pnl: list[float]) -> float:
    if not pnl:
        return 0.0
    return sum(1 for p in pnl if p > 0.0) / len(pnl)


def tail_ratio(pnl: list[float]) -> float:
    if not pnl:
        return 0.0
    wins = [p for p in pnl if p > 0.0]
    losses = [p for p in pnl if p < 0.0]
    if not wins or not losses:
        return 0.0
    loss_mag = abs(statistics.mean(losses))
    if loss_mag <= 1e-12:
        return 0.0
    return statistics.mean(wins) / loss_mag


def monotonicity_score(signal: list[float], target_return: list[float], direction: float, bins: int = 5) -> float:
    n = min(len(signal), len(target_return))
    if n < bins * 8:
        return 0.0
    pairs = sorted(zip(signal[:n], target_return[:n]), key=lambda x: x[0])
    bin_means: list[float] = []
    for i in range(bins):
        lo = (i * n) // bins
        hi = ((i + 1) * n) // bins
        if hi - lo <= 0:
            continue
        values = [direction * ret for _, ret in pairs[lo:hi]]
        bin_means.append(statistics.mean(values))
    if len(bin_means) < 2:
        return 0.0
    x = [float(i) for i in range(len(bin_means))]
    return corr(x, bin_means)


def quality_assessment(
    *,
    ir_train: float,
    ir_test: float,
    corr_train: float,
    corr_test: float,
    hit_rate_test: float,
    monotonicity_test: float,
    n_test: int,
) -> tuple[list[str], str]:
    flags: list[str] = []
    sign_consistent = (corr_train == 0.0) or (corr_train * corr_test >= 0.0)

    if not sign_consistent:
        flags.append("train_test_sign_flip")
    if abs(corr_test) < 0.20:
        flags.append("weak_test_corr")
    if ir_test < 0.20:
        flags.append("weak_test_ir")
    if abs(ir_train - ir_test) > 0.35:
        flags.append("unstable_ir")
    if hit_rate_test < 0.52:
        flags.append("weak_hit_rate")
    if monotonicity_test < 0.20:
        flags.append("weak_monotonicity")
    if n_test < 150:
        flags.append("small_test_set")

    points = 0
    if ir_test >= 0.60:
        points += 3
    elif ir_test >= 0.40:
        points += 2
    elif ir_test >= 0.25:
        points += 1

    if abs(corr_test) >= 0.60:
        points += 2
    elif abs(corr_test) >= 0.35:
        points += 1

    if sign_consistent:
        points += 1
    if abs(ir_train - ir_test) <= 0.20:
        points += 1
    elif abs(ir_train - ir_test) >= 0.45:
        points -= 1
    if hit_rate_test >= 0.58:
        points += 1
    if monotonicity_test >= 0.40:
        points += 1
    if n_test >= 400:
        points += 1

    if points >= 8:
        grade = "A"
    elif points >= 6:
        grade = "B"
    elif points >= 4:
        grade = "C"
    else:
        grade = "D"
    return flags, grade


def build_candidates(
    data: ParsedData,
    grid: list[float],
    mids_grid: dict[str, list[Optional[float]]],
    train_frac: float,
    flow_lookback_seconds: float,
) -> tuple[list[Candidate], list[str]]:
    candidates: list[Candidate] = []
    warnings: list[str] = []

    n_total = len(grid)
    train_cut = max(10, int(n_total * train_frac))

    # 1) ETF basket residual: ETF ~ A + B + C
    req = ("A", "B", "C", "ETF")
    if all(symbol in mids_grid for symbol in req):
        x_train: list[list[float]] = []
        y_train: list[float] = []
        for i in range(train_cut):
            vals = [mids_grid[s][i] for s in req]
            if any(v is None for v in vals):
                continue
            a, b, c, etf = vals
            x_train.append([float(a), float(b), float(c)])
            y_train.append(float(etf))
        beta = fit_linear_model(x_train, y_train)
        if beta is not None:
            residual: list[Optional[float]] = []
            for i in range(n_total):
                vals = [mids_grid[s][i] for s in req]
                if any(v is None for v in vals):
                    residual.append(None)
                    continue
                a, b, c, etf = vals
                pred = predict_linear(beta, [float(a), float(b), float(c)])
                residual.append(float(etf) - pred)
            note = (
                f"ETF - (a + wA*A + wB*B + wC*C), "
                f"fit a={beta[0]:+.2f} wA={beta[1]:+.3f} wB={beta[2]:+.3f} wC={beta[3]:+.3f}"
            )
            candidates.append(
                Candidate(
                    name="etf_basket_residual",
                    signal=residual,
                    target_level=residual,
                    note=note,
                )
            )
        else:
            warnings.append("Could not fit ETF basket residual model.")
    else:
        warnings.append("Missing A/B/C/ETF mids; skipping etf_basket_residual.")

    # 2) ETF vs A pair residual
    if all(symbol in mids_grid for symbol in ("A", "ETF")):
        x_train = []
        y_train = []
        for i in range(train_cut):
            a = mids_grid["A"][i]
            etf = mids_grid["ETF"][i]
            if a is None or etf is None:
                continue
            x_train.append([float(a)])
            y_train.append(float(etf))
        beta = fit_linear_model(x_train, y_train)
        if beta is not None:
            residual = []
            for i in range(n_total):
                a = mids_grid["A"][i]
                etf = mids_grid["ETF"][i]
                if a is None or etf is None:
                    residual.append(None)
                    continue
                pred = predict_linear(beta, [float(a)])
                residual.append(float(etf) - pred)
            note = f"ETF - (a + wA*A), fit a={beta[0]:+.2f} wA={beta[1]:+.3f}"
            candidates.append(
                Candidate(
                    name="etf_a_pair_residual",
                    signal=residual,
                    target_level=residual,
                    note=note,
                )
            )
        else:
            warnings.append("Could not fit ETF-A pair residual model.")

    # 3) Put-call parity error by strike
    for strike in (950, 1000, 1050):
        call_symbol = f"B_C_{strike}"
        put_symbol = f"B_P_{strike}"
        if all(symbol in mids_grid for symbol in ("B", call_symbol, put_symbol)):
            err: list[Optional[float]] = []
            for i in range(n_total):
                b = mids_grid["B"][i]
                c = mids_grid[call_symbol][i]
                p = mids_grid[put_symbol][i]
                if b is None or c is None or p is None:
                    err.append(None)
                    continue
                err.append(float(c) - float(p) - (float(b) - strike))
            candidates.append(
                Candidate(
                    name=f"parity_err_k{strike}",
                    signal=err,
                    target_level=err,
                    note=f"C({strike}) - P({strike}) - (B - {strike})",
                )
            )
        else:
            warnings.append(f"Missing B/{call_symbol}/{put_symbol}; skipping parity_err_k{strike}.")

    # 4) Option skew gap vs B move
    skew_symbols = ("B_C_950", "B_C_1050", "B_P_950", "B_P_1050", "B")
    if all(symbol in mids_grid for symbol in skew_symbols):
        signal: list[Optional[float]] = []
        for i in range(n_total):
            c950 = mids_grid["B_C_950"][i]
            c1050 = mids_grid["B_C_1050"][i]
            p950 = mids_grid["B_P_950"][i]
            p1050 = mids_grid["B_P_1050"][i]
            b = mids_grid["B"][i]
            if None in (c950, c1050, p950, p1050, b):
                signal.append(None)
                continue
            call_slope = float(c950) - float(c1050)
            put_slope = float(p1050) - float(p950)
            signal.append(call_slope - put_slope)
        candidates.append(
            Candidate(
                name="option_skew_gap_vs_b",
                signal=signal,
                target_level=mids_grid["B"],
                note="(C950-C1050) - (P1050-P950), target dB",
            )
        )

    # 5) Trade-flow imbalance (contrarian/momentum auto-selected by train corr)
    for symbol in ("A", "ETF", "C", "B"):
        mid_series = data.mids.get(symbol)
        trade_points = signed_trade_flow(data.trades.get(symbol, []), mid_series)
        if not trade_points:
            warnings.append(f"No signed trades for {symbol}; skipping flow_imbalance_{symbol}.")
            continue
        flow = rolling_sum_on_grid(trade_points, grid, flow_lookback_seconds)
        candidates.append(
            Candidate(
                name=f"flow_imbalance_{symbol.lower()}_{flow_lookback_seconds:.1f}s",
                signal=[float(v) for v in flow],
                target_level=mids_grid.get(symbol, [None] * n_total),
                note=f"Rolling signed trade qty over {flow_lookback_seconds:.1f}s, target d{symbol}",
            )
        )

    return candidates, warnings


def evaluate_candidate(
    candidate: Candidate,
    horizon_seconds: float,
    grid_step_seconds: float,
    train_frac: float,
    min_samples: int,
) -> Optional[EvalRow]:
    step_count = max(1, int(round(horizon_seconds / grid_step_seconds)))
    n = len(candidate.signal)
    samples: list[tuple[float, float]] = []
    for i in range(n - step_count):
        s = candidate.signal[i]
        y0 = candidate.target_level[i]
        y1 = candidate.target_level[i + step_count]
        if s is None or y0 is None or y1 is None:
            continue
        samples.append((float(s), float(y1) - float(y0)))

    sample_coverage = len(samples) / max(1, (n - step_count))
    if len(samples) < min_samples:
        return None

    train_cut = max(20, int(len(samples) * train_frac))
    if len(samples) - train_cut < 20:
        return None

    s_train = [s for s, _ in samples[:train_cut]]
    y_train = [y for _, y in samples[:train_cut]]
    s_test = [s for s, _ in samples[train_cut:]]
    y_test = [y for _, y in samples[train_cut:]]

    mu = statistics.mean(s_train)
    sigma = statistics.pstdev(s_train)
    if sigma <= 1e-12:
        return None

    z_all = [(s - mu) / sigma for s, _ in samples]
    corr_train = corr(s_train, y_train)
    corr_test = corr(s_test, y_test)

    # If training corr is negative, treat as mean-reversion candidate.
    direction = -1.0 if corr_train < 0.0 else 1.0
    mode = "contrarian" if direction < 0.0 else "momentum"

    pnl_all = [direction * z * y for z, (_, y) in zip(z_all, samples)]
    pnl_train = pnl_all[:train_cut]
    pnl_test = pnl_all[train_cut:]

    ir_train = info_ratio(pnl_train)
    ir_test = info_ratio(pnl_test)

    hit_rate_train = hit_rate(pnl_train)
    hit_rate_test = hit_rate(pnl_test)
    mean_train = statistics.mean(pnl_train)
    mean_test = statistics.mean(pnl_test)
    pnl_std_train = statistics.pstdev(pnl_train)
    pnl_std_test = statistics.pstdev(pnl_test)
    tail_ratio_test = tail_ratio(pnl_test)
    monotonicity_test = monotonicity_score(s_test, y_test, direction=direction, bins=5)
    sign_consistent = (corr_train == 0.0) or (corr_train * corr_test >= 0.0)
    quality_flags, quality_grade = quality_assessment(
        ir_train=ir_train,
        ir_test=ir_test,
        corr_train=corr_train,
        corr_test=corr_test,
        hit_rate_test=hit_rate_test,
        monotonicity_test=monotonicity_test,
        n_test=len(pnl_test),
    )

    # Robustness score: prioritize test IR, penalize train/test instability and sign flips.
    sign_penalty = -0.10 if (corr_train * corr_test) < 0.0 else 0.10
    stability_penalty = 0.20 * abs(ir_train - ir_test)
    score = ir_test - stability_penalty + sign_penalty

    return EvalRow(
        candidate=candidate.name,
        note=candidate.note,
        horizon_seconds=horizon_seconds,
        mode=mode,
        n_train=len(pnl_train),
        n_test=len(pnl_test),
        signal_coverage=sample_coverage,
        corr_train=corr_train,
        corr_test=corr_test,
        ir_train=ir_train,
        ir_test=ir_test,
        hit_rate_train=hit_rate_train,
        mean_pnl_train=mean_train,
        mean_pnl_test=mean_test,
        pnl_std_train=pnl_std_train,
        pnl_std_test=pnl_std_test,
        hit_rate_test=hit_rate_test,
        tail_ratio_test=tail_ratio_test,
        monotonicity_test=monotonicity_test,
        sign_consistent=sign_consistent,
        quality_flags=quality_flags,
        quality_grade=quality_grade,
        score=score,
    )


def summarize_best_by_candidate(rows: list[EvalRow]) -> list[CandidateBestRow]:
    rows_by_candidate: dict[str, list[EvalRow]] = defaultdict(list)
    for row in rows:
        rows_by_candidate[row.candidate].append(row)

    out: list[CandidateBestRow] = []
    for candidate, candidate_rows in rows_by_candidate.items():
        best = max(candidate_rows, key=lambda r: r.score)
        consistency_hits = sum(1 for r in candidate_rows if r.mode == best.mode and r.ir_test > 0.0)
        consistency = consistency_hits / len(candidate_rows)
        out.append(
            CandidateBestRow(
                candidate=candidate,
                note=best.note,
                best_horizon_seconds=best.horizon_seconds,
                mode=best.mode,
                score=best.score,
                ir_test=best.ir_test,
                corr_test=best.corr_test,
                hit_rate_test=best.hit_rate_test,
                monotonicity_test=best.monotonicity_test,
                n_test=best.n_test,
                quality_grade=best.quality_grade,
                quality_flags=list(best.quality_flags),
                horizon_consistency=consistency,
            )
        )
    return sorted(out, key=lambda r: r.score, reverse=True)


def build_data_summary(data: ParsedData, grid_points: int, grid_seconds: float) -> dict[str, object]:
    duration_seconds = max(0.0, data.last_t - data.first_t)
    return {
        "start_time_utc": datetime.fromtimestamp(data.first_t, tz=UTC).isoformat(timespec="seconds"),
        "end_time_utc": datetime.fromtimestamp(data.last_t, tz=UTC).isoformat(timespec="seconds"),
        "duration_seconds": duration_seconds,
        "duration_minutes": duration_seconds / 60.0,
        "grid_points": grid_points,
        "grid_seconds": grid_seconds,
        "mid_samples_by_symbol": {symbol: len(series.times) for symbol, series in sorted(data.mids.items())},
        "trade_count_by_symbol": {symbol: len(trades) for symbol, trades in sorted(data.trades.items())},
    }


def build_quality_summary(rows: list[EvalRow]) -> dict[str, object]:
    grade_counts: dict[str, int] = defaultdict(int)
    flag_counts: dict[str, int] = defaultdict(int)
    for row in rows:
        grade_counts[row.quality_grade] += 1
        for flag in row.quality_flags:
            flag_counts[flag] += 1
    return {
        "grade_counts": dict(sorted(grade_counts.items())),
        "flag_counts": dict(sorted(flag_counts.items(), key=lambda x: x[1], reverse=True)),
    }


def print_summary(rows: list[EvalRow], top_k: int) -> None:
    if not rows:
        print("No evaluable candidates found with the current settings.")
        return

    rows_sorted = sorted(rows, key=lambda r: r.score, reverse=True)
    print("\nTop Candidate-Horizon Results")
    print("rk grade score   testIR corrT  hitT  mono  nTest mode       horizon candidate")
    for i, row in enumerate(rows_sorted[:top_k], start=1):
        print(
            f"{i:>2} {row.quality_grade:^5} {row.score:+6.3f} {row.ir_test:+7.3f} "
            f"{row.corr_test:+6.3f} {row.hit_rate_test:>5.2f} {row.monotonicity_test:+6.2f} {row.n_test:>5} "
            f"{row.mode:<10} {row.horizon_seconds:>6.1f}s {row.candidate}"
        )
    best_rows = summarize_best_by_candidate(rows_sorted)
    print("\nBest Horizon Per Candidate")
    for row in best_rows:
        print(
            f"- {row.candidate}: h={row.best_horizon_seconds:.1f}s score={row.score:+.3f} "
            f"testIR={row.ir_test:+.3f} grade={row.quality_grade} "
            f"consistency={row.horizon_consistency:.2f} mode={row.mode} ({row.note})"
        )

    watchlist = [row for row in rows_sorted[:top_k] if row.quality_grade in {"C", "D"} or not row.sign_consistent]
    if watchlist:
        print("\nQuality Watchlist")
        for row in watchlist:
            print(
                f"- {row.candidate}@{row.horizon_seconds:.1f}s grade={row.quality_grade} "
                f"flags={','.join(row.quality_flags) or 'none'}"
            )


def build_markdown_report(
    *,
    log_path: Path,
    data_summary: dict[str, object],
    rows: list[EvalRow],
    best_rows: list[CandidateBestRow],
    warnings: list[str],
    top_k: int,
) -> str:
    rows_sorted = sorted(rows, key=lambda r: r.score, reverse=True)
    quality = build_quality_summary(rows_sorted)
    top_rows = rows_sorted[:top_k]

    lines: list[str] = []
    lines.append("# Alpha Lab Report")
    lines.append("")
    lines.append(f"- Log: `{log_path}`")
    lines.append(f"- Start (UTC): `{data_summary['start_time_utc']}`")
    lines.append(f"- End (UTC): `{data_summary['end_time_utc']}`")
    lines.append(f"- Duration: `{data_summary['duration_minutes']:.2f} min`")
    lines.append(f"- Grid: `{data_summary['grid_seconds']:.3f}s` with `{data_summary['grid_points']}` points")
    lines.append("")
    lines.append("## Top Candidate-Horizon Rows")
    lines.append("")
    lines.append("| rk | grade | candidate | horizon | score | ir_test | corr_test | hit_rate | mono | flags |")
    lines.append("| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |")
    for i, row in enumerate(top_rows, start=1):
        lines.append(
            f"| {i} | {row.quality_grade} | {row.candidate} | {row.horizon_seconds:.1f}s | "
            f"{row.score:+.3f} | {row.ir_test:+.3f} | {row.corr_test:+.3f} | {row.hit_rate_test:.3f} | "
            f"{row.monotonicity_test:+.2f} | {', '.join(row.quality_flags) if row.quality_flags else 'none'} |"
        )
    lines.append("")
    lines.append("## Best Per Candidate")
    lines.append("")
    lines.append("| candidate | best_h | score | ir_test | grade | consistency | mode |")
    lines.append("| --- | ---: | ---: | ---: | --- | ---: | --- |")
    for row in best_rows:
        lines.append(
            f"| {row.candidate} | {row.best_horizon_seconds:.1f}s | {row.score:+.3f} | "
            f"{row.ir_test:+.3f} | {row.quality_grade} | {row.horizon_consistency:.2f} | {row.mode} |"
        )
    lines.append("")
    lines.append("## Quality Audit")
    lines.append("")
    grade_counts = quality["grade_counts"]
    for grade in ("A", "B", "C", "D"):
        lines.append(f"- Grade {grade}: {grade_counts.get(grade, 0)} rows")
    lines.append("- Most common flags:")
    flag_counts = dict(quality["flag_counts"])
    if flag_counts:
        for flag, count in list(flag_counts.items())[:10]:
            lines.append(f"- {flag}: {count}")
    else:
        lines.append("- none")
    if warnings:
        lines.append("")
        lines.append("## Data Warnings")
        lines.append("")
        for warning in warnings:
            lines.append(f"- {warning}")
    return "\n".join(lines) + "\n"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Alpha lab: discover and rank short-horizon signals from UTC Case 1 logs.")
    parser.add_argument("log_path", help="Path to events.jsonl")
    parser.add_argument("--grid-seconds", type=float, default=0.5, help="Sampling grid in seconds")
    parser.add_argument("--flow-lookback-seconds", type=float, default=2.0, help="Rolling window for flow imbalance signals")
    parser.add_argument("--train-frac", type=float, default=0.60, help="Fraction of samples used for train (chronological)")
    parser.add_argument("--horizons", type=float, nargs="*", default=[1.0, 2.0, 5.0], help="Prediction horizons (seconds)")
    parser.add_argument("--min-samples", type=int, default=120, help="Minimum aligned samples to evaluate a candidate")
    parser.add_argument("--top-k", type=int, default=20, help="How many candidate-horizon rows to print")
    parser.add_argument("--json-out", default=None, help="Optional output path for full JSON report")
    parser.add_argument("--markdown-out", default=None, help="Optional output path for human-readable markdown report")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    log_path = Path(args.log_path)
    data = load_events(log_path)

    grid = build_grid(data.first_t, data.last_t, args.grid_seconds)
    mids_grid = {symbol: sample_series_on_grid(series, grid) for symbol, series in data.mids.items()}
    data_summary = build_data_summary(data, grid_points=len(grid), grid_seconds=args.grid_seconds)

    candidates, warnings = build_candidates(
        data=data,
        grid=grid,
        mids_grid=mids_grid,
        train_frac=args.train_frac,
        flow_lookback_seconds=args.flow_lookback_seconds,
    )

    print(f"Log: {log_path}")
    print(f"Grid points: {len(grid)} ({args.grid_seconds:.3f}s)")
    print(f"Candidate count: {len(candidates)}")
    if warnings:
        print("\nWarnings")
        for warning in warnings:
            print(f"- {warning}")

    rows: list[EvalRow] = []
    for candidate in candidates:
        for horizon in args.horizons:
            row = evaluate_candidate(
                candidate=candidate,
                horizon_seconds=float(horizon),
                grid_step_seconds=args.grid_seconds,
                train_frac=args.train_frac,
                min_samples=args.min_samples,
            )
            if row is not None:
                rows.append(row)

    print_summary(rows, top_k=args.top_k)

    rows_sorted = sorted(rows, key=lambda r: r.score, reverse=True)
    best_rows = summarize_best_by_candidate(rows_sorted)
    report = {
        "log_path": str(log_path),
        "grid_seconds": args.grid_seconds,
        "flow_lookback_seconds": args.flow_lookback_seconds,
        "train_frac": args.train_frac,
        "horizons": [float(h) for h in args.horizons],
        "min_samples": args.min_samples,
        "data_summary": data_summary,
        "warnings": warnings,
        "quality_summary": build_quality_summary(rows_sorted),
        "best_by_candidate": [asdict(r) for r in best_rows],
        "results": [asdict(r) for r in rows_sorted],
    }

    if args.json_out:
        json_out = Path(args.json_out)
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
        print(f"\nWrote JSON report: {json_out}")

    markdown_out: Optional[Path] = None
    if args.markdown_out:
        markdown_out = Path(args.markdown_out)
    elif args.json_out:
        markdown_out = Path(args.json_out).with_suffix(".md")

    if markdown_out is not None:
        markdown = build_markdown_report(
            log_path=log_path,
            data_summary=data_summary,
            rows=rows_sorted,
            best_rows=best_rows,
            warnings=warnings,
            top_k=args.top_k,
        )
        markdown_out.parent.mkdir(parents=True, exist_ok=True)
        markdown_out.write_text(markdown, encoding="utf-8")
        print(f"Wrote markdown report: {markdown_out}")


if __name__ == "__main__":
    main()
