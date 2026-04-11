import numpy as np
import pandas as pd
from sklearn.covariance import LedoitWolf
from scipy.optimize import minimize
import os

DATA_DIR = "/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-2-portfolio-optimization/participant"

def load_data():
    prices = pd.read_csv(os.path.join(DATA_DIR, "prices.csv"), index_col="tick")
    meta = pd.read_csv(os.path.join(DATA_DIR, "meta.csv"))
    return prices, meta

def backtest_one_fold(train_prices, hold_prices, meta, strategy_func):
    TICKS_PER_DAY = 30
    
    # Yearly stats for train
    train_daily = train_prices[::TICKS_PER_DAY]
    train_returns = np.diff(np.log(train_daily), axis=0)
    mu_train = train_returns.mean(axis=0) * 252
    lw = LedoitWolf().fit(train_returns)
    cov_train = lw.covariance_ * 252
    
    # Holdout returns
    hold_daily = hold_prices[::TICKS_PER_DAY]
    hold_returns = np.diff(np.log(hold_daily), axis=0) # T_hold x 25
    
    weights = strategy_func(mu_train, cov_train, meta)
    
    # Scale weights to sum(abs(w)) <= 1
    abs_sum = np.sum(np.abs(weights))
    if abs_sum > 1.0:
        weights = weights / abs_sum
        
    p_returns = hold_returns @ weights
    
    # Calculate Sharpe
    sharpe = np.mean(p_returns) / np.std(p_returns) * np.sqrt(252)
    return sharpe

def max_sharpe_long_only(mu, cov, meta):
    n = len(mu)
    def neg_sharpe(w):
        return -(w @ mu) / np.sqrt(w @ cov @ w + 1e-12)
    
    res = minimize(neg_sharpe, np.ones(n)/n, bounds=[(0, 0.15)]*n, 
                   constraints={'type': 'eq', 'fun': lambda w: w.sum() - 1})
    return res.x

def max_sharpe_long_short(mu, cov, meta):
    n = len(mu)
    def neg_sharpe(w):
        ret = w @ mu
        # Small penalty for borrow cost in the ret
        borrow = meta['borrow_bps_annual'].values / 1e4
        ret -= np.sum(np.maximum(-w, 0) * borrow)
        return -ret / np.sqrt(w @ cov @ w + 1e-12)
    
    # Weights between -0.15 and 0.15
    res = minimize(neg_sharpe, np.zeros(n), bounds=[(-0.15, 0.15)]*n,
                   constraints={'type': 'eq', 'fun': lambda w: np.sum(np.abs(w)) - 1.0})
    return res.x

def mu_shrinkage_strategy(mu, cov, meta):
    # Shrink asset mu towards sector mu
    sector_ids = meta['sector_id'].values
    shrunk_mu = np.zeros_like(mu)
    for sid in np.unique(sector_ids):
        mask = sector_ids == sid
        sector_mean = mu[mask].mean()
        # 0.5 shrinkage factor as heuristic
        shrunk_mu[mask] = 0.5 * mu[mask] + 0.5 * sector_mean
        
    return max_sharpe_long_only(shrunk_mu, cov, meta)

if __name__ == "__main__":
    prices, meta = load_data()
    TICKS_PER_YEAR = 252 * 30
    
    # Fold 3: Train Y0-3, Test Y4
    train_prices = prices.iloc[:4*TICKS_PER_YEAR].values
    hold_prices = prices.iloc[4*TICKS_PER_YEAR:5*TICKS_PER_YEAR].values
    
    print("Fold 3 - Long Only:")
    s1 = backtest_one_fold(train_prices, hold_prices, meta, max_sharpe_long_only)
    print(f"  Sharpe: {s1:.4f}")
    
    print("Fold 3 - Long Short:")
    s2 = backtest_one_fold(train_prices, hold_prices, meta, max_sharpe_long_short)
    print(f"  Sharpe: {s2:.4f}")
    
    print("Fold 3 - Mu Shrinkage (Long Only):")
    s3 = backtest_one_fold(train_prices, hold_prices, meta, mu_shrinkage_strategy)
    print(f"  Sharpe: {s3:.4f}")
