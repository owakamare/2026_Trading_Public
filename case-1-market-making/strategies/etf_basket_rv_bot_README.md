# ETF Basket Residual Bot

This document explains why `etf_basket_rv_bot.py` exists, what edge it targets, and how to tune it safely.

## Motivation

The strongest alpha-lab result was a short-horizon mean-reversion signal:

- Signal: `ETF - (a + wA*A + wB*B + wC*C)`
- Interpretation: when ETF deviates from the basket-implied fair value, it often reverts over the next few seconds.
- Empirical behavior observed in our logs: negative signal/forward-return correlation, good hit rate, and robust out-of-sample IR.
This makes the setup attractive for a simple taker bot:

- Execution instrument: `ETF` only.
- Signal inputs: `A/B/C` mids.
- Trade style: short-horizon contrarian reversion.

## Research Notebook

For a full step-by-step motivation from raw logs to bot parameters, use:

- [etf_basket_strategy_motivation.ipynb](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/notebooks/etf_basket_strategy_motivation.ipynb)

It walks through:

- data coverage and synchronization,
- train/test basket fit (`ETF ~ A + B + C`),
- residual diagnostics and horizon tests,
- monotonicity checks,
- and mapping observed residual scale into initial bot thresholds.

## Strategy Intuition

`A`, `B`, and `C` are the fundamental basket anchors. ETF can temporarily lag or overshoot due to flow, queue effects, and stale quotes. The bot enters only when deviation is large enough and exits when residual normalizes or risk limits trigger.

## Signal Definition

At each decision step:

- `fair_etf = intercept + wA*A_mid + wB*B_mid + wC*C_mid`
- `residual = ETF_mid - fair_etf`
- If `residual <= -entry_residual_abs`: buy ETF.
- If `residual >= +entry_residual_abs`: sell ETF.

Position exits on residual closure, adverse move, take-profit, or hold timeout.

Optional hybrid gate (new):

- `to_edge = ETF_bid - (A_ask + B_ask + C_ask) - conversion_fee_ticks`
- `from_edge = (A_bid + B_bid + C_bid) - ETF_ask - conversion_fee_ticks`
- If `--require-conversion-edge` is enabled:
  - Long ETF entries additionally require `from_edge >= min_conversion_edge`.
  - Short ETF entries additionally require `to_edge >= min_conversion_edge`.

This keeps only residual trades that are also supported by executable ETF create/redeem economics.

## Why This Implementation Is Practical

- Uses the same modern interface as `rates_led_c_bot.py` for easier operations and debugging.
- Uses `SingleSymbolTakerExecutor`, so order life cycle, stale-order cleanup, cooldowns, and fill bookkeeping are consistent with the rates bot.
- Uses freshness and spread filters to reduce false positives from stale basket components or bad ETF microstructure.
- Uses defensive exits designed for adverse-selection-heavy environments.

## Risk Controls

Core controls built in:

- Position cap: `--max-position`
- Spread filter: `--max-etf-spread`
- Component freshness gate: `--max-component-age-seconds`
- Optional conversion-edge gate: `--require-conversion-edge`, `--min-conversion-edge`, `--conversion-fee-ticks`
- Trade cooldown: `--min-trade-cooldown-seconds`
- Stale order cancellation: `--stale-order-seconds`
- Residual close exit (`--exit-residual-abs`)
- Adverse stop exit (`--adverse-move-ticks`)
- Take-profit exit (`--take-profit-ticks`)
- Lag-scaled hold limit (`--base-hold-seconds`, `--hold-seconds-per-entry-residual`, `--max-hold-seconds`)

News handling:

- Brief global cooldown after news (`--news-cooldown-seconds`)
- Longer cooldown after earnings (`--earnings-cooldown-seconds`)

Execution option:

- `--force-market-orders`: send true market orders instead of aggressive limit orders at the touch.

This is worth testing when the main pathology is that exit orders are not filling fast enough and we care more about flattening than about a few ticks of price protection.

## Tuning Guidance

Practical order of operations:

1. Calibrate signal sensitivity first (`entry/exit residual`).
2. Calibrate execution protection (`max spread`, cooldowns, stale timeout).
3. Calibrate exits (`adverse stop`, `take profit`, hold profile).
4. Increase risk only after stability is proven (`max-position`, then maybe `order-size`).

If the bot is overtrading with noisy PnL:

- Increase `--entry-residual-abs`
- Tighten `--max-etf-spread`
- Tighten freshness (`--max-component-age-seconds`)
- Enable `--require-conversion-edge` and raise `--min-conversion-edge`

If the bot misses too many opportunities:

- Decrease `--entry-residual-abs` slightly
- Relax spread/freshness filters carefully

If PnL shows many small losses with occasional wins:

- Tighten `--adverse-move-ticks`
- Reduce `--max-hold-seconds`
- Increase `--min-trade-cooldown-seconds`

## Position Sizing

The bot can now scale size with signal strength instead of always trading a single lot.

Two knobs matter:

- `--max-position N`: absolute inventory cap enforced by the executor.
- `--entry-size-intercept K`: base units for the first entry at threshold.
- `--entry-residual-per-extra-unit X`: how much additional absolute residual is needed to earn one more unit of ETF size.

Interpretation:

