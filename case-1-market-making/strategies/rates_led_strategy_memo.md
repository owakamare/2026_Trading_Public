# Rates-Led `C` Strategy Memo

## Why This Strategy Exists

This strategy is our first genuinely narrow, first-principles Case 1 idea.

We are **not** trying to model the whole exchange. We are trying to isolate one force that seems real in the beta environment and trade only that force well.

The force is:
- the rates prediction markets move quickly,
- `C` is economically exposed to rates,
- and sometimes `C` updates a little later than the rates complex.

So the strategy is a short-horizon propagation trade:
- watch rates,
- estimate what `C` should have done,
- trade `C` only if it still looks late,
- get out once the lag closes.

This is intentionally much simpler than a full fair-value engine or a broad market-making bot. That simplicity is a feature.

## Intuition

From the case packet, `C` is the product that should be most directly sensitive to rates. That makes it the cleanest candidate for a rates-led strategy.

The intuition is:
1. The rates markets are where macro information gets absorbed first.
2. `C` should react in a fairly consistent direction to that rates move.
3. If rates reprice immediately and `C` does not, there may be a brief catch-up opportunity.
4. That opportunity is short-lived, so this should behave like a propagation trade, not a long-horizon value trade.

In plain English:
- if the market becomes more hawkish, `C` should usually fall,
- if the market becomes more dovish, `C` should usually rise,
- and if `C` is slow, we try to capture that delay.

## Rates Glossary

When we say `rates` here, we mean interest rates, specifically the market's view of what the Fed will do next.

In this case, the relevant prediction markets are:
- `R_CUT`
- `R_HOLD`
- `R_HIKE`

You can think of them as the market-implied probabilities of:
- the Fed cuts rates,
- the Fed keeps rates unchanged,
- the Fed hikes rates.

So when we say `rates moved`, what we really mean is:
- the market's expected path of policy rates changed.

### Hawkish vs dovish

These are standard macro and trading words.

`Hawkish` usually means:
- more worried about inflation,
- more willing to keep rates high or raise them,
- fewer cuts expected,
- more hikes expected,
- tighter financial conditions.

In this market, more hawkish usually means:
- `R_HIKE` up,
- `R_CUT` down.

`Dovish` usually means:
- more worried about weak growth or unemployment,
- more willing to cut rates or keep them lower,
- more cuts expected,
- fewer hikes expected,
- easier financial conditions.

In this market, more dovish usually means:
- `R_CUT` up,
- `R_HIKE` down.

### Why we turn that into one number

In the bot, we summarize the rates state as:

- `rate_state_bps = 25 * ((R_HIKE - R_CUT) / 1000)`

This packs the rates complex into one live scalar.

The motivation for this formula is:
- we want one simple number that captures whether the market is leaning hawkish or dovish right now,
- we want that number in units that are economically interpretable,
- and we want something simple enough to update on every book change.

So the formula is doing three jobs at once:
- compare hike probability to cut probability,
- convert quote levels into probabilities,
- and express the result in approximate policy-rate basis points.

Interpretation:
- if `R_HIKE` rises relative to `R_CUT`, the number goes up, which means more hawkish,
- if `R_CUT` rises relative to `R_HIKE`, the number goes down, which means more dovish.

### Why divide by `1000` and multiply by `25`

The divide by `1000` is there because these prediction market quotes live on a `0` to `1000` scale rather than a `0.0` to `1.0` probability scale.

So:
- `340` means about `34.0%`,
- `300` means about `30.0%`.

Dividing by `1000` converts the quote scale into probabilities.

The multiply by `25` is there because we are treating one hike or one cut as a `25` basis point policy move.

That part is not some universal theorem. It is a modeling choice that is natural here because:
- in modern Fed language, one standard rate step is usually `25bp`,
- market participants often talk about hike/cut scenarios in `25bp` increments,
- and we want the resulting state variable in `bps`, not just in probability points.

So multiplying by `25` is reasonable and common as a shorthand in this kind of reduced-form setup, but it is not a mandatory market standard. It is better understood as:
- a practical approximation,
- chosen because it makes the state variable interpretable,
- and good enough for a short-horizon trading signal.

