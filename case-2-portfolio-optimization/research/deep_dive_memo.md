# Case 2: Portfolio Optimization - Research & Analysis Memo

This document provides a comprehensive analysis of the UChicago Trading Competition Case 2, summarized from exploratory data analysis and baseline performance testing. This is intended to provide the full context for a member to perform deeper technical thinking.

---

## 1. Data Context & Universe
- **Total Assets**: 25 (labeled `A00` to `A24`).
- **Sectors**: 5 distinct sectors (0, 1, 2, 3, 4).
- **Timeframe**: 5 years of historical tick data (30 ticks/day).
- **Evaluation Metric**: Annualized Sharpe Ratio (assuming zero risk-free rate).
- **Constraints**: 
    - Gross exposure $\leq 1.0$.
    - Per-asset cap: 0.15 (15%).
    - Transaction Costs: Linear ($\frac{\text{spread}}{2}$) + Quadratic (impact-based).
    - Borrow Costs: Applied to short positions (annualized).

---

## 2. Statistical Observations

### Asset-Level Performance (Full History)
There is significant dispersion in per-asset performance.

| Rank | Asset | Sector | Sharpe | Ann. Return | Ann. Vol |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Top 1** | A05 | 4 | **1.48** | 35.5% | 23.9% |
| **Top 2** | A11 | 3 | **1.32** | 46.5% | 35.1% |
| **Top 3** | A17 | 4 | **1.13** | 28.3% | 24.8% |
| **Bottom 1** | A14 | 1 | **-0.25** | -7.9% | 30.9% |
| **Bottom 2** | A20 | 2 | **-0.24** | -8.4% | 34.4% |

> [!NOTE]
> **Sectors 3 and 4** are the primary sources of positive Sharpe, with Sector 3 having highest mean return (0.11% daily) and Sector 4 following close behind. Sectors 0, 1, and 2 are nearly flat or negative on average.

### Correlation Structure
- **Mean Intra-sector Correlation**: 0.2314
- **Mean Inter-sector Correlation**: 0.2278

> [!IMPORTANT]
> The correlation difference between intra-sector and inter-sector is **negligible**. This suggests that while sectors distinguish "returns" well, they do not distinguish "risk factors" significantly in this dataset. Most assets move together with a common market factor (~23% correlation).

### Costs & Returns Correlation
- **Spread vs Sharpe**: +0.17 (Positive correlation; higher spread assets remarkably have slightly higher historical Sharpes).
- **Borrow vs Sharpe**: -0.29 (**Strong negative correlation**; assets with high borrow costs are significantly poorer performers).
- **Borrow vs Vol**: +0.31 (High borrow costs correlate with higher realized volatility).

---

## 3. Baseline Strategy Performance
The current `submission.py` implements a **Long-Only Max-Sharpe** portfolio targeting 8% volatility using Ledoit-Wolf shrinkage.

### Evaluation (Cross-Validation)
| Fold | Period | Ann. Sharpe | Max Drawdown |
| :--- | :--- | :--- | :--- |
| **Fold 1** | Year 2 | +1.1492 | -17.98% |
| **Fold 2** | Year 3 | +0.8548 | -11.27% |
| **Fold 3** | Year 4 | +2.0776 | -22.46% |
| **Mean** | - | **+1.3605** | - |

---

## 4. Potential Improvements for Deep Thinking

1.  **Mu Estimation Shrinkage**:
    - Asset-level means are noisy. Prototype testing showed that shrinking asset means toward sector means improved Fold 3 Sharpe from 1.14 to **1.39**.
    - Consider Hierarchical Bayes or Stein's Paradox approaches.

2.  **Long-Short Expansion**:
    - The competition allows shorting. Given the negative Sharpes in Sectors 0, 1, and 2, a long-short market-neutral or sector-neutral strategy could potentially double the available alpha while reducing drawdown.

3.  **Adaptive Volatility Targeting**:
    - Current targeting is static (8%). Dynamically adjusting target volatility based on predicted Sharpe (Kelly-style) or recent variance regimes could improve risk-adjusted metrics.

4.  **Transaction Cost Optimization**:
    - The current strategy penalizes spread in the `mu` calculation but does not explicitly solve for transaction cost impacts in the rebalancing step. A turnover-constrained optimizer or a "cost-to-trade" penalty in the quadratic objective might reduce the 0.40% annual cost drag.

---

## 5. Raw Data Dump (Subset)
- **Top Sectors (by Annualized Sharpe)**:
    - Sector 3: **1.48**
    - Sector 4: **1.45**
    - Sector 0: 0.51
    - Sector 1: 0.23
    - Sector 2: 0.17
