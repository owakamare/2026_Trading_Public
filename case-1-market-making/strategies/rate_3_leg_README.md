# Rate 3 Leg

## Motivation

This strategy is an exploratory extension of `rates_news_micro_bot`. The current rates-news book is strongest on CPI and high-confidence FedSpeak, but it still expresses news as a forced `R_HIKE` versus `R_CUT` tilt. The research question behind this bot is whether some of our avoidable drawdown comes from forcing ambiguous events into a binary trade instead of letting uncertainty sit in `R_HOLD`.

Why we believe this is worth testing:

- from [prediction_market_resolution_first_principles.md](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/logs/research-20260404/prediction_market_resolution_first_principles.md), interval-level macro pressure has real directional signal:
  - `corr(fed_net_score, winner_sign) = 0.496`
  - `corr(cpi_surprise_bps_sum, winner_sign) = 0.534`
- from [news_resolution_viability.md](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/logs/research-20260404/news_resolution_viability.md), `R_HOLD` reacts quickly enough to be tradable rather than purely informational:
  - long-observation `R_HOLD` latency p50 `121.5ms`
  - all-logs `R_HOLD` latency p50 `141ms`

Why this is useful relative to existing bots:

- `rates_news_micro_bot` is still the cleanest pure `HIKE-CUT` impulse bot.
- `rates_resolution_value_bot` is a slower always-on probability-vs-price model.
- `rate_3_leg` sits in between:
  - still event-driven,
  - still short-horizon,
  - but uses an internal 3-state view so weak/conflicted events can become smaller, more `R_HOLD`-heavy expressions instead of forced binary tilt.

This bot should be treated as exploratory until we see fresh live logs.

## Signal Definition

On CPI and FedSpeak:

1. Build a signed event direction:
   - hawkish CPI / hawkish FedSpeak -> positive
   - dovish CPI / dovish FedSpeak -> negative
2. Convert event magnitude into a confidence score in `[0, 1]`.
3. Map that confidence into a 3-state probability vector:
   - neutral baseline:
     - `p_hold = neutral_hold_prob`
     - remaining mass split evenly between `CUT` and `HIKE`
   - strong hawkish event:
     - most probability on `R_HIKE`
     - some on `R_HOLD`
     - residual on `R_CUT`
   - strong dovish event:
     - symmetric version with `R_CUT` dominant
4. Blend neutral and directional probabilities:
   - low confidence -> more `R_HOLD`
   - high confidence -> more directional mass
5. Compare target probabilities to live normalized market probabilities:
   - `q_i = mid_i / (mid_cut + mid_hold + mid_hike)`
   - `edge_i = 1000 * (p_i - q_i)`

Sizing:

- first entry requires `max_i |edge_i| >= entry_edge_ticks`
- base size is `entry_size_intercept`
- extra units are added every `edge_per_extra_unit`
- desired positions are distributed across the three legs in proportion to signed edge
- gross exposure is capped by `max_gross_units`

In plain English: strong clear news still behaves directionally, but low-confidence news can resolve into a smaller, more centered position instead of an overconfident `HIKE-CUT` pair.

## Execution / Thesis

This is a three-leg taker-style event bot:

- `R_HIKE`
- `R_HOLD`
- `R_CUT`

Each leg uses the shared single-symbol action engine. The bot recalculates target inventory continuously while the signal is active, and if the signal expires while we still have inventory, it stops adding risk and only manages the open position set down toward flat.

The thesis is:

- strong news should still move the rates complex directionally,
- weak or mixed news should often compress toward `R_HOLD`,
- and a 3-state position model may reduce the bad habit of trading uncertain events too aggressively.

## Risk Controls

- Per-leg cap: `--max-units`
- Gross cap across all three legs: `--max-gross-units`
- Spread gates:
  - `--max-hike-spread`
  - `--max-hold-spread`
  - `--max-cut-spread`
- Freshness gate:
  - `--max-component-age-seconds`
- Order hygiene:
  - `--stale-order-seconds`
  - `--min-trade-cooldown-seconds`
- Signal throttling:
  - `--signal-window-seconds`
  - `--min-signal-replace-seconds`
