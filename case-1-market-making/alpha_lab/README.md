# Alpha Lab

`alpha_lab` is a lightweight research workspace for discovering and ranking short-horizon alpha from Case 1 `events.jsonl` logs.

It currently evaluates:

- ETF basket residual mean reversion (`ETF` vs `A/B/C`)
- ETF-vs-`A` pair residual mean reversion
- `B` option put-call parity error mean reversion (`K=950/1000/1050`)
- Option skew-gap signal vs future `B` move
- Trade-flow imbalance signals for `A`, `ETF`, `C`, and `B`

Each candidate is tested chronologically with a train/test split and ranked by out-of-sample robustness.

## Run

From `case-1-market-making/`:

```bash
python alpha_lab/run_alpha_lab.py logs/obs-15min/events.jsonl
```

With custom settings and JSON output:

```bash
python alpha_lab/run_alpha_lab.py logs/obs-15min/events.jsonl \
  --grid-seconds 0.5 \
  --flow-lookback-seconds 2.0 \
  --train-frac 0.60 \
  --horizons 1 2 5 \
  --min-samples 120 \
  --top-k 25 \
  --json-out logs/obs-15min/alpha_lab_report.json
```

Optional explicit markdown output:

```bash
python alpha_lab/run_alpha_lab.py logs/obs-15min/events.jsonl \
  --json-out logs/obs-15min/alpha_lab_report.json \
  --markdown-out logs/obs-15min/alpha_lab_report.md
```

## Notebook Visualization

Open the notebook:

```bash
jupyter lab alpha_lab/alpha_lab_visualization.ipynb
```

Inside the notebook, set `REPORT_PATH` to the JSON you generated (default points to `logs/obs-15min/alpha_lab_report.json`).

## Output

The script prints:

- Top candidate-horizon rows sorted by robustness score
- Best horizon per candidate
- Quality grade and diagnostic flags per row
- Any data-availability warnings

If `--json-out` is provided, it writes all results and metrics for downstream analysis.
If `--markdown-out` is provided, it also writes a human-readable research summary.

When `--json-out` is set and `--markdown-out` is omitted, the script auto-writes a sibling markdown report with the same basename.
