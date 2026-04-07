# ETF Swap Arbitrage

## Motivation

The competition pricing engine does not enforce a rigid arbitrage-free bound between the ETF and its underlying components (A, B, C).

Per the case packet, `ETF = 1*A + 1*B + 1*C`, and participants can freely swap between the ETF and its components for a flat fee of 5 ticks.

However, analysis of 12 hours of observation logs reveals that the ETF is systematically and persistently mispriced relative to the fair value of its components:
- A profitable arbitrage opportunity (after accounting for spread costs and the 5-tick swap fee) exists on **35.2% of all ticks**.
- The mean profit when an arbitrage exists is **~8.7 ticks** (before the 5-tick swap fee, netting ~3.7 ticks per swap).
- Discrepancies can be massive, with the ETF deviation exceeding 10 ticks 45% of the time, and max arb profits in a single snapshot reaching 140 ticks.
- This strategy is highly complementary to existing strategies (like `rates_news_micro`), as it exploits a structural pricing identity rather than statistical or predictive momentum, offering a completely independent, near-riskless profit stream.


## Signal Definition

The signal is a pure pricing identity calculated on the Top of Book (TOB):
- **Component Fair Value (Bid side):** `Component_Bids = A_bid + B_bid + C_bid`
- **Component Fair Value (Ask side):** `Component_Asks = A_ask + B_ask + C_ask`

The arbitrage triggers when:
- **Buy-side Arb (ETF is relatively cheap):** `Component_Bids - ETF_ask - SWAP_FEE >= min_arb_profit`
- **Sell-side Arb (ETF is relatively rich):** `ETF_bid - Component_Asks - SWAP_FEE >= min_arb_profit`


## Execution / Thesis

The execution is straightforward since this is a structural arbitrage:
1. When a profitable deviation is detected, the bot submits all 4 legs (1 ETF + 1 A + 1 B + 1 C) to lock in the discrepancy.
	- For buy-side arb: Buy 1 ETF, Sell 1 A, Sell 1 B, Sell 1 C.
	- For sell-side arb: Sell 1 ETF, Buy 1 A, Buy 1 B, Buy 1 C.
2. It waits a brief moment (`--post-legs-settle-seconds`, default `0.10`) for fills.
3. It executes the corresponding swap (`fromETF` or `toETF`) using the **actually filled inventory** to avoid overswapping on partial fills.

Market orders are used by default (`--use-market-orders`) to prioritize speed. You can switch to marketable limits with `--use-limit-orders`.

## Risk Controls

This strategy is inherently low-risk due to the immediate offsetting of positions via swaps, but includes the following guards:
- **Max Net Position Limits:** Hard caps on `max_net_etf` and `max_net_stock` (default 25) prevent the bot from accumulating large unintentional positions if the swap somehow fails or legs are partially filled.
- **Max Leg Spread Guard:** `max_leg_spread` (default 10) prevents execution during periods of extreme illiquidity on any single asset, protecting against massive market order slippage.
- **Quote Freshness Guard:** `max_component_age_seconds` (default `1.0`) blocks decisions on stale top-of-book snapshots.
- **News Suspend Guards:** Suspends trading and cancels open orders for `flatten_on_news_seconds` during known high-volatility events (CPI, earnings, FedSpeak) where spreads might gap uncontrollably.
- **In-flight Lock:** The `arb_in_flight` boolean prevents concurrent execution of multiple arb sweeps, ensuring one clean round-trip (4 legs + swap) happens before the next is attempted.

## Tuning Guidance

- `min_arb_profit`: The most important knob. Lowering it (e.g., to `1.0` or `0.0`) increases trade frequency significantly but leaves less room for slippage. Raising it (e.g., to `3.0` or `4.0`) ensures only the highest-conviction, safest arbs are taken.
- `use_market_orders`: If set to `False` (via `--use-limit-orders`), the bot will try to use limit orders. This avoids slippage but introduces the risk of "legging risk" (getting filled on some legs but not all). Given the size of the mispricing, market orders are strongly recommended.
- `cooldown_after_arb_seconds`: Throttle to prevent spamming the exchange. Can be lowered (e.g., `0.5`) for more aggressive execution if the exchange limits allow.
- `max_component_age_seconds`: Raise this if feed latency is noisy; lower it for stricter data freshness.
- `post_legs_settle_seconds`: Increase if swaps are failing due to partial fills arriving late.

## Baseline Run

```bash
python strategies/etf_swap_arb.py \
  --duration 900 \
  --min-arb-profit 2.0 \
  --max-arb-size 10 \
  --log-dir logs/etf-swap-arb-live-$(date +%Y%m%d-%H%M%S)
```

python strategies/old_etf_swap_arb.py \
  --duration 900 \
  --min-arb-profit 2.0 \
  --max-arb-size 40 \
  --log-dir logs/etf-swap-arb-live-$(date +%Y%m%d-%H%M%S)
## Known Limitations

- **Legging Risk / Slippage:** Because market orders are sent for 4 different assets sequentially, the price of the later assets might move before the order arrives. A `min_arb_profit` buffer is required to absorb this slippage.
- **Swap Failure:** If swap calls fail repeatedly due to exchange-side issues, the bot can still be left with residual inventory. Position caps help contain this, and `--flatten-on-resolution` helps force cleanup at market resolution.
