# ETF Swap Arbitrage

## Motivation

This strategy targets the cleanest structural identity in Case 1:

- `ETF = A + B + C`
- and the exchange offers a direct `toETF` / `fromETF` swap for a flat `5` tick fee.

The reason this is interesting is not prediction. It is execution. When the ETF top of book drifts away from the component basket top of book by more than the swap fee and spread burden, we can lock the mismatch, swap the inventory, and flatten back toward zero.

Evidence from the existing observation work:

- A profitable ETF-vs-components arbitrage opportunity exists on **35.2% of all ticks**.
- Mean gross profit when an arbitrage exists is about **8.7 ticks**, which is about **3.7 ticks net** after the `5` tick swap fee.
- The ETF deviation exceeds **10 ticks** on **45%** of snapshots, and the largest observed single-snapshot opportunity reached about **140 ticks**.

Why this bot is useful relative to other ETF bots:

- `etf_basket_rv_bot` is a short-horizon valuation/convergence bot on ETF residuals.
- `etf_swap_arb.py` is a stricter structural bot: it only trades when there is a directly swappable top-of-book mismatch.
- It is complementary to the news/rates bots because it does not rely on macro prediction at all.

This refactor keeps the blunt structural personality of the legacy bot, but makes it less gullible: entries are now cost-aware, size scales with edge, open entry legs are canceled before swap, and any leftover inventory is actively repaired.

## Signal Definition

The core raw edge is still the same:

- Buy-side arb: `raw_from_edge = (A_bid + B_bid + C_bid) - ETF_ask - 5`
- Sell-side arb: `raw_to_edge = ETF_bid - (A_ask + B_ask + C_ask) - 5`

The bot no longer uses only a fixed raw threshold. It computes a required edge:

- `required_edge = min_arb_profit + entry_spread_cost_mult * spread_sum + entry_edge_per_inventory_unit * inventory_pressure`

where:

- `spread_sum = ETF_spread + A_spread + B_spread + C_spread`
- `inventory_pressure = max(abs(ETF_pos), abs(A_pos), abs(B_pos), abs(C_pos))`

A candidate is tradable only if:

- `raw_edge >= required_edge`
- quote freshness and spread guards pass
- size is available from both top-of-book depth and position caps
- optional `min_edge_to_spread_ratio` passes

Sizing is also edge-aware:

- `qty = entry_size_intercept + floor((raw_edge - required_edge) / edge_per_extra_unit)`
- then capped by book depth, position limits, and `max_arb_size`

So this version behaves like: stronger dislocation, bigger sweep.

## Execution / Thesis

Execution is still intentionally simple and taker-oriented:

1. Detect the stronger of the two structural opportunities: `buy_etf` or `sell_etf`.
2. Submit the 4 entry legs using market orders by default.
3. Order the legs using `leg_priority_mode`; default is `bottleneck_first`, which hits the most fragile leg first.
4. Wait briefly for fills.
5. Cancel any still-open entry orders before deriving swap size.
6. Compute the swap size from actual inventory, not intended size.
7. Submit the corresponding swap (`fromETF` or `toETF`).
8. If residual inventory remains, submit repair/flatten orders to get back toward flat.

That is the right execution style for this alpha. This is not a passive market-making problem. The edge lives in a transient structural mismatch, so speed and cleanup matter more than queue position.

Two execution modes are available:

- Default: `--force-market-orders`
  - best when we care more about certainty of completion than shaving a tick
- Optional: `--use-limit-orders --marketable-limit-improve-ticks N`
  - sends aggressive marketable limits instead of true market orders
  - useful only if live slippage is the main problem and we are willing to tolerate more missed legs

In practice, the default market-order path is the intended mode for this bot.

## Risk Controls

- Position caps: `max_net_etf`, `max_net_stock`
- Spread guard: `max_leg_spread`
- Freshness guard: `max_component_age_seconds`
- Optional edge quality filter: `min_edge_to_spread_ratio`
- Cost-aware entry bar: `entry_spread_cost_mult`, `entry_edge_per_inventory_unit`
- Optional flat-start rule: `require_flat_before_entry`
- Entry-order cleanup before swap: `cancel_open_entry_orders_before_swap`
- Residual inventory repair: `repair_residual_positions`, `repair_with_market_orders`, `repair_cooldown_seconds`
- Cooldowns: `cooldown_after_arb_seconds`, `news_suspend_seconds`
- Resolution cleanup: `flatten_on_resolution`

