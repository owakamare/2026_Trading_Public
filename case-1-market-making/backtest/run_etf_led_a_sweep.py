#!/usr/bin/env python3
"""
Comprehensive backtest harness for ETF-led-A strategy.

Runs the strategy across all observation sessions with:
  - Multiple fill models (touch, conservative)
  - Parameter sweeps to find optimal configuration
  - Aggregate statistics: PnL, Sharpe, max drawdown, win rate, adverse exit rate

Usage:
    python3 backtest/run_etf_led_a_sweep.py logs/obs-long-12h/
"""
from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from backtest.core import BacktestConfig, load_event_tape, run_backtest
from backtest.strategies import EtfLedABacktestAdapter, EtfLedABacktestConfig


# ── Parameter Grid ──────────────────────────────────────────────────────

PARAM_GRID = [
    # ── The core issue: A spread ≈ 6.7 ticks, so RT cost ≈ 13 ticks.
    #    Need lag >> 13 to profit as a taker. Focus on LARGE lag events. ──

    # Vary entry threshold: need to go much higher to overcome spread
    ("t15", {"entry_lag_threshold": 15.0}),
    ("t20", {"entry_lag_threshold": 20.0}),
    ("t25", {"entry_lag_threshold": 25.0}),
    ("t30", {"entry_lag_threshold": 30.0}),
    ("t40", {"entry_lag_threshold": 40.0}),
    ("t50", {"entry_lag_threshold": 50.0}),

    # Longer lookback windows to catch bigger divergences
    ("lb2_t20", {"lookback_seconds": 2.0, "entry_lag_threshold": 20.0}),
    ("lb3_t20", {"lookback_seconds": 3.0, "entry_lag_threshold": 20.0}),
    ("lb5_t20", {"lookback_seconds": 5.0, "entry_lag_threshold": 20.0}),
    ("lb2_t30", {"lookback_seconds": 2.0, "entry_lag_threshold": 30.0}),
    ("lb3_t30", {"lookback_seconds": 3.0, "entry_lag_threshold": 30.0}),
    ("lb5_t30", {"lookback_seconds": 5.0, "entry_lag_threshold": 30.0}),
    ("lb5_t40", {"lookback_seconds": 5.0, "entry_lag_threshold": 40.0}),

    # Wider stops to give trades room (predicted moves are 20-50 ticks)
    ("lb3_t25_adv15_tp30", {"lookback_seconds": 3.0, "entry_lag_threshold": 25.0,
                             "adverse_move_ticks": 15.0, "take_profit_ticks": 30.0,
                             "max_hold_seconds": 8.0}),
    ("lb5_t25_adv20_tp40", {"lookback_seconds": 5.0, "entry_lag_threshold": 25.0,
                             "adverse_move_ticks": 20.0, "take_profit_ticks": 40.0,
                             "max_hold_seconds": 10.0}),
    ("lb3_t30_adv15_tp30", {"lookback_seconds": 3.0, "entry_lag_threshold": 30.0,
                             "adverse_move_ticks": 15.0, "take_profit_ticks": 30.0,
                             "max_hold_seconds": 8.0}),
    ("lb5_t30_adv20_tp40", {"lookback_seconds": 5.0, "entry_lag_threshold": 30.0,
                             "adverse_move_ticks": 20.0, "take_profit_ticks": 40.0,
                             "max_hold_seconds": 10.0}),

    # Vary exit lag threshold (when to consider "converged")
    ("lb3_t25_x5", {"lookback_seconds": 3.0, "entry_lag_threshold": 25.0,
                     "exit_lag_threshold": 5.0, "max_hold_seconds": 8.0}),
    ("lb3_t25_x10", {"lookback_seconds": 3.0, "entry_lag_threshold": 25.0,
                      "exit_lag_threshold": 10.0, "max_hold_seconds": 8.0}),

    # Vary beta
    ("lb3_t25_b0.25", {"lookback_seconds": 3.0, "entry_lag_threshold": 25.0,
                        "a_beta_to_etf": 0.25, "max_hold_seconds": 8.0}),
    ("lb3_t25_b0.40", {"lookback_seconds": 3.0, "entry_lag_threshold": 25.0,
                        "a_beta_to_etf": 0.40, "max_hold_seconds": 8.0}),

    # Tighter spread gate + high threshold
    ("lb3_t25_spr6", {"lookback_seconds": 3.0, "entry_lag_threshold": 25.0,
                       "max_a_spread": 6, "max_hold_seconds": 8.0}),

    # Multi-unit scaling with large lag
    ("lb3_t20_mp5", {"lookback_seconds": 3.0, "entry_lag_threshold": 20.0,
                      "max_position": 5, "lag_per_extra_unit": 5.0,
                      "max_hold_seconds": 8.0, "adverse_move_ticks": 10.0}),

    # Best combos
    ("best1", {"lookback_seconds": 3.0, "entry_lag_threshold": 25.0,
               "exit_lag_threshold": 5.0, "adverse_move_ticks": 15.0,
               "take_profit_ticks": 25.0, "max_hold_seconds": 8.0,
               "max_a_spread": 8}),
    ("best2", {"lookback_seconds": 5.0, "entry_lag_threshold": 30.0,
               "exit_lag_threshold": 10.0, "adverse_move_ticks": 20.0,
               "take_profit_ticks": 40.0, "max_hold_seconds": 12.0,
               "hold_seconds_per_lag_tick": 0.2}),
    ("best3", {"lookback_seconds": 2.0, "entry_lag_threshold": 20.0,
               "exit_lag_threshold": 5.0, "adverse_move_ticks": 12.0,
               "take_profit_ticks": 20.0, "max_hold_seconds": 6.0,
               "max_a_spread": 8, "min_trade_cooldown_seconds": 0.8}),
]


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("log_dir", help="Path to obs-long-12h directory")
    p.add_argument("--max-sessions", type=int, default=48)
    p.add_argument("--fill-models", nargs="+", default=["touch", "conservative"])
    p.add_argument("--grid-seconds", type=float, default=0.5)
    p.add_argument("--out-dir", default=None, help="Output directory for results")
    p.add_argument("--quick", action="store_true", help="Run only 5 sessions for quick validation")
    return p.parse_args()


