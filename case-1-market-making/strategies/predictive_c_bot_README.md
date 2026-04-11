# Predictive C Bot

## Motivation

Stock `C` is tightly linked to the interest-rate prediction markets (`R_HIKE`, `R_HOLD`, `R_CUT`). Historically we observed a **very strong negative correlation** between the direction priced in by the rate markets and short-term moves in `C`, because the case competition valuation assumes parity between implied rates and earnings expectations.

Instead of waiting patiently for the book to drift, this bot **front-runs those shifts** by translating the live mids of the rate markets into a cash-flow-backed fair value for `C`. When the actual `C` quote refuses to keep up with the predicted change, we treat the difference as a mean-reverting edge and trade the deviation.

This is a predictive/valuation-driven idea that coexists cleanly with both structural strategies (ETF arb) and statistical/momentum strategies (news micro) because it relies purely on the **rate-market-implied valuation** rather than trend-following or news triggers.

## Signal Definition

1. Pull the top-of-book mids from each rate symbol (`R_HIKE`, `R_HOLD`, `R_CUT`).
2. Run the Case 1 valuation engine (`case1_valuation.Case1Valuer`) to compute the implied yield and convert that into a fair value for stock `C` given the current earnings estimate.
3. Compare the current mid of `C` to the fair value:
   - **Undervalued:** `C_mid + edge < fair_value` → target a long position
   - **Overvalued:** `C_mid - edge > fair_value` → target a short position
4. Constantly re-check the deviation and adjust the target exposure accordingly, including scaling/flattening moments when the deviation shrinks or adverse moves accelerate.

## Execution / Thesis

- The bot uses `SingleSymbolTakerExecutor`, so all orders behave like tuned taker orders with configurable size, cooldown, and optional market-order enforcement.
- By default the bot now runs **hybrid execution**:
  - entries are passive first for moderate residuals,
  - entries switch to market for very large residuals,
  - stale passive orders escalate to market after a short timeout,
  - risk exits (`adverse_stop`, `time_stop`, `flip`) are sent as market.
- Position targets are truncated to `±max_units`, so the bot never tries to take a huge bet on a single signal.
- If the deviation flips sign or narrows to within ~30% of the edge, it gracefully exits the position instead of blindly holding.
- Built-in adverse-move and take-profit ticks monitor PnL since the last fill, giving the executor a chance to cut losing trades early.

## Risk Controls

- **Max Units / Size Caps:** `initial_size` + `max_units` constrain how many contracts the executor will hold at once, limiting exposure when the signal is noisy.
- **Edge Threshold:** `min_value_edge` ensures only departures that are meaningfully outside the valuation are traded, providing a buffer for market noise.
- **Adverse Move / Take Profit Guards:** If the trade immediately moves against us by more than `adverse_move_ticks`, the bot exits. Likewise a positive move above `take_profit_ticks` flushes the trade.
- **Stale Quote Prevention:** The executor only acts when real prices are available for both `C` and the rate markets, avoiding sparse-book setups.
- **Graceful Shutdown:** The shared `NotebookXChangeClient` topology handles run metadata, logging, and `shutdown()` coordination so the strategy unwinds cleanly when interrupted.

## Tuning Guidance

- **`min_value_edge`:** Lower values make the bot chase smaller discrepancies, raising PnL but increasing trading friction. Raise it if `C` and the rate markets are often noisy in sync.
- **`force_market_orders`:** Defaults to `False`, matching the other taker bots. Enable `--force-market-orders` for immediacy when the signal edge is large enough to justify crossing the spread.
- **`hybrid_execution`:** Enabled by default (`--hybrid-execution`). Disable with `--no-hybrid-execution` to revert to the old single-style behavior.
- **`entry_market_residual_abs`:** Residual magnitude above which entry goes directly to market.
- **`passive_entry_timeout_seconds` / `passive_exit_timeout_seconds`:** How long passive orders are allowed to rest before escalation to market.
- **`adverse_move_ticks` / `take_profit_ticks`:** These are the stop-loss/take-profit thresholds for the current trade. Tighten for faster stop-outs, widen for more tolerance.
- **`refresh_interval_seconds`:** Controls how often the bot recomputes the fair value even without book updates. Keep it low (e.g., 0.1) if rate markets are shifting fast.

## Baseline Run

```
python strategies/predictive_c_bot.py \
  --log-dir logs/predictive-c-$(date +%Y%m%d-%H%M%S) \
  --order-size 5 \
  --max-units 30 \
  --min-value-edge 2.0 \
  --entry-market-residual-abs 14.0 \
  --passive-entry-timeout-seconds 0.35 \
  --passive-exit-timeout-seconds 0.35 \
  --duration 900 \
  --hybrid-execution
```

The bot will publish log metadata and status summaries every `status_interval_seconds` seconds, and continuously refresh its signal.

## Known Limitations

- **Signal Drift:** The Case 1 valuation assumes the rate markets are correct and that `C` should react instantly. When the rate books are stale or mismatched, the bot may rush into bad trades until the fair value catches up.
- **Execution Slippage:** Hybrid mode reduces spread costs, but market escalations still cross spread; ensure residual thresholds are large enough to cover execution costs.
- **Single-Symbol Exposure:** The entire alpha rests on stock `C`. Use position limits in the broader portfolio to keep this strategy from dominating risk.
