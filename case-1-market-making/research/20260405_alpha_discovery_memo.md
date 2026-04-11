# Alpha Discovery Memo: Pre-Resolution & Post-News Dynamics
**Date**: April 5, 2026
**Source Data**: `logs/obs-long-12h/alpha_hunt_results.json` (aggregate of 12 full trading sessions)
**Scanner Script**: `research/alpha_hunt.py`

Following the conclusion that the options market is 100% perfectly efficient (0% Put-Call or Box Spread arbitrage), our alpha hunt scanner identified two structurally exploitable inefficiencies in the rate markets (`R_HIKE`, `R_CUT`, `R_HOLD`).

---

## 1. Pre-Resolution Winner Selection (Near Risk-Free Carry)
The rate symbol markets resolve periodically (winner pays 1000, losers pay 0). The scanner analyzed the specific Top-of-Book pricing dynamics leading up to the exact moment of `market_resolved`.

### The Data Proof
Across all analyzed resolutions, we measured the market state exactly **60 seconds** prior to the resolution event (`lead_60s` horizon):
- **`mean_winner_prob`: 0.979**
- **`pct_winner_not_highest`: 0.0%**

### The Hypothesis & Trade
The market "solves" the rate outcome well in advance of the actual exchange engine resolution tick. 60 seconds before expiration, the winning symbol is *always* the highest-priced symbol (0% failure rate across the dataset), and it averages a price of ~979. 

Despite the outcome being mathematically sealed, liquidity providers still demand a ~2% risk premium to hold the position across the resolution line. 
**The Trade**: A structural bot can wake up at `T-60s`, identify the highest-priced rate symbol, aggressively cross the spread to buy it at ~975-980, and simply hold it into settlement to collect a near-risk-free ~20-25 tick payout.

---

## 2. Post-News Overshoot (Macro Fade)
We analyzed how the rate symbols reacted in the seconds immediately following a highly volatile macro news event (specifically structured `cpi_print` and unstructured `FedSpeak`).

### The Data Proof
By measuring the maximum absolute price excursion versus the final resting price at `T+30s`:
- **`pct_with_overshoot`**: **40% - 56%** (depending on the session)
- **`mean_overshoot_ratio`**: Routinely exceeds **1.8x** (max observed was >5x). 

### The Hypothesis & Trade
When a macro shock hits, momentum and high-frequency flow cause the rate symbols to dramatically overshoot their newly implied fair value. If the rate eventually settles 100 ticks higher than pre-news, the peak of the move frequently hits 280+ ticks before violently snapping back.
**The Trade**: A mean-reversion maker/taker bot that specifically triggers upon `news` events. It waits for the initial ~2 second violent leap, and then provides liquidity (or aggressively takes) in the opposite direction to fade the top/bottom of the overshoot, capturing the massive snap-back as the market digests the actual fair value.

---

## April 8 Follow-Up: Overshoot Tradeability Recheck

**Follow-up artifact**: `logs/research-20260406/post_news_overshoot_tradeability.md`  
**Follow-up script**: `research/post_news_overshoot_tradeability.py`  
**Source data**: all `48` long-observation sessions in `logs/obs-long-12h`

The original broad Post-News Overshoot claim should be **rejected as stated**.

What changed:
- The first pass proved overshoot exists descriptively, but it mixed together perfect-hindsight peak detection and realistic trade timing.
- The follow-up pass simulated crossing the recorded bid/ask at entry and exit.
- It also excludes any trade whose exit horizon crosses `market_resolved`, so we do not accidentally count settlement behavior as post-news reversion.

Clean findings:
- Overshoot exists, but only in `1543/5538 = 27.86%` of meaningful news-symbol moves.
- The first seconds after news are usually **continuation**, not fade:
  - clean momentum rule `entry=1s`, `exit=30s`, `min_move=40 ticks`:
  - n `1258`, mean `+37.605`, median `+38.0`, win `63.04%`, positive in `41/48` sessions.
- A narrower delayed-fade version is plausible:
  - clean reversal rule `entry=10s`, `exit=60s`, `min_move=80 ticks`, `reversal_started=True`:
  - n `468`, mean `+59.897`, median `+62.0`, win `60.04%`, positive in `36/47` sessions.
- The delayed fade is much stronger for CPI than FedSpeak:
  - CPI: n `288`, mean `+105.497`, median `+92.5`
  - FedSpeak: n `180`, mean `-13.061`, median `-19.5`

Updated interpretation:
- **Reject**: blind `~2s` post-news fade.
- **Accept as candidate alpha**: early news momentum.
- **Accept as candidate alpha, not production-ready**: delayed CPI-focused fade after a large move and observable reversal.
