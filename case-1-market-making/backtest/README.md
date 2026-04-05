# Backtest Suite

This folder contains a lightweight replay backtest engine for strategy logic on `events.jsonl` observation logs.

## What It Does

- Replays `top_of_book`, `news`, and `market_resolved` events on a fixed time grid.
- Runs strategy adapters (`rates_news_micro`, `rates_led_c`, `parity_err_k1050`) against snapshots.
- Simulates fills using configurable fill models.
- Outputs a summary plus optional detailed fills/round-trips/equity curve JSON.

## Quick Start

From `case-1-market-making/`:

```bash
python backtest/run_backtest.py \
  logs/obs-15min/events.jsonl \
  --strategy rates_news_micro \
  --print-summary-only
```

## Use Live Params Directly

If you already have a live run folder with `run_params.json`:

```bash
python backtest/run_backtest.py \
  logs/obs-15min/events.jsonl \
  --run-params-json logs/rates-news-micro-live-YYYYMMDD-HHMMSS/run_params.json \
  --print-summary-only
```

CLI flags override `run_params.json` values if both are provided.

## Example Command

```bash
python backtest/run_backtest.py \
  logs/obs-15min/events.jsonl \
  --strategy rates_news_micro \
  --order-size 1 \
  --max-units 100 \
  --cpi-minclear-surprise 0.0002 \
  --cpi-strength-scale 10000 \
  --signal-strength-per-extra-unit 1.0 \
  --fedspeak-min-abs-score 1.0 \
  --signal-window-seconds 2.0 \
  --min-hold-seconds 0.40 \
  --base-hold-seconds 0.90 \
  --max-hold-seconds 2.5 \
  --adverse-move-ticks 8.0 \
  --take-profit-ticks 14.0 \
  --max-hike-spread 14 \
  --max-cut-spread 14 \
  --max-component-age-seconds 1.0 \
  --min-trade-cooldown-seconds 0.5 \
  --resolution-flatten \
  --resolution-cooldown-seconds 60 \
  --print-summary-only
```

Note: `--cpi-minclear-surprise` is accepted as a compatibility alias for `--cpi-min-surprise`.

## Example: Rates-Led C (Defaults From Strategy Memo)

```bash
python backtest/run_backtest.py \
  logs/obs-15min/events.jsonl \
  --strategy rates_led_c \
  --order-size 1 \
  --max-position 1 \
  --shock-lookback-seconds 2.0 \
  --news-window-seconds 4.0 \
  --earnings-cooldown-seconds 6.0 \
  --min-rate-change-with-news-bps 0.45 \
  --min-rate-change-without-news-bps 0.90 \
  --c-beta-per-rate-bps -3.3 \
  --entry-lag-with-news 5.0 \
  --entry-lag-without-news 8.0 \
  --exit-lag-abs 2.5 \
  --min-hold-seconds 0.75 \
  --base-hold-seconds 2.0 \
  --hold-seconds-per-entry-lag 0.30 \
  --hold-lag-cap 20.0 \
  --max-hold-seconds 5.5 \
  --adverse-move-ticks 3.0 \
  --take-profit-ticks 8.0 \
  --min-trade-cooldown-seconds 1.0 \
  --max-c-spread 14 \
  --print-summary-only
```

## Example: Parity Error K1050 (Defaults From Strategy README)

```bash
python backtest/run_backtest.py \
  logs/obs-15min/events.jsonl \
  --strategy parity_err_k1050 \
  --order-size 1 \
  --max-units 2 \
  --strike 1050 \
  --entry-signal mid_error \
  --entry-error-abs 2.5 \
  --entry-error-spread-mult 0.05 \
  --entry-error-per-extra-unit 1.5 \
  --exit-error-abs 0.75 \
  --min-hold-seconds 0.5 \
  --base-hold-seconds 2.0 \
  --hold-seconds-per-entry-error 0.60 \
  --hold-error-cap 6.0 \
  --max-hold-seconds 7.0 \
  --adverse-move-ticks 1.5 \
  --take-profit-ticks 2.5 \
  --max-b-spread 8 \
  --max-option-spread 8 \
  --max-component-age-seconds 1.25 \
  --min-trade-cooldown-seconds 0.75 \
  --news-cooldown-seconds 2.0 \
  --earnings-cooldown-seconds 6.0 \
  --print-summary-only
```

## Interpreting Summary Fields

- `final_equity_ticks`: end equity (cash + marked open inventory).
- `realized_pnl_ticks`: realized PnL from closed trades only.
- `n_fills`: total fills (entries + exits + flatten).
- `n_exit_fills`: exit-side fills only.
- `n_round_trips`: completed entry->exit cycles.
- `round_trip_win_rate`: share of round trips with positive PnL.
- `round_trip_mean_ticks` / `round_trip_median_ticks`: per-trade PnL quality.
- `median_hold_seconds`: typical hold duration.
- `step_ir`: mean/std of per-grid equity changes (higher is better, but compare across similar settings).
- `max_drawdown_ticks`: worst peak-to-trough loss path.
- `adverse_exit_rate`: how often exits were forced by adverse-stop.
- `exit_reason_counts`: distribution of exit triggers (`take_profit`, `time_stop`, `adverse_stop`, etc.).
- `grid_points`: number of replay time steps used.

## Practical Reading Tips

- Start with: `realized_pnl_ticks`, `max_drawdown_ticks`, `round_trip_median_ticks`, `adverse_exit_rate`.
- If PnL is high but drawdown/adverse rate is also high, risk controls may be too loose.
- If win rate is high but median PnL is low, you may be taking profits too early.
- Compare runs across many logs (walk-forward), not one file.
