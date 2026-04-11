# Strategies Authoring Guide

This guide defines how to add a new strategy and how to document it.

## Goal

Every strategy in this folder should be:

- empirically motivated,
- operationally safe,
- easy to run and tune,
- and clearly documented for future iteration.

## Required Files

When adding a strategy `foo_bot.py`, also add:

- `foo_bot_README.md`

No strategy should be merged without its README.

## Strategy Implementation Checklist

1. Use the modern execution/runtime pattern (same style as `rates_led_c_bot.py` / `etf_basket_rv_bot.py`).
2. Include hard risk controls:
   - position caps,
   - spread/freshness guards,
   - stale-order handling,
   - adverse/take-profit/time-based exits where appropriate.
3. Expose key knobs via CLI args with sensible defaults.
4. Ensure structured logging for submit/fill/cancel/status.
5. Write run metadata (`write_run_metadata`) so runs are reproducible.
6. Compile-check before handoff (`python -m py_compile ...`).

## README Requirements (Mandatory)

Every strategy README must include these sections:

1. **Motivation** (required)
2. Signal Definition
3. Execution / Thesis
4. Risk Controls
5. Tuning Guidance
6. Baseline Run Command
7. Known Limitations

### Motivation Section Rules

The Motivation section is required and must include:

- what inefficiency the strategy targets,
- why we believe it exists,
- evidence from logs/research (at least 2 concrete metrics),
- and why this strategy is useful relative to existing bots (complementary vs overlapping).

If there is no evidence yet, state that clearly and label the bot as exploratory.

## README Template

Use this template when creating a new strategy README:

````md
# <Strategy Name>

## Motivation

<Describe inefficiency and evidence. Include metrics and source logs/reports.>

## Signal Definition

<Define signal math and decision thresholds.>

## Execution / Thesis

<Explain how orders are placed and why this execution style matches the alpha.>

## Risk Controls

<List position, spread, freshness, cooldown, stale-order, and exit guards.>

## Tuning Guidance

<Explain which knobs to tune first and expected effects/tradeoffs.>

## Baseline Run

```bash
python strategies/<file>.py \
  --duration 900 \
  --log-dir logs/<name>-live-$(date +%Y%m%d-%H%M%S)
```

## Known Limitations

<State failure modes and where model assumptions can break.>
````

## Suggested Review Pass Before Running Live

1. Dry-run/smoke test compiles and starts.
2. Confirm status logs include key signal + risk state.
3. Confirm cancel/fill loops are stable (no repeated orphan spam).
4. Run 5–15 minute live test at minimum size.
5. Produce post-run distribution analysis before increasing risk.

## On Options

Based on extensive empirical scans across 12 hours of observation logs (`logs/obs-long-12h`):
- **Put-Call Parity Arbitrage (`C - P = S - K`)**: **0.0%** profitable opportunities found across all strikes (950, 1000, 1050). The exchange intrinsically bounds options pricing tightly within the bid-ask spread of the underlying components.
- **Box Spreads**: **0** profitable box spread arbitrages found. The cost of legging into or out of a multi-leg options box always identically matches or exceeds the theoretical value of the spread (`K2 - K1`).

**Conclusion**: The options market in this environment is 100% efficient regarding risk-free structural arbitrage. Do not dedicate execution bandwidth to options parity bots unless the exchange mechanics fundamentally change.
