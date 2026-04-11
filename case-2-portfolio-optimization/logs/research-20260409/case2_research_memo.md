# Case 2 Research Memo

Date: 2026-04-09

## Bottom Line

The big opportunity in Case 2 still looks like **better static portfolio construction**, not high-turnover forecasting.

The non-standard takeaway is:

- the case packet talks about rebalancing and dynamic prediction,
- but the scoring mechanics heavily reward **low turnover**,
- and the strongest improvements seem to come from **constraint design, cost awareness, and robustness**, not daily alpha trading.

## What I Checked

- Read the Case 2 section of `case-packet.txt`
- Re-read `participant/submission.py` and `participant/validate.py`
- Summarized `meta.csv` and `prices.csv`
- Ran a few quick local backtests and CV sweeps against the provided evaluator

## Structural Facts That Matter

- There are `25` assets across `5` sectors, `5` names per sector.
- Sector correlations are moderately high (`~0.49` to `~0.63`), so concentration risk is real.
- Spreads are modest but not free:
  - mean spread `4.84 bps`
  - max spread `12 bps`
- Borrow is meaningful:
  - mean borrow `126 bps annual`
  - max borrow `197 bps annual`
- Simple sector drift in the full sample is strongest in sectors `3` and `4`; sectors `1` and `2` are weak to negative.

## What The Quick Tests Said

Single 4y/1y split:

- `equal_weight`: Sharpe `+0.9963`
- current `max_sharpe`: Sharpe `+1.0433`
- simple cost-aware static long-only: Sharpe `+1.2983`

3-fold time-series CV:

- `equal_weight`: mean Sharpe `+0.5153`
- current `max_sharpe`: mean Sharpe `+0.8685`
- true capped long-only max Sharpe: mean Sharpe `+0.9449`
- true capped + mild spread/borrow penalty: mean Sharpe `+0.9556`

The most useful finding is that a **real cap plus mild cost-aware expected-return penalty** beat the current portfolio in CV.

## Important Bug / Modeling Issue In Current Submission

The current `_max_sharpe_weights()` says it applies a `max_weight=0.15` cap, but after clipping it renormalizes the vector, which breaks the cap.

In the current holdout fit, the portfolio ends up roughly:

- sector 3: `75.6%`
- sector 4: `24.4%`
- top names around `23.2%`, `23.2%`, `18.0%`, `17.8%`

So the current strategy is more concentrated than it claims.

## Best New Ideas

## 1) True-Capped, Cost-Aware Static Portfolio

This is the strongest idea right now.

### Thesis

Keep the static, low-turnover structure, but optimize the portfolio we actually want:

- enforce the name cap for real,
- mildly penalize expensive-to-trade names,
- mildly penalize high-borrow names even in long-only mode as a proxy for "crowded / lower quality" names.

### Why I Like It

- directly aligned with the evaluator,
- low implementation risk,
- already showed better CV than the current submission,
- improves robustness without introducing turnover.

### Suggested objective framing

Use:

- `mu_adj = mu - a * spread - b * borrow`

then solve long-only max Sharpe with:

- `sum(w) = 1`
- `0 <= w_i <= 0.15`

This is still simple, but it is a much more honest portfolio.

## 2) Static Portfolio Ensemble Instead of One Optimizer

This is the most interesting non-standard direction.

### Thesis

Do not trust one optimizer. Build several low-turnover static sleeves and blend them:

- equal weight,
- true-capped Sharpe,
- inverse-vol,
- sector-balanced quality sleeve,
- cost-aware sparse sleeve.

Then choose the blend weights from training data or simple expanding-window CV.

### Why It Might Work

- Case 2 is only 5 years long, so one optimizer can easily overfit.
- A blend of a few stable static portfolios may preserve most of the drift signal while reducing estimation error.
- This is "dynamic" in a portfolio-construction sense without paying daily rebalance costs.

### Important note

