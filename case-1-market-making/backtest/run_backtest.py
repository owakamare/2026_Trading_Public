from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

CASE1_DIR = Path(__file__).resolve().parents[1]
if str(CASE1_DIR) not in sys.path:
    sys.path.insert(0, str(CASE1_DIR))

from backtest import BacktestConfig, load_event_tape, run_backtest
from backtest.strategies import (
    EtfLedABacktestAdapter,
    EtfLedABacktestConfig,
    ParityErrKBacktestAdapter,
    ParityErrKBacktestConfig,
    RatesLedCBacktestAdapter,
    RatesLedCBacktestConfig,
    RatesNewsMicroBacktestAdapter,
    RatesNewsMicroBacktestConfig,
)


PARAM_KEYS = {
    "strategy",
    "grid_seconds",
    "fill_model",
    "slippage_ticks",
    "flatten_end",
    "order_size",
    "max_units",
    "signal_window_seconds",
    "signal_strength_per_extra_unit",
    "min_signal_replace_seconds",
    "cpi_min_surprise",
    "cpi_strength_scale",
    "fedspeak_min_abs_score",
    "min_hold_seconds",
    "base_hold_seconds",
    "hold_seconds_per_entry_strength",
    "hold_strength_cap",
    "max_hold_seconds",
    "adverse_move_ticks",
    "take_profit_ticks",
    "max_hike_spread",
    "max_cut_spread",
    "max_component_age_seconds",
    "min_trade_cooldown_seconds",
    "resolution_flatten",
    "resolution_cooldown_seconds",
    "max_position",
    "shock_lookback_seconds",
    "news_window_seconds",
    "earnings_cooldown_seconds",
    "min_rate_change_with_news_bps",
    "min_rate_change_without_news_bps",
    "c_beta_per_rate_bps",
    "entry_lag_with_news",
    "entry_lag_without_news",
    "entry_lag_per_extra_unit",
    "exit_lag_abs",
    "hold_seconds_per_entry_lag",
    "hold_lag_cap",
    "max_c_spread",
    "strike",
    "entry_signal",
    "entry_error_abs",
    "entry_error_spread_mult",
    "entry_error_per_extra_unit",
    "exit_error_abs",
    "hold_seconds_per_entry_error",
    "hold_error_cap",
    "max_b_spread",
    "max_option_spread",
    "news_cooldown_seconds",
    # ETF-led A params
    "lookback_seconds",
    "a_beta_to_etf",
    "entry_lag_threshold",
    "exit_lag_threshold",
    "lag_per_extra_unit",
    "hold_seconds_per_lag_tick",
    "hold_lag_cap",
    "max_a_spread",
    "max_etf_spread",
    "max_a_age_seconds",
    "max_etf_age_seconds",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run event-log backtest for supported strategies.")
    parser.add_argument("events_file", help="Path to events.jsonl")
    parser.add_argument(
        "--run-params-json",
        default=None,
        help="Optional path to live run_params.json; mapped args are used unless overridden on CLI.",
    )
    parser.add_argument(
        "--strategy",
        choices=["rates_news_micro", "rates_led_c", "parity_err_k1050", "etf_led_a"],
        default="rates_news_micro",
    )

    parser.add_argument("--grid-seconds", type=float, default=0.5)
    parser.add_argument("--fill-model", choices=["mid", "touch", "conservative"], default="conservative")
    parser.add_argument("--slippage-ticks", type=float, default=0.5)
    parser.add_argument("--flatten-end", dest="flatten_end", action="store_true")
    parser.add_argument("--no-flatten-end", dest="flatten_end", action="store_false")
    parser.set_defaults(flatten_end=True)

    parser.add_argument("--order-size", type=int, default=1)
    parser.add_argument("--max-units", type=int, default=1)
    parser.add_argument("--signal-window-seconds", type=float, default=2.0)
    parser.add_argument("--signal-strength-per-extra-unit", type=float, default=2.0)
    parser.add_argument("--min-signal-replace-seconds", type=float, default=0.15)
    parser.add_argument("--cpi-min-surprise", type=float, default=0.0002)
    parser.add_argument("--cpi-strength-scale", type=float, default=3000.0)
    parser.add_argument("--fedspeak-min-abs-score", type=float, default=1.0)
    parser.add_argument("--min-hold-seconds", type=float, default=0.40)
    parser.add_argument("--base-hold-seconds", type=float, default=0.90)
    parser.add_argument("--hold-seconds-per-entry-strength", type=float, default=0.25)
    parser.add_argument("--hold-strength-cap", type=float, default=6.0)
    parser.add_argument("--max-hold-seconds", type=float, default=2.50)
    parser.add_argument("--adverse-move-ticks", type=float, default=8.0)
    parser.add_argument("--take-profit-ticks", type=float, default=14.0)
    parser.add_argument("--max-hike-spread", type=int, default=14)
    parser.add_argument("--max-cut-spread", type=int, default=14)
    parser.add_argument("--max-component-age-seconds", type=float, default=1.0)
    parser.add_argument("--min-trade-cooldown-seconds", type=float, default=0.5)
    parser.add_argument("--resolution-flatten", dest="resolution_flatten", action="store_true")
    parser.add_argument("--no-resolution-flatten", dest="resolution_flatten", action="store_false")
    parser.set_defaults(resolution_flatten=True)
    parser.add_argument("--resolution-cooldown-seconds", type=float, default=60.0)

    parser.add_argument("--max-position", type=int, default=1)
    parser.add_argument("--shock-lookback-seconds", type=float, default=2.0)
    parser.add_argument("--news-window-seconds", type=float, default=4.0)
    parser.add_argument("--earnings-cooldown-seconds", type=float, default=6.0)
    parser.add_argument("--min-rate-change-with-news-bps", type=float, default=0.5)
    parser.add_argument("--min-rate-change-without-news-bps", type=float, default=1.25)
    parser.add_argument("--c-beta-per-rate-bps", type=float, default=-3.3)
    parser.add_argument("--entry-lag-with-news", type=float, default=6.0)
    parser.add_argument("--entry-lag-without-news", type=float, default=10.0)
    parser.add_argument("--entry-lag-per-extra-unit", type=float, default=4.0)
    parser.add_argument("--exit-lag-abs", type=float, default=2.5)
    parser.add_argument("--hold-seconds-per-entry-lag", type=float, default=0.35)
    parser.add_argument("--hold-lag-cap", type=float, default=20.0)
    parser.add_argument("--max-c-spread", type=int, default=14)

    parser.add_argument("--strike", type=float, default=1050.0)
    parser.add_argument("--entry-signal", choices=["mid_error", "bound_skew"], default="mid_error")
    parser.add_argument("--entry-error-abs", type=float, default=2.5)
    parser.add_argument("--entry-error-spread-mult", type=float, default=0.05)
    parser.add_argument("--entry-error-per-extra-unit", type=float, default=1.5)
    parser.add_argument("--exit-error-abs", type=float, default=0.75)
    parser.add_argument("--hold-seconds-per-entry-error", type=float, default=0.60)
    parser.add_argument("--hold-error-cap", type=float, default=6.0)
    parser.add_argument("--max-b-spread", type=int, default=8)
    parser.add_argument("--max-option-spread", type=int, default=8)
    parser.add_argument("--news-cooldown-seconds", type=float, default=2.0)

    # ETF-led A strategy args
    parser.add_argument("--lookback-seconds", type=float, default=1.0)
    parser.add_argument("--a-beta-to-etf", type=float, default=0.334)
    parser.add_argument("--entry-lag-threshold", type=float, default=3.0)
    parser.add_argument("--exit-lag-threshold", type=float, default=1.0)
    parser.add_argument("--lag-per-extra-unit", type=float, default=2.0)
    parser.add_argument("--hold-seconds-per-lag-tick", type=float, default=0.15)
    parser.add_argument("--max-a-spread", type=int, default=10)
    parser.add_argument("--max-etf-spread", type=int, default=12)
    parser.add_argument("--max-a-age-seconds", type=float, default=1.0)
    parser.add_argument("--max-etf-age-seconds", type=float, default=1.0)

    parser.add_argument("--json-out", default=None, help="Optional output JSON path for full results.")
    parser.add_argument(
        "--print-summary-only",
        action="store_true",
        help="Only print summary JSON to stdout (default prints full result).",
    )
    return parser.parse_args()


def _cli_specified_keys(argv: list[str]) -> set[str]:
    keys: set[str] = set()
    for token in argv:
        if not token.startswith("--"):
            continue
        name = token[2:]
        if name.startswith("no-"):
            name = name[3:]
        keys.add(name.replace("-", "_"))
    return keys


def _load_run_params(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, dict) and isinstance(payload.get("args"), dict):
        return dict(payload["args"])
    if isinstance(payload, dict):
        return dict(payload)
    return {}


def apply_run_params(
    *,
    args: argparse.Namespace,
    cli_keys: set[str],
) -> argparse.Namespace:
    if not args.run_params_json:
        return args
    run_params_path = Path(args.run_params_json)
    loaded = _load_run_params(run_params_path)
    for key, value in loaded.items():
        if key not in PARAM_KEYS:
            continue
        if key in cli_keys:
            continue
        setattr(args, key, value)
    return args


def build_strategy(args: argparse.Namespace):
    if args.strategy == "rates_news_micro":
        cfg = RatesNewsMicroBacktestConfig(
            order_size=args.order_size,
            max_units=args.max_units,
            signal_window_seconds=args.signal_window_seconds,
            signal_strength_per_extra_unit=args.signal_strength_per_extra_unit,
            min_signal_replace_seconds=args.min_signal_replace_seconds,
            cpi_min_surprise=args.cpi_min_surprise,
            cpi_strength_scale=args.cpi_strength_scale,
            fedspeak_min_abs_score=args.fedspeak_min_abs_score,
            min_hold_seconds=args.min_hold_seconds,
            base_hold_seconds=args.base_hold_seconds,
            hold_seconds_per_entry_strength=args.hold_seconds_per_entry_strength,
            hold_strength_cap=args.hold_strength_cap,
            max_hold_seconds=args.max_hold_seconds,
            adverse_move_ticks=args.adverse_move_ticks,
            take_profit_ticks=args.take_profit_ticks,
            max_hike_spread=args.max_hike_spread,
            max_cut_spread=args.max_cut_spread,
            max_component_age_seconds=args.max_component_age_seconds,
            min_trade_cooldown_seconds=args.min_trade_cooldown_seconds,
            resolution_flatten=args.resolution_flatten,
            resolution_cooldown_seconds=args.resolution_cooldown_seconds,
        )
        return RatesNewsMicroBacktestAdapter(cfg)
    if args.strategy == "rates_led_c":
        cfg = RatesLedCBacktestConfig(
            order_size=args.order_size,
            max_position=args.max_position,
            shock_lookback_seconds=args.shock_lookback_seconds,
            news_window_seconds=args.news_window_seconds,
            earnings_cooldown_seconds=args.earnings_cooldown_seconds,
            min_rate_change_with_news_bps=args.min_rate_change_with_news_bps,
            min_rate_change_without_news_bps=args.min_rate_change_without_news_bps,
            c_beta_per_rate_bps=args.c_beta_per_rate_bps,
            entry_lag_with_news=args.entry_lag_with_news,
            entry_lag_without_news=args.entry_lag_without_news,
            entry_lag_per_extra_unit=args.entry_lag_per_extra_unit,
            exit_lag_abs=args.exit_lag_abs,
            min_hold_seconds=args.min_hold_seconds,
            base_hold_seconds=args.base_hold_seconds,
            hold_seconds_per_entry_lag=args.hold_seconds_per_entry_lag,
            hold_lag_cap=args.hold_lag_cap,
            max_hold_seconds=args.max_hold_seconds,
            adverse_move_ticks=args.adverse_move_ticks,
            take_profit_ticks=args.take_profit_ticks,
            min_trade_cooldown_seconds=args.min_trade_cooldown_seconds,
            max_c_spread=args.max_c_spread,
        )
        return RatesLedCBacktestAdapter(cfg)
    if args.strategy == "parity_err_k1050":
        cfg = ParityErrKBacktestConfig(
            order_size=args.order_size,
            max_units=args.max_units,
            strike=args.strike,
            entry_signal=args.entry_signal,
            entry_error_abs=args.entry_error_abs,
            entry_error_spread_mult=args.entry_error_spread_mult,
            entry_error_per_extra_unit=args.entry_error_per_extra_unit,
            exit_error_abs=args.exit_error_abs,
            min_hold_seconds=args.min_hold_seconds,
            base_hold_seconds=args.base_hold_seconds,
            hold_seconds_per_entry_error=args.hold_seconds_per_entry_error,
            hold_error_cap=args.hold_error_cap,
            max_hold_seconds=args.max_hold_seconds,
            adverse_move_ticks=args.adverse_move_ticks,
            take_profit_ticks=args.take_profit_ticks,
            max_b_spread=args.max_b_spread,
            max_option_spread=args.max_option_spread,
            max_component_age_seconds=args.max_component_age_seconds,
            min_trade_cooldown_seconds=args.min_trade_cooldown_seconds,
            news_cooldown_seconds=args.news_cooldown_seconds,
            earnings_cooldown_seconds=args.earnings_cooldown_seconds,
        )
        return ParityErrKBacktestAdapter(cfg)
    if args.strategy == "etf_led_a":
        cfg = EtfLedABacktestConfig(
            order_size=args.order_size,
            max_position=getattr(args, "max_position", 10),
            lookback_seconds=args.lookback_seconds,
            a_beta_to_etf=args.a_beta_to_etf,
            entry_lag_threshold=args.entry_lag_threshold,
            exit_lag_threshold=args.exit_lag_threshold,
            lag_per_extra_unit=args.lag_per_extra_unit,
            min_hold_seconds=args.min_hold_seconds,
            base_hold_seconds=args.base_hold_seconds,
            hold_seconds_per_lag_tick=args.hold_seconds_per_lag_tick,
            hold_lag_cap=getattr(args, "hold_lag_cap", 15.0),
            max_hold_seconds=args.max_hold_seconds,
            adverse_move_ticks=args.adverse_move_ticks,
            take_profit_ticks=args.take_profit_ticks,
            max_a_spread=args.max_a_spread,
            max_etf_spread=args.max_etf_spread,
            max_a_age_seconds=args.max_a_age_seconds,
            max_etf_age_seconds=args.max_etf_age_seconds,
            min_trade_cooldown_seconds=args.min_trade_cooldown_seconds,
            earnings_cooldown_seconds=args.earnings_cooldown_seconds,
            news_cooldown_seconds=args.news_cooldown_seconds,
        )
        return EtfLedABacktestAdapter(cfg)
    raise ValueError(f"Unsupported strategy: {args.strategy}")


def main() -> None:
    args = parse_args()
    cli_keys = _cli_specified_keys(sys.argv[1:])
    args = apply_run_params(args=args, cli_keys=cli_keys)
    events_path = Path(args.events_file)
    tape = load_event_tape(events_path)
    strategy = build_strategy(args)
    bt_cfg = BacktestConfig(
        grid_seconds=args.grid_seconds,
        fill_model=args.fill_model,
        slippage_ticks=args.slippage_ticks,
        flatten_end=args.flatten_end,
    )
    result = run_backtest(strategy=strategy, tape=tape, config=bt_cfg)

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, indent=2), encoding="utf-8")

    payload = result["summary"] if args.print_summary_only else result
    print(json.dumps(payload, indent=2))


if __name__ == "__main__":
    main()
