# Rates CPI Delayed Fade Bot

## Motivation

This strategy targets a narrower version of the post-news overshoot idea in the rates prediction markets (`R_CUT`, `R_HOLD`, `R_HIKE`). The broad idea, "wait roughly 2 seconds after news and fade the move," was rejected. The cleaner observation is more specific:

- immediately after CPI/FedSpeak, the first few seconds usually behave like continuation, not reversal,
- after a very large CPI move, if the move has already started to bend by the later checkpoint, a delayed fade becomes interesting.

Evidence from [post_news_overshoot_tradeability.md](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/logs/research-20260406/post_news_overshoot_tradeability.md):

- Overshoot exists, but only in `1543/5538 = 27.86%` of meaningful news-symbol moves, so broad fading is not justified.
- The clean early momentum rule `entry=1s`, `exit=30s`, `min_move=40 ticks` had mean `+37.605`, median `+38.0`, win `63.04%`, positive in `41/48` sessions.
- The clean delayed reversal rule `entry=10s`, `exit=60s`, `min_move=80 ticks`, `reversal_started=True` had mean `+59.897`, median `+62.0`, win `60.04%`, positive in `36/47` sessions.
- That delayed reversal rule was much stronger for CPI than FedSpeak: CPI mean `+105.497`, median `+92.5`; FedSpeak mean `-13.061`, median `-19.5`.

Why this is useful relative to existing bots:

- `rates_news_micro_bot` trades early post-news momentum/tilt.
- This bot trades later post-CPI reversion only after the move is large and visibly bending.
- It should not be run on the same account at the same time as `rates_news_micro_bot` unless we intentionally want overlapping/offsetting rates exposure.

## Signal Definition

On each CPI print:

1. Snapshot pre-news mids for `R_CUT`, `R_HOLD`, and `R_HIKE`.
2. Wait until `--reversal-checkpoint-seconds` (default `7.5s`) and store checkpoint mids.
3. Wait until `--entry-delay-seconds` (default `10s`) and compute, per symbol:
   - `checkpoint_move = mid_at_checkpoint - pre_mid`
   - `entry_move = mid_at_entry - pre_mid`
4. A symbol qualifies only if:
   - `abs(entry_move) >= --min-entry-move-ticks`, default `80`,
   - `entry_move` and `checkpoint_move` have the same sign,
   - `abs(entry_move) < abs(checkpoint_move)`, meaning reversal has already started.
5. Trade direction fades the entry move:
   - if the symbol rose, short it,
   - if the symbol fell, buy it.

Sizing:

- Base size is `--order-size`.
- Additional units come from `--entry-move-ticks-per-extra-unit`.
- Per-symbol position is capped by `--max-units`.
- `--max-concurrent-symbols` caps how many rate symbols can be entered from the same CPI event.

## Execution / Thesis

This is a delayed taker strategy. It does not try to catch the peak. It waits for a large move and a real-time reversal clue, then crosses the spread in the opposite direction.

Default timing:

- CPI event at `T+0s`
- checkpoint at `T+7.5s`
- entry at `T+10s`
- time exit at `T+60s` from the CPI event

This matches the strongest clean research cell. For a more cautious live test, set `--exit-after-news-seconds 30`; that also had positive research support and has less time-in-market.

## Risk Controls

- Per-symbol max position: `--max-units`
- Spread gate: `--max-rate-spread`
- Freshness gate: `--max-component-age-seconds`
- Stale-order handling: `--stale-order-seconds`
- Cooldown between trades: `--min-trade-cooldown-seconds`
- Exit controls:
  - `--exit-after-news-seconds`
  - `--adverse-move-ticks`
  - `--take-profit-ticks`
  - `--min-hold-seconds`
- Resolution guard:
  - `--avoid-resolution-crossing` is on by default,
  - it uses `--resolution-tick`, `--ticks-per-second`, and `--resolution-safety-seconds` to skip CPI events whose planned exit would cross settlement,
  - on `market_resolved`, the bot clears pending signals, cancels open orders, and suspends new entries for `--resolution-cooldown-seconds`.

## Tuning Guidance

Tune in this order:

1. `--exit-after-news-seconds`
   - `60` matches the strongest research cell,
   - `30` is the safer validation run.