A naive resampled-efficient-frontier test I ran was **not** better than the capped portfolio, so I would not start with bootstrap averaging. I would start with a **small deterministic ensemble**.

## 3) Sector-First, Name-Second Optimization

This is a good medium-risk research lane.

### Thesis

The sector structure is not decorative. Optimize in two stages:

1. choose sector weights,
2. choose names within each sector.

### Example

- sector sleeve weights from sector drift / sector risk
- within-sector allocation by low-vol + positive drift + low-cost preference

### Why This Might Help

- it controls accidental single-name concentration,
- it uses the structure the packet explicitly tells us about,
- it is easier to regularize than full 25-name optimization.

### Caveat

A hard sector cap alone was not enough in my quick tests. The benefit seems to come more from the **name cap** than the sector cap by itself.

## 4) Hysteretic Re-estimation, Not Daily Rebalancing

This is the best dynamic idea that still respects costs.

### Thesis

Re-fit the static portfolio only when something meaningfully changes:

- every 21 or 63 trading days,
- and only if target weights move enough to justify costs.

### Why I Like It

- preserves low-turnover behavior,
- gives us some regime adaptation,
- avoids the trap of daily signal-chasing.

### Design sketch

- compute new target monthly,
- trade only if `sum(abs(delta_w))` exceeds a threshold,
- otherwise keep current portfolio.

I did **not** see evidence that frequent dynamic sector rotation is good. The idea only makes sense with very sticky hysteresis.

## What I Would Avoid

These looked worse in quick testing or from first principles:

- daily or weekly cross-sectional mean reversion,
- short-heavy sector rotation,
- within-sector residual long/short books,
- anything that depends on frequent re-hedging.

Quick tests:

- monthly sector mean reversion: weak (`Sharpe ~ +0.17`)
- slow sector residual long/short: negative (`Sharpe ~ -0.09`)

So the short-book / turnover-heavy ideas are not where I would spend time first.

## My Ranked Recommendation

1. **Implement true-capped + cost-aware long-only Sharpe**
2. **Test a small ensemble of 3-5 static sleeves**
3. **Add optional monthly/quarterly hysteretic re-estimation**
4. **Only then explore sector-first optimization**

## Practical Next Step

If we want the highest expected payoff per hour, the next thing to build is:

- fix the real cap,
- add mild spread/borrow penalties,
- validate on CV,
- inspect resulting weights for concentration and sector balance.

That is not the flashiest answer, but right now it looks like the most honest edge.

## Implementation Update

Completed on 2026-04-09:

- `participant/submission.py` now enforces the `0.15` cap as a true optimization bound rather than clipping and renormalizing.
- The fit now uses a mildly cost-aware adjusted expected return:
  - `mu_adj = mu_raw - 1.0 * spread - 0.5 * borrow`
- If the strict positive-drift filter leaves too few names to satisfy the cap, the eligible universe is broadened to the best risk-adjusted names so the optimization remains feasible.
- The live allocation layer is now volatility-managed:
  - every `5` trading days,
  - estimate realized annualized volatility of the base portfolio over the trailing `5` daily returns,
  - scale gross exposure down toward an `8%` target.

Updated validator results:

- single 4y/1y split Sharpe: `+2.0776`
- CV folds: `+1.1492 / +0.8548 / +2.0776`
- mean CV Sharpe: `+1.3605`

Resulting holdout-fit portfolio shape:

- max name weight: exactly `15%`
- names used: `9`
- sector weights: `{2: 1.6%, 3: 60.0%, 4: 38.4%}`
- average realized gross exposure over the holdout: about `53.5%`

Interpretation:

- the best jump came from combining the cleaner base portfolio with a very simple volatility-targeting overlay,
- the strategy now behaves more like a cautious allocator than a permanently fully invested book,
- the portfolio is still meaningfully tilted toward sectors `3` and `4`,
- but it is no longer violating its own stated cap.
