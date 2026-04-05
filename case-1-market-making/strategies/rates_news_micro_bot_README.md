# Rates News Micro Bot

## Motivation

This strategy targets short-horizon price discovery right after macro news, especially in the rates prediction markets (`R_HIKE`, `R_CUT`).

Evidence from [news_resolution_viability.md](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/logs/research-20260404/news_resolution_viability.md):

- CPI surprise is strongly predictive for rates tilt at 2s:
  - obs: `corr=+0.948`, `hit_rate=0.946` (`n=37`)
  - all substantial logs: `corr=+0.839`, `hit_rate=0.901` (`n=213`)
- FedSpeak template score is also predictive:
  - obs: `corr=+0.803`, `hit_rate=0.833` (`n=36`)
  - all substantial logs: `corr=+0.637`, `hit_rate=0.775` (`n=182`)
- Text is highly templated (`11-12` unique FedSpeak strings), so a lightweight rule score is viable before heavy NLP.

### Why the FedSpeak Learner Is Defined This Way

The template learner in [fedspeak_template_score_learner.ipynb](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/notebooks/fedspeak_template_score_learner.ipynb) uses the most direct target for this bot’s trade objective:

1. For each exact FedSpeak template `τ`, collect all release timestamps where `content == τ`.
2. Compute the 2s rates-tilt response:
   - `delta_tilt_2s = (R_HIKE - R_CUT)_{t+2s} - (R_HIKE - R_CUT)_t`
3. Define the raw template score as the historical mean response:
   - `score_raw(τ) = E[delta_tilt_2s | template=τ]`
4. Apply small-sample regularization:
   - `score(τ) = score_raw(τ) * n_τ / (n_τ + K)`, with `K=5`
5. Save the template→score map to [fedspeak_template_score_map.json](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/research/artifacts/fedspeak_template_score_map.json).

Motivation for each step:

- We trade `R_HIKE` vs `R_CUT`, so learning directly on `delta(R_HIKE - R_CUT)` aligns the learner with executable PnL direction.
- A 2-second horizon matches the micro-reaction window this strategy targets.
- Per-template averages exploit the low template diversity and avoid unnecessary model complexity.
- Shrinkage reduces overfitting from rare templates while preserving strong frequent-template signals.

### Why Small-Sample Regularization Is Necessary

Without regularization, rare templates can get extreme scores from noise. If a phrase appears only a few times, its sample mean is high-variance and unstable out of sample.

Using

- `score(τ) = score_raw(τ) * n_τ / (n_τ + K)`

is equivalent to a simple empirical-Bayes style shrink toward zero:

- high `n_τ` => multiplier near `1`, so we trust data-rich templates,
- low `n_τ` => multiplier small, so noisy templates are pulled toward neutral.

Interpretation:

- `K` acts like prior pseudo-samples with mean `0` (no directional edge),
- with `K=5`, a template with `n=5` keeps only half of its raw score,
- a template with `n=25` keeps `25/30 = 83%` of its raw score.

This makes live behavior less jumpy and materially lowers overfit risk from infrequent phrases.

### Unlearned Mode: Why `#good - #bad` for Sentence Scoring

The unlearned fallback mode (used when template-map lookup is disabled or misses) scores text as:

- `score_keyword = (#hawkish_tokens) - (#dovish_tokens)`

Why this difference form is chosen:

- It gives a signed direction in one pass (positive = hawkish, negative = dovish).
- It is symmetric: adding one hawkish token offsets one dovish token.
- It is robust to mixed headlines that contain both hawkish and dovish language.
- It is low-latency and transparent, which is useful under event-time constraints.

Compared with counting only “good” tokens, the difference is better aligned with our trading decision, which is inherently relative (`R_HIKE` vs `R_CUT`) rather than one-sided sentiment.

Why this complements existing bots:

- It trades event timing directly in rates symbols, rather than relying on downstream lag in `C` or ETF residual mechanics.
- It adds a distinct event-driven alpha stream to the current parity/ETF/rates-lag stack.

