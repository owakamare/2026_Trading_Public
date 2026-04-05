#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import json
import re
from pathlib import Path
from typing import Any

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd


SUBMIT_RE = re.compile(
    r"submit order_id=(\d+) purpose=(entry|exit) reason=([a-zA-Z0-9_]+)(?: [^|]*?)? "
    r"side=(buy|sell) px=([^ ]+) qty=(\d+) c_pos=([-0-9]+) metadata=(\{.*\})"
)
FILL_RE = re.compile(
    r"fill order_id=(\d+) purpose=(entry|exit) reason=([a-zA-Z0-9_]+)(?: [^|]*?)? "
    r"qty=(\d+) px=([-0-9.]+) c_pos=([-0-9]+) cash=([-0-9.]+) pnl=([-0-9.]+)"
)
STATUS_RE = re.compile(r"status pnl=([-0-9.]+)")


def _safe_metadata(raw: str) -> dict[str, Any]:
    try:
        out = ast.literal_eval(raw)
    except Exception:
        return {}
    return out if isinstance(out, dict) else {}


def parse_strategy_log(strategy_log: Path) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    submits: list[dict[str, Any]] = []
    fills: list[dict[str, Any]] = []
    statuses: list[dict[str, Any]] = []

    with strategy_log.open("r", encoding="utf-8") as f:
        for line in f:
            m = SUBMIT_RE.search(line)
            if m:
                order_id, purpose, reason, side, px, qty, c_pos, metadata = m.groups()
                submits.append(
                    {
                        "order_id": order_id,
                        "purpose": purpose,
                        "reason": reason,
                        "side": side,
                        "px": px,
                        "qty": int(qty),
                        "c_pos": int(c_pos),
                        "metadata": _safe_metadata(metadata),
                    }
                )
                continue

            m = FILL_RE.search(line)
            if m:
                order_id, purpose, reason, qty, px, c_pos, cash, pnl = m.groups()
                fills.append(
                    {
                        "order_id": order_id,
                        "purpose": purpose,
                        "reason": reason,
                        "qty": int(qty),
                        "fill_px": float(px),
                        "c_pos": int(c_pos),
                        "cash": float(cash),
                        "pnl": float(pnl),
                    }
                )
                continue

            m = STATUS_RE.search(line)
            if m:
                statuses.append({"pnl": float(m.group(1))})

    return pd.DataFrame(submits), pd.DataFrame(fills), pd.DataFrame(statuses)


def compute_cycles(fill_df: pd.DataFrame) -> pd.DataFrame:
    if fill_df.empty:
        return pd.DataFrame()

    prev_flat_pnl = 0.0
    in_cycle = False
    cycle_max_pos = 0
    cycle_rows: list[dict[str, Any]] = []

    for row in fill_df.itertuples(index=False):
        if not in_cycle and row.purpose == "entry":
            in_cycle = True
            cycle_max_pos = abs(int(row.c_pos))

        if in_cycle:
            cycle_max_pos = max(cycle_max_pos, abs(int(row.c_pos)))

        if in_cycle and row.purpose == "exit" and int(row.c_pos) == 0:
            cycle_pnl = float(row.pnl) - prev_flat_pnl
            prev_flat_pnl = float(row.pnl)
            cycle_rows.append(
                {
                    "cycle_pnl": cycle_pnl,
                    "exit_reason": row.reason,
                    "max_position": cycle_max_pos,
                }
            )
            in_cycle = False
            cycle_max_pos = 0

    return pd.DataFrame(cycle_rows)


