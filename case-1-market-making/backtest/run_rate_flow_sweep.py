#!/usr/bin/env python3
"""
Backtest sweep for Rate Flow Fade strategy across all observation sessions.

Usage:
    python3 backtest/run_rate_flow_sweep.py logs/obs-long-12h/
    python3 backtest/run_rate_flow_sweep.py logs/obs-long-12h/ --quick
"""
from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
from pathlib import Path
from typing import Any

CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from backtest.core import BacktestConfig, load_event_tape, run_backtest
from backtest.strategies import RateFlowFadeBacktestAdapter, RateFlowFadeBacktestConfig


PARAM_GRID = [
    # ── Baseline configs ──
    ("base", {}),

    # Vary imbalance threshold
    ("imb0.3", {"entry_imbalance_threshold": 0.3}),
    ("imb0.5", {"entry_imbalance_threshold": 0.5}),
    ("imb0.6", {"entry_imbalance_threshold": 0.6}),
    ("imb0.7", {"entry_imbalance_threshold": 0.7}),
    ("imb0.8", {"entry_imbalance_threshold": 0.8}),

    # Vary flow window
    ("win1", {"flow_window_seconds": 1.0}),
    ("win3", {"flow_window_seconds": 3.0}),
    ("win5", {"flow_window_seconds": 5.0}),

    # Vary large trade weight
    ("ltw1", {"large_trade_weight": 1.0}),  # no weighting
    ("ltw5", {"large_trade_weight": 5.0}),
    ("ltw10", {"large_trade_weight": 10.0}),

    # Vary min flow volume
    ("vol20", {"min_flow_volume": 20}),
    ("vol60", {"min_flow_volume": 60}),
    ("vol80", {"min_flow_volume": 80}),

    # Vary hold/exit
    ("hold5", {"max_hold_seconds": 5.0}),
    ("hold15", {"max_hold_seconds": 15.0}),
    ("hold20", {"max_hold_seconds": 20.0}),

    # Vary stops
    ("adv10", {"adverse_move_ticks": 10.0}),
    ("adv20", {"adverse_move_ticks": 20.0}),
    ("adv30", {"adverse_move_ticks": 30.0}),
    ("tp10", {"take_profit_ticks": 10.0}),
    ("tp30", {"take_profit_ticks": 30.0}),
    ("tp50", {"take_profit_ticks": 50.0}),

    # Trade only R_HIKE (strongest signal)
    ("hike_only", {"symbols": ("R_HIKE",)}),
    # Trade only R_CUT
    ("cut_only", {"symbols": ("R_CUT",)}),
    # All three rate symbols
    ("all_rates", {"symbols": ("R_HIKE", "R_CUT", "R_HOLD")}),

    # Cooldown variations
    ("cd0", {"min_trade_cooldown_seconds": 0.5}),
    ("cd2", {"min_trade_cooldown_seconds": 2.0}),

    # Combos
    ("combo1", {"entry_imbalance_threshold": 0.5, "flow_window_seconds": 3.0,
                "large_trade_weight": 5.0, "max_hold_seconds": 15.0,
                "adverse_move_ticks": 20.0, "take_profit_ticks": 30.0}),
    ("combo2", {"entry_imbalance_threshold": 0.6, "flow_window_seconds": 2.0,
                "large_trade_weight": 5.0, "max_hold_seconds": 10.0,
                "adverse_move_ticks": 15.0, "take_profit_ticks": 20.0,
                "symbols": ("R_HIKE",)}),
    ("combo3", {"entry_imbalance_threshold": 0.7, "flow_window_seconds": 3.0,
                "large_trade_weight": 10.0, "max_hold_seconds": 15.0,
                "adverse_move_ticks": 25.0, "take_profit_ticks": 40.0}),
    ("combo4", {"entry_imbalance_threshold": 0.5, "flow_window_seconds": 5.0,
                "large_trade_weight": 3.0, "max_hold_seconds": 20.0,
                "adverse_move_ticks": 20.0, "take_profit_ticks": 30.0,
                "min_flow_volume": 60}),
]


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("log_dir", help="Path to obs-long-12h directory")
    p.add_argument("--max-sessions", type=int, default=48)
    p.add_argument("--fill-models", nargs="+", default=["touch", "conservative"])
    p.add_argument("--grid-seconds", type=float, default=0.5)
    p.add_argument("--out-dir", default=None)
    p.add_argument("--quick", action="store_true", help="5 sessions only")
    return p.parse_args()


