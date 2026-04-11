# ETF O-Triangle Bot

## Motivation
The core signal is a basis mismatch for implied `B`:

- `B_etf = ETF - A - C`
- `B_opt(K) = Call_K - Put_K + K`
- `edge = B_etf - avg(B_opt(950), B_opt(1000), B_opt(1050))`

When `|edge|` is large, this spread tends to compress over short horizons, so the thesis is a mean-reversion basis trade rather than directional ETF betting.

## How It Compares to `etf_basket_rv` and `rates_news_micro`
This bot now follows the same risk-control style as those two:

- Cost-aware entry threshold, not raw signal threshold:
  `required_edge = min_arb_profit + entry_spread_cost_mult * spread_sum + entry_edge_per_extra_unit * inventory_level`
- Structured exits:
  convergence exit (`exit_profit_threshold`), signal-flip exit (`flip_exit_edge`), and time exit (`max_hold_seconds`).
- Forced flatten mode:
  once exit is triggered, the bot keeps pressing all tracked legs back to zero before allowing new entries.
- Decision de-noising:
  a step lock prevents concurrent decision loops from over-firing on bursty book updates.

These are the same design principles behind the stronger stability of `etf_basket_rv` and `rates_news_micro`: explicit target/risk logic, bounded hold time, and execution-aware thresholds.

## Execution Notes
- Entry legs: `ETF`, `A`, `C`, `B_C_1000`, `B_P_1000`.
- The signal uses all 3 strikes for pricing, but execution stays on the 1000 pair for liquidity consistency.
- Swap-assisted exits are still supported; if swap preconditions are not met, the bot falls back to full direct flatten.

### Bounded Iteration: Fewer-Leg Lifecycle
To reduce paid spread legs materially, there is now an execution mode:

- `--execution-mode b_proxy`
- Signal is unchanged (`B_etf - B_opt_avg`), but execution uses only 3 traded legs:
  - `B`, `B_C_1000`, `B_P_1000`
- This is intended as a bounded structural test of execution economics (3 paid legs instead of 5).

You can also require a minimum edge quality relative to current spread burden:

- `--min-edge-to-spread-ratio X`

This blocks weak edges when friction is high.

## Key Hyperparameters
- `--min-arb-profit`: base edge requirement.
- `--entry-spread-cost-mult`: how strongly current spread friction raises entry bar.
- `--entry-edge-per-extra-unit`: extra edge required as inventory grows.
- `--exit-profit-threshold`: how close to zero edge must be to treat as convergence.
- `--flip-exit-edge`: edge level that forces exit when signal flips against inventory.
- `--max-hold-seconds`: hard cap on position lifetime.

## Baseline Run
```bash
python strategies/etf_o_triangle.py \
  --duration 900 \
  --min-arb-profit 7.0 \
  --entry-spread-cost-mult 0.35 \
  --entry-edge-per-extra-unit 4.0 \
  --exit-profit-threshold 0.8 \
  --flip-exit-edge 12.0 \
  --max-hold-seconds 8.0 \
  --max-arb-size 10 \
  --max-total-position 50 \
  --max-leg-spread 12 \
  --max-component-age-seconds 1.0 \
  --stale-order-seconds 0.5 \
  --min-trade-cooldown-seconds 0.75 \
  --process-interval-seconds 0.25 \
  --post-swap-settle-seconds 0.05 \
  --status-interval-seconds 5.0 \
  --log-dir logs/etf-o-triangle-live-$(date +%Y%m%d-%H%M%S)
```

## Bounded Iteration Run (Recommended Next Test)
```bash
python strategies/etf_o_triangle.py \
  --duration 900 \
  --execution-mode b_proxy \
  --min-arb-profit 7.0 \
  --entry-spread-cost-mult 0.35 \
  --entry-edge-per-extra-unit 4.0 \
  --min-edge-to-spread-ratio 0.45 \
  --exit-profit-threshold 0.8 \
  --flip-exit-edge 12.0 \
  --max-hold-seconds 8.0 \
  --max-arb-size 10 \
  --max-total-position 50 \
  --max-leg-spread 12 \
  --max-component-age-seconds 1.0 \
  --stale-order-seconds 0.5 \
  --min-trade-cooldown-seconds 0.75 \
  --process-interval-seconds 0.25 \
  --status-interval-seconds 5.0 \
  --log-dir logs/etf-o-triangle-bproxy-live-$(date +%Y%m%d-%H%M%S)
```

## Known Limitations
- `full_triangle` is still 5-leg entry and can remain spread-heavy.
- `b_proxy` reduces leg count but introduces proxy risk (`B` standing in for `ETF-A-C` execution).
- If options fill quality degrades, basis can stay open longer than expected.
- Best evaluated in isolated runs; multi-bot runs can contaminate cancel/fill statistics.
