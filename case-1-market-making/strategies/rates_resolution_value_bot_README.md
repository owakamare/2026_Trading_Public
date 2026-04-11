# Rates Resolution Value Bot

## Motivation

This strategy targets a different inefficiency from `rates_news_micro_bot`.

`rates_news_micro_bot` is a short-horizon event-reaction bot:

- it reacts right after CPI / FedSpeak,
- trades mainly `R_HIKE` vs `R_CUT`,
- and exits quickly.

This bot is an always-on **probability-vs-price** strategy:

- it continuously estimates likely terminal resolution for `R_CUT`, `R_HOLD`, and `R_HIKE`,
- compares those fair values to live contract prices,
- and trades whichever legs look mispriced.

Why we believe this exists:

- from [prediction_market_resolution_first_principles.md](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/logs/research-20260404/prediction_market_resolution_first_principles.md):
  - `corr(fed_net_score, winner_sign) = 0.496`
  - `corr(cpi_surprise_bps_sum, winner_sign) = 0.534`
  - simple pressure model reached `69.2%` in-sample accuracy and `53.8%` leave-one-out accuracy across `26` resolution intervals.
- the three rates contracts can also become internally inconsistent:
  - if `R_CUT + R_HOLD + R_HIKE` is materially away from `1000`, there is basket-style mispricing even without a fresh headline.

Why this is useful relative to existing bots:

- it can trade `R_HOLD`, which `rates_news_micro_bot` ignores,
- it can keep trading after the initial news impulse is gone,
- and in quiet periods it can still act on basket mispricing instead of waiting for the next event.

## Signal Definition

The bot maintains a decayed macro state:

- CPI surprise state:
  - `cpi_state_bps(t) = sum surprise_bps_j * exp(-(t - t_j) / tau_cpi)`
- FedSpeak state:
  - `fed_state(t) = sum score_j * exp(-(t - t_j) / tau_fed)`

Pressure:

- `pressure = fed_weight * fed_state + cpi_weight * cpi_state_bps`
- pressure is clipped to avoid overconfidence.

Model probabilities:

- start from empirical base rates (`CUT/HOLD/HIKE` frequency from the research sample),
- tilt `CUT` down / `HIKE` up as pressure becomes more hawkish,
- penalize `HOLD` as `|pressure|` grows.

The bot then blends:

- model probabilities,
- with normalized market probabilities (`mid / sum(mids)`),
- using a signal-strength-dependent model weight.

So:

- with weak macro state: it mostly anchors to the market and mainly sees basket mispricing,
- with strong macro state: it leans harder on the macro model.

Per-leg fair value and edge:

- `fair_i = 1000 * p_i`
- `edge_i = fair_i - mid_i`

Position sizing is edge-based with hysteresis:

- enter when `|edge_i| >= entry_edge_ticks`,
- keep/reduce until `|edge_i| < exit_edge_ticks`,
- add units every `edge_per_extra_unit`.

Litmus / falsification switch:

- `--invert-trade-direction` makes the bot take the exact opposite side of its normal recommendation while keeping the same signal stack, thresholds, and risk controls.
- This is useful for checking whether the measured edge is genuinely directional or mostly noise / execution artifact.

## Execution / Thesis

- Three independent single-symbol executors on:
  - `R_CUT`
  - `R_HOLD`
  - `R_HIKE`
- Taker-style execution using the shared action engine.
- Target inventory is recalculated continuously from fair value minus price.
- Gross exposure is capped with `max_gross_units`.

This means the bot can trade three different effects:

1. Fresh macro repricing after CPI / FedSpeak.
2. Post-event drift when the market keeps adjusting after the impulse.
3. Basket / cross-leg inconsistency when the three contracts are not coherent.

## Risk Controls

- Per-leg cap: `--max-units`
- Gross cap across all three legs: `--max-gross-units`
- Spread gates:
  - `--max-cut-spread`
  - `--max-hold-spread`
  - `--max-hike-spread`
- Freshness gate:
  - `--max-component-age-seconds`
- Stale-order / pacing:
  - `--stale-order-seconds`
  - `--min-trade-cooldown-seconds`
- Position management:
  - `--entry-edge-ticks`
  - `--exit-edge-ticks`
  - `--edge-per-extra-unit`
- Exit controls:
  - `--adverse-move-ticks`
  - `--take-profit-ticks`
  - score-aware hold envelope via:
    - `--base-hold-seconds`
    - `--hold-seconds-per-entry-edge`
    - `--max-hold-seconds`
- Resolution safety:
  - `--resolution-flatten`
  - `--resolution-cooldown-seconds`

## Tuning Guidance

Tune in this order:

1. `--entry-edge-ticks`, `--exit-edge-ticks`
   - higher means fewer but cleaner trades.
