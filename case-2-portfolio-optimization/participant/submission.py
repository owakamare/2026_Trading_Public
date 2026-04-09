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


def _risk_parity_weights(cov: np.ndarray) -> np.ndarray:
    """Equal risk contribution (risk parity) portfolio.

    Solves the Maillard et al. formulation:
        min  (1/2) w^T Σ w  -  (1/n) Σ log(w_i)
    which yields weights where each asset contributes equally to total
    portfolio variance. Falls back to inverse-volatility if optimization fails.
    """
    n = cov.shape[0]
    x0 = np.ones(n) / n

    result = minimize(
        lambda w: 0.5 * w @ cov @ w - np.sum(np.log(w)) / n,
        x0,
        jac=lambda w: cov @ w - 1.0 / (n * w),
        method="SLSQP",
        bounds=[(1e-8, None)] * n,
        options={"maxiter": 500, "ftol": 1e-12},
    )

    if not result.success or np.any(result.x <= 0):
        raw = 1.0 / np.sqrt(np.diag(cov))  # fallback: inverse-volatility
    else:
        raw = result.x

    return raw / raw.sum()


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


class SectorMaxSharpeStrategy(StrategyBase):
    """Two-level hierarchical max Sharpe strategy with sector awareness.

    Level 1 — sector allocation: builds an equal-weighted portfolio for each
    sector, then runs max Sharpe across the 5 sector portfolios to decide how
    much capital each sector receives.

    Level 2 — intra-sector allocation: within each funded sector, runs max
    Sharpe on its constituent assets to decide the per-asset split.

    Both levels use Ledoit-Wolf covariance and a t-stat filter (with the
    correct SE formula). Weights are fixed after fit(), so ongoing transaction
    costs are zero.
    """

    def __init__(self, max_weight: float = 0.12, t_thresh: float = 1.0):
        self._equal_w = np.ones(N_ASSETS) / N_ASSETS
        self._fixed_weights: np.ndarray | None = None
        self._max_weight = max_weight
        self._t_thresh = t_thresh

    def fit(self, train_prices: np.ndarray, meta: PublicMeta, **kwargs) -> None:
        daily_prices = train_prices[::TICKS_PER_DAY]
        log_returns = np.diff(np.log(daily_prices), axis=0)  # (T-1) × N
        T = log_returns.shape[0]

        sectors = np.unique(meta.sector_id)
        n_sectors = len(sectors)

        # --- Level 1: sector allocation ---
        # Equal-weighted sector portfolio returns
        sector_returns = np.zeros((T, n_sectors))
        for i, s in enumerate(sectors):
            mask = meta.sector_id == s
            sector_returns[:, i] = log_returns[:, mask].mean(axis=1)

        lw_s = LedoitWolf().fit(sector_returns)
        cov_s = lw_s.covariance_ * 252
        mu_s_daily = sector_returns.mean(axis=0)
        std_s_daily = sector_returns.std(axis=0, ddof=1)
        t_s = mu_s_daily / (std_s_daily / np.sqrt(T))  # correct t-stat in daily units
        mu_s = np.where(t_s > self._t_thresh, mu_s_daily * 252, 0.0)

        sector_weights = _max_sharpe_weights(mu_s, cov_s, max_weight=1.0)  # no cap at sector level

        # --- Level 2: intra-sector asset allocation ---
        lw_a = LedoitWolf().fit(log_returns)
        cov_a = lw_a.covariance_ * 252
        mu_a_daily = log_returns.mean(axis=0)
        std_a_daily = log_returns.std(axis=0, ddof=1)
        t_a = mu_a_daily / (std_a_daily / np.sqrt(T))  # correct t-stat
        mu_a = np.where(t_a > self._t_thresh, mu_a_daily * 252, 0.0)

        final_weights = np.zeros(N_ASSETS)
        for i, s in enumerate(sectors):
            if sector_weights[i] < 1e-10:
                continue
            mask = meta.sector_id == s
            asset_idx = np.where(mask)[0]
            intra = _max_sharpe_weights(mu_a[mask], cov_a[np.ix_(mask, mask)], max_weight=1.0)
            final_weights[asset_idx] = sector_weights[i] * intra

        # Cap individual weights and renormalize
        final_weights = np.minimum(final_weights, self._max_weight)
        s = final_weights.sum()
        self._fixed_weights = final_weights / s if s > 1e-10 else self._equal_w.copy()

    def get_weights(self, price_history: np.ndarray, meta: PublicMeta, day: int) -> np.ndarray:
        if self._fixed_weights is None:
            return self._equal_w.copy()
        return self._fixed_weights.copy()


