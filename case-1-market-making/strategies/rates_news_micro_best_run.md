# Rates News Micro: Best Live Run Command

This is the exact parameter set from the strong run profile (`order_size=2`) for a 15-minute live session.

```bash
python strategies/rates_news_micro_bot.py \
  --duration 900 \
  --order-size 2 \
  --max-units 30 \
  --signal-strength-per-extra-unit 0.5 \
  --cpi-min-surprise 0.0002 \
  --force-market-orders \
  --cpi-strength-scale 10000 \
  --fedspeak-min-abs-score 20 \
  --fedspeak-use-template-scores \
  --fedspeak-score-map-path research/artifacts/fedspeak_template_score_map.json \
  --fedspeak-proportional-sizing \
  --fedspeak-score-at-max-units 80 \
  --signal-window-seconds 2.0 \
  --min-hold-seconds 0.40 \
  --base-hold-seconds 0.90 \
  --max-hold-seconds 3.5 \
  --adverse-move-ticks 8.0 \
  --take-profit-ticks 14.0 \
  --max-hike-spread 14 \
  --max-cut-spread 14 \
  --max-component-age-seconds 1.0 \
  --stale-order-seconds 0.75 \
  --min-trade-cooldown-seconds 0.5 \
  --resolution-flatten \
  --resolution-cooldown-seconds 60 \
  --refresh-interval-seconds 0.20 \
  --status-interval-seconds 5.0 \
  --log-dir logs/rates-news-micro-live-$(date +%Y%m%d-%H%M%S)
```

If the template score map is absent, the bot will log a warning and fall back to keyword-based FedSpeak scoring.
