# Current Hyperparameters

These are the current live-run command lines we are using for the two active Case 1 bots.

## Setup

```bash
cd /users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making
source ../.venv/bin/activate
```

## ETF Basket Residual Bot

How these were chosen:

- The core ETF fair-value coefficients come from the alpha-lab fit and observation pass:
  - `basket_intercept = 37.04`
  - `basket_weight_a = 0.992`
  - `basket_weight_b = 1.041`
  - `basket_weight_c = 0.933`
- The alpha-lab report ranked `etf_basket_residual` as the strongest candidate, with the best row at `5.0s` horizon and strong out-of-sample behavior.
- The remaining parameters are not “fit coefficients”; they are trading controls layered on top:
  - entry / exit residual thresholds,
  - size scaling,
  - spread and freshness gates,
  - short-horizon hold / stop / take-profit logic,
  - and the `--force-market-orders` experiment to reduce stuck exits.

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

Small notes:

- `--max-position 3`: let the bot scale, but keep inventory bounded.
- `--force-market-orders`: explicitly test whether faster exits beat the extra slippage.
- `--entry-residual-abs 14.0`: require a meaningful dislocation before the first unit.
- `--entry-residual-per-extra-unit 10.0`: each extra unit must be earned by a clearly larger residual.
- `--exit-residual-abs 4.0`: flatten once most of the dislocation is gone.
- `--max-etf-spread 10` and `--max-component-age-seconds 1.25`: try to avoid trading on stale/noisy basket inputs.
- `--max-hold-seconds 5.5`: keep it as a short-horizon residual trade, not a long conviction hold.

## Rates-Led C Bot

How these were chosen:

- The rates state comes from the prediction markets:
  - `rate_state_bps = 25 * ((R_HIKE - R_CUT) / 1000)`
- The `c_beta_per_rate_bps = -3.3` slope and the short-horizon trigger idea came from the lead-lag analysis on our collected beta logs.
- `C` looked like the cleanest rates-sensitive product, especially over short horizons, so the bot focuses on `C` only.
- The rest of the parameters are execution and risk choices:
  - how large a rates move we require,
  - how much lag `C` must show before we enter,
  - how quickly we scale from 1 unit to 2,
  - and how fast we cut or realize the trade.

```bash
python strategies/rates_led_c_bot.py \
  --duration 900 \
  --order-size 1 \
  --max-position 3 \
  --force-market-orders \
  --shock-lookback-seconds 2.0 \
  --news-window-seconds 4.0 \
  --earnings-cooldown-seconds 6.0 \
  --min-rate-change-with-news-bps 0.45 \
  --min-rate-change-without-news-bps 0.90 \
  --c-beta-per-rate-bps -3.3 \
  --entry-lag-with-news 5.0 \
  --entry-lag-without-news 8.0 \
  --entry-lag-per-extra-unit 4.0 \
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

Small notes:

- `--max-position 2`: let the bot press stronger rates lags a bit, but not pyramid too hard.
- `--force-market-orders`: test whether we can get out of `C` more reliably.
- `--min-rate-change-without-news-bps 0.90` and `--entry-lag-without-news 8.0`: active enough to trade, but still filter random motion.
- `--entry-lag-per-extra-unit 5.0`: the second unit only turns on for materially stronger lags.
- `--adverse-move-ticks 3.0` and `--take-profit-ticks 8.0`: keep the trade short-horizon and reactive.
- `--max-hold-seconds 5.5`: if the catch-up has not happened quickly, we stop pretending it is still the same propagation trade.





## New ETF Basketbot. 

```bash