## Signal Definition

The bot builds a directional signal on news:

1. CPI (`structured_subtype = cpi_print`)
   - `cpi_surprise = actual - forecast`
   - surprise > 0 => hawkish => long tilt (`+R_HIKE`, `-R_CUT`)
   - surprise < 0 => dovish => short tilt (`-R_HIKE`, `+R_CUT`)
2. FedSpeak (`unstructured`, `type = FedSpeak`)
   - learned mode: `score = score_map[exact_template]` (from the learner artifact)
   - fallback/unlearned mode: `score = #hawkish_tokens - #dovish_tokens`
   - score sign maps to same tilt direction
   - optional proportional sizing for FedSpeak signals only:
     - threshold basis: `--fedspeak-min-abs-score`
     - full-size anchor: `--fedspeak-score-at-max-units`

Signal is only actionable for a short time window (`--signal-window-seconds`).

## Execution / Thesis

- Primary instrument is the pair `R_HIKE` vs `R_CUT`.
- One synthetic unit is:
  - hawkish: `+1 R_HIKE, -1 R_CUT`
  - dovish: `-1 R_HIKE, +1 R_CUT`
- Position size can scale with signal strength (up to `--max-units`).

This is intentionally a short-hold micro strategy, not a long-horizon carry trade.

## Risk Controls

- Per-leg spread gates: `--max-hike-spread`, `--max-cut-spread`
- Freshness gate: `--max-component-age-seconds`
- Tight holding controls:
  - `--min-hold-seconds`
  - `--max-hold-seconds`
  - `--adverse-move-ticks`
  - `--take-profit-ticks`
- Execution controls:
  - `--stale-order-seconds`
  - `--min-trade-cooldown-seconds`
- Resolution safety:
  - on `market_resolved`, suspend new entries for cooldown (`--resolution-cooldown-seconds`)
  - note: `--resolution-flatten` is deprecated and now a no-op

## Tuning Guidance

Tune in this order:

1. `--cpi-min-surprise`, `--fedspeak-min-abs-score`
   - higher => fewer, cleaner entries
2. `--signal-window-seconds`
   - shorter => faster impulse only, lower exposure
3. `--max-hike-spread`, `--max-cut-spread`
   - tighter => less slippage, less fill rate
4. exit controls (`--adverse-move-ticks`, `--take-profit-ticks`, `--max-hold-seconds`)
   - adjust loss clipping vs upside capture
5. Signal learner + sizing controls (`--fedspeak-use-template-scores`, `--fedspeak-score-at-max-units`, `--fedspeak-proportional-sizing`)
   - controls whether FedSpeak uses learned template mapping and whether FedSpeak signals use proportional size mapping

## Elasticity

If you want higher volume with `max_units=10`, tune `--signal-strength-per-extra-unit` first, then `--cpi-strength-scale`.

Empirical CPI surprise distribution from substantial logs (`n_logs=22`, `n_events=213`):

- `|actual-forecast|` quantiles:
  - p50: `0.000552`
  - p70: `0.000760`
  - p80: `0.000984`
  - p90: `0.001218`
  - p95: `0.001482`
  - p99: `0.001630`
  - max: `0.001631`

Backtest Reality Check (execution-aware) with `max_units=10`, `cpi_min_surprise=0.0002`, `grid=0.5s`:

