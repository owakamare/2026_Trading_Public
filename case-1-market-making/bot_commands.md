# Case 1 Bot Commands

All commands below assume the repo-local Python environment.

## Setup

From the repo root:

```bash
cd /users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making
source ../.venv/bin/activate
```

The bots load credentials from `case-1-market-making/.env` by default.

## Data Collection

### 15-minute observe-only collection

```bash
python data_collection/collect_beta_data.py \
  --duration 900 \
  --snapshot-every 1
```

`900` seconds = `15` minutes.

### 15-minute observe-only collection with fixed log folder

```bash
python data_collection/collect_beta_data.py \
  --duration 900 \
  --snapshot-every 1 \
  --log-dir logs/obs-15min
```

That writes the raw event feed to:

```bash
logs/obs-15min/events.jsonl
```

## Rates-Led C Bot

This is the `C`-only rates propagation bot.

### Dry run

```bash
python strategies/rates_led_c_bot.py \
  --dry-run \
  --duration 120 \
  --log-dir logs/rates-led-c-dryrun-$(date +%Y%m%d-%H%M%S)
```

### Live run

```bash
python strategies/rates_led_c_bot.py \
  --duration 600 \
  --log-dir logs/rates-led-c-live-$(date +%Y%m%d-%H%M%S)
```

### Live run with explicit thresholds

```bash
python strategies/rates_led_c_bot.py \
  --duration 600 \
  --order-size 1 \
  --max-position 1 \
  --shock-lookback-seconds 2.0 \
  --news-window-seconds 4.0 \
  --earnings-cooldown-seconds 6.0 \
  --min-rate-change-with-news-bps 0.5 \
  --min-rate-change-without-news-bps 1.25 \
  --c-beta-per-rate-bps -3.3 \
  --entry-lag-with-news 6.0 \
  --entry-lag-without-news 10.0 \
  --exit-lag-abs 2.5 \
  --min-hold-seconds 0.75 \
  --base-hold-seconds 2.0 \
  --hold-seconds-per-entry-lag 0.35 \
  --hold-lag-cap 20.0 \
  --max-hold-seconds 6.0 \
  --adverse-move-ticks 4.0 \
  --take-profit-ticks 10.0 \
  --min-trade-cooldown-seconds 1.5 \
  --max-c-spread 14 \
  --stale-order-seconds 1.0 \
  --refresh-interval-seconds 0.5 \
  --status-interval-seconds 5.0 \
  --log-dir logs/rates-led-c-live-$(date +%Y%m%d-%H%M%S)
```

### Recommended balanced starting profile

This version is a bit more active than the strict defaults, but still selective enough that we are not firing on every wiggle.

```bash
python strategies/rates_led_c_bot.py \
  --duration 600 \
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

### Recommended scaled starting profile

This version still stays selective, but allows the bot to scale from `1` to `2` units when the lag is materially stronger.

```bash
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

### Same profile, but force true market orders

Use this when we specifically want to test whether faster flattening and fewer stuck exits outweigh the extra slippage.

```bash
python strategies/rates_led_c_bot.py \
  --duration 900 \
  --order-size 1 \
  --max-position 2 \
  --force-market-orders \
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

## ETF Basket Residual Bot

This is the `ETF`-only taker bot using basket residual mean reversion against `A/B/C`.

### Dry run

```bash
python strategies/etf_basket_rv_bot.py \
  --dry-run \
  --duration 120 \
  --log-dir logs/etf-basket-rv-dryrun-$(date +%Y%m%d-%H%M%S)
```

### Live run

```bash
python strategies/etf_basket_rv_bot.py \
  --duration 600 \
  --log-dir logs/etf-basket-rv-live-$(date +%Y%m%d-%H%M%S)
