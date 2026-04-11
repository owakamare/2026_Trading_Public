# Fundamental Valuation - Parameters & Intuition

Following the update to the exchange's asset behavior, we have integrated a **Mathematical Fair Value** model for Stocks A and C. This shifts our strategy from sentiment guessing (News Templates) to **Mathematical Arbitrage**.

## The Parameters

| Parameter | Value | Meaning |
| :--- | :--- | :--- |
| **$y_0$** | `0.045` (4.5%) | Baseline Yield (Refers to interest rates). |
| **$PE_0$** | `14.0` | Baseline Price-to-Earnings Ratio. |
| **$EPS_0$** | `2.00` | Baseline Earnings Per Share. |
| **$D$** | `7.5` | **Duration**: Sensitivity of the Bond component to interest rates. |
| **$C$** | `55.0` | **Convexity**: The curvature of the Bond pricing. |
| **$B_0 / N$** | `40.0` | Initial Bond value per share for Stock C. |
| **$\lambda$** | `0.65` | Constant additive term for Stock C's price. |

---

## The Intuition: Why these matter

### 1. The Yield-Price Sensitivity
The parameters reveal that the interest rate (Yield) is the **primary lead indicator** for the entire market.
*   **If Rates Hike**: 
    1.  The $PE$ ratio for Stock C **shrinks** exponentially (making it less valuable).
    2.  The **Bond Portfolio** inside Stock C **loses value** linearly (based on Duration) and non-linearly (based on Convexity).
*   **The Result**: A simple 25bps hike in the rate prediction market triggers a multi-legged sell-off in Stock C and the ETF.

### 2. Stock A: "Pure Earnings"
Stock A is relatively simple compared to C. Because it has a **Constant PE (14.0)**, its price is anchored entirely by the Earnings (EPS) news.
*   **Intuition**: If EPS is reported as $2.10$ instead of $2.00$, the stock *should* jump by exactly $(2.10 - 2.00) \times 14.0 = +1.40$ ticks. 
*   **Strategy**: Any move significantly larger or smaller than this jump is an arbitrage opportunity.

### 3. Duration & Convexity ($D=7.5, C=55$)
These are "Greeks" but for Stock C's bond holdings:
*   **Duration ($D$)**: This is the heavy lifter. A $1\%$ increase in yield ($100$ bps) will drop the bond portion of Stock C by $7.5\%$.
*   **Convexity ($C$)**: This acts as a "buffer." As rates move significantly, convexity helps stop the price from dropping as fast as it otherwise would (or helps it rise faster when rates fall).

---

## Implications for our Bots

### A. Non-Scheduled Execution
Because the exchange has removed the fixed "News at 22 and 88 seconds" logic, our bots can no longer wait for a schedule. We must be **High-Frequency Listeners**. 
- The moment an `earnings` news event hits, the "Fair Value" of the stock shifts instantly. 
- The market takes time to "digest" this move, creating a window for our bots to trade the gap.

### B. Prediction Market Settlement
Prediction market settlements are now random. 
- When the `market_resolved` event fires, the "Yield" ($y_t$) becomes locked at either the Hike, Hold, or Cut level.
- This creates massive volatility as the Bond Component of Stock C re-values to the final result. 
- **Opportunity**: If we react to the Settlement event before the Stock C market makers do, we capture the entire resolution move cleanly.
