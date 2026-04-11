# Stock A Value-Arb Bot

## Overview

The **Stock A Value-Arb Bot** is an event-driven taker strategy designed to capture price-to-value discrepancies in Stock A. Following the UChicago Trading Competition's latest environment updates, Stock A's price is anchored by a fundamental mathematical identity. This bot "Value Arbs" the market by calculating the ground-truth fair value and trading aggressively toward it whenever a deviation occurs.

---

## Fundamental Valuation

Stock A is a small-cap equity whose **Fair Value** is derived from its latest reported Earnings Per Share (EPS) and a calibrated price baseline:

$$ \text{Fair Value} = \text{Baseline} + (\text{EPS} \times 14.0 \times \text{Multiplier}) $$

- **PE Multiplier**: Baseline is `14.0`, typically scaled by a factor of ~10.7 for Stock A.
- **Auto-Calibration**: The bot anchors its `Baseline` to the initial market price to resolve the ~1100 tick discrepancy.
- **EPS Source**: Real-time structured news events.

---

## Signal Hierarchy & Precedence

The bot maintains a stateful estimate of `current_eps` and `fair_value`. It evaluates signals with the following priority:

### 1. Value Delta (Primary)
- **Calculation**: $\text{Edge} = \text{Mid Price} - \text{Fair Value}$.
- **Triggers**:
    - **Enter Long**: if $\text{Mid} < \text{FairValue} - \text{min\_value\_edge}$.
    - **Enter Short**: if $\text{Mid} > \text{FairValue} + \text{min\_value\_edge}$.
- **Precedence**: This logic overrides all sentiment-based signals. If the value delta is significant, the bot will hit the market for full size (`--max-units`).

### 2. Sentiment Leads (Secondary/fallback)
- **Source**: Unstructured news headlines.
- **Logic**: Uses learned **Templates** and **Keyword** scoring to anticipate price moves.
- **Role**: Serves as a "Lead Indicator" to enter positions *before* the structured earnings message arrives, or as a secondary check when the stock is at fair value.

---

## Execution Logic

### Value-Driven Holding
Unlike traditional news bots that exit after a fixed timer (e.g., 2 seconds), the Value-Arb bot holds its position as long as the market remains "Away" from the Fair Value.
- **Profit Capture**: The bot exits automatically when the market price converges to within $0.5 \times \text{min\_value\_edge}$ of the Fair Value.

### Risk Controls
- **Adverse Move Stop**: Closes position if the stock moves against us by more than `--adverse-move-ticks`.
- **Take Profit**: Hard exit if we capture more than `--take-profit-ticks`.
- **Macro Overlap Block**: (Optional) Suspends trading during CPI or FedSpeak bursts to avoid volatility spikes.

---

## Configuration Reference (CLI)

### Fundamental Parameters
- `--price-baseline` (float, default: `1100.0`): The baseline anchor price for Stock A.
- `--pe-multiplier` (float, default: `10.7`): The scalar applied to the PE move (calculated from log regression).
- `--auto-anchor` (bool, default: `True`): Automatically aligns the `price-baseline` to the market mid on the first quote.
- `--min-value-edge` (float, default: `1.0`): The tick-gap required to enter or hold a valuation trade.
- `--pe-ratio` (float, default: `14.0`): The fundamental P/E multiplier.
- `--initial-eps` (float, default: `2.0`): The starting EPS estimate.

### Position & Sizing
- `--max-units` (int, default: `5`): Maximum net position the bot can hold.
- `--initial-size` (int, default: `1`): The clip size for the taker executor.
- `--force-market-orders`: Always uses Market orders for entries and exits.

### Sentiment & Timers (Secondary)
- `--use-template-scores`: Enables learned template scores from `company_news_template_map.json`.
- `--use-keyword-fallback`: Enables keyword-based scoring for novel headlines.
- `--min-hold-seconds`: Minimum time to hold an entry (to avoid micro-churn).
- `--max-hold-seconds`: Maximum time to hold a *sentiment-based* trade.

---

## Baseline Run Command

Run the bot with standard risk limits for Stock A:

```bash
python strategies/a_news_template_micro_bot.py \
  --symbol A \
  --initial-size 2 \
  --max-units 10 \
  --min-value-edge 1.0 \
  --pe-ratio 14.0 \
  --initial-eps 2.0 \
  --auto-anchor \
  --force-market-orders \
  --max-symbol-spread 15 \
  --min-trade-cooldown-seconds 0.5 \
  --log-dir logs/a-value-bot-live
```

## Status Monitoring
The info logs (`strategy.log`) provide a real-time status update every 5 seconds:
`status pnl=1200 bot_pnl=550 pos=10 mid=1130 fv=1142.5 eps=1.05 ...`
- **fv**: Our current calculation of Stock A's fair value.
- **eps**: The latest reported EPS value.
- **pnl**: Overall account P&L.
