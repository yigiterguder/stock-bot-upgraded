"""Verify the Stage 1 indicator extraction (strategy/indicators.py).

Numeric-equality against FROZEN reference outputs computed from a fixed input
series, proving the move is behavior-preserving, plus:
  - stock_bot_1h re-exports the SAME function objects (single source)
  - bot call sites and external importers still resolve the names
  - guard branches (too-short input) still return all-None
  - determinism (same input -> same output)

Run:  python verify_indicators.py    (exit 0 = all pass)
"""
import math
import sys

from strategy import indicators as ind
import stock_bot_1h as b

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


def almost(a, b_, tol=1e-9):
    """Elementwise compare two lists allowing None and float tolerance."""
    if len(a) != len(b_):
        return False
    for x, y in zip(a, b_):
        if x is None or y is None:
            if x is not y and not (x is None and y is None):
                return False
        elif not math.isclose(x, y, rel_tol=0, abs_tol=tol):
            return False
    return True


# ---- frozen reference data (input + expected output) ---------------------
PRICES = [10, 11, 12, 11, 13, 14, 13, 15, 16, 15, 17, 18, 17, 19, 20, 19, 21, 22]
CANDLES = [{"high": p + 1, "low": p - 1, "close": p} for p in PRICES]

EXP_EMA5 = [None, None, None, None, 11.4, 12.266666666666667, 12.511111111111113,
            13.340740740740744, 14.227160493827164, 14.484773662551444,
            15.323182441700963, 16.21545496113398, 16.47696997408932,
            17.317979982726214, 18.21198665515081, 18.474657770100542,
            19.316438513400364, 20.210959008933578]
EXP_RSI14 = [None] * 14 + [77.77777777777777, 73.38709677419355,
                           76.27212389380531, 77.58080077182828]
EXP_ATR14 = [None] * 14 + [2.2857142857142856, 2.265306122448979,
                           2.3177842565597664, 2.2950853810912117]

# 1) numeric equality vs frozen reference
record("1. EMA matches frozen reference", almost(ind.calculate_ema_series(PRICES, 5), EXP_EMA5))
record("2. RSI matches frozen reference", almost(ind.calculate_rsi_series(PRICES, 14), EXP_RSI14))
record("3. ATR matches frozen reference", almost(ind.calculate_atr_series(CANDLES, 14), EXP_ATR14))

# 2) re-export is the SAME object on the bot (single source, behavior-preserving)
record("4. bot.calculate_ema_series IS strategy.indicators.calculate_ema_series",
       b.calculate_ema_series is ind.calculate_ema_series)
record("5. bot.calculate_rsi_series IS strategy.indicators.calculate_rsi_series",
       b.calculate_rsi_series is ind.calculate_rsi_series)
record("6. bot.calculate_atr_series IS strategy.indicators.calculate_atr_series",
       b.calculate_atr_series is ind.calculate_atr_series)

# 3) calling via the bot re-export yields identical output
record("7. bot re-export produces identical EMA",
       almost(b.calculate_ema_series(PRICES, 5), EXP_EMA5))

# 4) guard branches: too-short input -> all None of correct length
record("8. EMA too-short -> all None", ind.calculate_ema_series([1, 2], 5) == [None] * 2)
record("9. RSI too-short -> all None", ind.calculate_rsi_series([1, 2, 3], 14) == [None] * 3)
record("10. ATR too-short -> all None",
       ind.calculate_atr_series(CANDLES[:3], 14) == [None] * 3)

# 5) determinism
record("11. EMA deterministic", ind.calculate_ema_series(PRICES, 5) == ind.calculate_ema_series(PRICES, 5))

# 6) ATR uses high/low/close exactly (default period honored)
record("12. ATR default period=14 honored",
       ind.calculate_atr_series(CANDLES) == ind.calculate_atr_series(CANDLES, 14))

print("\n=== indicators (Stage 1) verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
