# Parity Error Bot (B Options)

## Motivation

This strategy targets short-horizon mean reversion in B put-call parity error. From [complementary_alpha_report.md](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/logs/research-20260403/complementary_alpha_report.md), parity was the strongest orthogonal family to ETF basket RV:

- `parity_err_k1050`: `score_med=+0.489`, `ir_med=+0.392`, `overlap_vs_etf=+0.014`.
- Similar robustness held for nearby strikes (`k950`, `k1000`), which supports strike-level portability.

A follow-up regime study (22 substantial logs) showed:

- k1050 remained strongest overall (`score_med=+0.490`, `ir_med=+0.392`).
- Higher dislocations were much cleaner; on observation logs, requiring larger entry error gave materially higher parity-convergence probability.

This gives us a complementary alpha stream that is not just another ETF residual clone.

## Signal Definition

For strike `K`:

- Mid parity error: `err = C_K - P_K - (B - K)`.
- If signal is high, target **short parity** (`-Call +Put +B`).
- If signal is low, target **long parity** (`+Call -Put -B`).

The bot now supports strike-specific symbols derived from `--strike`, so:

- `--strike 950` trades `B_C_950` / `B_P_950`,
- `--strike 1000` trades `B_C_1000` / `B_P_1000`,
- `--strike 1050` trades `B_C_1050` / `B_P_1050`.

## Execution / Thesis

- It is a multi-leg taker strategy (one executor per leg) with synchronized target units.
- It now uses basket-aware phases (`flat`, `entering`, `open`, `exiting`) to reduce partial-fill churn.
- Entries are gated by both absolute dislocation and spread-aware required edge:
  - `required_abs = entry_error_abs + entry_error_spread_mult * total_spread`.
- Optional directional executable gate:
  - short-parity entries (`+B,-C,+P`) can require `short_bound_gap >= min_directional_bound_gap`.
  - long-parity entries (`-B,+C,-P`) can require `long_bound_gap >= min_directional_bound_gap`.
- This helps avoid paying 3-leg crossing cost on weak dislocations.

## Risk Controls

- `--max-units`, `--order-size`: inventory sizing.
- `--max-b-spread`, `--max-option-spread`, `--max-total-spread`, `--max-component-age-seconds`: quality/freshness guards.
- `--require-directional-bound-gap`, `--min-directional-bound-gap`: executable directional edge filter.
- `--entry-completion-timeout-seconds`: flatten if a basket cannot complete quickly.
- `--adverse-move-ticks`, `--take-profit-ticks`, `--max-hold-seconds`: defensive/profit/time exits.
- `--news-cooldown-seconds`, `--earnings-cooldown-seconds`: event risk throttles.
- `--stale-order-seconds`: stale order cancel handling.

## Tuning Guidance

- Tune `--entry-error-abs` first (trade frequency vs quality).
- Increase `--entry-error-spread-mult` if you see many small, noisy entries.
- Use `--entry-error-per-extra-unit` to slow scaling until dislocations are clearly extreme.
- If exits feel too sticky, lower `--exit-error-abs` or `--max-hold-seconds`.

## Baseline Run

From `case-1-market-making/`:

```bash
python strategies/parity_err_k1050_bot.py \
  --duration 900 \
  --order-size 1 \
  --max-units 2 \
  --strike 1050 \
  --entry-signal mid_error \
  --entry-error-abs 4.0 \
  --entry-error-spread-mult 0.08 \
  --entry-error-per-extra-unit 3.0 \
  --exit-error-abs 0.5 \
  --min-hold-seconds 1.0 \
  --base-hold-seconds 2.5 \
  --hold-seconds-per-entry-error 0.45 \
  --hold-error-cap 8.0 \
  --max-hold-seconds 6.0 \
  --adverse-move-ticks 4.0 \
  --take-profit-ticks 6.0 \
  --max-b-spread 7 \
  --max-option-spread 6 \
  --max-total-spread 16 \
  --require-directional-bound-gap \
  --min-directional-bound-gap 0.0 \
  --entry-completion-timeout-seconds 1.25 \
  --max-component-age-seconds 0.90 \
  --min-trade-cooldown-seconds 1.0 \
  --stale-order-seconds 0.50 \
  --refresh-interval-seconds 0.25 \
  --status-interval-seconds 5.0 \
  --log-dir logs/parity-err-live-$(date +%Y%m%d-%H%M%S)
```

## Known Limitations

- It is still a 3-leg strategy, so temporary leg imbalance and slippage risk remain.
- Signal quality can degrade during very fast event bursts or when option books desynchronize.
- Spread-aware gating can reduce trade count significantly; overly high values may under-trade.
