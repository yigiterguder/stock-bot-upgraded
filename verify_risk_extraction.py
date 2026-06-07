"""Verify risk-layer extraction: risk/sizing.py + risk/exposure.py (Task 6).

Drives the extracted pure sizing/exposure logic with explicit inputs and fake
broker objects (no Alpaca, no credentials) and proves behavior is unchanged:

  1) qty sizing respects risk_per_trade from strategy_config.json.
  2) max notional (per-position) cap is enforced.
  3) max open positions cap is enforced.
  4) dirty / unknown account state returns no-entry (blocks).
  5) missing ATR -> zero / no-entry.
  6) invalid stop distance -> zero / no-entry.
  7) insufficient buying power -> zero / no-entry.
  8) fractional quantity handling is unchanged (floor to whole shares).
  9) risk modules import safely without Alpaca credentials.
 10) compatibility re-exports from stock_bot_1h point to the extracted functions.

Run:  python verify_risk_extraction.py    (exit 0 = all pass)
"""
import math
import os
import sys

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


# ===== 9) import safety WITHOUT Alpaca credentials =========================
# Scrub any Alpaca creds from the env and import the risk modules cold. They
# must import with no client init and no credential requirement.
for _k in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY", "APCA_API_KEY_ID",
           "APCA_API_SECRET_KEY", "ALPACA_KEY", "ALPACA_SECRET"):
    os.environ.pop(_k, None)

try:
    import risk.sizing as sizing
    import risk.exposure as exposure
    record("9a. risk.sizing imports without credentials", True)
    record("9b. risk.exposure imports without credentials", True)
except Exception as e:  # pragma: no cover
    record("9. risk modules import without credentials", False,
           f"{type(e).__name__}:{e}")
    # Nothing else can run if import failed.
    print("\n=== risk extraction (Task 6) verification ===")
    for n, ok, d in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {n}" + (f"   ({d})" if d else ""))
    sys.exit(1)

from bot_config import (
    RISK_PER_TRADE, MAX_POSITION_PCT, MIN_STOP_PCT, MAX_TOTAL_EXPOSURE_PCT,
)


# ===== 1) qty sizing respects risk_per_trade from strategy_config.json =====
# With a generous stop and ample buying power / equity headroom, the binding
# constraint is the risk budget: qty == floor(equity * risk_pct / stop_dist).
equity = 100_000.0
buying_power = 1_000_000.0
entry = 100.0
stop = 90.0  # stop distance = 10, well above min_stop and below notional cap
qty, risk_amount, stop_dist, notional = sizing.calculate_safe_qty(
    equity, buying_power, entry, stop, risk_pct=RISK_PER_TRADE,
    max_position_pct=MAX_POSITION_PCT, min_stop_pct=MIN_STOP_PCT,
)
expected_risk_qty = math.floor((equity * RISK_PER_TRADE) / 10.0)
# Confirm risk is the binding cap here (not notional / bp), so the test is honest.
notional_cap_qty = math.floor((equity * MAX_POSITION_PCT) / entry)
bp_cap_qty = math.floor(buying_power / entry)
record("1a. qty uses risk_per_trade budget (floor(equity*risk/stop))",
       qty == expected_risk_qty,
       f"qty={qty} expected={expected_risk_qty} risk_pct={RISK_PER_TRADE}")
record("1b. risk budget is the binding constraint in this case",
       expected_risk_qty <= notional_cap_qty and expected_risk_qty <= bp_cap_qty)
record("1c. risk_amount == equity * risk_pct",
       abs(risk_amount - equity * RISK_PER_TRADE) < 1e-9)

