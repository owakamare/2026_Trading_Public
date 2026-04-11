import math

class Valuer:
    Y0 = 0.045
    C_BASE = 1000.0
    PE0 = 14.0
    PE_SCALER = 10.71
    RATE_SENS_C = -6.44
    LAMBDA = 0.65

    @staticmethod
    def calculate_yield(qh, qld, qc):
        # If I don't normalize, what happens?
        expected_move_bps = (25.0 * qh) + (0 * qld) + (-25.0 * qc)
        expected_move_decimal = expected_move_bps / 10000.0
        return Valuer.Y0 + expected_move_decimal

    @staticmethod
    def value_stock_c(eps, yield_t):
        pe_t = Valuer.PE0 * math.exp(1.0 * (Valuer.Y0 - yield_t))
        equity = eps * pe_t * Valuer.PE_SCALER
        dy_bps = (yield_t - Valuer.Y0) * 10000.0
        bond = dy_bps * Valuer.RATE_SENS_C
        print(f"DEBUG: dy_bps={dy_bps}, bond={bond}, equity={equity}")
        return Valuer.C_BASE + equity + bond + Valuer.LAMBDA

# Scenario 1: Initialized to 50/50/50 (sum=150)
print("Scenario 50/50/50")
yt = Valuer.calculate_yield(50, 50, 50)
print(f"YT: {yt}")
fv = Valuer.value_stock_c(1.815, yt)
print(f"FV: {fv}\n")

# Scenario 2: One market is missing?
print("Scenario Hike=1000, others 0")
yt = Valuer.calculate_yield(1000, 0, 0) # Oops, price=1000? No, mid usually ~50.
print(f"YT: {yt}")
fv = Valuer.value_stock_c(1.815, yt)
print(f"FV: {fv}\n")

# Scenario 3: EPS=1.815, maybe dy_bps is HUGE?
# To get -150000, bond must be -150000.
# dy_bps = -150000 / -6.44 = 23291 bps = 2.3 yield shift.
# yt = 0.045 + 2.3 = 2.345
# expected_move_bps = 23291.
# expected_move_bps = 25 * qh - 25 * qc.
# 25 * (qh - qc) = 23291 -> qh - qc = 931.
# This means qh is 931 ticks higher than qc!