```

### Live run with explicit alpha-lab fit and risk knobs

```bash
python strategies/etf_basket_rv_bot.py \
  --duration 600 \
  --order-size 1 \
  --max-position 1 \
  --basket-intercept 37.04 \
  --basket-weight-a 0.992 \
  --basket-weight-b 1.041 \
  --basket-weight-c 0.933 \
  --entry-residual-abs 12.0 \
  --exit-residual-abs 3.0 \
  --min-hold-seconds 0.75 \
  --base-hold-seconds 2.0 \
  --hold-seconds-per-entry-residual 0.20 \
  --hold-residual-cap 40.0 \
  --max-hold-seconds 7.0 \
  --adverse-move-ticks 4.0 \
  --take-profit-ticks 10.0 \
  --min-trade-cooldown-seconds 1.0 \
  --max-etf-spread 12 \
  --max-component-age-seconds 1.5 \
  --news-cooldown-seconds 2.0 \
  --earnings-cooldown-seconds 6.0 \
  --stale-order-seconds 1.0 \
  --refresh-interval-seconds 0.5 \
  --status-interval-seconds 5.0 \
  --log-dir logs/etf-basket-rv-live-$(date +%Y%m%d-%H%M%S)
```

### Recommended scaled starting profile

```bash
python strategies/etf_basket_rv_bot.py \
  --duration 900 \
  --order-size 1 \
  --max-position 3 \
  --basket-intercept 37.04 \
  --basket-weight-a 0.992 \
  --basket-weight-b 1.041 \
  --basket-weight-c 0.933 \
  --entry-residual-abs 14.0 \
  --entry-residual-per-extra-unit 10.0 \
  --exit-residual-abs 4.0 \
  --min-hold-seconds 0.75 \
  --base-hold-seconds 1.75 \
  --hold-seconds-per-entry-residual 0.18 \
  --hold-residual-cap 40.0 \
  --max-hold-seconds 5.5 \
  --adverse-move-ticks 5.0 \
  --take-profit-ticks 12.0 \
  --min-trade-cooldown-seconds 0.75 \
  --max-etf-spread 10 \
  --max-component-age-seconds 1.25 \
  --news-cooldown-seconds 2.0 \
  --earnings-cooldown-seconds 6.0 \
  --stale-order-seconds 0.75 \
  --refresh-interval-seconds 0.5 \
  --status-interval-seconds 5.0 \
  --log-dir logs/etf-basket-rv-live-$(date +%Y%m%d-%H%M%S)
```

### Same profile, but force true market orders

Use this when we want to prioritize getting filled and flattening over price protection.

```bash
python strategies/etf_basket_rv_bot.py \
  --duration 900 \
  --order-size 1 \
  --max-position 3 \
  --force-market-orders \
  --basket-intercept 37.04 \
  --basket-weight-a 0.992 \
  --basket-weight-b 1.041 \
  --basket-weight-c 0.933 \
  --entry-residual-abs 14.0 \
  --entry-residual-per-extra-unit 10.0 \
  --exit-residual-abs 4.0 \
  --min-hold-seconds 0.75 \
  --base-hold-seconds 1.75 \
  --hold-seconds-per-entry-residual 0.18 \
  --hold-residual-cap 40.0 \
  --max-hold-seconds 5.5 \
  --adverse-move-ticks 5.0 \
  --take-profit-ticks 12.0 \
  --min-trade-cooldown-seconds 0.75 \
  --max-etf-spread 10 \
  --max-component-age-seconds 1.25 \
  --news-cooldown-seconds 2.0 \
  --earnings-cooldown-seconds 6.0 \
  --stale-order-seconds 0.75 \
  --refresh-interval-seconds 0.5 \
  --status-interval-seconds 5.0 \
  --log-dir logs/etf-basket-rv-live-$(date +%Y%m%d-%H%M%S)
```

## Notes

- `--duration 0` means the bot runs until you stop it with `Ctrl+C`.
- All bots write logs under `case-1-market-making/logs/`.
- The rates-led bot now logs explicit submit, fill, and cancel events in the terminal.
- If you start mid-round, you may inherit existing positions from the exchange account.