- If `entry_residual_abs = 12`, `entry_size_intercept = 3`, and `entry_residual_per_extra_unit = 10`,
- then a residual of about `12` trades `3` units,
- a residual of about `22` can trade `4` units,
- a residual of about `32` can trade `5` units,
- and so on, clipped by `--max-position`.

Yes, max position is still a bot parameter:

- CLI: `--max-position N`
- Example: `--max-position 3`

This controls absolute inventory limit enforced by the executor.

If you want scaling, you generally want:

- `--max-position > 1`
- `--entry-size-intercept > 1` if you want bigger initial clips
- and a positive `--entry-residual-per-extra-unit`

## How To Think About ETF Scaling

Why I like the scaled ETF profile:

- `max-position 3`: lets the bot press stronger residual dislocations, but still keeps the inventory bounded.
- `entry-residual-abs 14.0`: the first unit still requires a meaningful dislocation, not just a tiny wobble.
- `entry-residual-per-extra-unit 10.0`: each extra unit has to be earned by another substantial chunk of residual.
- `exit-residual-abs 4.0`: once the residual mostly closes, we stop trying to squeeze the last few ticks.
- `adverse-move-ticks 5.0` and `take-profit-ticks 12.0`: quick enough to respect microstructure risk, but not so tight that we panic out of every trade.

Practical interpretation with:

- `entry_residual_abs = 14.0`
- `entry_size_intercept = 3`
- `entry_residual_per_extra_unit = 10.0`
- `max_position = 30`

is roughly:

- residual around `14` -> `3` units,
- residual around `24` -> `4` units,
- residual around `34` -> `5` units,

all clipped by `--max-position`.

So the scaling rule is:

- the intercept units say “this looks meaningfully cheap/rich and we want an initial clip right away,”
- additional units say “this dislocation is large enough that we are willing to commit more inventory.”

That is a much healthier way to scale than simply increasing `order-size` everywhere, because it ties risk to signal strength instead of making every trade uniformly bigger. In this bot, `entry-size-intercept` plus residual scaling are the primary entry-size controls.

## Run

From `case-1-market-making/`:

```bash
python strategies/etf_basket_rv_bot.py \
  --duration 900 \
  --max-position 1 \
  --log-dir logs/etf-basket-rv-live-$(date +%Y%m%d-%H%M%S)
```

With explicit fitted coefficients:

```bash
python strategies/etf_basket_rv_bot.py \
  --duration 900 \
  --basket-intercept 37.04 \
  --basket-weight-a 0.992 \
  --basket-weight-b 1.041 \
  --basket-weight-c 0.933 \
  --entry-residual-abs 12.0 \
  --entry-residual-per-extra-unit 10.0 \
  --exit-residual-abs 3.0 \
  --max-position 5 \
  --log-dir logs/etf-basket-rv-live-$(date +%Y%m%d-%H%M%S)
```

Recommended scaled starting profile:

```bash
python strategies/etf_basket_rv_bot.py \
  --duration 900 \
  --order-size 3 \
  --max-position 30 \
  --entry-size-intercept 3 \
  --require-conversion-edge \
  --min-conversion-edge 0.0 \
  --conversion-fee-ticks 5.0 \
  --basket-intercept 37.04 \
  --basket-weight-a 0.992 \
  --basket-weight-b 1.041 \
  --basket-weight-c 0.933 \
  --entry-residual-abs 14.0 \
  --entry-residual-per-extra-unit 10.0 \
  --exit-residual-abs 4.0 \
  --min-hold-seconds 0.75 \
  --base-hold-seconds 1.75 \
  --hold-seconds-per-entry-residual 0.18 \
  --hold-residual-cap 40.0 \
  --max-hold-seconds 6.5 \
  --adverse-move-ticks 10.0 \
  --take-profit-ticks 12.0 \
  --min-trade-cooldown-seconds 0.75 \
  --max-etf-spread 10 \
  --max-component-age-seconds 1.25 \
  --news-cooldown-seconds 2.0 \
  --earnings-cooldown-seconds 6.0 \
  --stale-order-seconds 0.75 \
  --refresh-interval-seconds 0.5 \
  --status-interval-seconds 5.0 \
  --log-dir logs/etf-basket-rv-live-$(date +%Y%m%d-%H%M%S)
```

## Visualizing Run Distributions

From `case-1-market-making/`, generate a distribution dashboard and summary JSON for any ETF run:

```bash
python tools/plot_etf_run_distributions.py \
  --log-dir logs/etf-basket-rv-live-20260403-150833
```

By default this writes:

- `logs/<run-dir>/distribution_dashboard.png`
- `logs/<run-dir>/distribution_summary.json`

Optional output override:

```bash
python tools/plot_etf_run_distributions.py \
  --log-dir logs/etf-basket-rv-live-20260403-150833 \
  --out-png logs/etf-basket-rv-live-20260403-150833/my_dashboard.png \
  --out-summary logs/etf-basket-rv-live-20260403-150833/my_summary.json
```

## Known Limitations

- ETF-only execution means no live hedge legs in `A/B/C`.
- Coefficients are regime-dependent and may drift intraday.
- Very short-horizon edges are sensitive to latency and queue state.

Treat this bot as a robust baseline for residual alpha, then iterate using fresh logs and periodic coefficient refits.