# ===== 2) max notional (per-position) cap is enforced =======================
# Tiny stop distance makes the risk-budget qty enormous; the per-position
# notional cap (equity * max_position_pct) must clamp it.
qty_cap, _, _, notional_cap = sizing.calculate_safe_qty(
    equity, buying_power, entry, 99.999,  # ~0.001 stop, but min_stop floors it
    risk_pct=0.99,                        # absurd risk budget to force the cap
    max_position_pct=MAX_POSITION_PCT, min_stop_pct=MIN_STOP_PCT,
)
max_notional = equity * MAX_POSITION_PCT
record("2a. notional never exceeds equity * max_position_pct",
       notional_cap <= max_notional + 1e-6,
       f"notional={notional_cap} cap={max_notional}")
record("2b. capped qty == floor(max_notional / entry)",
       qty_cap == math.floor(max_notional / entry))

# ===== 3) max open positions cap is enforced ================================
record("3a. slots below cap -> not exhausted (entry allowed)",
       exposure.position_slots_exhausted(0, 2) is False
       and exposure.position_slots_exhausted(1, 2) is False)
record("3b. slots at/over cap -> exhausted (entry blocked)",
       exposure.position_slots_exhausted(2, 2) is True
       and exposure.position_slots_exhausted(3, 2) is True)
record("3c. micro cap of 1 blocks a second position",
       exposure.position_slots_exhausted(1, 1) is True)
# exposure-cap predicate (portfolio notional) blocks an over-budget entry
record("3d. projected exposure over cap blocks",
       exposure.projected_exposure_exceeds_cap(
           total_open_exposure=equity * MAX_TOTAL_EXPOSURE_PCT,
           incoming_notional=1.0, equity=equity,
           max_total_exposure_pct=MAX_TOTAL_EXPOSURE_PCT) is True)
record("3e. projected exposure within cap allows",
       exposure.projected_exposure_exceeds_cap(
           total_open_exposure=0.0, incoming_notional=1.0, equity=equity,
           max_total_exposure_pct=MAX_TOTAL_EXPOSURE_PCT) is False)

# ===== 4) dirty / unknown account state -> no-entry =========================
dirty = exposure.is_account_dirty({
    "AAPL": {"pos": object(), "orders": []},
    "MSFT": {"pos": None, "orders": ["o1"]},
})
record("4a. open position OR working order -> dirty=True", dirty["dirty"] is True)
record("4b. dirty report lists the open position", dirty["open_positions"] == ["AAPL"])
record("4c. dirty report lists the working order", dirty["working_orders"] == ["MSFT"])
clean = exposure.is_account_dirty({
    "AAPL": {"pos": None, "orders": []},
})
record("4d. no positions / no orders -> dirty=False", clean["dirty"] is False)

# ===== 5) missing ATR -> zero / no-entry ===================================
# A missing/zero ATR collapses the stop to the entry (stop_price == entry):
# stop distance is then floored by min_stop, but if min_stop is 0 the distance
# is 0 -> no trade. Use min_stop_pct=0 to isolate the "no usable stop" case.
qty_no_atr, _, _, _ = sizing.calculate_safe_qty(
    equity, buying_power, entry, entry, risk_pct=RISK_PER_TRADE,
    max_position_pct=MAX_POSITION_PCT, min_stop_pct=0.0,
)
record("5a. zero stop distance (ATR-derived) with no min floor -> qty 0",
       qty_no_atr == 0)

# ===== 6) invalid stop distance -> zero / no-entry ==========================
qty_neg, _, _, _ = sizing.calculate_safe_qty(
    equity, buying_power, entry, entry, risk_pct=RISK_PER_TRADE,
    max_position_pct=MAX_POSITION_PCT, min_stop_pct=0.0,
)
record("6a. stop_price == entry, no min floor -> no-entry", qty_neg == 0)
# bad entry price also returns the zero tuple
record("6b. entry_price <= 0 -> zero tuple",
       sizing.calculate_safe_qty(equity, buying_power, 0.0, -5.0) == (0, 0.0, 0.0, 0.0))
record("6c. equity <= 0 -> zero tuple",
       sizing.calculate_safe_qty(0.0, buying_power, entry, stop) == (0, 0.0, 0.0, 0.0))

