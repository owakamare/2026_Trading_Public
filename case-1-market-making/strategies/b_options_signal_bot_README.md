# B Options Signal Bot

## Motivation

We have been underusing the option chain. The repo evidence says two things at once:

- pure static no-arb options execution is not attractive here,
- but option-derived signals are real and meaningfully different from our ETF and news books.

Concrete evidence:

- from `logs/research-20260403/complementary_alpha_report.md`:
  - `parity_err_k1050` had `score_med=+0.489` and `ir_med=+0.392`,
  - `parity_err_k950` had `score_med=+0.460` and `ir_med=+0.374`,
  - `option_skew_gap_vs_b` had `score_med=+0.302` and `ir_med=+0.218`, with ETF overlap `-0.019`.
- from `logs/research-20260408/etf_o_triangle_bproxy_iteration_note.md`:
  - direct full-triangle execution stayed too expensive,
  - but reduced-lifecycle proxy execution improved materially:
    - at `2s`, `ratio >= 1.4` gave `mean net = +3.757`,
    - at `5s`, `ratio >= 1.0` gave `mean net = +2.884`.

That combination is exactly why this bot exists.

Instead of paying option spreads every time, we let the option chain tell us whether `B` looks rich or cheap, then we execute only in `B`. That makes this strategy complementary to:

- `old_etf_swap_arb`: structural ETF identity / swap behavior,
- `rates_news_micro_bot`: fast macro headline impulse trading.

This bot is a third style: **derivatives-implied relative value in a single-name underlying**.

## Signal Definition

For each strike `K` in `{950, 1000, 1050}`:

- `syn_K = B_C_K - B_P_K + K`
- `err_K = syn_K - B_mid`

Interpretation:

- `err_K > 0`: the option-implied synthetic spot is above `B`, so `B` looks cheap,
- `err_K < 0`: the option-implied synthetic spot is below `B`, so `B` looks rich.

The bot then computes:

- `consensus_err = weighted_avg(err_K)`
- weights are inverse to option-pair spread, raised to `weight_power`
- `dispersion = weighted std(err_K)`
- `cross_strike_gap = max(syn_K) - min(syn_K)`
- `quality = |consensus_err| / (B_spread + weighted_pair_spread)`

Entry requires:

- enough valid/fresh strikes,
- acceptable `B` and option spreads,
- `dispersion <= max_dispersion`,
- `cross_strike_gap <= max_cross_strike_gap`,
- `quality >= min_signal_to_spread_ratio`,
- and `|consensus_err| >= entry_consensus_err_abs`.

Position size is directional in the sign of `consensus_err` and scales with signal size:

- base size = `entry_size_intercept`
- each additional `entry_err_per_extra_unit` of signal strength adds one more unit
- size is capped by `max_units`

## Execution / Thesis

- The bot **reads** the option chain but **trades only `B`**.
- Execution uses the same `SingleSymbolTakerExecutor` / action-engine pattern as the other modern bots.
- By default it supports hybrid execution:
  - stronger signals can go directly to market,
  - moderate signals can rest passively for a short timeout and then escalate.
- Existing positions are exited when:
  - the consensus error converges,
  - the signal flips strongly,
  - the option chain degrades or starts disagreeing too much,
  - a stop / take-profit / time-stop triggers.

This matches the thesis well:

- the alpha is informational, not risk-free structural,
- the signal should live longer than a pure microstructure blip,
- but we still want bounded holding periods and clean exits.

## Risk Controls

- **Single-symbol risk only:** the bot holds inventory only in `B`.
- **Position cap:** `max_units` limits total directional exposure.
- **Spread gates:** `max_b_spread`, `max_option_spread`, and `max_pair_spread` block noisy books.
- **Freshness gate:** all pricing inputs must be updated within `max_component_age_seconds`.
- **Agreement gates:** `min_valid_strikes`, `min_agreeing_strikes`, `max_dispersion`, and `max_cross_strike_gap` prevent trading when strikes disagree.
- **Convergence exit:** positions flatten once `|consensus_err| <= exit_consensus_err_abs`.
- **Risk exits:** `adverse_move_ticks`, `take_profit_ticks`, and `max_hold_seconds` bound path risk.
- **News suspension:** the bot steps aside briefly around macro news and `B` earnings so it does not become a noisy shadow version of the news bots.
- **Stale-order handling:** passive orders escalate or cancel using the shared action-engine controls.

## Tuning Guidance

The first knobs to tune are:

- `entry_consensus_err_abs`
  - higher = fewer, cleaner trades
  - lower = more activity, more false positives
- `min_signal_to_spread_ratio`
  - higher = demand more edge relative to friction / chain noise
  - lower = more frequency
- `max_dispersion` and `max_cross_strike_gap`
  - tighter = require stronger strike agreement
  - looser = trade more often when the chain is messy
- `entry_size_intercept` and `entry_err_per_extra_unit`
  - these control how aggressively size ramps with conviction
- `entry_market_error_abs`
  - lower = more immediate fills
  - higher = more passive behavior / lower spread cost

A useful mental model:

- `entry_consensus_err_abs` decides whether we trade at all,
- `quality` decides whether the signal is worth trusting,
- `dispersion` / `cross_strike_gap` decide whether the strikes are telling the same story,
- sizing knobs decide how hard we lean once the story is clean.

## Baseline Run

```bash
python strategies/b_options_signal_bot.py \
  --duration 900 \
  --order-size 1 \
  --max-units 8 \
  --entry-size-intercept 2 \
  --entry-consensus-err-abs 10.0 \
  --entry-err-per-extra-unit 4.0 \
  --exit-consensus-err-abs 3.0 \
  --flip-consensus-err-abs 8.0 \
  --min-valid-strikes 2 \
  --min-agreeing-strikes 2 \
  --max-dispersion 8.0 \
  --max-cross-strike-gap 16.0 \
  --min-signal-to-spread-ratio 0.60 \
  --max-b-spread 12 \
  --max-option-spread 18 \
  --max-pair-spread 28 \
  --max-component-age-seconds 1.0 \
  --hybrid-execution \
  --entry-market-error-abs 18.0 \
  --passive-entry-timeout-seconds 0.35 \
  --passive-exit-timeout-seconds 0.35 \
  --macro-news-cooldown-seconds 2.0 \
  --earnings-cooldown-seconds 4.0 \
  --min-hold-seconds 0.40 \
  --base-hold-seconds 1.20 \
  --hold-seconds-per-entry-error 0.12 \
  --hold-error-cap 20.0 \
  --max-hold-seconds 5.0 \
  --adverse-move-ticks 12.0 \
  --take-profit-ticks 22.0 \
  --stale-order-seconds 0.75 \
  --min-trade-cooldown-seconds 0.50 \
  --refresh-interval-seconds 0.20 \
  --status-interval-seconds 5.0 \
  --log-dir logs/b-options-signal-live-$(date +%Y%m%d-%H%M%S)
```

## Known Limitations

- This is still an **exploratory live candidate**, not a fully proven deployable winner yet.
- The bot assumes option-chain disagreement contains short-horizon information for `B`; if the chain and `B` reprice together, there may be no monetizable lag.
- If a single strike goes stale or noisy while others remain fresh, the signal can become unstable; the agreement gates help, but they are not magic.
- Because we execute only in `B`, we are choosing lower friction over exact hedge purity; that is intentional, but it means this is not a full parity lock.
- If macro or earnings news becomes the dominant driver, this bot should not be expected to outperform the dedicated event-driven books.
