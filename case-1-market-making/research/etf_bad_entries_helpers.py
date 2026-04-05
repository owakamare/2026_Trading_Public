from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Optional

import pandas as pd


def find_case1_dir(start: Optional[Path] = None) -> Path:
    cwd = (start or Path.cwd()).resolve()
    for candidate in [cwd, *cwd.parents]:
        if (candidate / "research" / "artifacts" / "run_index.csv").exists():
            return candidate
    raise FileNotFoundError("Could not find case-1-market-making root with research/artifacts.")


def load_research_artifacts(case1_dir: Path) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    artifacts_dir = case1_dir / "research" / "artifacts"
    runs = pd.read_csv(artifacts_dir / "run_index.csv")
    fills = pd.read_csv(artifacts_dir / "fills.csv")
    trades = pd.read_csv(artifacts_dir / "trades.csv")
    pathologies = pd.read_csv(artifacts_dir / "pathologies.csv")
    return runs, fills, trades, pathologies


def bucket_exit_reason(reason: str) -> str:
    if pd.isna(reason):
        return "unknown"
    reason = str(reason)
    for prefix in ("adverse_stop", "take_profit", "time_stop", "lag_closed", "residual_closed", "parity_closed"):
        if reason.startswith(prefix):
            return prefix
    return reason.split()[0] if reason else "unknown"


def load_live_etf_trades(case1_dir: Path) -> tuple[pd.DataFrame, pd.DataFrame]:
    runs, _fills, trades, _pathologies = load_research_artifacts(case1_dir)

    run_cols = ["run_id", "run_dir", "run_kind", "dry_run", "force_market_orders", "bot_family"]
    merged = trades.merge(runs[run_cols], on="run_id", how="left", suffixes=("", "_run"))
    merged = merged[
        (merged["bot_family"] == "etf_basket_rv")
        & (merged["run_kind"] == "strategy")
        & (merged["dry_run"] != True)
    ].copy()

    entry_meta = merged["entry_metadata_json"].map(lambda raw: json.loads(raw) if isinstance(raw, str) and raw else {})
    merged["entry_metadata"] = entry_meta
    merged["entry_residual"] = entry_meta.map(lambda meta: meta.get("residual"))
    merged["entry_abs_residual"] = pd.to_numeric(merged["entry_residual"], errors="coerce").abs()
    merged["entry_etf_spread"] = pd.to_numeric(entry_meta.map(lambda meta: meta.get("etf_spread")), errors="coerce")
    merged["entry_etf_mid"] = pd.to_numeric(entry_meta.map(lambda meta: meta.get("etf_mid")), errors="coerce")
    merged["entry_fair_etf"] = pd.to_numeric(entry_meta.map(lambda meta: meta.get("fair_etf")), errors="coerce")
    merged["entry_side_meta"] = entry_meta.map(lambda meta: meta.get("side"))
    merged["is_scale_in"] = merged["entry_reason"].fillna("").astype(str).str.contains("scale_in")
    merged["entry_time"] = pd.to_datetime(merged["entry_time"], utc=True, format="mixed")
    merged["exit_time"] = pd.to_datetime(merged["exit_time"], utc=True, format="mixed")
    merged["exit_bucket"] = merged["exit_reason"].map(bucket_exit_reason)
    return merged, runs