def find_sessions(log_dir: str, max_sessions: int) -> list[Path]:
    sessions = []
    base = Path(log_dir)
    for d in sorted(base.iterdir()):
        if not d.is_dir() or not d.name.startswith("session-"):
            continue
        events_file = d / "events.jsonl"
        if not events_file.exists() or events_file.stat().st_size < 10000:
            continue
        sessions.append(events_file)
        if len(sessions) >= max_sessions:
            break
    return sessions


def make_config(overrides: dict) -> RateFlowFadeBacktestConfig:
    return RateFlowFadeBacktestConfig(**overrides)


def aggregate_results(session_results: list[dict]) -> dict:
    if not session_results:
        return {}

    total_pnl = sum(r["summary"]["realized_pnl_ticks"] for r in session_results)
    total_trips = sum(r["summary"]["n_round_trips"] for r in session_results)
    total_fills = sum(r["summary"]["n_fills"] for r in session_results)

    all_trips = []
    for r in session_results:
        all_trips.extend(r.get("round_trips", []))

    if all_trips:
        pnls = [rt["pnl_ticks"] for rt in all_trips]
        holds = [rt["hold_seconds"] for rt in all_trips]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        win_rate = len(wins) / len(pnls) if pnls else 0
        mean_pnl = statistics.mean(pnls) if pnls else 0
        median_pnl = statistics.median(pnls) if pnls else 0
        mean_hold = statistics.mean(holds) if holds else 0
        median_hold = statistics.median(holds) if holds else 0
    else:
        pnls, wins, losses = [], [], []
        win_rate = mean_pnl = median_pnl = 0
        mean_hold = median_hold = 0

    session_pnls = [r["summary"]["realized_pnl_ticks"] for r in session_results]
    session_mean = statistics.mean(session_pnls) if session_pnls else 0
    session_std = statistics.pstdev(session_pnls) if len(session_pnls) >= 2 else 0
    sharpe_proxy = session_mean / session_std if session_std > 1e-6 else 0

    peak = -math.inf
    max_dd = 0
    combined_equity = []
    offset = 0
    for r in session_results:
        ec = r.get("equity_curve", [])
        for pt in ec:
            combined_equity.append(pt["equity"] + offset)
        if ec:
            offset += ec[-1]["equity"]
    for eq in combined_equity:
        peak = max(peak, eq)
        max_dd = max(max_dd, peak - eq)

    exit_reason_counts: dict[str, int] = {}
    for r in session_results:
        for reason, count in r["summary"].get("exit_reason_counts", {}).items():
            exit_reason_counts[reason] = exit_reason_counts.get(reason, 0) + count
    total_exits = sum(exit_reason_counts.values())
    adverse_exits = exit_reason_counts.get("adverse_stop", 0)

    return {
        "total_pnl_ticks": total_pnl,
        "n_sessions": len(session_results),
        "n_round_trips": total_trips,
        "n_fills": total_fills,
        "win_rate": round(win_rate, 4),
        "mean_pnl_per_trip": round(mean_pnl, 2),
        "median_pnl_per_trip": round(median_pnl, 2),
        "mean_pnl_per_session": round(session_mean, 2),
        "sharpe_proxy": round(sharpe_proxy, 4),
        "max_drawdown_ticks": round(max_dd, 2),
        "mean_hold_seconds": round(mean_hold, 2),
        "median_hold_seconds": round(median_hold, 2),
        "n_wins": len(wins),
        "n_losses": len(losses),
        "mean_win": round(statistics.mean(wins), 2) if wins else 0,
        "mean_loss": round(statistics.mean(losses), 2) if losses else 0,
        "adverse_exit_rate": round(adverse_exits / total_exits, 4) if total_exits else 0,
        "exit_reasons": exit_reason_counts,
    }


def run_single_session(events_path: Path, config: RateFlowFadeBacktestConfig, bt_config: BacktestConfig) -> dict:
    tape = load_event_tape(events_path)
    adapter = RateFlowFadeBacktestAdapter(config)
    return run_backtest(strategy=adapter, tape=tape, config=bt_config)


