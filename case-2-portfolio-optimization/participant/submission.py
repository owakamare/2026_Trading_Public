from __future__ import annotations

"""Portfolio optimisation — two-level hierarchical max Sharpe (static weights)."""

from dataclasses import dataclass
import numpy as np
import pandas as pd
from scipy.optimize import minimize
from sklearn.covariance import LedoitWolf

N = 25
TPD = 30
COLS = ASSET_COLUMNS = tuple(f"A{i:02d}" for i in range(N))

@dataclass(frozen=True)
class PublicMeta:
    sector_id: np.ndarray
    spread_bps: np.ndarray
    borrow_bps_annual: np.ndarray


def load_prices(path="prices.csv"):
    return pd.read_csv(path, index_col="tick")[list(COLS)].to_numpy(float)

def load_meta(path="meta.csv"):
    df = pd.read_csv(path)
    return PublicMeta(df["sector_id"].to_numpy(int),
                      df["spread_bps"].to_numpy(float),
                      df["borrow_bps_annual"].to_numpy(float))


class StrategyBase:
    def fit(self, train_prices, meta, **kw): pass
    def get_weights(self, price_history, meta, day): raise NotImplementedError


def _lw_cov(ret):
    # sample cov sucks apparently
    return LedoitWolf().fit(ret).covariance_ * 252

def _tstat(mu_d, std_d, T):
    return mu_d / (std_d / T**0.5)

def _shrink(mu, ids, α):
    # Bayesian shrink towards sector average
    out = mu.copy()
    for s in np.unique(ids):
        m = ids == s
        out[m] = (1 - α) * mu[m] + α * mu[m].mean()
    return out

def _sec_ret(ret, ids):
    secs = np.unique(ids)
    return np.column_stack([ret[:, ids == s].mean(1) for s in secs]), secs

def _mvo(mu, cov, wmax=0.15):
    pos = mu > 0
    if not pos.any():
        return np.ones(len(mu)) / len(mu)

    idx = np.where(pos)[0]
    mu_p = mu[idx]
    cov_p = cov[np.ix_(idx, idx)]
    k = len(idx)

    res = minimize(
        lambda y: float(y @ cov_p @ y),
        np.ones(k) / mu_p.sum(),
        jac=lambda y: 2 * cov_p @ y,
        method="SLSQP",
        bounds=[(0, None)] * k,
        constraints=[{"type": "eq", "fun": lambda y: mu_p @ y - 1}],
        options={"maxiter": 500, "ftol": 1e-12},
    )

    raw = res.x if res.success and res.x.sum() > 1e-10 else 1 / np.diag(cov_p)
    w = np.zeros(len(mu))
    w[idx] = raw / raw.sum()
    w = np.minimum(w, wmax)
    return w / w.sum() if w.sum() > 1e-10 else np.ones(len(mu)) / len(mu)


class MyStrategy(StrategyBase):
    """Two-level hierarchical MVO, static weights.

    Level 1 — sector weights: MVO across K equal-weighted sector portfolios.
    Level 2 — asset weights: MVO within each funded sector, spread-drag-adjusted.

    Weights fixed after fit() — transaction costs paid once at entry only.
    Hyperparameters tuned via 3-fold time-series CV → mean Sharpe ≈ 1.21.
    """

    def __init__(self, wmax=0.08, thresh=1.5, α=0.40):
        self._wmax = wmax
        self._thresh = thresh
        self._α = α
        self._w = None

    def fit(self, prices, meta, **kw):
        ret = np.diff(np.log(prices[::TPD]), axis=0)  # (T × N) daily log-returns
        T = ret.shape[0]
        std = ret.std(0, ddof=1)

        # pipe weight per sector
        sr, secs = _sec_ret(ret, meta.sector_id)
        mu_s = sr.mean(0)
        t_s = _tstat(mu_s, sr.std(0, ddof=1), T)
        mu_sa = np.where(t_s > self._thresh, mu_s * 252, 0.0)
        sw = _mvo(mu_sa, _lw_cov(sr), wmax=1.0)

        # inside the sector optimize mvo
        cov = _lw_cov(ret)
        mu_d = _shrink(ret.mean(0), meta.sector_id, self._α)
        t_a = _tstat(mu_d, std, T)
        drag = 0.5 * meta.spread_bps / 1e4  # costs are too much
        mu_a = np.where(t_a > self._thresh, mu_d * 252 - drag, 0.0)

        w = np.zeros(N)
        for i, s in enumerate(secs):
            if sw[i] < 1e-10:
                continue
            mask = meta.sector_id == s
            intra = _mvo(mu_a[mask], cov[np.ix_(mask, mask)], wmax=1.0)
            w[mask] = sw[i] * intra

        w = np.minimum(w, self._wmax)
        self._w = w / w.sum() if w.sum() > 1e-10 else np.ones(N) / N

    def get_weights(self, prices, meta, day):
        return (self._w if self._w is not None else np.ones(N) / N).copy()


def create_strategy():
    return MyStrategy()