python strategies/rates_news_micro_bot.py   --duration 900   --order-size 1   --max-units 15   --cpi-min-surprise 0.0002   --force-market-orders   --cpi-strength-scale 10000   --fedspeak-min-abs-score 20   --fedspeak-use-template-scores   --fedspeak-score-map-path research/artifacts/fedspeak_template_score_map.json   --fedspeak-proportional-sizing   --fedspeak-score-at-max-units 80   --signal-window-seconds 2.0   --min-hold-seconds 0.40   --base-hold-seconds 0.90   --max-hold-seconds 2.5   --adverse-move-ticks 8.0   --take-profit-ticks 14.0   --max-hike-spread 14   --max-cut-spread 14   --max-component-age-seconds 1.0   --stale-order-seconds 0.75   --min-trade-cooldown-seconds 0.5   --resolution-flatten   --resolution-cooldown-seconds 60   --refresh-interval-seconds 0.20   --status-interval-seconds 5.0   --log-dir logs/rates-news-micro-live-$(date +%Y%m%d-%H%M%S)```





## Current best config. 
# /users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/logs/rates-news-micro-live-20260404-202115
python strategies/rates_news_micro_bot.py   --duration 900   --order-size 2   --max-units 15 --signal-strength-per-extra-unit 1.0  --cpi-min-surprise 0.0002   --force-market-orders   --cpi-strength-scale 10000   --fedspeak-min-abs-score 20   --fedspeak-use-template-scores   --fedspeak-score-map-path research/artifacts/fedspeak_template_score_map.json   --fedspeak-proportional-sizing --fedspeak-score-at-max-units 80   --signal-window-seconds 2.0   --min-hold-seconds 0.40   --base-hold-seconds 0.90   --max-hold-seconds 2.5   --adverse-move-ticks 8.0   --take-profit-ticks 14.0   --max-hike-spread 14   --max-cut-spread 14   --max-component-age-seconds 1.0   --stale-order-seconds 0.75   --min-trade-cooldown-seconds 0.5   --resolution-flatten   --resolution-cooldown-seconds 60   --refresh-interval-seconds 0.20   --status-interval-seconds 5.0   --log-dir logs/rates-news-micro-live-$(date +%Y%m%d-%H%M%S)


##   --signal-strength-per-extra-unit 1.0 \ this is unchaged right now


python strategies/rates_news_micro_bot.py   --duration 900   --order-size 5   --max-units 25 --signal-strength-per-extra-unit 1.0  --cpi-min-surprise 0.0002   --force-market-orders   --cpi-strength-scale 10000   --fedspeak-min-abs-score 20   --fedspeak-use-template-scores   --fedspeak-score-map-path research/artifacts/fedspeak_template_score_map.json   --fedspeak-proportional-sizing --fedspeak-score-at-max-units 80   --signal-window-seconds 2.0   --min-hold-seconds 0.40   --base-hold-seconds 0.90   --max-hold-seconds 2.5   --adverse-move-ticks 8.0   --take-profit-ticks 14.0   --max-hike-spread 14   --max-cut-spread 14   --max-component-age-seconds 1.0   --stale-order-seconds 0.75   --min-trade-cooldown-seconds 0.5   --resolution-flatten   --resolution-cooldown-seconds 60   --refresh-interval-seconds 0.20   --status-interval-seconds 5.0   --log-dir logs/rates-news-micro-live-$(date +%Y%m%d-%H%M%S)


python strategies/rates_news_micro_bot.py   --duration 900   --order-size 2   --max-units 35  --signal-strength-per-extra-unit 0.5  --cpi-min-surprise 0.0002   --force-market-orders   --cpi-strength-scale 10000   --fedspeak-min-abs-score 20   --fedspeak-use-template-scores   --fedspeak-score-map-path research/artifacts/fedspeak_template_score_map.json   --fedspeak-proportional-sizing --fedspeak-score-at-max-units 80   --signal-window-seconds 2.0   --min-hold-seconds 0.40   --base-hold-seconds 0.90   --max-hold-seconds 3.5   --adverse-move-ticks 8.0   --take-profit-ticks 18.0   --max-hike-spread 14   --max-cut-spread 14   --max-component-age-seconds 1.0   --stale-order-seconds 0.75   --min-trade-cooldown-seconds 0.5   --resolution-flatten   --resolution-cooldown-seconds 60   --refresh-interval-seconds 0.20   --status-interval-seconds 5.0   --log-dir logs/rates-news-micro-live-$(date +%Y%m%d-%H%M%S)




## Need to investigate


python strategies/rates_news_micro_bot.py   --duration 900   --order-size 3   --max-units 20 --signal-strength-per-extra-unit 1.0  --cpi-min-surprise 0.0002   --force-market-orders   --cpi-strength-scale 10000   --fedspeak-min-abs-score 20   --fedspeak-use-template-scores   --fedspeak-score-map-path research/artifacts/fedspeak_template_score_map.json   --fedspeak-proportional-sizing --fedspeak-score-at-max-units 80   --signal-window-seconds 2.0   --min-hold-seconds 0.40   --base-hold-seconds 0.90   --max-hold-seconds 2.5   --adverse-move-ticks 8.0   --take-profit-ticks 15.0   --max-hike-spread 14   --max-cut-spread 14   --max-component-age-seconds 1.0   --stale-order-seconds 0.75   --min-trade-cooldown-seconds 0.5   --resolution-flatten   --resolution-cooldown-seconds 60   --refresh-interval-seconds 0.20   --status-interval-seconds 5.0   --log-dir logs/rates-news-micro-live-$(date +%Y%m%d-%H%M%S)




# New ideas

python strategies/rates_news_micro_bot.py   --duration 900   --order-size 2   --max-units 15 --signal-strength-per-extra-unit 1.0  --cpi-min-surprise 0.0002   --force-market-orders   --cpi-strength-scale 10000   --fedspeak-min-abs-score 20   --fedspeak-use-template-scores   --fedspeak-score-map-path research/artifacts/fedspeak_template_score_map.json   --fedspeak-proportional-sizing --fedspeak-score-at-max-units 80   --signal-window-seconds 2.0   --min-hold-seconds 0.40   --base-hold-seconds 0.90   --max-hold-seconds 2.5   --adverse-move-ticks 8.0   --take-profit-ticks 14.0   --max-hike-spread 14   --max-cut-spread 14   --max-component-age-seconds 1.0   --stale-order-seconds 0.75   --min-trade-cooldown-seconds 0.2   --resolution-flatten   --resolution-cooldown-seconds 60   --refresh-interval-seconds 0.20   --status-interval-seconds 5.0   --log-dir logs/rates-news-micro-live-$(date +%Y%m%d-%H%M%S)





# ETF BOT

python strategies/etf_basket_rv_bot.py \
  --duration 900 \
  --order-size 3 \
  --max-position 30 \
   --force-market-orders \
  --entry-size-intercept 3 \
  --require-conversion-edge \
  --min-conversion-edge 0.0 \
  --conversion-fee-ticks 5.0 \
  --basket-intercept 37.04 \
  --basket-weight-a 0.992 \
  --basket-weight-b 1.041 \
  --basket-weight-c 0.933 \
  --entry-residual-abs 14.0 \
  --entry-residual-per-extra-unit 10.0 \
  --exit-residual-abs 3.0 \
  --min-hold-seconds 0.75 \
  --base-hold-seconds 1.75 \
  --hold-seconds-per-entry-residual 0.18 \
  --hold-residual-cap 40.0 \
  --max-hold-seconds 6.5 \
  --adverse-move-ticks 10.0 \
  --take-profit-ticks 12.0 \
  --min-trade-cooldown-seconds 0.75 \
  --max-etf-spread 10 \
  --max-component-age-seconds 1.25 \
  --news-cooldown-seconds 2.0 \
  --earnings-cooldown-seconds 6.0 \
  --stale-order-seconds 0.5 \
  --refresh-interval-seconds 0.5 \
  --status-interval-seconds 5.0 \
  --log-dir logs/etf-basket-rv-live-$(date +%Y%m%d-%H%M%S)


  /users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/logs/etf-basket-rv-live-20260405-120801
  



# One I really like, has been very consistent. 

python strategies/rates_news_micro_bot.py   --duration 900   --order-size 2   --max-units 30   --signal-strength-per-extra-unit 0.5   --cpi-min-surprise 0.0002   --force-market-orders   --cpi-strength-scale 10000   --fedspeak-min-abs-score 20   --fedspeak-use-template-scores   --fedspeak-score-map-path research/artifacts/fedspeak_template_score_map.json   --fedspeak-proportional-sizing   --fedspeak-score-at-max-units 80   --signal-window-seconds 2.0   --min-hold-seconds 0.40   --base-hold-seconds 0.90   --max-hold-seconds 3.5   --adverse-move-ticks 8.0   --take-profit-ticks 20.0   --max-hike-spread 14   --max-cut-spread 14   --max-component-age-seconds 1.0   --stale-order-seconds 0.75   --min-trade-cooldown-seconds 0.2   --resolution-flatten   --resolution-cooldown-seconds 60   --refresh-interval-seconds 0.20   --status-interval-seconds 5.0   --log-dir logs/rates-news-micro-live-$(date +%Y%m%d-%H%M%S)



# not making any money......
python strategies/rates_news_micro_bot.py   --duration 900   --order-size 3   --max-units 40   --signal-strength-per-extra-unit 0.5   --cpi-min-surprise 0.0002   --force-market-orders   --cpi-strength-scale 10000   --fedspeak-min-abs-score 20   --fedspeak-use-template-scores   --fedspeak-score-map-path research/artifacts/fedspeak_template_score_map.json   --fedspeak-proportional-sizing   --fedspeak-score-at-max-units 80   --signal-window-seconds 4.0   --min-hold-seconds 0.40   --base-hold-seconds 0.90   --max-hold-seconds 3.5   --adverse-move-ticks 8.0   --take-profit-ticks 20.0   --max-hike-spread 14   --max-cut-spread 14   --max-component-age-seconds 1.0   --stale-order-seconds 0.75   --min-trade-cooldown-seconds 0.2   --resolution-flatten   --resolution-cooldown-seconds 60   --refresh-interval-seconds 0.20   --status-interval-seconds 5.0   --log-dir logs/rates-news-micro-live-$(date +%Y%m%d-%H%M%S)




# Good Combo:

python strategies/rates_news_micro_bot.py   --duration 900   --order-size 2   --max-units 30   --signal-strength-per-extra-unit 0.5   --cpi-min-surprise 0.0002   --force-market-orders   --cpi-strength-scale 10000   --fedspeak-min-abs-score 20   --fedspeak-use-template-scores   --fedspeak-score-map-path research/artifacts/fedspeak_template_score_map.json   --fedspeak-proportional-sizing   --fedspeak-score-at-max-units 80   --signal-window-seconds 2.0   --min-hold-seconds 0.40   --base-hold-seconds 0.90   --max-hold-seconds 3.5   --adverse-move-ticks 8.0   --take-profit-ticks 20.0   --max-hike-spread 14   --max-cut-spread 14   --max-component-age-seconds 1.0   --stale-order-seconds 0.75   --min-trade-cooldown-seconds 0.2   --resolution-flatten   --resolution-cooldown-seconds 60   --refresh-interval-seconds 0.20   --status-interval-seconds 5.0   --log-dir logs/rates-news-micro-live-$(date +%Y%m%d-%H%M%S)


python strategies/etf_swap_arb.py   --duration 900   --min-arb-profit 2.0   --log-dir logs/etf-swap-arb-live-$(date +%Y%m%d-%H%M%S)




## Combination that has been getting 40k+ PNL



python strategies/rates_news_micro_bot.py   --duration 900   --order-size 2   --max-units 30   --signal-strength-per-extra-unit 0.5   --cpi-min-surprise 0.0002   --force-market-orders   --cpi-strength-scale 10000   --fedspeak-min-abs-score 20   --fedspeak-use-template-scores   --fedspeak-score-map-path research/artifacts/fedspeak_template_score_map.json   --fedspeak-proportional-sizing   --fedspeak-score-at-max-units 80   --signal-window-seconds 2.0   --min-hold-seconds 0.40   --base-hold-seconds 0.90   --max-hold-seconds 3.5   --adverse-move-ticks 8.0   --take-profit-ticks 20.0   --max-hike-spread 14   --max-cut-spread 14   --max-component-age-seconds 1.0   --stale-order-seconds 0.75   --min-trade-cooldown-seconds 0.2   --resolution-flatten   --resolution-cooldown-seconds 60   --refresh-interval-seconds 0.20   --status-interval-seconds 5.0   --log-dir logs/rates-news-micro-live-$(date +%Y%m%d-%H%M%S)




# This command two times
python strategies/old_etf_swap_arb.py \
  --duration 900 \
  --min-arb-profit 2.0 \
  --max-arb-size 40 \
  --log-dir logs/etf-swap-arb-live-$(date +%Y%m%d-%H%M%S)
