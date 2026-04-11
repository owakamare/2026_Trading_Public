from __future__ import annotations

"""Participant submission scaffold for the portfolio optimization case.

Implement your strategy by modifying the MyStrategy class below.
The default is equal-weight (1/N) across all 25 assets.
"""

from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from sklearn.covariance import LedoitWolf


N_ASSETS = 25
TICKS_PER_DAY = 30
ASSET_COLUMNS = tuple(f"A{i:02d}" for i in range(N_ASSETS))
MAX_WEIGHT = 0.15
MIN_T_STAT = 1.0
SPREAD_PENALTY = 1.0
BORROW_PENALTY = 0.5
VOL_TARGET = 0.08
VOL_LOOKBACK_DAYS = 5
VOL_REBALANCE_DAYS = 5


@dataclass(frozen=True)
class PublicMeta:
    """Per-asset metadata visible to participants."""

    sector_id: np.ndarray
    spread_bps: np.ndarray
    borrow_bps_annual: np.ndarray


def load_prices(path: str = "prices.csv") -> np.ndarray:
    """Load the price matrix from CSV. Returns shape (n_ticks, 25)."""
    df = pd.read_csv(path, index_col="tick")
    return df[list(ASSET_COLUMNS)].to_numpy(dtype=float)


def load_meta(path: str = "meta.csv") -> PublicMeta:
    """Load asset metadata from CSV."""
    df = pd.read_csv(path)
    return PublicMeta(
        sector_id=df["sector_id"].to_numpy(dtype=int),
        spread_bps=df["spread_bps"].to_numpy(dtype=float),
        borrow_bps_annual=df["borrow_bps_annual"].to_numpy(dtype=float),
    )


class StrategyBase:
    def fit(self, train_prices: np.ndarray, meta: PublicMeta, **kwargs) -> None:
        pass

    def get_weights(self, price_history: np.ndarray, meta: PublicMeta, day: int) -> np.ndarray:
        raise NotImplementedError


def _project_to_capped_simplex(v: np.ndarray, cap: float) -> np.ndarray:
    """Project a nonnegative vector onto {w >= 0, sum(w)=1, w_i <= cap}."""
    v = np.maximum(np.asarray(v, dtype=float), 0.0)
    if cap * len(v) < 1.0 - 1e-12:
        raise ValueError("Infeasible capped simplex: cap too small for dimension")
    lo = float(v.min() - cap)
    hi = float(v.max())
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        w = np.clip(v - mid, 0.0, cap)
        if w.sum() > 1.0:
            lo = mid
        else:
            hi = mid
    w = np.clip(v - hi, 0.0, cap)
    total = w.sum()
    if total <= 1e-12:
        return np.full(len(v), 1.0 / len(v))
    return w / total


def _max_sharpe_weights(
    mu: np.ndarray,
    cov: np.ndarray,
    eligible: np.ndarray,
    max_weight: float = MAX_WEIGHT,
) -> np.ndarray:
    """Long-only maximum Sharpe portfolio with a true per-name cap."""
    n = len(mu)
    idx = np.where(np.asarray(eligible, dtype=bool))[0]
    if len(idx) == 0:
        return np.ones(n) / n

    mu_sel = mu[idx]
    cov_sel = cov[np.ix_(idx, idx)]
    k = len(idx)
    x0 = np.full(k, 1.0 / k)

    def neg_sharpe(w: np.ndarray) -> float:
        ret = float(w @ mu_sel)
        risk = float(np.sqrt(max(w @ cov_sel @ w, 1e-12)))
        return -ret / risk

    result = minimize(
        neg_sharpe,
        x0,
        method="SLSQP",
        bounds=[(0.0, max_weight)] * k,
        constraints=[{"type": "eq", "fun": lambda w: float(w.sum() - 1.0)}],
        options={"maxiter": 500, "ftol": 1e-12},
    )

    w_full = np.zeros(n)
    if result.success and np.isfinite(result.fun):
        w_full[idx] = result.x
        return w_full

    # Fallback to a capped projection of a risk-adjusted score vector.
    raw_score = np.maximum(mu_sel, 0.0) / np.sqrt(np.maximum(np.diag(cov_sel), 1e-12))
    if raw_score.sum() <= 1e-12:
        raw_score = 1.0 / np.sqrt(np.maximum(np.diag(cov_sel), 1e-12))
    w_full[idx] = _project_to_capped_simplex(raw_score, max_weight)
    return w_full


