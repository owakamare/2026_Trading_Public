# Rate Flow Fade Market-Making Bot

## Motivation

Market-making (MM) strategies often suffer from adverse selection—providing liquidity to informed traders who know the price is about to move against the MM's position.

Analysis of observation logs reveals that **trade flow in rate symbols (R_HIKE, R_CUT) is highly predictive of short-term reversals**:
- The flow-return correlation for `R_HIKE` stands at roughly **-0.39** at a 2-second horizon.
- Aggressive flow metrics heavily reward tracking *large* trades, which were empirically found to be **7-111x more informative** than median-sized trades.

This implies a powerful market-making signal: instead of trading directionally as a taker and paying the spread, we can act as a maker and *lean* our quotes based on trade flow imbalance. By quoting conservatively or one-sided when strong flow is detected, we capture the spread when the flow means reverts, avoiding adverse selection from the initial push.


## Signal Definition

The signal tracks the volume-weighted trade imbalance over a rolling `flow_window_seconds` (default: 2.0s):
- Trades larger than the median (`large_trade_multiplier`) get amplified by `large_trade_weight` (default: 3.0x).
- Imbalance = `(Weighted_Buy_Vol - Weighted_Sell_Vol) / Total_Vol` (range: `[-1, 1]`)

Decisions are made based on the absolute imbalance:
1. **Neutral (`|imbalance| < 0.3`)**: Supply symmetric, two-sided liquidity (1 tick offset).
2. **Lean (`0.3 <= |imbalance| < 0.6`)**: Fade the flow. If buyers are aggressive, keep the ask symmetric but pull the bid deeper (`directional_lean_ticks`) to avoid catching falling knives.
3. **One-Sided (`|imbalance| >= 0.6`)**: Refuse to quote the side facing aggressive flow entirely. 


## Execution / Thesis

The bot places standard limit orders at offsets calculated from the current best bid/ask.

Unlike taker strategies, this bot operates purely as a maker, refreshing its quotes every `refresh_interval_seconds` (default: 0.5s). A strict lock restricts order cancellation/replacement cycles from happening concurrently, preventing API errors (`GRPC_CALL_ERROR_TOO_MANY_OPERATIONS`). Quotes are only refreshed if the desired prices shift or if a cooldown timer lapses. 

This execution style matches the thesis because the edge relies on providing liquidity and capturing the spread *after* the informed flow stops pushing the price.


## Risk Controls

- **Position Limits:** `max_position` caps inventory (default: 200). Order sizing scales down as this limit is approached.
- **Inventory Skew:** Existing inventory adjusts quote prices. The bot shifts its quotes by `inventory_skew_per_unit` (default: 0.5 ticks) per standard order size held. 
- **In-flight / Requote Guards:** Minimum requote intervals and a strict `_requoting` boolean guard to prevent order/cancel thrashing when the book updates rapidly.
- **News/Resolution Cooldowns:** Flattens positions and suspends trading automatically for `flatten_on_news_seconds` following unstructured news or structured CPI/Earnings releases, to prevent catching massive fundamental repricing risk.


## Tuning Guidance

- `lean_imbalance_threshold` & `one_sided_imbalance_threshold`: Adjusts how sensitive the bot is to the flow signal. Lowering them makes it fade more aggressively, turning one-sided earlier.
- `flow_window_seconds`: The memory of the flow. Shortening it Reacts faster to bursts but is noisier. 
- `large_trade_weight`: Defines how much heavier large trades inform the imbalance. 
- `min_requote_interval`: Throttles exchange interactions. Essential to keep high enough to avoid gRPC API rate limits.


## Baseline Run

```bash
python strategies/rate_flow_fade_mm.py \
  --duration 900 \
  --symbols R_HIKE R_CUT \
  --log-dir logs/rate-flow-fade-live-$(date +%Y%m%d-%H%M%S)
```

## Known Limitations

- **Adverse Selection:** The flow signal reduces, but does not completely eliminate, adverse selection. If a massive structural move happens (e.g., completely decoupled from recent flow patterns, or driven by a news event that bypasses the event listener delay), the limit orders will be run over.
- **Spread Width:** If the market spread tightens to 1 tick, the bot will quote at or inside the mid, effectively acting as a weak taker or tightening the market further. 
