import pandas as pd
import numpy as np
import matplotlib.pyplot as plt
import seaborn as sns
import os

# Set paths
DATA_DIR = "/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-2-portfolio-optimization/participant"
RESEARCH_DIR = "/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-2-portfolio-optimization/research"

def analyze_data():
    prices = pd.read_csv(os.path.join(DATA_DIR, "prices.csv"), index_col="tick")
    meta = pd.read_csv(os.path.join(DATA_DIR, "meta.csv"))
    
    # Calculate daily prices (using 30 ticks per day)
    TICKS_PER_DAY = 30
    daily_prices = prices.iloc[::TICKS_PER_DAY]
    daily_returns = daily_prices.pct_change().dropna()
    
    # 1. Sector Analysis
    print("--- Sector Performance ---")
    sector_returns = {}
    for sector in sorted(meta['sector_id'].unique()):
        assets = meta[meta['sector_id'] == sector]['asset'].tolist()
        sector_returns[sector] = daily_returns[assets].mean(axis=1)
    
    sector_df = pd.DataFrame(sector_returns)
    (1 + sector_df).cumprod().plot(title="Cumulative Returns by Sector")
    plt.savefig(os.path.join(RESEARCH_DIR, "sector_returns.png"))
    plt.close()
    
    # Calculate Sharpe by sector
    sector_sharpe = (sector_df.mean() / sector_df.std()) * np.sqrt(252)
    print("Mean daily returns by sector:\n", sector_df.mean())
    print("Sharpe by sector (annualized):\n", sector_sharpe)

    # 2. Correlation Analysis
    plt.figure(figsize=(12, 10))
    sns.heatmap(daily_returns.corr(), cmap='coolwarm', center=0)
    plt.title("Asset Correlation Matrix")
    plt.savefig(os.path.join(RESEARCH_DIR, "correlation_matrix.png"))
    plt.close()

    # 3. Momentum / Mean Reversion Analysis
    print("\n--- Momentum/Reversion Analysis ---")
    for lookback in [1, 5, 20]:
        corrs = []
        for asset in daily_returns.columns:
            corr = daily_returns[asset].autocorr(lag=lookback)
            corrs.append(corr)
        print(f"Mean {lookback}-day return autocorrelation: {np.mean(corrs):.4f}")

    # 4. Costs vs Returns
    print("\n--- Costs vs Returns ---")
    avg_annual_returns = daily_returns.mean() * 252
    cost_df = meta.copy()
    cost_df.index = meta['asset']
    cost_df['avg_annual_return'] = avg_annual_returns
    
    print("Correlation between spread and return:", cost_df['spread_bps'].corr(cost_df['avg_annual_return']))
    print("Correlation between borrow and return:", cost_df['borrow_bps_annual'].corr(cost_df['avg_annual_return']))

if __name__ == "__main__":
    analyze_data()
