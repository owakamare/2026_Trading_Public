# A News Template Micro Bot

## Motivation

This strategy targets short-horizon price reaction in `A` after unstructured company `News` headlines.

Evidence from [news_earnings_modeling_first_principles.md](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/logs/research-20260404/news_earnings_modeling_first_principles.md) and [news_earnings_first_principles_metrics.json](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/logs/research-20260404/news_earnings_first_principles_metrics.json):

- Company `News` templates are repeated and stable:
  - substantial logs: `36` unique templates over `96` events.
  - templates with repeated samples show strong sign consistency:
    - `n>=2`: `27/27` templates have >=80% consistent 2s sign.
    - `n>=3`: `19/19`.
    - `n>=4`: `11/11`.
- `News` events are `A`-specific in the data (`96/96` mention `A`).
- Company news is not huge in count vs CPI/FedSpeak, but each event can move `A` meaningfully:
  - mean `|ΔA@2s| ≈ 16.5` ticks in substantial logs.

Why this complements current bots:

- It is orthogonal to rates-tilt and parity signals.
- It captures template-specific reaction structure that generic sentiment often misses.

## Signal Definition

Signal source hierarchy:

1. Template map (preferred)
   - exact `content` lookup in `company_news_template_map.json`.
   - learned score is shrinkage-regularized:
     - `score = mean_delta * n / (n + K)`.
2. Keyword fallback (optional)
   - `score = #positive_tokens - #negative_tokens`.
   - used only when template is unseen (by default).

Direction:

- `score > 0` -> long `A`
- `score < 0` -> short `A`

Template quality gates:

- `n >= --template-min-samples`
- `directional_hit_rate >= --template-min-hit-rate`
- `|score| >= --template-min-abs-score`

Trade-all mode:

- `--template-trade-all-signals` bypasses template quality gates and trades every non-zero learned template score.
- with `--template-proportional-sizing`, trade-all mode now anchors from `0` (not `--template-min-abs-score`), so very small non-zero template scores still map to at least 1 unit.

Overlap guard:

- skip company-news signal if near CPI/FedSpeak/Earnings within configured windows.

## Execution / Thesis

- Single-symbol taker on `A` using the same modern runtime/executor pattern as the newer bots.
- Position target is driven by signal sign + sizing rule.
- Sizing:
  - proportional sizing for template signals (optional), anchored by `--template-score-at-max-units`,
  - step-size sizing fallback via `--signal-strength-per-extra-unit`.
- `--initial-size` is the execution clip size used by the shared taker executor (not the signal target position itself).
- Fast-horizon strategy:
  - signal active for `--signal-window-seconds`,
  - exits by adverse / take-profit / time-stop.
  - time-stop uses score-aware hold timing, including a score-proportional max-hold envelope.

## Risk Controls

- Position cap: `--max-units`
- Spread gate: `--max-symbol-spread`
- Freshness gate: `--max-component-age-seconds`
- Entry/exit pacing:
  - `--stale-order-seconds`
  - `--min-trade-cooldown-seconds`
- Exit controls:
  - `--min-hold-seconds`
  - `--max-hold-seconds`
  - `--adverse-move-ticks`
  - `--take-profit-ticks`
- Event overlap gates:
  - `--macro-overlap-block-seconds`
  - `--earnings-overlap-block-seconds`
- Resolution safety:
  - `--resolution-flatten`
  - `--resolution-cooldown-seconds`

## Tuning Guidance

Tune in this order:

1. `--template-min-samples`, `--template-min-hit-rate`, `--template-min-abs-score`
   - higher => cleaner but fewer template trades.
2. `--macro-overlap-block-seconds`, `--earnings-overlap-block-seconds`
   - larger => less contamination, lower frequency.
3. `--template-score-at-max-units`, `--max-units`
   - controls risk/size elasticity.
4. exit controls (`--adverse-move-ticks`, `--take-profit-ticks`, `--max-hold-seconds`)
   - controls stop aggressiveness vs winner capture.