2. `--max-model-weight`, `--signal-strength-at-max-model-weight`
   - controls how aggressively we trust the macro model instead of the market.
3. `--cpi-weight`, `--fed-weight`, `--pressure-scale`, `--hold-abs-pressure-weight`
   - changes the mapping from macro state to `CUT/HOLD/HIKE` probabilities.
4. `--max-gross-units`, `--max-units`, `--edge-per-extra-unit`
   - controls elasticity and inventory risk.
5. exit controls
   - `--adverse-move-ticks`, `--take-profit-ticks`, `--max-hold-seconds`
   - controls how much mark-to-market pain we tolerate before giving up.

How to think about the market-anchor blend:

- smaller `max_model_weight`:
  - more conservative,
  - mostly basket / relative-value behavior.
- larger `max_model_weight`:
  - more conviction,
  - more willing to disagree with the live market after news.

How to use the inversion switch:

- normal run:
  - tests whether the thesis makes money.
- inverted run:
  - tests whether the thesis sign is wrong or whether we are mostly harvesting noise.
- If the inverted version performs similarly or better over repeated runs, that is a warning sign that the model is not yet capturing true directional resolution edge.

## Baseline Run

From `case-1-market-making/`:

```bash
python strategies/rates_resolution_value_bot.py \
  --duration 900 \
  --order-size 1 \
  --max-units 10 \
  --max-gross-units 4 \
  --force-market-orders \
  --cpi-min-surprise 0.0002 \
  --cpi-weight 0.10 \
  --cpi-decay-seconds 240 \
  --fedspeak-min-abs-score 20 \
  --fed-weight 1.0 \
  --fed-decay-seconds 180 \
  --fedspeak-use-template-scores \
  --fedspeak-score-map-path research/artifacts/fedspeak_template_score_map.json \
  --base-prob-cut 0.2692307692 \
  --base-prob-hold 0.3076923077 \
  --base-prob-hike 0.4230769231 \
  --pressure-scale 0.35 \
  --hold-abs-pressure-weight 1.25 \
  --pressure-clip 12.0 \
  --base-model-weight 0.0 \
  --max-model-weight 0.80 \
  --signal-strength-at-max-model-weight 12.0 \
  --entry-edge-ticks 18.0 \
  --exit-edge-ticks 8.0 \
  --edge-per-extra-unit 12.0 \
  --min-hold-seconds 3.0 \
  --base-hold-seconds 25.0 \
  --hold-seconds-per-entry-edge 0.60 \
  --hold-edge-cap 40.0 \
  --max-hold-seconds 120.0 \
  --adverse-move-ticks 35.0 \
  --take-profit-ticks 45.0 \
  --max-cut-spread 14 \
  --max-hold-spread 14 \
  --max-hike-spread 14 \
  --max-component-age-seconds 1.0 \
  --stale-order-seconds 0.75 \
  --min-trade-cooldown-seconds 1.0 \
  --resolution-flatten \
  --resolution-cooldown-seconds 60 \
  --refresh-interval-seconds 0.25 \
  --status-interval-seconds 5.0 \
  --log-dir logs/rates-resolution-value-live-$(date +%Y%m%d-%H%M%S)
```

## Known Limitations

- This bot trades the same account and the same rate symbols as `rates_news_micro_bot`, so it should not be run live alongside other bots trading `R_CUT`, `R_HOLD`, or `R_HIKE` on the same account.
- The resolution model is still small-sample and only lightly calibrated; it is best treated as an informed first version, not a finished forecaster.
- Decayed CPI / FedSpeak state is a simplification; it does not yet use richer regime logic, confidence calibration, or market micro features beyond spreads and mids.



python strategies/rates_news_micro_bot.py   --duration 900   --order-size 2   --max-units 30   --signal-strength-per-extra-unit 0.5   --cpi-min-surprise 0.0002   --force-market-orders   --cpi-strength-scale 10000   --fedspeak-min-abs-score 20   --fedspeak-use-template-scores   --fedspeak-score-map-path research/artifacts/fedspeak_template_score_map.json   --fedspeak-proportional-sizing   --fedspeak-score-at-max-units 80   --signal-window-seconds 2.0   --min-hold-seconds 0.40   --base-hold-seconds 0.90   --max-hold-seconds 3.5   --adverse-move-ticks 8.0   --take-profit-ticks 20.0   --max-hike-spread 14   --max-cut-spread 14   --max-component-age-seconds 1.0   --stale-order-seconds 0.75   --min-trade-cooldown-seconds 0.2   --resolution-flatten   --resolution-cooldown-seconds 60   --refresh-interval-seconds 0.20   --status-interval-seconds 5.0   --log-dir logs/rates-news-micro-live-$(date +%Y%m%d-%H%M%S)


