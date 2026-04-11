# Pre-Resolution Sweep Bot

## Motivation

The market simulation contains a structural anomaly heavily favoring one interest rate outcome right before the market resolves at the end of the session. Exhaustive scanning of historical logs reveals that at roughly 60 seconds prior to resolution (which equates to `tick: 3750` on the simulation tick counter), the highest-bidded interest rate symbol (`R_HIKE`, `R_CUT`, or `R_HOLD`) predicts the actual resolved winner with exactly 100% accuracy.

Instead of guessing wall-clock duration to time this sweep (since session length varies), we can intercept the simulation `tick` property from scheduled news updates and explicitly sweep the target exactly 300 ticks (60s) before the `4050` resolution boundary.


## Signal Definition

The signal is entirely based on two deterministic constraints:
1. **Tick Time**: Wait until `bot_handle_news` receives a `news.tick >= 3750`.
2. **Probability Max**: Read the order book via `_top_of_book`. The symbol among `[R_HIKE, R_CUT, R_HOLD]` with the highest `best_bid_px` is immediately identified as the "implied winner".

## Execution / Thesis

- **Thesis**: The final state of the rate futures cleanly reflects all fundamental economic data prior to the decision. Due to informational lag or structural rules, price efficiently prices the winner but leaves liquidity that can be reliably swept without risk of the outcome changing.
- **Execution**: The bot runs passively for most of the session. Once `tick >= sweep_tick`, it enters sweep mode and repeatedly submits aggressive buys in clips (`--order-size`) for the inferred winner symbol. By default it uses marketable limit buys capped below 1000 (`--max-limit-price 999`) and can fallback to market orders if no valid ask is available.

## Risk Controls

- `max_position`: The bot prevents buying more than the default configured limit per symbol logic (defaults to 100).
- `max_sweep_orders`: Hard cap on submitted sweep orders per run (default `20`).
- Trigger + completion semaphores: prevent runaway resubmission loops.
- Optional pre-sweep cancel to avoid accidental over-buying or stranded orders consuming margin.

## Tuning Guidance

- `--sweep-tick`: Adjust the timing of the entry. Default is `3750` (300 ticks or 60 seconds before resolution at 4050). If liquidity at `3750` becomes thin as competition increases, moving this strictly lower (e.g. `3600`) gives earlier priority but slightly increased tail-risk of the implied probability altering.
- `--max-position`: Scale linearly with the allowed interest rate position maximum bounds.

## Baseline Run

```bash
python strategies/legacy_strategies/pre_resolution_sweep_bot.py \
  --duration 900 \
  --order-size 10 \
  --max-position 300 \
  --max-sweep-orders 30 \
  --sweep-tick 3750 \
  --max-limit-price 999 \
  --log-dir logs/pre-sweep-live-$(date +%Y%m%d-%H%M%S)
```

## Known Limitations

- **News frequency dependency**: This model intercepts the simulation progress via `news.tick`. If the exchange stops broadcasting scheduled news late in the session, the tick update may stall or arrive after `4050`, resulting in a missed sweep.
- **Liquidity Depletion**: As other bots spot this structural anomaly, the book overhead may empty entirely at `T-60s`.