This bot is still not risk-free. The main failure mode is legging risk: fills arrive unevenly, the clean swap quantity is smaller than planned, and the leftover needs to be flattened at worse prices. The new repair logic is there to contain exactly that failure mode rather than ignore it.

## Tuning Guidance

Tune in this order:

1. `min_arb_profit`
   - higher means fewer but safer cycles
   - lower means more activity but more slippage exposure
2. `entry_spread_cost_mult`
   - raises the bar when current spread burden is wide
   - this is the main “don’t be dumb in ugly books” knob
3. `entry_size_intercept` and `edge_per_extra_unit`
   - control how aggressively size scales with conviction
   - larger intercept = bigger base sweep
   - smaller `edge_per_extra_unit` = faster scaling
4. `leg_priority_mode`
   - `bottleneck_first` is the safest default
   - `etf_first` can make sense if ETF is usually the fast-moving leg
5. `post_legs_settle_seconds`, `post_cancel_settle_seconds`, `post_swap_settle_seconds`
   - increase slightly if fills/swap responses are arriving later than expected
6. `min_edge_to_spread_ratio`
   - useful as a second-pass quality filter once raw edge thresholding is roughly right
   - helps reject cycles where the apparent edge is small relative to total microstructure burden
7. `repair_residual_positions`
   - leave this on unless you explicitly want to study raw residual exposure

## Baseline Run

```bash
python strategies/etf_swap_arb.py \
  --duration 900 \
  --min-arb-profit 2.0 \
  --entry-spread-cost-mult 0.25 \
  --entry-edge-per-inventory-unit 0.5 \
  --entry-size-intercept 3 \
  --edge-per-extra-unit 2.0 \
  --max-arb-size 20 \
  --max-leg-spread 10 \
  --max-component-age-seconds 1.0 \
  --force-market-orders \
  --leg-priority-mode bottleneck_first \
  --cancel-open-entry-orders-before-swap \
  --post-legs-settle-seconds 0.10 \
  --post-cancel-settle-seconds 0.05 \
  --post-swap-settle-seconds 0.05 \
  --repair-residual-positions \
  --repair-with-market-orders \
  --repair-residual-seconds 0.10 \
  --refresh-interval-seconds 0.25 \
  --cooldown-after-arb-seconds 0.50 \
  --status-interval-seconds 5.0 \
  --news-suspend-seconds 2.0 \
  --cancel-on-news \
  --flatten-on-resolution \
  --max-net-etf 25 \
  --max-net-stock 25 \
  --log-dir logs/etf-swap-arb-live-$(date +%Y%m%d-%H%M%S)
```

Legacy reference run:

```bash
python strategies/old_etf_swap_arb.py \
  --duration 900 \
  --min-arb-profit 2.0 \
  --max-arb-size 20 \
  --log-dir logs/etf-swap-arb-live-$(date +%Y%m%d-%H%M%S)
```

## Logs And Artifacts

Each run writes into its `--log-dir`:

- `strategy.log`
  - human-readable runtime logs
  - includes `cycle_start`, `swap_submit`, `swap_response`, `repair_start`, `cycle_closed`, and periodic `status`
- `run_params.json`
  - exact CLI args and working directory for reproducibility
- `events.jsonl`
  - raw exchange/runtime event stream from the shared live client layer

The most useful cycle-level fields are:

- `raw_edge`
  - gross swap arb edge before extra guards
- `req_edge`
  - the dynamically required entry bar after spread and inventory penalties
- `matched_fill_ticks`
  - realized fill-quality proxy from the actual filled legs
- `est_pnl_delta`
  - estimated account-PnL change over the cycle
- `residual_after`
  - leftover inventory after swap plus repair

The status line also reports:

- `candidate`
  - what the bot would trade right now if nothing is in flight
- `active`
  - the currently executing arb cycle, if any
- `last_cycle`
  - a compact summary of the most recent completed cycle

That makes this bot much easier to debug than the legacy version: we can inspect not just whether it traded, but whether the predicted edge actually survived fills, swap sizing, and repair.

## Known Limitations

- This is still a sequential 4-leg taker strategy; there is no true atomic basket order.
- `matched_fill_ticks` is better than the old estimated counter, but it still does not capture every downstream repair-path nuance perfectly.
- If the exchange sends fills/cancels more slowly than expected, the timing knobs may need to be relaxed.
- In multi-bot runs, account-level `pnl` and `cash` in status logs are shared-account values, so cycle attribution is most reliable in isolated runs.
- The residual repair path is intentionally aggressive; in very noisy books it can save risk while giving back some edge.