| dataset | config | fill model | final equity (ticks) | round trips | mean round-trip ticks | win rate |
|---|---|---|---:|---:|---:|---:|
| `obs-15min` | `scale=7000, per=1.5` | `touch (0.0)` | +1204 | 84 | 14.33 | 0.702 |
| `obs-15min` | `scale=7000, per=1.5` | `conservative (0.5)` | +1120 | 84 | 13.33 | 0.679 |
| `obs-15min` | `scale=10000, per=1.0` | `touch (0.0)` | +1191 | 88 | 13.53 | 0.682 |
| `obs-15min` | `scale=10000, per=1.0` | `conservative (0.5)` | +1103 | 88 | 12.53 | 0.659 |
| `obs-20260403-134150` | `scale=7000, per=1.5` | `touch (0.0)` | +333 | 40 | 8.32 | 0.500 |
| `obs-20260403-134150` | `scale=7000, per=1.5` | `conservative (0.5)` | +293 | 40 | 7.33 | 0.500 |
| `obs-20260403-134150` | `scale=10000, per=1.0` | `touch (0.0)` | +343 | 42 | 8.17 | 0.476 |
| `obs-20260403-134150` | `scale=10000, per=1.0` | `conservative (0.5)` | +301 | 42 | 7.17 | 0.476 |

Recommended starting point for elastic sizing:

- `--max-units 10`
- `--cpi-strength-scale 7000`
- `--signal-strength-per-extra-unit 1.5`

This keeps sizing elastic without immediate saturation at `10`, and gives expected observed-run PnL scale in the low-hundreds to low-thousands of ticks (not six figures).

Important: the old 2s no-slippage replay proxy is a signal upper bound, not expected live realized PnL.

## How Key Hparams Shape Trade Profile

### `--max-units 100`

- This is a hard cap, not a target. Realized size depends on signal-strength mapping.
- In CPI step-size mode, raising the cap only matters if the scaling rule can reach it.
- In FedSpeak proportional mode, this directly stretches size range:
  - strong templates can allocate much larger units,
  - PnL dispersion and drawdown tails both increase materially.
- Practical intuition: `max-units` mostly controls tail risk and tail upside, not median trade behavior.

### `--take-profit-ticks 14.0`

- Higher take-profit thresholds keep winners open longer and reduce quick profit exits.
- That usually means:
  - fewer take-profit exits,
  - longer median hold on winning trades,
  - larger winner variance (more “big wins” and more “gave back” paths).
- Lowering this value makes the strategy more “scalping-like” and typically compresses hold-time and PnL spread.

### `--max-component-age-seconds 1.0`

- This is a quote freshness gate on `R_HIKE` and `R_CUT` inputs before entry.
- Lower values:
  - reduce stale-quote entries,
  - improve signal integrity,
  - but can skip more trades during choppy feed conditions.
- Higher values increase participation but raise risk of acting on stale or desynced books.

For cross-strategy overlap intuition on shared knobs, see [general_hparams_intuitions.md](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/strategies/general_hparams_intuitions.md).

## Baseline Run

From `case-1-market-making/`:

```bash
python strategies/rates_news_micro_bot.py \
  --duration 900 \
  --order-size 1 \
  --max-units 100 \
  --force-market-orders \
  --cpi-min-surprise 0.0002 \
  --cpi-strength-scale 10000 \
  --fedspeak-min-abs-score 20 \
  --fedspeak-use-template-scores \
  --fedspeak-score-map-path research/artifacts/fedspeak_template_score_map.json \
  --fedspeak-proportional-sizing \
  --fedspeak-score-at-max-units 80 \
  --signal-window-seconds 2.0 \
  --min-hold-seconds 0.40 \
  --base-hold-seconds 0.90 \
  --max-hold-seconds 2.5 \
  --adverse-move-ticks 8.0 \
  --take-profit-ticks 14.0 \
  --max-hike-spread 14 \
  --max-cut-spread 14 \
  --max-component-age-seconds 1.0 \
  --stale-order-seconds 0.75 \
  --min-trade-cooldown-seconds 0.5 \
  --resolution-cooldown-seconds 60 \
  --refresh-interval-seconds 0.20 \
  --status-interval-seconds 5.0 \
  --log-dir logs/rates-news-micro-live-$(date +%Y%m%d-%H%M%S)
```

## Known Limitations

- FedSpeak signals are template-based; they do not model deeper language context beyond known phrase patterns.
- Multi-leg pairing can experience temporary leg imbalance in fast tape.
- Very late pre-resolution trades are usually low-edge because winner is often already obvious by then.