def build_derived_frames(
    submit_df: pd.DataFrame, fill_df: pd.DataFrame
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    if submit_df.empty:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    entry_submit = submit_df[submit_df["purpose"] == "entry"].copy()
    exit_submit = submit_df[submit_df["purpose"] == "exit"].copy()

    entry_submit["abs_lag"] = entry_submit["metadata"].apply(
        lambda m: abs(float(m.get("lag"))) if "lag" in m else np.nan
    )
    entry_submit["abs_rate_change"] = entry_submit["metadata"].apply(
        lambda m: abs(float(m.get("rate_change"))) if "rate_change" in m else np.nan
    )
    entry_submit["entry_mid_px"] = entry_submit["metadata"].apply(
        lambda m: float(m.get("entry_mid_px")) if "entry_mid_px" in m else np.nan
    )

    exit_submit["hold_time"] = exit_submit["metadata"].apply(
        lambda m: float(m.get("hold_time")) if "hold_time" in m else np.nan
    )
    exit_submit["net_unrealized_ticks"] = exit_submit["metadata"].apply(
        lambda m: float(m.get("net_unrealized_ticks")) if "net_unrealized_ticks" in m else np.nan
    )
    exit_submit["post_entry_move_ticks"] = exit_submit["metadata"].apply(
        lambda m: float(m.get("post_entry_move_ticks")) if "post_entry_move_ticks" in m else np.nan
    )

    entry_fill = fill_df[fill_df["purpose"] == "entry"].copy()
    if not entry_fill.empty:
        entry_fill = entry_fill.merge(
            entry_submit[["order_id", "side", "entry_mid_px"]],
            on="order_id",
            how="left",
        )
        entry_fill["signed_slippage_ticks"] = np.where(
            entry_fill["side"] == "buy",
            entry_fill["fill_px"] - entry_fill["entry_mid_px"],
            entry_fill["entry_mid_px"] - entry_fill["fill_px"],
        )
    else:
        entry_fill["signed_slippage_ticks"] = pd.Series(dtype=float)

    return entry_submit, exit_submit, entry_fill if isinstance(entry_fill, pd.DataFrame) else pd.DataFrame()


def _hist(ax, series: pd.Series, title: str, bins: int = 30) -> None:
    vals = series.dropna().to_numpy()
    if vals.size == 0:
        ax.text(0.5, 0.5, "No data", ha="center", va="center")
        ax.set_title(title)
        return
    ax.hist(vals, bins=bins, alpha=0.85)
    ax.set_title(title)


def _bar(ax, series: pd.Series, title: str) -> None:
    if series.empty:
        ax.text(0.5, 0.5, "No data", ha="center", va="center")
        ax.set_title(title)
        return
    series.plot(kind="bar", ax=ax)
    ax.set_title(title)
    ax.tick_params(axis="x", rotation=20)


def plot_dashboard(
    entry_submit: pd.DataFrame,
    exit_submit: pd.DataFrame,
    entry_fill: pd.DataFrame,
    cycles: pd.DataFrame,
    out_png: Path,
    dpi: int,
) -> None:
    plt.style.use("seaborn-v0_8-whitegrid")
    fig, axes = plt.subplots(2, 3, figsize=(17, 10))

    _hist(axes[0, 0], entry_submit.get("abs_lag", pd.Series(dtype=float)), "Entry |Lag|")
    _hist(axes[0, 1], entry_submit.get("abs_rate_change", pd.Series(dtype=float)), "Entry |Rate Change| (bps)")
    _hist(axes[0, 2], entry_fill.get("signed_slippage_ticks", pd.Series(dtype=float)), "Entry Signed Slippage")

    _bar(axes[1, 0], exit_submit.get("reason", pd.Series(dtype=str)).value_counts(), "Exit Reason Counts")
    _hist(axes[1, 1], exit_submit.get("hold_time", pd.Series(dtype=float)), "Exit Hold Time (seconds)")

    if cycles.empty:
        axes[1, 2].text(0.5, 0.5, "No data", ha="center", va="center")
        axes[1, 2].set_title("Avg Cycle PnL by Max Position")
    else:
        by_pos = cycles.groupby("max_position")["cycle_pnl"].mean().sort_index()
        by_pos.plot(kind="bar", ax=axes[1, 2], color="#4e79a7")
        axes[1, 2].set_title("Avg Cycle PnL by Max Position")
        axes[1, 2].set_ylabel("ticks")
        axes[1, 2].tick_params(axis="x", rotation=0)

    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=dpi)
    plt.close(fig)


