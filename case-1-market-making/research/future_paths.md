# Future Paths (Notes To Self)

## Core Direction

- Keep prioritizing short-horizon, execution-aware alpha rather than pure “signal strength” proxy metrics.
- Treat every strategy as a modular alpha sleeve and optimize the portfolio-level blend, not each sleeve in isolation.
- Favor robustness and controllable drawdowns over peak simulated PnL.

## Rates News Micro (`R_HIKE` / `R_CUT` / `R_HOLD`)

- Incorporate `R_HOLD` into the rates-news strategy instead of only trading the `R_HIKE` vs `R_CUT` spread.
- Explore a 3-state position model (`R_HIKE`, `R_HOLD`, `R_CUT`) so neutral or uncertain FedSpeak/CPI outcomes can express through `R_HOLD` rather than forcing binary positioning.
- Use template-score confidence to decide whether to trade binary tilt or a more balanced 3-leg expression.
- Intuition: low-confidence events are likely where `R_HOLD` helps most by reducing overreaction risk.
- Evaluate whether `R_HOLD` integration improves risk-adjusted PnL and reduces adverse-stop frequency.

## Rates-Led C Strategy

- Re-estimate `C` beta to rates on rolling windows and gate entries when beta stability deteriorates.
- Keep defensive exits dynamic: stronger entries can tolerate longer hold, weak entries should exit faster.
- Intuition: adverse selection appears regime-dependent; we should scale aggressiveness by current propagation quality.

## ETF Basket RV

- Continue treating ETF-vs-basket residual as primary signal, but split entries by residual regime (moderate vs extreme dislocations).
- Add stricter “entry quality” filters during event-cluster windows where components can desync.
- Intuition: biggest misses likely come from chasing noisy residuals that are not true dislocations.

## Parity Error Strategy (`B_C_1050` / `B_P_1050`)

- Keep thresholded trading (`|err|` filters) as the core idea; larger error buckets are clearly cleaner.
- Research regime tags for parity (quiet vs event-driven tape) and condition thresholds by regime.
- Intuition: parity edge is real but sparse; quality gating matters more than trade count.

## Cross-Strategy Portfolio Layer

- Add portfolio-level risk budget so multiple bots do not all lean the same macro direction simultaneously.
- Track shared factor exposure (`rates tilt`, `A shock`, `ETF residual`) and cap aggregate exposure.
- Intuition: multiple “good” strategies can still create concentrated risk if they align during the same event burst.

## Research Process Upgrades

- Standardize reports on execution-aware backtests (`touch` and `conservative`) and de-emphasize no-slippage proxy headlines.
- Log per-signal diagnostics by template, CPI bucket, and event type so drift is visible quickly.
- Build a recurring “post-run attribution” notebook to separate signal miss vs execution miss vs risk-policy miss.
- TODO: normalize strategy CLI naming from `--order-size` to `--initial-size` across the remaining bots for consistency with the new news-template bot; remove legacy aliases after docs and runbooks are updated.