5. score-aware hold envelope:
   - `--max-hold-seconds-per-entry-strength` and `--max-hold-seconds-cap`
   - lets strong templates hold longer while weak templates stay short.

## Build Artifact

Generate template map from logs:

```bash
python research/company_news_template_learner.py \
  --logs-root logs \
  --out-json research/artifacts/company_news_template_map.json \
  --horizon-seconds 2.0 \
  --overlap-window-seconds 2.0 \
  --shrinkage-k 5.0 \
  --min-clean-samples 2 \
  --min-log-size-mb 8.0 \
  --include-obs-logs
```

## Baseline Run

From `case-1-market-making/`:

```bash
python strategies/a_news_template_micro_bot.py \
  --duration 900 \
  --symbol A \
  --initial-size 2 \
  --max-units 6 \
  --force-market-orders \
  --use-template-scores \
  --template-score-map-path research/artifacts/company_news_template_map.json \
  --template-min-abs-score 3.0 \
  --template-min-samples 2 \
  --template-min-hit-rate 0.55 \
  --template-proportional-sizing \
  --template-score-at-max-units 35.0 \
  --use-keyword-fallback \
  --keyword-min-abs-score 1.0 \
  --macro-overlap-block-seconds 2.0 \
  --earnings-overlap-block-seconds 2.0 \
  --signal-window-seconds 2.0 \
  --min-hold-seconds 0.40 \
  --base-hold-seconds 0.90 \
  --max-hold-seconds 2.5 \
  --max-hold-seconds-per-entry-strength 0.15 \
  --max-hold-seconds-cap 5.0 \
  --adverse-move-ticks 10.0 \
  --take-profit-ticks 16.0 \
  --max-symbol-spread 20 \
  --max-component-age-seconds 1.0 \
  --stale-order-seconds 0.75 \
  --min-trade-cooldown-seconds 0.5 \
  --resolution-flatten \
  --resolution-cooldown-seconds 60 \
  --refresh-interval-seconds 0.20 \
  --status-interval-seconds 5.0 \
  --log-dir logs/a-news-template-micro-live-$(date +%Y%m%d-%H%M%S)
```

Aggressive all-signals variant:

```bash
python strategies/a_news_template_micro_bot.py \
  --duration 900 \
  --symbol A \
  --initial-size 3 \
  --max-units 20 \
  --force-market-orders \
  --use-template-scores \
  --template-score-map-path research/artifacts/company_news_template_map.json \
  --template-trade-all-signals \
  --template-proportional-sizing \
  --template-score-at-max-units 35.0 \
  --use-keyword-fallback \
  --keyword-min-abs-score 1.0 \
  --macro-overlap-block-seconds 2.0 \
  --earnings-overlap-block-seconds 2.0 \
  --signal-window-seconds 2.0 \
  --min-hold-seconds 0.40 \
  --base-hold-seconds 0.90 \
  --max-hold-seconds 2.5 \
  --max-hold-seconds-per-entry-strength 0.15 \
  --max-hold-seconds-cap 5.0 \
  --adverse-move-ticks 10.0 \
  --take-profit-ticks 16.0 \
  --max-symbol-spread 20 \
  --max-component-age-seconds 1.0 \
  --stale-order-seconds 0.75 \
  --min-trade-cooldown-seconds 0.5 \
  --resolution-flatten \
  --resolution-cooldown-seconds 60 \
  --refresh-interval-seconds 0.20 \
  --status-interval-seconds 5.0 \
  --log-dir logs/a-news-template-micro-live-$(date +%Y%m%d-%H%M%S)
```

## Known Limitations

- Company `News` sample size is still smaller than CPI/FedSpeak; low-sample templates need shrinkage and conservative sizing.
- Template semantics are simulator-regime dependent; map should be refreshed as logs evolve.
- Event clustering is common; overlap filters are required to avoid attribution leakage.