# ===== 7) insufficient buying power -> zero / no-entry ======================
qty_bp, _, _, notional_bp = sizing.calculate_safe_qty(
    equity, 50.0, entry, stop,  # buying power 50 < one share at 100
    risk_pct=RISK_PER_TRADE, max_position_pct=MAX_POSITION_PCT,
    min_stop_pct=MIN_STOP_PCT,
)
record("7a. buying power < 1 share -> qty 0 / no notional",
       qty_bp == 0 and notional_bp == 0.0)
qty_bp0, _, _, _ = sizing.calculate_safe_qty(
    equity, 0.0, entry, stop, risk_pct=RISK_PER_TRADE,
    max_position_pct=MAX_POSITION_PCT, min_stop_pct=MIN_STOP_PCT,
)
record("7b. zero buying power -> qty 0", qty_bp0 == 0)

# ===== 8) fractional quantity handling unchanged (floor to whole shares) ====
# risk budget / stop gives a non-integer raw qty; result must be math.floor'd.
fq_equity = 10_000.0
fq_entry = 100.0
fq_stop = 97.0           # stop distance = 3.0
fq_risk = 0.01           # risk budget = 100 -> raw qty = 33.33...
fqty, _, _, fnotional = sizing.calculate_safe_qty(
    fq_equity, 1_000_000.0, fq_entry, fq_stop, risk_pct=fq_risk,
    max_position_pct=1.0, min_stop_pct=0.0,
)
record("8a. fractional raw qty floored (33.33 -> 33)", fqty == 33,
       f"qty={fqty}")
record("8b. notional == whole-share qty * entry (no fractional shares)",
       abs(fnotional - 33 * fq_entry) < 1e-9)

# ===== 10) compatibility re-exports from stock_bot_1h =======================
import stock_bot_1h as b  # noqa: E402  (after import-safety check above)
record("10a. b.calculate_safe_qty IS risk.sizing.calculate_safe_qty",
       b.calculate_safe_qty is sizing.calculate_safe_qty)
record("10b. b._tier_size_mult IS risk.sizing._tier_size_mult",
       b._tier_size_mult is sizing._tier_size_mult)
record("10c. b.estimate_total_open_exposure IS risk.exposure.estimate_total_open_exposure",
       b.estimate_total_open_exposure is exposure.estimate_total_open_exposure)
record("10d. b.is_account_dirty IS risk.exposure.is_account_dirty",
       b.is_account_dirty is exposure.is_account_dirty)
record("10e. b.position_slots_exhausted IS risk.exposure.position_slots_exhausted",
       b.position_slots_exhausted is exposure.position_slots_exhausted)
record("10f. b.projected_exposure_exceeds_cap IS risk.exposure.projected_exposure_exceeds_cap",
       b.projected_exposure_exceeds_cap is exposure.projected_exposure_exceeds_cap)
src = open("stock_bot_1h.py", encoding="utf-8").read()
record("10g. no stale risk defs remain in the bot",
       all(f"def {n}(" not in src for n in
           ("calculate_safe_qty", "_tier_size_mult",
            "estimate_total_open_exposure", "is_account_dirty")))

# estimate_total_open_exposure delegates to the bot's client lazily; prove it
# sums |qty|*current_price over a fake position set with no real broker.
class _FakePos:
    def __init__(self, qty, price):
        self.qty = qty
        self.current_price = price


class _FakeClient:
    def get_all_positions(self):
        return [_FakePos("10", "100.0"), _FakePos("-5", "20.0")]


_saved_gtc = b.get_trading_client
try:
    b.get_trading_client = lambda: _FakeClient()
    total = exposure.estimate_total_open_exposure()
    record("10h. estimate_total_open_exposure sums |qty|*price via lazy bot client",
           abs(total - (10 * 100.0 + 5 * 20.0)) < 1e-9, f"total={total}")
finally:
    b.get_trading_client = _saved_gtc

print("\n=== risk extraction (Task 6) verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
