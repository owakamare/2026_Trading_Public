# Rates Flow MM Bot

## Motivation

This strategy targets a market-making version of the rates-flow idea: provide passive liquidity in `R_HIKE`, `R_CUT`, and optionally `R_HOLD`, but lean the quotes using recent trade flow so we avoid being run over by one-sided tape.

The honest research result is mixed at best, which is exactly why this bot is built as an exploratory maker rather than a high-conviction deployment bot.

Concrete evidence from the current data:

- In [passive_rates_mm_study.md](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/logs/research-20260410/passive_rates_mm_study.md), we studied `80,937` passive-fill opportunities across `48` observation sessions. No configuration with at least `50` fills produced a positive mean markout at `0.5s`, `1.0s`, `2.0s`, or `5.0s`.
- Unconditional passive-touch markouts at `2s` were deeply negative in every rates name:
  - `R_HIKE`: mean `-69.52` ticks over `29,940` fills
  - `R_CUT`: mean `-73.08` ticks over `23,063` fills
  - `R_HOLD`: mean `-71.85` ticks over `25,726` fills
- Even the least-bad filtered region we found was still negative. For `R_HIKE`, `mode=with_flow|imb=0.4|spread>=4|news>2` had mean markout `-12.81` ticks at `0.5s` and `-28.23` ticks at `2s`.

So the conclusion is not “rates market making is solved.” The conclusion is:

- naive join-the-touch quoting looks toxic,
- the old `rate_flow_fade_mm` idea needed much stricter fill selection and inventory discipline,
- if we want a maker sleeve at all, it has to quote deeper, go one-sided earlier, flatten inventory faster, and respect hard risk limits automatically.

That is what this bot tries to do.

Relative to our current trusted bots, this is complementary because it explores passive liquidity provision rather than taker arbitrage or taker news reaction. But it is lower-conviction than `old_etf_swap_arb.py` and `rates_news_micro_bot.py` right now.

## Signal Definition

For each configured rates symbol, the bot computes a rolling flow imbalance over `flow_window_seconds`:

```text
imbalance = (weighted_buy_volume - weighted_sell_volume) / (weighted_buy_volume + weighted_sell_volume)
```

where:

- trades are classified as buy/sell aggressive using trade price versus current mid,
- trades larger than `large_trade_multiplier * median_recent_trade_size` get weight `large_trade_weight`,
- the signal is ignored until raw flow volume exceeds `min_flow_volume`.

Interpretation:

- positive imbalance: recent buy pressure dominates,
- negative imbalance: recent sell pressure dominates,
- small imbalance: tape is more balanced and we can consider two-sided quoting.

The bot then maps that into quote posture:

- `|imbalance| < two_sided_imbalance_threshold`: quote both sides,
- `two_sided <= |imbalance| < one_sided`: keep the favorable side near the touch and pull the other side deeper by `directional_lean_ticks`,
- `|imbalance| >= one_sided`: quote one-sided only,
- if held inventory is on the wrong side of a very strong imbalance (`risk_off_imbalance_threshold`), cancel quotes and flatten.

## Execution / Thesis

This is a passive-first strategy.

It posts at or behind the touch and refreshes on a controlled timer rather than every callback. The two key ideas are:

1. do **not** naively join both sides all the time,
2. do **not** let inventory survive in the exact regime where the tape says it is most dangerous.

Operationally, the bot:

- loads hard symbol limits from `risk.yaml`,
- clamps requested `order_size` and `max_position` to those limits,
- tracks one bid and one ask per symbol,
- cancels/replaces only when quote state changes or a forced refresh is triggered,
- skews quotes away from existing inventory,
- suspends and optionally flattens around CPI / FedSpeak / other news,
- optionally flattens around resolution.

Because touch-joining looked toxic in the research, the default run below uses:

- wider minimum spreads,
- a positive quote offset,
- early one-sided behavior,
- smaller inventory than the hard limits allow.

## Risk Controls

- Hard caps are loaded from `risk.yaml` per symbol.
- `order_size` and `max_position` are automatically clamped to the file’s absolute limits.
- `min_spread` / `max_spread` avoid quoting when the book is either too tight to pay us or too disorderly.
- `max_quote_age_seconds` avoids quoting on stale books.
- `inventory_soft_limit_frac` suppresses the side that would worsen inventory before we hit the hard cap.
- `inventory_skew_per_unit` shifts quotes away from existing inventory.
- `risk_off_imbalance_threshold` plus `risk_off_cooldown_seconds` forces flattening when held inventory is on the wrong side of strong flow.
- `flatten_on_news` and `flatten_on_resolution` provide explicit regime protection.
- `min_requote_interval` and `refresh_interval_seconds` prevent cancel/replace thrash.

## Tuning Guidance

Start with these knobs:

- `quote_offset_ticks`: the most important practical knob. Raising it makes fills rarer but less toxic.
- `min_spread`: higher means we only quote when the spread is worth competing for.
- `two_sided_imbalance_threshold` and `one_sided_imbalance_threshold`: lower values make the bot lean or go one-sided earlier.
- `risk_off_imbalance_threshold`: lower values make inventory cleanup faster but can over-flatten.
- `inventory_skew_per_unit`: higher means we unwind inventory more aggressively through quote placement.
- `symbols`: safest starting point is `R_HIKE R_CUT`; add `R_HOLD` only after reviewing live logs.

A good mental model is:

- if fills are too frequent and ugly, raise `quote_offset_ticks` or `min_spread`,
- if inventory sticks around too long, lower `risk_off_imbalance_threshold` or increase `inventory_skew_per_unit`,
- if the bot is too quiet, reduce `quote_offset_ticks` or `one_sided_imbalance_threshold`.

## Baseline Run

```bash
python strategies/rates_flow_mm_bot.py \
  --duration 900 \
  --symbols R_HIKE R_CUT \
  --order-size 4 \
  --max-position 20 \
  --min-spread 6 \
  --max-spread 18 \
  --quote-offset-ticks 1 \
  --directional-lean-ticks 2 \
  --flow-window-seconds 2.0 \
  --min-flow-volume 40 \
  --large-trade-multiplier 2.0 \
  --large-trade-weight 3.0 \
  --two-sided-imbalance-threshold 0.15 \
  --one-sided-imbalance-threshold 0.35 \
  --risk-off-imbalance-threshold 0.60 \
  --inventory-skew-per-unit 0.35 \
  --inventory-soft-limit-frac 0.45 \
  --any-news-cooldown-seconds 1.5 \
  --cpi-cooldown-seconds 3.0 \
  --fedspeak-cooldown-seconds 2.0 \
  --flatten-on-news \
  --flatten-on-resolution \
  --min-requote-interval 0.25 \
  --refresh-interval-seconds 0.20 \
  --status-interval-seconds 5.0 \
  --log-dir logs/rates-flow-mm-live-$(date +%Y%m%d-%H%M%S)
```

## Known Limitations

- The current offline evidence does **not** show a positive passive-touch edge in the rates names. This bot is therefore exploratory by design.
- The study does not model queue position or full depth. A deeper quote can be better than the touch, but we do not yet have a strong ex-ante estimate for that improvement.
- If multiple bots trade the same account and same symbols simultaneously, account-level PnL and position state become harder to attribute cleanly.
- This bot uses a pure flow-and-inventory lens; it does not incorporate higher-level fair value or resolution-state logic.
