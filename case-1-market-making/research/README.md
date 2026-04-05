# Research Workflow

This folder turns raw Case 1 run folders into easier-to-analyze artifacts.

## Main Files

- `build_artifacts.py`
  - scans `logs/` and writes the derived CSVs/JSON summary
- `starter_analysis.ipynb`
  - starter notebook for browsing runs, trades, and pathologies
- `etf_bad_entries_analysis.ipynb`
  - focused notebook for investigating ETF basket entries that later become bad exits
- `etf_bad_entries_helpers.py`
  - ETF-specific helper functions for enriching trades with spread, freshness, and news context
- `artifacts/`
  - generated outputs from the builder

## What We Build

Running `build_artifacts.py` produces:

- `artifacts/run_index.csv`
  - one row per log folder
  - includes run kind, bot name, event counts, strategy counts, basic params, final status, and trade summary
- `artifacts/fills.csv`
  - one row per strategy fill log
  - includes side, reason, price, order style, and serialized metadata
- `artifacts/trades.csv`
  - FIFO-matched per-symbol round trips
  - includes entry/exit reason, hold time, and realized ticks
- `artifacts/strategy_trade_closes.csv`
  - one row per bot-attributed flat-to-flat trade close emitted by the shared executor
  - includes realized ticks, hold time, and cumulative realized PnL for that run
- `artifacts/pathologies.csv`
  - rows for things we should inspect
  - examples: `adverse_stop_exit`, `cancelled_unfilled_order`, `exit_wait_episode`, `inventory_open_at_end`
- `artifacts/summary.json`
  - a tiny build summary

## Command

From the Case 1 directory:

```bash
cd /users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making
source ../.venv/bin/activate
python research/build_artifacts.py
```

If you want a different destination:

```bash
python research/build_artifacts.py --out-dir research/artifacts
```

## Notes

- Observation-only runs still show up in `run_index.csv`, even if they have no `strategy.log`.
- Older strategy runs may be missing `run_params.json`; the parser keeps those and fills whatever it can infer.
- Older runs created before the new executor attribution work may not have `strategy_trade_closed` events, so `strategy_trade_closes.csv` will be most useful on newer runs.
- `trades.csv` is per-symbol. That is perfect for single-symbol bots and still useful for multi-leg bots, but it does not yet reconstruct whole basket-level or parity-level packages as one synthetic trade.
- `run_index.csv` now includes both account-level final status fields and bot-attributed final status fields when the strategy logs expose them.