def main():
    args = parse_args()
    sessions = find_sessions(args.log_dir, args.max_sessions)
    if args.quick:
        sessions = sessions[:5]

    print(f"Found {len(sessions)} sessions")

    out_dir = Path(args.out_dir) if args.out_dir else Path(args.log_dir) / "backtest_results"
    out_dir.mkdir(parents=True, exist_ok=True)

    all_results = {}

    for fill_model in args.fill_models:
        print(f"\n{'='*80}")
        print(f"  FILL MODEL: {fill_model}")
        print(f"{'='*80}")

        bt_config = BacktestConfig(
            grid_seconds=args.grid_seconds,
            fill_model=fill_model,
            slippage_ticks=0.5 if fill_model == "conservative" else 0.0,
            flatten_end=True,
        )

        for param_label, overrides in PARAM_GRID:
            config = make_config(overrides)
            run_key = f"{fill_model}__{param_label}"

            t0 = time.time()
            session_results = []
            for events_path in sessions:
                try:
                    result = run_single_session(events_path, config, bt_config)
                    session_results.append(result)
                except Exception as e:
                    print(f"    ERROR on {events_path.parent.name}: {e}")
                    continue

            elapsed = time.time() - t0
            agg = aggregate_results(session_results)
            all_results[run_key] = {
                "fill_model": fill_model,
                "param_label": param_label,
                "config_overrides": {k: list(v) if isinstance(v, tuple) else v for k, v in overrides.items()},
                "aggregate": agg,
                "elapsed_seconds": round(elapsed, 1),
            }

            pnl = agg.get("total_pnl_ticks", 0)
            wr = agg.get("win_rate", 0)
            trips = agg.get("n_round_trips", 0)
            sharpe = agg.get("sharpe_proxy", 0)
            dd = agg.get("max_drawdown_ticks", 0)
            ae = agg.get("adverse_exit_rate", 0)
            mean_pnl = agg.get("mean_pnl_per_trip", 0)
            flag = " ★★★" if pnl > 0 and sharpe > 0.3 else " ★★" if pnl > 0 else ""

            print(
                f"  {run_key:40s}  PnL={pnl:+8.0f}  trips={trips:5d}  "
                f"WR={wr:.2%}  mean={mean_pnl:+6.1f}  sharpe={sharpe:+.3f}  "
                f"DD={dd:6.0f}  AE={ae:.2%}  [{elapsed:.1f}s]{flag}"
            )

    # Save
    out_path = out_dir / "rate_flow_sweep_results.json"
    with open(out_path, "w") as f:
        json.dump(all_results, f, indent=2, default=str)

    # Rankings
    print(f"\n{'='*80}")
    print("  TOP CONFIGURATIONS BY PnL")
    print(f"{'='*80}")
    for fill_model in args.fill_models:
        print(f"\n  --- {fill_model} fill model ---")
        configs = [(k, v) for k, v in all_results.items() if v["fill_model"] == fill_model]
        configs.sort(key=lambda x: x[1]["aggregate"].get("total_pnl_ticks", -1e9), reverse=True)
        for rank, (k, v) in enumerate(configs[:10], 1):
            agg = v["aggregate"]
            pnl = agg.get("total_pnl_ticks", 0)
            wr = agg.get("win_rate", 0)
            trips = agg.get("n_round_trips", 0)
            sharpe = agg.get("sharpe_proxy", 0)
            dd = agg.get("max_drawdown_ticks", 0)
            mean_pnl = agg.get("mean_pnl_per_trip", 0)
            ae = agg.get("adverse_exit_rate", 0)
            print(
                f"  #{rank:2d} {v['param_label']:20s}  PnL={pnl:+8.0f}  trips={trips:5d}  "
                f"WR={wr:.2%}  mean={mean_pnl:+6.1f}  sharpe={sharpe:+.3f}  "
                f"DD={dd:6.0f}  AE={ae:.2%}"
            )
            if v["config_overrides"]:
                print(f"       overrides: {v['config_overrides']}")

    print(f"\nFull results saved to: {out_path}")


if __name__ == "__main__":
    main()
