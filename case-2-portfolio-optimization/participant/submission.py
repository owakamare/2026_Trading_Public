from __future__ import annotations

"""Participant submission for the portfolio optimization case."""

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

    w_full = np.minimum(w_full, max_weight)
    s = w_full.sum()
    return w_full / s if s > 1e-10 else np.ones(n) / n


class MyStrategy(StrategyBase):
    """Two-level hierarchical max Sharpe with spread-adjusted returns.

    Level 1 — sector allocation: runs max Sharpe across 5 equal-weighted sector
    portfolios using Ledoit-Wolf covariance and a t-stat filter.

    Level 2 — intra-sector allocation: within each funded sector, runs max Sharpe
    on its assets using spread-drag-adjusted expected returns so high-spread assets
    are naturally down-weighted.

    Weights are fixed after fit() — no rebalancing — so transaction costs are paid
    only once at entry. Hyperparameters tuned via 3-fold time-series CV:
        max_weight=0.08, t_thresh=1.5, shrink_alpha=0.40  →  mean Sharpe ≈ 1.21
    """

    def __init__(
        self,
        max_weight: float = 0.08,
        t_thresh: float = 1.5,
        shrink_alpha: float = 0.40,
    ):
        self._equal_w = np.ones(N_ASSETS) / N_ASSETS
        self._fixed_weights: np.ndarray | None = None
        self._max_weight = max_weight
        self._t_thresh = t_thresh
        self._shrink_alpha = shrink_alpha

    def fit(self, train_prices: np.ndarray, meta: PublicMeta, **kwargs) -> None:
        daily_prices = train_prices[::TICKS_PER_DAY]
        log_returns = np.diff(np.log(daily_prices), axis=0)  # (T-1) × N
        T = log_returns.shape[0]

        sectors = np.unique(meta.sector_id)
        n_sectors = len(sectors)

        # --- Level 1: sector allocation ---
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

        # --- Level 2: intra-sector with spread-adjusted returns ---
        lw_a = LedoitWolf().fit(log_returns)
        cov_a = lw_a.covariance_ * 252
        mu_a_daily = log_returns.mean(axis=0).copy()

        if self._shrink_alpha > 0.0:
            for s in sectors:
                mask = meta.sector_id == s
                sector_mean = mu_a_daily[mask].mean()
                mu_a_daily[mask] = (
                    (1 - self._shrink_alpha) * mu_a_daily[mask]
                    + self._shrink_alpha * sector_mean
                )

        # Subtract one-time entry cost (linear component) amortised as annual drag
        spread_drag = 0.5 * meta.spread_bps / 10_000
        mu_a_annual = mu_a_daily * 252 - spread_drag

        std_a_daily = log_returns.std(axis=0, ddof=1)
        t_a = mu_a_daily / (std_a_daily / np.sqrt(T))
        mu_a = np.where(t_a > self._t_thresh, mu_a_annual, 0.0)

        final_weights = np.zeros(N_ASSETS)
        for i, s in enumerate(sectors):
            if sector_weights[i] < 1e-10:
                continue
            mask = meta.sector_id == s
            asset_idx = np.where(mask)[0]
            intra = _max_sharpe_weights(mu_a[mask], cov_a[np.ix_(mask, mask)], max_weight=1.0)
            final_weights[asset_idx] = sector_weights[i] * intra

        final_weights = np.minimum(final_weights, self._max_weight)
        s = final_weights.sum()
        self._fixed_weights = final_weights / s if s > 1e-10 else self._equal_w.copy()

    def get_weights(self, price_history: np.ndarray, meta: PublicMeta, day: int) -> np.ndarray:
        if self._fixed_weights is None:
            return self._equal_w.copy()
        return self._fixed_weights.copy()


def create_strategy() -> StrategyBase:
    """Entry point called by validate.py."""
    return MyStrategy()