class SectorRPAStrategy(StrategyBase):
    """Two-level hierarchical strategy: max Sharpe across sectors, risk parity within.

    Level 1 — sector allocation: identical to SectorMaxSharpeStrategy (equal-weighted
    sector portfolios, Ledoit-Wolf covariance, max Sharpe with t-stat filter).

    Level 2 — intra-sector allocation: instead of max Sharpe, uses equal risk
    contribution (risk parity) so no return estimates are needed within a sector.
    This avoids overfitting to noisy per-asset mean estimates.

    Weights are fixed after fit(); no rebalancing costs after entry.
    """

    def __init__(self, max_weight: float = 0.15, t_thresh: float = 1.0):
        self._equal_w = np.ones(N_ASSETS) / N_ASSETS
        self._fixed_weights: np.ndarray | None = None
        self._max_weight = max_weight
        self._t_thresh = t_thresh

    def fit(self, train_prices: np.ndarray, meta: PublicMeta, **kwargs) -> None:
        daily_prices = train_prices[::TICKS_PER_DAY]
        log_returns = np.diff(np.log(daily_prices), axis=0)  # (T-1) × N
        T = log_returns.shape[0]

        sectors = np.unique(meta.sector_id)
        n_sectors = len(sectors)

        # --- Level 1: sector allocation (max Sharpe) ---
        sector_returns = np.zeros((T, n_sectors))
        for i, s in enumerate(sectors):
            mask = meta.sector_id == s
            sector_returns[:, i] = log_returns[:, mask].mean(axis=1)

        lw_s = LedoitWolf().fit(sector_returns)
        cov_s = lw_s.covariance_ * 252
        mu_s_daily = sector_returns.mean(axis=0)
        std_s_daily = sector_returns.std(axis=0, ddof=1)
        t_s = mu_s_daily / (std_s_daily / np.sqrt(T))
        mu_s = np.where(t_s > self._t_thresh, mu_s_daily * 252, 0.0)

        sector_weights = _max_sharpe_weights(mu_s, cov_s, max_weight=1.0)

        # --- Level 2: intra-sector allocation (risk parity) ---
        lw_a = LedoitWolf().fit(log_returns)
        cov_a = lw_a.covariance_ * 252

        final_weights = np.zeros(N_ASSETS)
        for i, s in enumerate(sectors):
            if sector_weights[i] < 1e-10:
                continue
            mask = meta.sector_id == s
            asset_idx = np.where(mask)[0]
            intra = _risk_parity_weights(cov_a[np.ix_(mask, mask)])
            final_weights[asset_idx] = sector_weights[i] * intra

        # Cap individual weights and renormalize
        final_weights = np.minimum(final_weights, self._max_weight)
        s = final_weights.sum()
        self._fixed_weights = final_weights / s if s > 1e-10 else self._equal_w.copy()

    def get_weights(self, price_history: np.ndarray, meta: PublicMeta, day: int) -> np.ndarray:
        if self._fixed_weights is None:
            return self._equal_w.copy()
        return self._fixed_weights.copy()


class SectorRPAv2Strategy(StrategyBase):
    """Improved two-level strategy: max Sharpe across sectors, risk parity within.

    Improvements over SectorRPAStrategy:
    1. Level 1 sector portfolios are built using risk-parity weights (not equal
       weights), so the sector return series fed into the Level 1 optimizer
       reflects the actual portfolios that will be held.
    2. No weight cap — RPA already provides within-sector diversification, and
       the cap was breaking the equal risk contribution property.
    """

    def __init__(self, t_thresh: float = 1.0):
        self._equal_w = np.ones(N_ASSETS) / N_ASSETS
        self._fixed_weights: np.ndarray | None = None
        self._t_thresh = t_thresh

    def fit(self, train_prices: np.ndarray, meta: PublicMeta, **kwargs) -> None:
        daily_prices = train_prices[::TICKS_PER_DAY]
        log_returns = np.diff(np.log(daily_prices), axis=0)  # (T-1) × N
        T = log_returns.shape[0]

        sectors = np.unique(meta.sector_id)
        n_sectors = len(sectors)

        # Fit asset-level covariance once — used for intra-sector RPA
        lw_a = LedoitWolf().fit(log_returns)
        cov_a = lw_a.covariance_ * 252

        # Compute intra-sector RPA weights first
        intra_weights = {}
        for s in sectors:
            mask = meta.sector_id == s
            intra_weights[s] = _risk_parity_weights(cov_a[np.ix_(mask, mask)])

        # --- Level 1: sector allocation using RPA-weighted sector portfolios ---
        sector_returns = np.zeros((T, n_sectors))
        for i, s in enumerate(sectors):
            mask = meta.sector_id == s
            sector_returns[:, i] = log_returns[:, mask] @ intra_weights[s]

        lw_s = LedoitWolf().fit(sector_returns)
        cov_s = lw_s.covariance_ * 252
        mu_s_daily = sector_returns.mean(axis=0)
        std_s_daily = sector_returns.std(axis=0, ddof=1)
        t_s = mu_s_daily / (std_s_daily / np.sqrt(T))
        mu_s = np.where(t_s > self._t_thresh, mu_s_daily * 252, 0.0)

        sector_weights = _max_sharpe_weights(mu_s, cov_s, max_weight=1.0)

        # --- Level 2: combine sector and intra-sector weights (no cap) ---
        final_weights = np.zeros(N_ASSETS)
        for i, s in enumerate(sectors):
            if sector_weights[i] < 1e-10:
                continue
            mask = meta.sector_id == s
            asset_idx = np.where(mask)[0]
            final_weights[asset_idx] = sector_weights[i] * intra_weights[s]

        s = final_weights.sum()
        self._fixed_weights = final_weights / s if s > 1e-10 else self._equal_w.copy()

    def get_weights(self, price_history: np.ndarray, meta: PublicMeta, day: int) -> np.ndarray:
        if self._fixed_weights is None:
            return self._equal_w.copy()
        return self._fixed_weights.copy()


STRATEGY = "sector_max_sharpe"  # options: "max_sharpe", "sector_max_sharpe", "sector_rpa", "sector_rpa_v2", "equal_weight"

def create_strategy() -> StrategyBase:
    """Entry point called by validate.py."""
    if STRATEGY == "equal_weight":
        class _EqualWeight(StrategyBase):
            def get_weights(self, price_history, meta, day):
                return np.ones(N_ASSETS) / N_ASSETS
        return _EqualWeight()
    if STRATEGY == "max_sharpe":
        return MyStrategy()
    if STRATEGY == "sector_max_sharpe":
        return SectorMaxSharpeStrategy()
    if STRATEGY == "sector_rpa":
        return SectorRPAStrategy()
    return SectorRPAv2Strategy()