def enrich_etf_trade_entries_with_event_context(trades: pd.DataFrame, runs: pd.DataFrame) -> pd.DataFrame:
    trades = trades.copy()
    run_dir_by_id = {row.run_id: Path(row.run_dir) for row in runs.itertuples(index=False)}

    valid_mask = trades["run_id"].map(lambda rid: (run_dir_by_id.get(rid, Path()) / "events.jsonl").exists())
    trades = trades[valid_mask].copy()
    trades = trades.reset_index(drop=True)
    trades["entry_idx"] = range(len(trades))

    entries_by_run: dict[str, list[tuple[datetime, int]]] = defaultdict(list)
    for row in trades[["run_id", "entry_time", "entry_idx"]].itertuples(index=False):
        entries_by_run[str(row.run_id)].append((row.entry_time.to_pydatetime(), int(row.entry_idx)))
    for run_id in entries_by_run:
        entries_by_run[run_id].sort()

    context: dict[int, dict[str, float | bool | None]] = {}

    for run_id, entry_points in entries_by_run.items():
        events_path = run_dir_by_id[run_id] / "events.jsonl"
        last_top_of_book: dict[str, datetime] = {}
        last_news: dict[str, Optional[datetime]] = {
            "any": None,
            "earnings": None,
            "cpi_print": None,
            "fedspeak": None,
        }
        idx = 0

        with events_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                payload = json.loads(line)
                wall_time_raw = payload.get("wall_time")
                if not wall_time_raw:
                    continue
                try:
                    wall_time = datetime.fromisoformat(wall_time_raw)
                except ValueError:
                    continue

                while idx < len(entry_points) and wall_time > entry_points[idx][0]:
                    entry_time, entry_idx = entry_points[idx]
                    ages = {
                        symbol: (entry_time - last_top_of_book.get(symbol)).total_seconds()
                        if last_top_of_book.get(symbol) is not None
                        else None
                        for symbol in ("A", "B", "C", "ETF")
                    }
                    component_ages = [ages[symbol] for symbol in ("A", "B", "C") if ages[symbol] is not None]
                    context[entry_idx] = {
                        "age_a": ages["A"],
                        "age_b": ages["B"],
                        "age_c": ages["C"],
                        "age_etf": ages["ETF"],
                        "max_component_age": max(component_ages) if component_ages else None,
                        "min_component_age": min(component_ages) if component_ages else None,
                        "age_dispersion": (max(component_ages) - min(component_ages)) if len(component_ages) >= 2 else None,
                        "seconds_since_news": (entry_time - last_news["any"]).total_seconds() if last_news["any"] else None,
                        "seconds_since_earnings": (entry_time - last_news["earnings"]).total_seconds() if last_news["earnings"] else None,
                        "seconds_since_cpi": (entry_time - last_news["cpi_print"]).total_seconds() if last_news["cpi_print"] else None,
                        "seconds_since_fedspeak": (entry_time - last_news["fedspeak"]).total_seconds() if last_news["fedspeak"] else None,
                    }
                    idx += 1

                event_name = payload.get("event")
                if event_name == "top_of_book" and payload.get("symbol") in {"A", "B", "C", "ETF"}:
                    last_top_of_book[str(payload["symbol"])] = wall_time
                elif event_name == "news":
                    last_news["any"] = wall_time
                    release = payload.get("news_release", {})
                    if release.get("kind") == "structured":
                        subtype = release.get("new_data", {}).get("structured_subtype")
                        if subtype == "earnings":
                            last_news["earnings"] = wall_time
                        elif subtype == "cpi_print":
                            last_news["cpi_print"] = wall_time
                    else:
                        new_data = release.get("new_data", {})
                        if new_data.get("type") == "FedSpeak" or "fed" in str(new_data.get("content", "")).lower():
                            last_news["fedspeak"] = wall_time

        while idx < len(entry_points):
            entry_time, entry_idx = entry_points[idx]
            ages = {
                symbol: (entry_time - last_top_of_book.get(symbol)).total_seconds()
                if last_top_of_book.get(symbol) is not None
                else None
                for symbol in ("A", "B", "C", "ETF")
            }
            component_ages = [ages[symbol] for symbol in ("A", "B", "C") if ages[symbol] is not None]
            context[entry_idx] = {
                "age_a": ages["A"],
                "age_b": ages["B"],
                "age_c": ages["C"],
                "age_etf": ages["ETF"],
                "max_component_age": max(component_ages) if component_ages else None,
                "min_component_age": min(component_ages) if component_ages else None,
                "age_dispersion": (max(component_ages) - min(component_ages)) if len(component_ages) >= 2 else None,
                "seconds_since_news": (entry_time - last_news["any"]).total_seconds() if last_news["any"] else None,
                "seconds_since_earnings": (entry_time - last_news["earnings"]).total_seconds() if last_news["earnings"] else None,
                "seconds_since_cpi": (entry_time - last_news["cpi_print"]).total_seconds() if last_news["cpi_print"] else None,
                "seconds_since_fedspeak": (entry_time - last_news["fedspeak"]).total_seconds() if last_news["fedspeak"] else None,
            }
            idx += 1

    context_df = pd.DataFrame.from_dict(context, orient="index").sort_index()
    trades = pd.concat([trades.sort_values("entry_idx").reset_index(drop=True), context_df.reset_index(drop=True)], axis=1)

    trades["after_any_news_5s"] = trades["seconds_since_news"].notna() & (trades["seconds_since_news"] <= 5.0)
    trades["after_any_news_10s"] = trades["seconds_since_news"].notna() & (trades["seconds_since_news"] <= 10.0)
    trades["after_earnings_10s"] = trades["seconds_since_earnings"].notna() & (trades["seconds_since_earnings"] <= 10.0)
    trades["after_cpi_10s"] = trades["seconds_since_cpi"].notna() & (trades["seconds_since_cpi"] <= 10.0)
    trades["after_fedspeak_10s"] = trades["seconds_since_fedspeak"].notna() & (trades["seconds_since_fedspeak"] <= 10.0)
    return trades.drop(columns=["entry_idx"])