More formally, let:
- `p_hike = R_HIKE / 1000`
- `p_cut = R_CUT / 1000`

and define a simplified one-step policy shock variable `X` in basis points by:
- `X = +25` with probability `p_hike`
- `X = -25` with probability `p_cut`
- `X = 0` otherwise

Then:
- `E[X] = 25 * p_hike - 25 * p_cut`
- `E[X] = 25 * (p_hike - p_cut)`
- `E[X] = 25 * ((R_HIKE - R_CUT) / 1000)`

The quantity `p_hike - p_cut` is useful on its own because it is the market's net directional bias:
- positive means the market is leaning toward tighter policy,
- negative means the market is leaning toward easier policy,
- near zero means hike and cut pressure are roughly balanced.

That is why we use the difference rather than just `p_hike` or just `p_cut`.
By itself, `p_hike` cannot tell us whether the market is hawkish relative to cuts, and `p_cut` cannot tell us whether the market is dovish relative to hikes.
The difference gives us one signed summary statistic that points in the direction we care about.

Equivalently, this gives us a clean formal interpretation:
- `p_hike - p_cut` is the net directional bias,
- `25 * (p_hike - p_cut)` is the expected signed one-step policy shock, measured in basis points,
- under the simplified three-outcome model `X in {+25, 0, -25}`.

So `rate_state_bps` should be interpreted as:
- a reduced-form estimate of the expected signed one-step policy move, measured in basis points,
- relative to a no-change baseline.

That is a more precise interpretation than saying “number of hikes.”

For example:
- `rate_state_bps = +2` means about `+2` expected basis points of hawkish tilt,
- not “2 hikes.”

Since one standard move is `25bp`, a value of `+2` is only:
- `2 / 25 = 0.08`

of one full `25bp` hike in expectation.

This is still a deliberately simplified model. It is not trying to price the full distribution of future rates. It is just giving us one intuitive macro state variable in `bps`.

### Concrete examples

Suppose:
- `R_HIKE = 340`
- `R_CUT = 300`

Then:
- `(340 - 300) / 1000 = 0.04`
- `25 * 0.04 = 1.0 bps`

That is slightly hawkish.

If instead:
- `R_HIKE = 260`
- `R_CUT = 360`

Then:
- `(260 - 360) / 1000 = -0.10`
- `25 * -0.10 = -2.5 bps`

That is dovish.

### Why this matters for `C`

Our working assumption is:
- more hawkish means `C` should tend to go down,
- more dovish means `C` should tend to go up.

That is why the fitted slope in the bot is negative.

Short version:
- `rates` = the market's expected interest-rate path,
- `hawkish` = higher-for-longer / more hikes / fewer cuts,
- `dovish` = lower-for-longer / more cuts / fewer hikes.

## What We Observed In The Beta Feed

This strategy did not come out of nowhere. It came from repeated observations in our logs.

### 1. The rates markets are active and coherent

From the early observe-only pass:
- `R_CUT`, `R_HOLD`, and `R_HIKE` were among the most active books.
- Their sum stayed very close to `1000`, which is exactly what we would expect if they behave like a coherent probability system.

That told us the rates complex is not background decoration. It is a live state variable.

### 2. `C` had the cleanest relationship to rates

From the rates lead-lag analyzer in [analyze_rates_leadlag.py](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/data_collection/analyze_rates_leadlag.py):

On the 5-minute sample:
- `C` had strong negative correlation to rate-state changes:
  - about `-0.62` at `1s`
  - about `-0.73` at `2s`
  - about `-0.80` at `5s`
  - about `-0.88` at `30s`

On the clean 10-minute run:
- `C` again looked strongest:
  - about `-0.51` at `1s`
  - about `-0.58` at `2s`
  - about `-0.63` at `5s`
  - about `-0.81` at `30s`

That is exactly the kind of repeated structure we want.

### 3. `A` and ETF were noisier

We did not see the same clean short-horizon relationship for `A` or ETF.
- `A` looked more idiosyncratic and earnings-driven.
- ETF mixed multiple influences together.
- `C` was the cleanest place to express a rates view.

### 4. The signal is sparse, not constant

At the analyzer default settings:
- threshold = `0.5 bps`
- cooldown = `2.0s`

