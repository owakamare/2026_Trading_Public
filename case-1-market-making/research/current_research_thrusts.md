# Current Research Thrusts

## Why This Exists

- We now have multiple working alpha sleeves.
- The bottleneck is no longer “find any signal,” it is “allocate risk to the right sleeve in the right regime.”
- This note captures current intuitions and where to focus next.

## Portfolio-Level Intuition

- The biggest hidden risk is correlated positioning across bots during the same macro event burst.
- A decent single bot can look great alone and still hurt portfolio quality if it overlaps factor exposure with others.
- We should evaluate strategies both standalone and as a combined book with shared exposure caps.

## Rates News Micro

- Current edge is strongest in CPI and high-confidence FedSpeak templates.
- Learned template scores are directionally useful, but we should treat weak-template scores as near-zero.
- Next thrust: include `R_HOLD` so low-conviction news is expressed as “less directional” rather than forced binary tilt.
- Intuition: much of avoidable drawdown comes from trading uncertain events too aggressively.

## Rates-Led C

- The core thesis (rates impulse leading `C`) still works, but edge quality is regime-dependent.
- Dynamic exits were a good move; now focus should be on dynamic entry quality filtering.
- Next thrust: rolling beta/stability checks before entry and smaller size when propagation confidence is low.

## ETF Basket RV

- Residual mean reversion is real, but not every residual is tradable.
- Good trades are usually dislocations with coherent component books; bad trades are noisy residuals during desync windows.
- Next thrust: classify residual quality at entry (spread quality, staleness, event context) and tighten weak-regime gating.

## Parity Error (`K1050`)

- Large parity dislocations are high-quality but sparse.
- Trade count is less important than only taking high-conviction errors that historically shrink reliably.
- Next thrust: regime-conditioned thresholds and stricter handling around event windows where option books can lag.

## Execution + Measurement

- Standardize all strategy reports on execution-aware assumptions (`touch` and `conservative`) and stop headline reliance on no-slippage proxy PnL.
- Track per-strategy attribution consistently: entry quality, exit reason mix, adverse-stop rate, and realized hold-time profile.
- Add a weekly “why we lost” review: signal miss, execution miss, or risk-policy miss.

## Near-Term Priority Queue

1. Add `R_HOLD` integration experiment for rates-news and compare against current binary version.
2. Add portfolio risk budget layer to cap aggregate macro tilt across running bots.
3. Add entry-quality tags for ETF and parity to reduce low-quality trade frequency.
4. Build one unified post-run attribution notebook across all strategies.