class MyStrategy(StrategyBase):
    """Static capped portfolio with slow volatility targeting.

    The base portfolio is fit once from the training history using a true
    per-name cap and mild spread/borrow penalties. We then scale the gross
    exposure down when recent realized volatility of that base portfolio is
    elevated, updating only every few days to keep turnover modest.
    """

    def __init__(self):
        self._equal_w = np.ones(N_ASSETS) / N_ASSETS
        self._base_weights: np.ndarray | None = None
        self._current_weights: np.ndarray | None = None

    def fit(self, train_prices: np.ndarray, meta: PublicMeta, **kwargs) -> None:
        daily_prices = train_prices[::TICKS_PER_DAY]
        log_returns = np.diff(np.log(daily_prices), axis=0)  # (T-1) × N

        lw = LedoitWolf().fit(log_returns)
        cov = lw.covariance_ * 252  # annualized

        T = log_returns.shape[0]
        mu_raw = log_returns.mean(axis=0) * 252
        std_err = np.sqrt(np.diag(cov) / T)
        t_stat = mu_raw / std_err
        spread = meta.spread_bps / 1e4
        borrow = meta.borrow_bps_annual / 1e4

        # Penalize expensive and high-borrow names mildly before optimization.
        mu_adj = mu_raw - SPREAD_PENALTY * spread - BORROW_PENALTY * borrow

        min_names = int(np.ceil(1.0 / MAX_WEIGHT))
        strict_eligible = (t_stat > MIN_T_STAT) & (mu_adj > 0.0)

        if strict_eligible.sum() >= min_names:
            eligible = strict_eligible
        else:
            score = mu_adj / np.sqrt(np.maximum(np.diag(cov), 1e-12))
            top_idx = np.argsort(score)[-min_names:]
            eligible = np.zeros(N_ASSETS, dtype=bool)
            eligible[top_idx] = True

        self._base_weights = _max_sharpe_weights(mu_adj, cov, eligible, max_weight=MAX_WEIGHT)
        self._current_weights = None

    def _scaled_weights(self, price_history: np.ndarray) -> np.ndarray:
        if self._base_weights is None:
            return self._equal_w.copy()
        if price_history.shape[0] < (VOL_LOOKBACK_DAYS + 1) * TICKS_PER_DAY:
            return self._base_weights.copy()

        daily_prices = price_history[::TICKS_PER_DAY]
        log_returns = np.diff(np.log(daily_prices), axis=0)
        lookback = min(VOL_LOOKBACK_DAYS, log_returns.shape[0])
        port_returns = log_returns[-lookback:] @ self._base_weights
        realized_vol = float(np.std(port_returns, ddof=1) * np.sqrt(252))
        if not np.isfinite(realized_vol) or realized_vol < 1e-8:
            return self._base_weights.copy()
        scale = min(1.0, VOL_TARGET / realized_vol)
        return self._base_weights * scale

    def get_weights(self, price_history: np.ndarray, meta: PublicMeta, day: int) -> np.ndarray:
        if self._base_weights is None:
            return self._equal_w.copy()
        if self._current_weights is not None and day > 0 and day % VOL_REBALANCE_DAYS != 0:
            return self._current_weights.copy()
        self._current_weights = self._scaled_weights(price_history)
        return self._current_weights.copy()


STRATEGY = "max_sharpe"  # options: "max_sharpe", "equal_weight"

def create_strategy() -> StrategyBase:
    """Entry point called by validate.py."""
    if STRATEGY == "equal_weight":
        class _EqualWeight(StrategyBase):
            def get_weights(self, price_history, meta, day):
                return np.ones(N_ASSETS) / N_ASSETS
        return _EqualWeight()
    return MyStrategy()
