# ETF Basket MM

## Motivation

This strategy is a passive extension of the ETF basket work we already trust.

We already know two things from earlier research:

- ETF has a real short-horizon residual signal versus basket fair value:
  - `ETF - (a + wA*A + wB*B + wC*C)` was the strongest alpha-lab result and powered `etf_basket_rv_bot`.
- Structural ETF-vs-components dislocations are common:
  - from [etf_swap_arb_README.md](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/strategies/etf_swap_arb_README.md), a profitable ETF-vs-components arbitrage existed on about `35.2%` of snapshots with mean gross edge about `8.7` ticks.

That suggests a natural market-making thesis:

- use `A/B/C` as a live fair-value anchor for ETF,
- quote passively only when the touch is favorable relative to that fair,
- lean or suppress one side when ETF is obviously rich/cheap,
- and use inventory skew plus hard risk caps to stop the bot from turning into an accidental directional bet.

This bot also reads the hard limits directly from `risk.yaml`, so if the competition updates absolute caps, the strategy inherits them automatically instead of quietly drifting out of compliance.

## Signal Definition

The fair value anchor is:

- `fair_etf = intercept + wA*A_mid + wB*B_mid + wC*C_mid`

The bot computes:

- `residual = ETF_mid - fair_etf`
- `adjusted_fair = fair_etf - inventory_skew_per_unit * ETF_position`
- `bid_edge = adjusted_fair - ETF_bid`
- `ask_edge = ETF_ask - adjusted_fair`

Interpretation:

- large positive `bid_edge` means joining the bid is favorable,
- large positive `ask_edge` means joining the ask is favorable.

Quoting logic:

- if both sides have enough edge and residual is near fair, quote both sides,
- if ETF is materially cheap, suppress the ask and lean bid-side only,
- if ETF is materially rich, suppress the bid and lean ask-side only,
- if current inventory disagrees strongly with fair, cancel passive quotes and cross out of risk.

## Execution / Thesis

This is an ETF-only passive market maker:

- it quotes `ETF`,
- but prices those quotes off live `A/B/C` mids,
- and refreshes only on a throttled timer, not on every book callback.

Why this execution style matches the thesis:

- the external fair value comes from the basket,
- the realized edge comes from spread capture plus reversion toward fair,
- and throttled quote replacement avoids the cancel/repost thrash that showed up in earlier maker experiments.

The bot is intentionally not trying to atomically hedge every fill with components. Instead, it keeps ETF inventory bounded and uses fair-driven one-sided quoting plus explicit risk-off flattening to manage inventory.

## Risk Controls

- Hard caps loaded from `risk.yaml`:
  - `max_order_size`
  - `max_open_orders`
  - `max_outstanding_volume`
  - `max_absolute_position`
- User-requested `--order-size` and `--max-position` are clamped to those hard limits.
- ETF spread gate: `--max-etf-spread`
- Component freshness gate: `--max-component-age-seconds`
- Inventory skew: `--inventory-skew-per-unit`
- Soft inventory one-sided suppression: `--inventory-soft-limit-frac`
- Strong disagreement risk-off flatten: `--inventory-risk-off-residual-abs`
- News suspensions:
  - `--any-news-cooldown-seconds`
  - `--earnings-cooldown-seconds`
  - `--cpi-cooldown-seconds`
  - `--fedspeak-cooldown-seconds`
- Optional flatten on news and resolution:
  - `--flatten-on-news`
  - `--flatten-on-resolution`
- Requote throttles:
  - `--min-requote-interval`
  - `--refresh-interval-seconds`

## Tuning Guidance

Tune in this order:

1. `--min-join-edge-ticks`
   - higher means fewer but cleaner passive quotes
   - lower means more fills but more adverse selection
2. `--two-sided-residual-abs` and `--one-sided-residual-abs`
   - these determine when the bot behaves like a true two-sided MM versus a one-sided value taker
3. `--inventory-skew-per-unit` and `--inventory-soft-limit-frac`
   - these control how quickly the book backs away from adding more same-direction inventory
4. `--inventory-risk-off-residual-abs`
   - lower means faster emergency flattening when inventory is wrong-way versus fair
5. `--max-etf-spread` and `--max-component-age-seconds`
   - tighten if fills look stale or toxic

Practical interpretation:

- `min_join_edge_ticks` is the main “don’t quote bad edges” knob.
- `two_sided_residual_abs` says “how close to fair do we need to be before we’re comfortable being a real market maker.”
- `one_sided_residual_abs` says “when is ETF so cheap/rich that we should stop pretending to be neutral.”

## Baseline Run Command

From `case-1-market-making/`:

```bash
python strategies/etf_basket_mm.py \
  --duration 900 \
  --risk-path ../risk.yaml \
  --basket-intercept 37.04 \
  --basket-weight-a 0.992 \
  --basket-weight-b 1.041 \
  --basket-weight-c 0.933 \
  --order-size 12 \
  --max-position 40 \
  --min-join-edge-ticks 6.0 \
  --two-sided-residual-abs 6.0 \
  --one-sided-residual-abs 14.0 \
  --inventory-risk-off-residual-abs 24.0 \
  --quote-offset-ticks 0 \
  --max-etf-spread 12 \
  --max-component-age-seconds 1.0 \
  --inventory-skew-per-unit 0.30 \
  --inventory-soft-limit-frac 0.65 \
  --any-news-cooldown-seconds 1.5 \
  --earnings-cooldown-seconds 6.0 \
  --cpi-cooldown-seconds 3.0 \
  --fedspeak-cooldown-seconds 2.0 \
  --flatten-on-news \
  --flatten-on-resolution \
  --min-requote-interval 0.40 \
  --refresh-interval-seconds 0.20 \
  --status-interval-seconds 5.0 \
  --log-dir logs/etf-basket-mm-live-$(date +%Y%m%d-%H%M%S)
```

## Known Limitations

- This is still a first liveable version, not a fully hardened production MM stack.
- It does not do component hedging or ETF swap repair after every fill; inventory is managed through ETF quoting and explicit risk-off flattening instead.
- If the exchange enters prolonged locked/crossed-book states, passive quote quality can degrade quickly.
- Market-making PnL is more path-dependent than the pure taker ETF bots; a good fair model does not automatically mean good passive execution.
- It should not be run alongside another ETF bot on the same account unless we intentionally want shared ETF inventory and shared PnL.
