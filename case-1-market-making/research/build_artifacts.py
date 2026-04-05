from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any

from log_artifacts import (
    canonical_bot_family,
    load_run_params,
    pair_fills_to_trades,
    scan_events_file,
    scan_strategy_log,
    summarize_run,
)


RUN_INDEX_FIELDS = [
    "run_id",
    "run_dir",
    "run_kind",
    "bot_name",
    "bot_family",
    "script_name",
    "has_events",
    "has_strategy_log",
    "has_run_params",
    "dry_run",
    "force_market_orders",
    "order_size",
    "max_position",
    "start_time",
    "end_time",
    "duration_seconds",
    "event_start_time",
    "event_end_time",
    "strategy_start_time",
    "strategy_end_time",
    "n_event_lines",
    "n_strategy_lines",
    "n_events_top_of_book",
    "n_events_trade",
    "n_events_news",
    "n_events_order_fill",
    "n_events_strategy_trade_closed",
    "n_events_cash_update",
    "n_events_position_update",
    "n_status_lines",
    "n_submits",
    "n_scale_in_submits",
    "n_fills",
    "n_cancel_responses",
    "n_rejections",
    "n_cancelled_unfilled_orders",
    "n_unresolved_orders",
    "n_adverse_stop_exits",
    "n_time_stop_exits",
    "n_take_profit_exits",
    "n_exit_wait_episodes",
    "trade_count",
    "realized_ticks_total",
    "realized_ticks_avg",
    "hold_seconds_avg",
    "attributed_trade_count",
    "attributed_realized_ticks_total",
    "attributed_realized_ticks_avg",
    "attributed_hold_seconds_avg",
    "final_status_pnl",
    "final_status_bot_pnl",
    "final_status_bot_realized",
    "final_status_cash",
    "final_status_open_orders",
    "final_nonzero_positions",
    "final_status_raw",
    "args_json",
]

FILL_FIELDS = [
    "run_id",
    "bot_name",
    "bot_family",
    "timestamp",
    "order_id",
    "symbol",
    "side",
    "purpose",
    "reason",
    "qty",
    "fill_px",
    "submitted_px",
    "submitted_px_raw",
    "order_style",
    "position_after_fill",
    "cash_after",
    "estimated_pnl_after",
    "open_orders_after",
    "entry_mid_px",
    "signal_key",
    "signal_value",
    "metadata_json",
]

TRADE_FIELDS = [
    "run_id",
    "bot_name",
    "bot_family",
    "symbol",
    "entry_time",
    "exit_time",
    "hold_seconds",
    "entry_order_id",
    "exit_order_id",
    "entry_side",
    "qty",
    "entry_px",
    "exit_px",
    "realized_ticks",
    "entry_reason",
    "exit_reason",
    "entry_purpose",
    "exit_purpose",
    "entry_order_style",
    "exit_order_style",
    "entry_signal_key",
    "entry_signal_value",
    "exit_signal_key",
    "exit_signal_value",
    "entry_metadata_json",
    "exit_metadata_json",
]

STRATEGY_TRADE_CLOSE_FIELDS = [
    "run_id",
    "bot_name",
    "bot_family",
    "timestamp",
    "symbol",
    "order_id",
    "purpose",
    "reason",
    "realized_ticks",
    "hold_seconds",
    "closed_trade_count",
    "cumulative_realized_ticks",
]

PATHOLOGY_FIELDS = [
    "run_id",
    "bot_name",
    "bot_family",
    "timestamp",
    "symbol",
    "pathology_type",
    "severity",
    "order_id",
    "reason",
    "details_json",
]