2. `--min-entry-move-ticks`
   - higher means fewer, cleaner, more extreme reversal candidates,
   - lower increases participation but risks drifting back toward weak broad fade behavior.
3. `--reversal-checkpoint-seconds` and `--entry-delay-seconds`
   - default `7.5 -> 10` mirrors the research definition of `reversal_started`.
4. `--order-size`, `--max-units`, and `--entry-move-ticks-per-extra-unit`
   - increase only after fresh live/shadow validation.
5. `--adverse-move-ticks` and `--take-profit-ticks`
   - tighter values turn this into a shorter scalp,
   - looser values more closely reproduce the research hold-to-horizon behavior.

## Baseline Run

From `case-1-market-making/`:

```bash
python strategies/rates_cpi_delayed_fade_bot.py \
  --duration 900 \
  --order-size 1 \
  --max-units 10 \
  --force-market-orders \
  --cpi-min-surprise 0.0 \
  --reversal-checkpoint-seconds 7.5 \
  --entry-delay-seconds 10.0 \
  --exit-after-news-seconds 60.0 \
  --signal-window-seconds 2.0 \
  --min-entry-move-ticks 80.0 \
  --entry-move-ticks-per-extra-unit 80.0 \
  --max-concurrent-symbols 3 \
  --min-hold-seconds 0.40 \
  --adverse-move-ticks 120.0 \
  --take-profit-ticks 120.0 \
  --max-rate-spread 14 \
  --max-component-age-seconds 1.0 \
  --stale-order-seconds 0.75 \
  --min-trade-cooldown-seconds 0.5 \
  --avoid-resolution-crossing \
  --resolution-tick 4050 \
  --ticks-per-second 5.0 \
  --resolution-safety-seconds 5.0 \
  --resolution-cooldown-seconds 60 \
  --refresh-interval-seconds 0.20 \
  --status-interval-seconds 5.0 \
  --log-dir logs/rates-cpi-delayed-fade-live-$(date +%Y%m%d-%H%M%S)
```

Cautious validation variant:

```bash
python strategies/rates_cpi_delayed_fade_bot.py \
  --duration 900 \
  --order-size 1 \
  --max-units 2 \
  --force-market-orders \
  --exit-after-news-seconds 30.0 \
  --min-entry-move-ticks 80.0 \
  --adverse-move-ticks 120.0 \
  --take-profit-ticks 120.0 \
  --avoid-resolution-crossing \
  --log-dir logs/rates-cpi-delayed-fade-live-$(date +%Y%m%d-%H%M%S)
```


python strategies/rates_cpi_delayed_fade_bot.py \
  --duration 900 \
  --order-size 4 \
  --max-units 20 \
  --force-market-orders \
  --cpi-min-surprise 0.0002 \
  --reversal-checkpoint-seconds 7.5 \
  --entry-delay-seconds 10.0 \
  --exit-after-news-seconds 60.0 \
  --signal-window-seconds 2.0 \
  --min-entry-move-ticks 80.0 \
  --entry-move-ticks-per-extra-unit 40.0 \
  --max-concurrent-symbols 1 \
  --min-hold-seconds 0.75 \
  --adverse-move-ticks 160.0 \
  --take-profit-ticks 200.0 \
  --max-rate-spread 12 \
  --max-component-age-seconds 0.75 \
  --stale-order-seconds 0.50 \
  --min-trade-cooldown-seconds 0.75 \
  --avoid-resolution-crossing \
  --resolution-tick 4050 \
  --ticks-per-second 5.0 \
  --resolution-safety-seconds 5.0 \
  --resolution-cooldown-seconds 60 \
  --refresh-interval-seconds 0.20 \
  --status-interval-seconds 5.0 \
  --log-dir logs/rates-cpi-delayed-fade-live-$(date +%Y%m%d-%H%M%S)


## Known Limitations

- This is an in-sample research candidate, not a proven production bot.
- It can conflict directly with early rates momentum bots.
- The research signal is strongest for CPI; FedSpeak fade was weak/negative, so this bot ignores FedSpeak.
- The strategy trades rate symbols independently, not as a balanced basket.
- The resolution guard relies on the observed `tick ~= 5/sec` and `resolution_tick=4050` convention; if the case mechanics change, revisit those knobs.
