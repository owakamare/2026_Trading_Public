# Dutch Book Arbitrage Bot

## Motivation
This strategy exploits a fundamental "unintended" simulation artifact in the Case 1 exchange: the independent market making of prediction market contracts (`R_HIKE`, `R_HOLD`, `R_CUT`). Analysis of 12-hour observation logs shows that the sum of midpoints for these three exhaustive outcomes deviates from $1000$ (representing $100\%$) more than $34\%$ of the time, with errors as large as $62.5$ ticks.

At resolution, these contracts MUST sum to exactly $1000$. By taking a position in the full basket when the sum is mispriced, we lock in a risk-free profit at settlement.

## Signal Definition
The signal is the **Overround/Underround** of the prediction market basket:
$$Signal = (Mid_{HIKE} + Mid_{HOLD} + Mid_{CUT}) - 1000$$

The bot uses **Spread-Aware Hysteresis**:
- **Entry**: Only enters if the $|Signal|$ exceeds the Cost of Entry (Total Basket Spread / 2) plus a `min_profit_ticks` buffer.
- **Reversal**: Only flips position if the new Signal in the opposite direction exceeds the Full Cost of Reversal (Total Basket Spread) plus the buffer.

This "Sticky" behavior ensures the bot doesn't churn through the spread during small oscillations.

## Execution / Thesis
The bot acts as a **taker**, hitting the bids or lifting the asks of all three contracts simultaneously when a mispricing is detected. Because the mispricing usually persists or moves slowly between exchange bot updates, we prioritize getting filled across the entire basket.

## Risk Controls
- **Position Caps**: `max_units` limits the total number of baskets held to manage inventory risk and exchange "Outstanding Volume" limits.
- **Spread Guard**: `max_spread` ensures we don't enter when the market maker is effectively wide, which would eat the arbitrage profit.
- **Stale Data Guard**: `max_component_age_seconds` prevents trading on stale mid-prices if one contract stops updating.

## Tuning Guidance
- `min_profit_ticks`: Set to $2.0$ (default). This is the "net" ticks of profit you want to capture *after* paying the 3-leg spread.
- `max_units`: Limits the total number of baskets held to manage inventory risk.

## Baseline Run
```bash
python strategies/dutch_arb.py \
  --min-profit-ticks 1.5 \
  --max-units 20 \
  --log-dir logs/dutch-arb-live-$(date +%Y%m%d-%H%M%S)
```

## Known Limitations
- Position is held until the end of the round; this strategy consumes risk limits that could be used by other high-turnover bots.
- relies on the "Independent MM" assumption of the exchange; if the exchange fixes the sum-to-1000 constraint, the bot will remain idle.