def build_summary(
    submit_df: pd.DataFrame,
    fill_df: pd.DataFrame,
    status_df: pd.DataFrame,
    entry_submit: pd.DataFrame,
    exit_submit: pd.DataFrame,
    entry_fill: pd.DataFrame,
    cycles: pd.DataFrame,
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "counts": {
            "submits": int(len(submit_df)),
            "fills": int(len(fill_df)),
            "entry_submits": int((submit_df["purpose"] == "entry").sum()) if "purpose" in submit_df else 0,
            "exit_submits": int((submit_df["purpose"] == "exit").sum()) if "purpose" in submit_df else 0,
            "entry_fills": int((fill_df["purpose"] == "entry").sum()) if "purpose" in fill_df else 0,
            "exit_fills": int((fill_df["purpose"] == "exit").sum()) if "purpose" in fill_df else 0,
            "closed_cycles": int(len(cycles)),
        }
    }

    if not status_df.empty:
        pnl = status_df["pnl"].dropna()
        if not pnl.empty:
            summary["status_pnl"] = {
                "final": float(pnl.iloc[-1]),
                "max": float(pnl.max()),
                "min": float(pnl.min()),
            }

    def _stats(series: pd.Series) -> dict[str, float]:
        vals = series.dropna()
        if vals.empty:
            return {}
        return {
            "mean": float(vals.mean()),
            "median": float(vals.median()),
            "p90": float(vals.quantile(0.90)),
        }

    summary["entry_abs_lag"] = _stats(entry_submit.get("abs_lag", pd.Series(dtype=float)))
    summary["entry_abs_rate_change"] = _stats(entry_submit.get("abs_rate_change", pd.Series(dtype=float)))
    summary["entry_signed_slippage"] = _stats(entry_fill.get("signed_slippage_ticks", pd.Series(dtype=float)))
    summary["exit_hold_time"] = _stats(exit_submit.get("hold_time", pd.Series(dtype=float)))
    summary["exit_net_unrealized_ticks"] = _stats(
        exit_submit.get("net_unrealized_ticks", pd.Series(dtype=float))
    )

    if "reason" in exit_submit:
        summary["exit_reason_counts"] = exit_submit["reason"].value_counts().to_dict()

    if not cycles.empty:
        summary["cycle_pnl"] = _stats(cycles["cycle_pnl"])
        summary["cycle_pnl_by_exit_reason"] = (
            cycles.groupby("exit_reason")["cycle_pnl"].mean().sort_values(ascending=False).to_dict()
        )
        summary["cycle_pnl_by_max_position"] = (
            cycles.groupby("max_position")["cycle_pnl"].mean().sort_index().to_dict()
        )

    return summary


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Plot rates-led run distributions from strategy.log")
    parser.add_argument("--log-dir", type=Path, required=True, help="Run directory containing strategy.log")
    parser.add_argument(
        "--out-png",
        type=Path,
        default=None,
        help="Output PNG path (default: <log-dir>/distribution_dashboard.png)",
    )
    parser.add_argument(
        "--out-summary",
        type=Path,
        default=None,
        help="Output JSON path (default: <log-dir>/distribution_summary.json)",
    )
    parser.add_argument("--dpi", type=int, default=180)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    strategy_log = args.log_dir / "strategy.log"
    if not strategy_log.exists():
        raise SystemExit(f"Missing strategy.log at: {strategy_log}")

    out_png = args.out_png or (args.log_dir / "distribution_dashboard.png")
    out_summary = args.out_summary or (args.log_dir / "distribution_summary.json")

    submit_df, fill_df, status_df = parse_strategy_log(strategy_log)
    entry_submit, exit_submit, entry_fill = build_derived_frames(submit_df, fill_df)
    cycles = compute_cycles(fill_df)

    plot_dashboard(entry_submit, exit_submit, entry_fill, cycles, out_png=out_png, dpi=args.dpi)
    summary = build_summary(submit_df, fill_df, status_df, entry_submit, exit_submit, entry_fill, cycles)

    out_summary.parent.mkdir(parents=True, exist_ok=True)
    with out_summary.open("w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, sort_keys=True)

    print(f"Saved dashboard: {out_png}")
    print(f"Saved summary:   {out_summary}")


if __name__ == "__main__":
    main()
