from __future__ import annotations

import math
from typing import Optional


class Case1Valuer:
    """
    Centralized valuation logic for Case 1 assets based on the exchange parameters:
    y0 = 0.045
    PE0 = 14.0
    EPS0 = 2.00
    D = 7.5
    B0/N = 40.0
    C = 55.0
    lambda = 0.65
    """

    # Constants provided by the exchange
    Y0 = 0.045
    PE0 = 14.0
    EPS0 = 2.00
    DURATION = 7.5
    B0_OVER_N = 40.0
    CONVEXITY = 55.0
    LAMBDA = 0.65

    # --- Discovered Empirical Constants ---
    # Prices in the simulation are anchored around 1000-1100.
    A_BASE = 1100.0
    C_BASE = 1000.0
    
    # PE Multiplier found from regression analysis: dPx/dEPS ~ 150
    # 150 / 14.0 = ~10.71
    PE_SCALER = 10.71
    
    # Rate Sensitivity: Price move in ticks per basis point of E[dr]
    # Found from regression on C mid vs R-Market mid.
    RATE_SENS_C = -6.44

    @staticmethod
    def calculate_yield(
        q_hike: float,
        q_hold: float,
        q_cut: float,
        beta_y: float = 1.0,
    ) -> float:
        """
        Calculates the expected yield y_t based on prediction market probabilities.
        E[dr] = (+25) * q_hike + (0) * q_hold + (-25) * q_cut (in bps)
        Returns the yield as a decimal (e.g., 0.045).
        """
        # Expected rate move in basis points
        expected_move_bps = (25.0 * q_hike) + (0.0 * q_hold) + (-25.0 * q_cut)
        # Convert bps to decimal (1 bps = 0.0001)
        expected_move_decimal = expected_move_bps / 10000.0
        # y_t = y_0 + beta_y * E[dr]
        return Case1Valuer.Y0 + (beta_y * expected_move_decimal)

    @staticmethod
    def value_stock_a(
        eps_a: float,
        baseline: Optional[float] = None,
        pe_multiplier: Optional[float] = None,
    ) -> float:
        """
        Stock A Valuation: P = Baseline + (EPS * PE * Scaler)
        """
        base = baseline if baseline is not None else Case1Valuer.A_BASE
        mult = pe_multiplier if pe_multiplier is not None else Case1Valuer.PE_SCALER
        return base + (eps_a * Case1Valuer.PE0 * mult)

    @staticmethod
    def value_stock_c(
        eps_c: float,
        yield_t: float,
        gamma: float = 1.0,
    ) -> float:
        """
        Stock C Valuation: P = Base + Equity + Bond + Lambda
        """
        # 1. Price-Earnings Component (Equity)
        # PE decays as yield increases
        pe_t = Case1Valuer.PE0 * math.exp(gamma * (Case1Valuer.Y0 - yield_t))
        # Use our discovered PE_SCALER for the moving part
        equity_component = eps_c * pe_t * Case1Valuer.PE_SCALER

        # 2. Bond Portfolio Component (Empirical Leading Signal)
        # We discovered C leads yield news by reacting to Prediction Markets.
        # Calculate dy_basis_points = (yt - Y0) * 10000
        dy_bps = (yield_t - Case1Valuer.Y0) * 10000.0
        bond_component = dy_bps * Case1Valuer.RATE_SENS_C

        # 3. Final Price
        # P = Base + Equity + Bond + Lambda
        return Case1Valuer.C_BASE + equity_component + bond_component + Case1Valuer.LAMBDA

    @staticmethod
    def value_etf(
        price_a: float,
        price_b: float,
        price_c: float,
    ) -> float:
        """
        ETF Valuation: Sum of components (A + B + C)
        """
        return price_a + price_b + price_c


def test_valuation():
    """Simple smoke test for the formulas."""
    valuer = Case1Valuer()
    
    # Test Yield: Balanced odds should return y0
    y_mid = valuer.calculate_yield(0.333, 0.334, 0.333)
    assert abs(y_mid - valuer.Y0) < 1e-6
    
    # Test Stock A: Baseline EPS=2.0 -> Price ~ Baseline + 2*14*10.7
    p_a = valuer.value_stock_a(2.0)
    # Expected: 1100 + 2 * 14 * 10.71 = 1100 + 299.88 = 1399.88
    assert abs(p_a - 1399.88) < 1.0
    
    # Test Stock C: Baseline (y=y0, EPS=2.0)
    # P = 1000 + (2.0 * 14.0 * 10.71) * e^0 + 0 + 0.65 = 1000 + 299.88 + 0.65 = 1290.53
    p_c_base = valuer.value_stock_c(2.0, valuer.Y0)
    assert abs(p_c_base - 1300.53) < 1.0
    
    # Test Stock C: Rates hike (+25bps)
    y_hike = valuer.calculate_yield(1.0, 0.0, 0.0) # 0.0475
    p_c_hike = valuer.value_stock_c(2.0, y_hike)
    # dy_bps = 25. Bond move = 25 * -6.44 = -161 ticks.
    # Equity move = 2.0 * 14 * 10.71 * (exp(-0.0025) - 1) = 299.88 * (-0.00249) = -0.75 ticks.
    # Total hike move = -161.75
    assert p_c_hike < p_c_base - 160.0
    
    print("Valuation tests passed!")


if __name__ == "__main__":
    test_valuation()