we saw roughly:
- `2` detected shocks in a 5-minute sample
- `8` detected shocks in a clean 10-minute sample

That is actually encouraging. It means this strategy is selective. We are not trying to force a trade every second.

### 5. The fitted slope was stable enough to be usable

Empirically, the relationship between rate changes and `C` changes looked close to:
- `C move ≈ -3.3 * rate_state_move`

That is why the bot uses `c_beta_per_rate_bps = -3.3`.

## What The Bot Actually Does

Implementation: [rates_led_c_bot.py](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/strategies/rates_led_c_bot.py)

### 1. Build a live rates state

In [rates_led_c_bot.py#L78](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/strategies/rates_led_c_bot.py#L78):

- `rate_state_bps = 25 * ((R_HIKE - R_CUT) / 1000)`

Interpretation:
- more `R_HIKE` relative to `R_CUT` means more hawkish,
- less means more dovish.

This is not a full macro model. It is just a compact live summary of the rates complex.

### 2. Compare now versus a short lookback

In [rates_led_c_bot.py#L116](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/strategies/rates_led_c_bot.py#L116):

- look back `2.0` seconds,
- compute `rate_change`,
- compute `c_change`.

### 3. Predict how much `C` should have moved

In [rates_led_c_bot.py#L123](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/strategies/rates_led_c_bot.py#L123):

- `predicted_c_change = c_beta_per_rate_bps * rate_change`

Currently:
- `c_beta_per_rate_bps = -3.3`

### 4. Measure the lag

In [rates_led_c_bot.py#L124](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/strategies/rates_led_c_bot.py#L124):

- `lag = predicted_c_change - c_change`

Interpretation:
- `lag > 0`: `C` looks too low relative to rates, so buy
- `lag < 0`: `C` looks too high relative to rates, so sell

### 5. Only trade meaningful moves

The bot refuses to act on tiny wiggles.

In [rates_led_c_bot.py#L125](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/strategies/rates_led_c_bot.py#L125):
- if macro news is recent, use looser thresholds,
- otherwise use tighter thresholds.

That reflects the idea that a small move right after CPI or FedSpeak is more informative than the same move in a quiet regime.

### 6. Convert the signal into an action

The strategy layer is in [rates_led_c_bot.py#L156](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/strategies/rates_led_c_bot.py#L156):
- if flat and the lag is strong enough, emit an entry action,
- if in position and the lag has closed or the hold timer expired, emit an exit action.

The execution layer is shared and action-based.
That means the strategy says what it wants, and the shared executor handles the order logistics.

### 7. Separate adverse selection from net PnL

The current bot uses two different post-entry measurements:
- `post_entry_move_ticks`: how far the mid moved after entry, measured relative to the entry mid,
- `net_unrealized_ticks`: how far we are up or down relative to the actual fill price.

That distinction matters.

It lets us treat:
- `adverse_stop` as a pure post-entry move filter, which is closer to adverse selection,
- `take_profit` as a net-economics filter, which properly includes the spread we paid to enter.

This is cleaner than using one number for both jobs.

## Current Hyperparameters

Yes, this bot has hyperparameters, and they are all explicit in `BotConfig` and exposed through CLI args.

Current defaults are in [rates_led_c_bot.py#L21](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/strategies/rates_led_c_bot.py#L21).

There is also a practical execution switch:

- `--force-market-orders`: send true market orders instead of aggressive limit orders at the current touch.

That flag is useful when we suspect the main pathology is getting stuck in positions because our marketable limits are arriving to a stale book and turning into resting orders.

### Signal hyperparameters

| Parameter | Current value | What it controls |
|---|---:|---|
| `shock_lookback_seconds` | `2.0` | how far back we compare rates and `C` |
| `news_window_seconds` | `4.0` | how long after macro news we treat the regime as news-conditioned |
| `min_rate_change_with_news_bps` | `0.5` | minimum rate move to care about when news is recent |
| `min_rate_change_without_news_bps` | `1.25` | minimum rate move to care about in quiet periods |
| `c_beta_per_rate_bps` | `-3.3` | slope mapping rates move to expected `C` move |
| `entry_lag_with_news` | `6.0` | lag threshold to enter after recent macro news |
| `entry_lag_without_news` | `10.0` | lag threshold to enter without recent macro news |

### Exit and risk hyperparameters

| Parameter | Current value | What it controls |
|---|---:|---|
| `exit_lag_abs` | `2.5` | exit once the lag has mostly closed |
| `min_hold_seconds` | `0.75` | minimum time to stay in the trade before stop/take-profit exits can fire |
| `base_hold_seconds` | `2.0` | baseline hold time before the dynamic lag-based extension |
| `hold_seconds_per_entry_lag` | `0.35` | additional hold time granted for larger entry lag signals |
| `hold_lag_cap` | `20.0` | cap on how much entry lag can extend the hold limit |
| `max_hold_seconds` | `6.0` | hard maximum hold time |
| `adverse_move_ticks` | `4.0` | post-entry move against us, measured from the entry mid, that triggers an adverse stop |
| `take_profit_ticks` | `10.0` | net mark-to-fill gain that triggers profit taking |
| `order_size` | `1` | entry size |
| `max_position` | `1` | maximum intended position |
| `max_c_spread` | `14` | don’t trade if `C` spread is too wide |
| `min_trade_cooldown_seconds` | `1.5` | cooldown between trades |
| `stale_order_seconds` | `1.0` | cancel if an order sits too long |
| `refresh_interval_seconds` | `0.5` | periodic decision cadence |
| `status_interval_seconds` | `5.0` | status logging cadence |
| `earnings_cooldown_seconds` | `6.0` | pause around earnings |

### What these hyperparameters really mean

These are not “ML hyperparameters” in the usual sense. They are mostly:
- microstructure thresholds,
- horizon choices,
- risk controls,
- and trigger sensitivity.

So when we tune them, we are really deciding:
- how fast the lead-lag should be,
- how selective we want to be,
- how small a move is worth acting on,
- how quickly we give up if the catch-up does not happen,
- and how much post-entry adverse movement we are willing to tolerate.

## Why The Thresholds Make Sense

The thresholds are trying to balance two competing problems:

### If thresholds are too loose
- we trade on noise,
- we churn,
- we pay spread for tiny non-signals,
- we overfit to random book motion.

### If thresholds are too strict
- we miss real propagations,
- we trade too rarely,
- we may only catch huge obvious moves that everyone else already saw.

So the current defaults are just a first sensible middle ground, not sacred values.

## Why We Pause Around Earnings

In [rates_led_c_bot.py#L222](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/strategies/rates_led_c_bot.py#L222), the bot pauses around earnings.

That is deliberate.

Around earnings, `C` can move for reasons that have nothing to do with rates. So a rates-only propagation model is less trustworthy in that window.

This is a good example of the broader philosophy:
- trade the slice of reality we understand,
- and step back when a different force is clearly dominant.

## What Success Looks Like

This strategy should work best when:
- macro information hits the rates complex first,
- `C` lags by a small but real amount,
- the lag closes within a few seconds,
- and spreads are not too wide.

The ideal trade is:
- sparse,
- interpretable,
- short-lived,
- and easy to explain after the fact.

## What Failure Looks Like

This strategy should fail when:
- `C` already updates as fast as the rates books,
- the `-3.3` slope is wrong for the current round,
- the move in rates is not actually informative for `C`,
- the strategy gets chewed up by spread on tiny false positives,
- or another force is dominating `C`.

Those are good failure modes because they are diagnosable.

## Why I Still Like This Strategy

I still like it because it has the properties we want in an early competition strategy:
- narrow scope,
- strong economic story,
- backed by actual feed observations,
- easy to monitor,
- easy to falsify,
- easy to tune.

It is not trying to be the whole bot. It is trying to be one clean edge.

## Current One-Line Summary

The strategy is:
- use the rates prediction markets as the fast state variable,
- estimate what `C` should have done over the last few seconds,
- trade only when `C` still looks late,
- and exit quickly once that lag closes or the time stop hits.

## Example Command

A good starting live run is the balanced profile below. It is active enough to trade, but still selective enough that we are not firing on every wiggle.

```bash
cd /users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making
source ../.venv/bin/activate
python strategies/rates_led_c_bot.py \
  --duration 900 \
  --order-size 1 \
  --max-position 1 \
  --shock-lookback-seconds 2.0 \
  --news-window-seconds 4.0 \
  --earnings-cooldown-seconds 6.0 \
  --min-rate-change-with-news-bps 0.45 \
  --min-rate-change-without-news-bps 0.90 \
  --c-beta-per-rate-bps -3.3 \
  --entry-lag-with-news 5.0 \
  --entry-lag-without-news 8.0 \
  --exit-lag-abs 2.5 \
  --min-hold-seconds 0.75 \
  --base-hold-seconds 2.0 \
  --hold-seconds-per-entry-lag 0.30 \
  --hold-lag-cap 20.0 \
  --max-hold-seconds 5.5 \
  --adverse-move-ticks 3.0 \
  --take-profit-ticks 8.0 \
  --min-trade-cooldown-seconds 1.0 \
  --max-c-spread 14 \
  --stale-order-seconds 0.75 \
  --refresh-interval-seconds 0.5 \
  --status-interval-seconds 5.0 \
  --log-dir logs/rates-led-c-live-$(date +%Y%m%d-%H%M%S)
```

This writes both:
- `events.jsonl` for the raw exchange/event stream
- `strategy.log` for the human-readable strategy logs

into the same log folder.

## Recommended Scaled Starting Profile

If we want the rates bot to size up a little when the lag is clearly stronger, this is the profile I would start with:

```bash
cd /users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making
source ../.venv/bin/activate
python strategies/rates_led_c_bot.py \
  --duration 900 \
  --order-size 1 \
  --max-position 2 \
  --shock-lookback-seconds 2.0 \
  --news-window-seconds 4.0 \
  --earnings-cooldown-seconds 6.0 \
  --min-rate-change-with-news-bps 0.45 \
  --min-rate-change-without-news-bps 0.90 \
  --c-beta-per-rate-bps -3.3 \
  --entry-lag-with-news 5.0 \
  --entry-lag-without-news 8.0 \
  --entry-lag-per-extra-unit 5.0 \
  --exit-lag-abs 2.5 \
  --min-hold-seconds 0.75 \
  --base-hold-seconds 2.0 \
  --hold-seconds-per-entry-lag 0.30 \
  --hold-lag-cap 20.0 \
  --max-hold-seconds 5.5 \
  --adverse-move-ticks 3.0 \
  --take-profit-ticks 8.0 \
  --min-trade-cooldown-seconds 1.0 \
  --max-c-spread 14 \
  --stale-order-seconds 0.75 \
  --refresh-interval-seconds 0.5 \
  --status-interval-seconds 5.0 \
  --log-dir logs/rates-led-c-live-$(date +%Y%m%d-%H%M%S)
```

Interpretation:

- a normal qualifying lag trades `1` unit,
- a clearly larger lag can scale to `2`,
- and we still avoid letting the strategy pyramid too aggressively.

With `entry_lag_per_extra_unit = 5.0`, a rough mental model is:

- with-news threshold around `5` -> `1` unit,
- with-news lag around `10` -> `2` units,
- no-news threshold around `8` -> `1` unit,
- no-news lag around `13` -> `2` units,

all clipped by `--max-position`.

## How To Think About Rates Scaling

Why I like this scaled profile:

- `max-position 2`: lets us scale a bit, but keeps us from overcommitting in `C`.
- `entry-lag-per-extra-unit 5.0`: a noticeably stronger lag is required before we add the second unit.
- `min-rate-change-without-news-bps 0.90` and `entry-lag-without-news 8.0`: active enough to trade, but still filtering random noise.
- `adverse-move-ticks 3.0` and `take-profit-ticks 8.0`: fairly quick risk control, consistent with a short-horizon propagation trade.

Practical interpretation:

- with-news lag around `5` -> `1` unit,
- with-news lag around `10` -> `2` units,
- no-news lag around `8` -> `1` unit,
- no-news lag around `13` -> `2` units,

all clipped by `--max-position`.

So the scaling rule is not:
- “trade bigger whenever the signal is nonzero,”

it is:
- “earn the extra unit only when the lag is materially stronger than the normal entry threshold.”

That keeps the strategy from pyramiding on marginal moves while still letting us press a cleaner propagation when the evidence is stronger.