def find_sessions(log_dir: str, max_sessions: int) -> list[Path]:
    """Find valid session directories with events.jsonl."""
    sessions = []
    base = Path(log_dir)
    for d in sorted(base.iterdir()):
        if not d.is_dir() or not d.name.startswith("session-"):
            continue
        events_file = d / "events.jsonl"
        if not events_file.exists():
            continue
        if events_file.stat().st_size < 10000:
            continue
        sessions.append(events_file)
        if len(sessions) >= max_sessions:
            break
    return sessions


def make_config(overrides: dict) -> EtfLedABacktestConfig:
    """Create EtfLedABacktestConfig with overrides applied."""
    return EtfLedABacktestConfig(**overrides)


def aggregate_results(session_results: list[dict]) -> dict:
    """Aggregate per-session results into summary statistics."""
    if not session_results:
        return {}

    total_pnl = sum(r["summary"]["realized_pnl_ticks"] for r in session_results)
    total_trips = sum(r["summary"]["n_round_trips"] for r in session_results)
    total_fills = sum(r["summary"]["n_fills"] for r in session_results)

    # Combine all round trips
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
        std_pnl = statistics.pstdev(pnls) if len(pnls) >= 2 else 0
        mean_hold = statistics.mean(holds) if holds else 0
        median_hold = statistics.median(holds) if holds else 0
    else:
        pnls, wins, losses = [], [], []
        win_rate = mean_pnl = median_pnl = std_pnl = 0
        mean_hold = median_hold = 0

    # Per-session PnL for Sharpe
    session_pnls = [r["summary"]["realized_pnl_ticks"] for r in session_results]
    session_mean = statistics.mean(session_pnls) if session_pnls else 0
    session_std = statistics.pstdev(session_pnls) if len(session_pnls) >= 2 else 0
    sharpe_proxy = session_mean / session_std if session_std > 1e-6 else 0

    # Max drawdown across combined equity curve
    combined_equity = []
    offset = 0
    for r in session_results:
        ec = r.get("equity_curve", [])
        for pt in ec:
            combined_equity.append(pt["equity"] + offset)
        if ec:
            offset += ec[-1]["equity"]

    peak = -math.inf
    max_dd = 0
    for eq in combined_equity:
        peak = max(peak, eq)
        max_dd = max(max_dd, peak - eq)

    # Adverse exit rate
    exit_reason_counts: dict[str, int] = {}
    for r in session_results:
        for reason, count in r["summary"].get("exit_reason_counts", {}).items():
            exit_reason_counts[reason] = exit_reason_counts.get(reason, 0) + count
    total_exits = sum(exit_reason_counts.values())
    adverse_exits = exit_reason_counts.get("adverse_stop", 0)
    tp_exits = exit_reason_counts.get("take_profit", 0)
    lag_closed_exits = exit_reason_counts.get("lag_closed", 0)
    time_stop_exits = exit_reason_counts.get("time_stop", 0)

    return {
        "total_pnl_ticks": total_pnl,
        "n_sessions": len(session_results),
        "n_round_trips": total_trips,
        "n_fills": total_fills,
        "win_rate": round(win_rate, 4),
        "mean_pnl_per_trip": round(mean_pnl, 2),
        "median_pnl_per_trip": round(median_pnl, 2),
        "std_pnl_per_trip": round(std_pnl, 2),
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
        "exit_reasons": {
            "adverse_stop": adverse_exits,
            "take_profit": tp_exits,
            "lag_closed": lag_closed_exits,
            "time_stop": time_stop_exits,
        },
    }


def run_single_session(events_path: Path, config: EtfLedABacktestConfig, bt_config: BacktestConfig) -> dict:
    """Run backtest on a single session, return results dict."""
    tape = load_event_tape(events_path)
    adapter = EtfLedABacktestAdapter(config)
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
            for i, events_path in enumerate(sessions):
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
                "config_overrides": overrides,
                "aggregate": agg,
                "elapsed_seconds": round(elapsed, 1),
            }

            # Compact summary line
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

    # Save full results
    out_path = out_dir / "etf_led_a_sweep_results.json"
    with open(out_path, "w") as f:
        json.dump(all_results, f, indent=2, default=str)

    # Print top configurations
    print(f"\n{'='*80}")
    print("  TOP CONFIGURATIONS BY PnL (touch fill model)")
    print(f"{'='*80}")

    # Sort by PnL for each fill model
    for fill_model in args.fill_models:
        print(f"\n  --- {fill_model} fill model ---")
        configs = [
            (k, v) for k, v in all_results.items()
            if v["fill_model"] == fill_model
        ]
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

    # Also save concise summary
    summary_path = out_dir / "etf_led_a_sweep_summary.json"
    summary = {}
    for k, v in all_results.items():
        summary[k] = {
            "param_label": v["param_label"],
            "fill_model": v["fill_model"],
            "config_overrides": v["config_overrides"],
            **v["aggregate"],
        }
    with open(summary_path, "w") as f:
        json.dump(summary, f, indent=2, default=str)
    print(f"Summary saved to: {summary_path}")


if __name__ == "__main__":
    main()