- Exit controls:
  - `--exit-edge-ticks`
  - `--adverse-move-ticks`
  - `--take-profit-ticks`
  - `--min-hold-seconds`
  - `--base-hold-seconds`
  - `--hold-seconds-per-entry-edge`
  - `--max-hold-seconds`
- Resolution safety:
  - `--resolution-flatten`
  - `--resolution-cooldown-seconds`

## Tuning Guidance

Tune in this order:

1. `--neutral-hold-prob`, `--strong-direction-prob`, `--strong-hold-prob`
   - these control the actual 3-state shape
   - higher `neutral-hold-prob` means weak news becomes more centered / more selective
2. `--entry-edge-ticks`, `--exit-edge-ticks`
   - higher entry means fewer, cleaner trades
   - lower exit means positions stay on longer waiting for edge to fully compress
3. `--entry-size-intercept`, `--edge-per-extra-unit`, `--max-gross-units`
   - controls how elastic and concentrated the 3-leg book becomes
4. `--cpi-confidence-at-full`, `--fedspeak-confidence-at-full`
   - smaller values make the bot become directional faster
   - larger values keep more mass in `R_HOLD` for medium-strength events
5. exit controls
   - `--adverse-move-ticks`, `--take-profit-ticks`, `--max-hold-seconds`
   - tighten them if the book churns too much after news

How to think about the probability knobs:

- larger `neutral_hold_prob`:
  - more skepticism on weak signals
  - more no-trades / smaller positions
- larger `strong_direction_prob`:
  - more aggressive `HIKE` or `CUT` expression on strong events
- larger `strong_hold_prob`:
  - even strong events keep some center mass in `R_HOLD`
  - useful if we believe many headlines move the center more than the tails

## Baseline Run Command

From `case-1-market-making/`:

```bash
python strategies/rate_3_leg.py \
  --duration 900 \
  --order-size 1 \
  --max-units 4 \
  --max-gross-units 8 \
  --force-market-orders \
  --signal-window-seconds 2.0 \
  --min-signal-replace-seconds 0.15 \
  --cpi-min-surprise 0.0002 \
  --cpi-strength-scale 10000 \
  --cpi-confidence-at-full 12.0 \
  --fedspeak-min-abs-score 20 \
  --fedspeak-confidence-at-full 80.0 \
  --fedspeak-use-template-scores \
  --fedspeak-score-map-path research/artifacts/fedspeak_template_score_map.json \
  --neutral-hold-prob 0.60 \
  --strong-direction-prob 0.75 \
  --strong-hold-prob 0.20 \
  --entry-size-intercept 1 \
  --entry-edge-ticks 16.0 \
  --exit-edge-ticks 6.0 \
  --edge-per-extra-unit 10.0 \
  --min-hold-seconds 0.40 \
  --base-hold-seconds 1.00 \
  --hold-seconds-per-entry-edge 0.12 \
  --hold-edge-cap 30.0 \
  --max-hold-seconds 3.50 \
  --adverse-move-ticks 10.0 \
  --take-profit-ticks 16.0 \
  --max-hike-spread 14 \
  --max-hold-spread 14 \
  --max-cut-spread 14 \
  --max-component-age-seconds 1.0 \
  --stale-order-seconds 0.75 \
  --min-trade-cooldown-seconds 0.50 \
  --resolution-flatten \
  --resolution-cooldown-seconds 60 \
  --refresh-interval-seconds 0.20 \
  --status-interval-seconds 5.0 \
  --log-dir logs/rate-3-leg-live-$(date +%Y%m%d-%H%M%S)
```

## Known Limitations

- This is still a first research implementation, not a proven live workhorse.
- It trades the same account and the same rates symbols as `rates_news_micro_bot`, `rates_resolution_value_bot`, and other rates books, so do not run them live together unless we intentionally want overlapping exposure.
- The confidence mapping is hand-shaped rather than fully calibrated from held-out data.
- Three-leg execution is mechanically noisier than a simple `HIKE-CUT` pair, so the extra expressiveness may or may not survive live friction.
- If `R_HOLD` mostly helps as a filter rather than a tradable leg, the better long-run answer may be a hold-aware sizing layer on `rates_news_micro_bot` rather than a standalone 3-leg live book.
