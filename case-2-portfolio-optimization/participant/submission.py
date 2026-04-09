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


def _max_sharpe_weights(mu: np.ndarray, cov: np.ndarray, max_weight: float = 0.15) -> np.ndarray:
    """Long-only maximum Sharpe portfolio.

    Only invests in assets with positive expected return. Each weight capped at
    max_weight to limit concentration. Falls back to inverse-variance weighting
    among positive-mu assets if optimization fails.
    """
    n = len(mu)
    pos = mu > 0
    if pos.sum() == 0:
        return np.ones(n) / n

    idx = np.where(pos)[0]
    mu_pos = mu[idx]
    cov_pos = cov[np.ix_(idx, idx)]
    k = len(idx)

    # Max Sharpe via dual: min y^T Σ y  s.t. μ^T y = 1, y >= 0
    # then w = y / sum(y)
    x0 = np.ones(k) / (mu_pos @ np.ones(k))

    result = minimize(
        lambda y: float(y @ cov_pos @ y),
        x0,
        jac=lambda y: 2.0 * (cov_pos @ y),
        method="SLSQP",
        bounds=[(0.0, None)] * k,
        constraints=[{"type": "eq", "fun": lambda y: mu_pos @ y - 1.0}],
        options={"maxiter": 500, "ftol": 1e-12},
    )

    if not result.success or result.x.sum() < 1e-10:
        raw = 1.0 / np.diag(cov_pos)  # fallback: inverse-variance
    else:
        raw = result.x

    w_full = np.zeros(n)
    w_full[idx] = raw / raw.sum()

    # Cap each weight and renormalize
    w_full = np.minimum(w_full, max_weight)
    s = w_full.sum()
    return w_full / s if s > 1e-10 else np.ones(n) / n


class MyStrategy(StrategyBase):
    """Long-only maximum Sharpe strategy, computed once from training data.

    Weights are fixed for the entire holdout period — no ongoing rebalancing,
    so transaction costs are essentially zero after the initial entry trade.
    Uses Ledoit-Wolf covariance and a t-stat filter to identify positive-drift
    assets from the 4-year training history.
    """

    def __init__(self):
        self._equal_w = np.ones(N_ASSETS) / N_ASSETS
        self._fixed_weights: np.ndarray | None = None

    def fit(self, train_prices: np.ndarray, meta: PublicMeta, **kwargs) -> None:
        daily_prices = train_prices[::TICKS_PER_DAY]
        log_returns = np.diff(np.log(daily_prices), axis=0)  # (T-1) × N

        lw = LedoitWolf().fit(log_returns)
        cov = lw.covariance_ * 252  # annualized

        T = log_returns.shape[0]
        mu_raw = log_returns.mean(axis=0) * 252
        std_err = np.sqrt(np.diag(cov) / T)
        t_stat = mu_raw / std_err
        # Only invest in assets with statistically positive drift (t > 1)
        mu = np.where(t_stat > 1.0, mu_raw, 0.0)

        self._fixed_weights = _max_sharpe_weights(mu, cov)

    def get_weights(self, price_history: np.ndarray, meta: PublicMeta, day: int) -> np.ndarray:
        if self._fixed_weights is None:
            return self._equal_w.copy()
        return self._fixed_weights.copy()


STRATEGY = "max_sharpe"  # options: "max_sharpe", "equal_weight"

def create_strategy() -> StrategyBase:
    """Entry point called by validate.py."""
    if STRATEGY == "equal_weight":
        class _EqualWeight(StrategyBase):
            def get_weights(self, price_history, meta, day):
                return np.ones(N_ASSETS) / N_ASSETS
        return _EqualWeight()
    return MyStrategy()
