import numpy as np
import pandas as pd
from sklearn.covariance import LedoitWolf
from scipy.optimize import minimize
import os

# Paths (adjust to your local setup)
DATA_DIR = "/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-2-portfolio-optimization/participant"

def load_data():
    prices = pd.read_csv(os.path.join(DATA_DIR, "prices.csv"), index_col="tick")
    meta = pd.read_csv(os.path.join(DATA_DIR, "meta.csv"))
    return prices, meta

def backtest_strategy(weights_func):
    prices, meta = load_data()
    TICKS_PER_DAY = 30
    daily_prices = prices.iloc[::TICKS_PER_DAY]
    daily_returns = daily_prices.pct_change().dropna()
    
    # Simple backtest (no costs for now, just to see raw alpha)
    weights = []
    portfolio_returns = []
    
    # Start after some warmup (e.g. 252 days)
    warmup = 252
    for i in range(warmup, len(daily_returns)):
        history = daily_returns.iloc[:i]
        w = weights_func(history, meta)
        weights.append(w)
        
        # Next day return
        next_ret = daily_returns.iloc[i]
        portfolio_returns.append(np.sum(w * next_ret))
        
    portfolio_returns = np.array(portfolio_returns)
    sharpe = np.mean(portfolio_returns) / np.std(portfolio_returns) * np.sqrt(252)
    return sharpe, portfolio_returns

def current_style_weights(history, meta):
    # Simplified version of current strategy
    mu = history.mean() * 252
    lw = LedoitWolf().fit(history)
    cov = lw.covariance_ * 252
    
    # Only positive mu
    eligible = mu > 0
    mu_adj = mu[eligible]
    cov_adj = cov[np.ix_(eligible, eligible)]
    
    if len(mu_adj) == 0:
        return np.zeros(len(mu))
        
    def solve_max_sharpe(m, c):
        n = len(m)
        def neg_sharpe(w):
            r = w @ m
            v = np.sqrt(w @ c @ w)
            return -r / v
        
        res = minimize(neg_sharpe, np.ones(n)/n, bounds=[(0, 0.15)]*n, 
                       constraints={'type': 'eq', 'fun': lambda w: w.sum() - 1})
        return res.x
    
    w_sub = solve_max_sharpe(mu_adj, cov_adj)
    w_full = np.zeros(len(mu))
    w_full[eligible] = w_sub
    return w_full

def long_short_weights(history, meta):
    # Simple long-short based on 20-day momentum and sector performance
    lookback = 20
    mom = (history.iloc[-1] / history.iloc[-lookback] - 1)
    
    # Scale to sum(abs(w)) = 1
    w = mom - mom.mean()
    if np.sum(np.abs(w)) > 0:
        w = w / np.sum(np.abs(w))
    return w

if __name__ == "__main__":
    print("Testing current style...")
    # sharpe_curr, _ = backtest_strategy(current_style_weights)
    # print(f"Current Style Sharpe: {sharpe_curr:.4f}")
    
    print("Testing Long-Short Momentum...")
    sharpe_ls, _ = backtest_strategy(long_short_weights)
    print(f"Long-Short Momentum Sharpe: {sharpe_ls:.4f}")
