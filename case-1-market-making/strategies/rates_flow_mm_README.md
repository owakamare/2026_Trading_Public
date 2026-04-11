# Rates Flow MM Bot

## Motivation

We want a true market-making strategy that can run with hard exchange limits from `risk.yaml` while staying defensive in a noisy, fast tape.

From our current observation data (`logs/obs-long-12h`), two empirical facts matter:

- Flow in rates does carry short-horizon information (`R_HIKE` flow-return corr around `-0.39` at `2s` from earlier sweep notes).
- Naive passive quoting at the touch is toxic in our current dataset:
  - `passive_rates_mm_study`: best `2s` mean markout is still negative (e.g. `R_HIKE` best around `-25.4` ticks, `R_CUT` best around `-35.9`, `R_HOLD` best around `-37.7`).
  - `passive_etf_mm_study`: best `2s` ETF markout is also negative (about `-6.1` ticks).

So this bot is intentionally a **guarded maker** rather than a pure spread-capture bot:

- quote less when flow is dangerous,
- skew quotes with inventory and cross-rates fair,
- and flatten quickly when inventory is on the wrong side of strong imbalance.

Relative to our taker bots, this gives us a complementary execution mode (passive-first) while keeping strict risk discipline.

## Signal Definition

For each configured rate symbol (`R_HIKE`, `R_CUT`, optionally `R_HOLD`):

- Compute rolling flow imbalance over `flow_window_seconds`:

`imbalance = (weighted_buy - weighted_sell) / (weighted_buy + weighted_sell)`

- Large trades are up-weighted (`large_trade_multiplier`, `large_trade_weight`).
- Build a blended fair:
  - local fair = current symbol mid,
  - implied fair from simplex = `1000 - mid(other_1) - mid(other_2)`,
  - blended with `fair_blend_weight`.

Quote-side eligibility is controlled by:

- fair edge (`min_fair_edge_ticks`),
- flow regime (`lean_imbalance_threshold`, `one_sided_imbalance_threshold`, `flow_mode`),
- inventory state (`inventory_soft_limit_frac`, `inventory_skew_per_unit`).

## Execution / Thesis

This is passive-first execution:

- Maintains at most one bid and one ask per symbol.
- Requotes only from a timed refresh loop (`refresh_interval_seconds`) with throttling (`min_requote_interval`).
- Cancels stale orders (`stale_order_seconds`) instead of over-churning.
- Uses one-sided quoting when imbalance is strong, to reduce adverse-side fills.

In the extreme adverse case (strong imbalance against held inventory), it force-flattens and temporarily suspends quoting for that symbol.

## Risk Controls

- Hard limits loaded from `risk.yaml` per symbol:
  - `max_order_size`
  - `max_absolute_position`
  - `max_open_orders`
  - `max_outstanding_volume`
- Requested `--order-size` and `--max-position` are clamped to hard limits.
- Spread and freshness gates:
  - `min_spread`, `max_spread`, `max_age_seconds`
- Inventory controls:
  - soft limit suppression,
  - inventory skewing,
  - risk-off flatten (`inventory_risk_off_imbalance`)
- Event controls:
  - suspend/flatten around news and resolution
- Lifecycle controls:
  - cancel on shutdown

## Tuning Guidance

Start with these knobs first:

- `flow_mode`:
  - `fade` is the thesis mode,
  - `follow` is a falsification mode if fade keeps getting run over.
- `one_sided_imbalance_threshold`:
  - lower = safer, less quoting under pressure.
- `min_fair_edge_ticks`:
  - higher = fewer trades, better expected edge per fill.
- `neutral_offset_ticks` and `lean_offset_ticks`:
  - larger offsets reduce fill rate and usually reduce toxicity.
- `inventory_risk_off_imbalance`:
  - lower = more aggressive defensive flattening.

If the bot is too quiet:

- lower `min_fair_edge_ticks`,
- reduce offsets,
- or trade only the most liquid symbols (`R_HIKE`, `R_CUT`).

If it is too toxic:

- raise offsets,
- raise `one_sided_imbalance_threshold` aggressiveness (or lower threshold to suppress earlier),
- tighten spread/freshness gates,
- reduce `max-position`.

## Baseline Run

```bash
python strategies/rates_flow_mm.py \
  --duration 900 \
  --symbols R_HIKE R_CUT \
  --risk-path ../risk.yaml \
  --order-size 5 \
  --max-position 20 \
  --flow-mode fade \
  --flow-window-seconds 2.0 \
  --min-flow-volume 40 \
  --large-trade-multiplier 2.0 \
  --large-trade-weight 3.0 \
  --lean-imbalance-threshold 0.30 \
  --one-sided-imbalance-threshold 0.60 \
  --fair-blend-weight 0.35 \
  --min-fair-edge-ticks 2.0 \
  --neutral-offset-ticks 1 \
  --lean-offset-ticks 3 \
  --min-spread 2 \
  --max-spread 14 \
  --max-age-seconds 1.0 \
  --inventory-skew-per-unit 0.20 \
  --inventory-soft-limit-frac 0.70 \
  --inventory-risk-off-imbalance 0.85 \
  --inventory-risk-off-cooldown-seconds 2.0 \
  --stale-order-seconds 1.25 \
  --min-requote-interval 0.35 \
  --refresh-interval-seconds 0.20 \
  --status-interval-seconds 5.0 \
  --flatten-on-news \
  --flatten-on-resolution \
  --flatten-on-shutdown \
  --log-dir logs/rates-flow-mm-live-$(date +%Y%m%d-%H%M%S)
```

## Known Limitations

- Current passive-fill studies are still negative at touch; this bot is defensive but not yet proven positive live.
- Flow sign quality can degrade in extremely fast/fragmented updates.
- `R_HOLD` can be thin; quoting it may increase stale/selection risk.
- This is execution-alpha sensitive; small microstructure changes can invalidate settings quickly.