def write_csv(path: Path, rows: list[dict[str, Any]], fieldnames: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def parse_args() -> argparse.Namespace:
    case1_dir = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="Build research artifacts from Case 1 log folders.")
    parser.add_argument("--logs-dir", type=Path, default=case1_dir / "logs")
    parser.add_argument("--out-dir", type=Path, default=Path(__file__).resolve().parent / "artifacts")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    logs_dir = args.logs_dir.resolve()
    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    run_rows: list[dict[str, Any]] = []
    fill_rows: list[dict[str, Any]] = []
    trade_rows: list[dict[str, Any]] = []
    strategy_trade_close_rows: list[dict[str, Any]] = []
    pathology_rows: list[dict[str, Any]] = []

    for run_dir in sorted(path for path in logs_dir.iterdir() if path.is_dir()):
        events_path = run_dir / "events.jsonl"
        strategy_path = run_dir / "strategy.log"
        params_path = run_dir / "run_params.json"
        if not (events_path.exists() or strategy_path.exists() or params_path.exists()):
            continue

        events_stats = scan_events_file(events_path) if events_path.exists() else None
        run_params = load_run_params(params_path) if params_path.exists() else None
        bot_name = None
        if run_params and run_params.get("argv"):
            bot_name = Path(run_params["argv"][0]).stem
        strategy_stats = scan_strategy_log(
            strategy_path,
            run_id=run_dir.name,
            bot_name=bot_name,
        ) if strategy_path.exists() else None
        if bot_name is None and strategy_stats and strategy_stats["loggers"]:
            bot_name = sorted(strategy_stats["loggers"])[0]

        if events_stats is not None:
            for close in events_stats.get("strategy_trade_closes", []):
                strategy_trade_close_rows.append(
                    {
                        "run_id": run_dir.name,
                        "bot_name": bot_name,
                        "bot_family": canonical_bot_family(bot_name),
                        "timestamp": close["timestamp"].isoformat(),
                        "symbol": close.get("symbol"),
                        "order_id": close.get("order_id"),
                        "purpose": close.get("purpose"),
                        "reason": close.get("reason"),
                        "realized_ticks": close.get("realized_ticks"),
                        "hold_seconds": close.get("hold_seconds"),
                        "closed_trade_count": close.get("closed_trade_count"),
                        "cumulative_realized_ticks": close.get("cumulative_realized_ticks"),
                    }
                )

        strategy_fills = []
        if strategy_stats is not None:
            for fill in strategy_stats["fills"]:
                export_fill = dict(fill)
                export_fill["run_id"] = run_dir.name
                export_fill["bot_name"] = bot_name
                export_fill["bot_family"] = canonical_bot_family(bot_name)
                export_fill["timestamp"] = fill["timestamp"].isoformat()
                export_fill["metadata_json"] = json.dumps(fill.get("metadata", {}), sort_keys=True)
                strategy_fills.append(export_fill)
            fill_rows.extend(strategy_fills)
            pathology_rows.extend(strategy_stats["pathologies"])

        trade_input_rows = []
        if strategy_stats is not None:
            for fill in strategy_stats["fills"]:
                enriched = dict(fill)
                enriched["run_id"] = run_dir.name
                enriched["bot_name"] = bot_name
                trade_input_rows.append(enriched)

        trades_for_run, trade_pathologies = pair_fills_to_trades(trade_input_rows)
        trade_rows.extend(trades_for_run)
        pathology_rows.extend(trade_pathologies)

        run_rows.append(
            summarize_run(
                run_dir=run_dir,
                events_stats=events_stats,
                strategy_stats=strategy_stats,
                run_params=run_params,
                trade_rows=trades_for_run,
            )
        )

    write_csv(out_dir / "run_index.csv", run_rows, RUN_INDEX_FIELDS)
    write_csv(out_dir / "fills.csv", fill_rows, FILL_FIELDS)
    write_csv(out_dir / "trades.csv", trade_rows, TRADE_FIELDS)
    write_csv(out_dir / "strategy_trade_closes.csv", strategy_trade_close_rows, STRATEGY_TRADE_CLOSE_FIELDS)
    write_csv(out_dir / "pathologies.csv", pathology_rows, PATHOLOGY_FIELDS)

    summary = {
        "run_count": len(run_rows),
        "fill_count": len(fill_rows),
        "trade_count": len(trade_rows),
        "strategy_trade_close_count": len(strategy_trade_close_rows),
        "pathology_count": len(pathology_rows),
        "artifacts_dir": str(out_dir),
    }
    with (out_dir / "summary.json").open("w", encoding="utf-8") as handle:
        json.dump(summary, handle, indent=2, sort_keys=True)

    print(f"Wrote artifacts to {out_dir}")
    print(json.dumps(summary, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
