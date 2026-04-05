# General Hparams Intuitions

This note captures cross-strategy intuition for knobs that appear in multiple bots (`rates_news_micro`, `rates_led_c`, `etf_basket_rv`, `parity_err_k1050`).

## Position Sizing Knobs

### `--max-units` / `--max-position`

- Hard risk cap; not an expected trade size.
- Raising it mainly changes tail behavior (both upside and drawdown), especially during high-conviction signals.
- If your mapping logic never reaches high sizes, increasing the cap does little.

### `--order-size`

- Controls how quickly the strategy can move to target position (inventory ramp speed).
- Larger values reduce time-to-target but can worsen slippage/impact and increase legging risk in multi-leg bots.

## Exit Shape Knobs

### `--take-profit-ticks`

- Higher values: wider winners, fewer quick profit exits, longer winner holds, larger PnL variance.
- Lower values: more frequent profit-taking, shorter holds, more “scalping-like” profile.

### `--adverse-move-ticks`

- Lower values: tighter stop, lower left-tail per trade, but more stop-outs/noise exits.
- Higher values: fewer stop-outs but larger loss tails when wrong.

### `--max-hold-seconds` (and hold-slope knobs)

- Lower cap tightens reaction speed and reduces stale exposure.
- Higher cap can capture slower reversion/propagation but risks drift and event-regime contamination.

## Data Quality / Execution Gating

### `--max-component-age-seconds`

- Freshness requirement for input books.
- Lower values improve signal validity and reduce stale-book entries; trade count usually drops.
- Higher values raise participation but increase stale/desync risk.

### Spread gates (`--max-*-spread`, `--max-total-spread`)

- Tighter gates filter poor liquidity and reduce execution drag.
- Too tight can remove too much opportunity and create under-trading.

### `--stale-order-seconds`

- Lower values: cancel/replace quickly; better adaptability but higher cancel traffic.
- Higher values: fewer cancels but greater chance of stale resting orders.

### `--min-trade-cooldown-seconds`

- Lower values increase aggressiveness and turnover.
- Higher values suppress overtrading and reduce self-churn.

## Practical Tuning Pattern

1. First, set risk envelope (`max-units`/`max-position`, stop/take-profit, hold cap).
2. Second, set data/exec quality gates (`max_component_age`, spread gates, stale-order).
3. Third, tune aggressiveness (`order-size`, cooldown, signal-to-size mapping).

If performance worsens after a size increase, suspect execution quality first (spread, freshness, stale orders), not signal quality.
