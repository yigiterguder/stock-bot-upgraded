"""Verification for the R-coverage investigation (trades=14, r_eligible=13).

Proves, against the SAVED closed_trades.csv:
  1. the malformed row is identified (with reason),
  2. no R value is fabricated (sl_price stays empty on disk),
  3. valid trades remain unchanged (the other 13 stay R-eligible),
  4. the analysis pipeline is deterministic and does not mutate the CSV,
  5. r_eligible_trades only equals trades if the missing SL is genuinely
     supplied (i.e. recovery would have to be real, not invented).

Run:  python verify_r_coverage.py    (exit 0 = all pass)
"""
import copy
import hashlib
import sys

from analysis.trade_loader import load_trades
from analysis import live_readiness as lr

CLOSED = "closed_trades.csv"
results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


def _digest(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


before_digest = _digest(CLOSED)
trades = load_trades(CLOSED)
inelig = lr.r_ineligible_details(trades)

# 1) malformed row identified
ok1 = len(inelig) == 1 and inelig[0]["symbol"] == "AAPL" \
    and inelig[0]["direction"] == "SELL" and inelig[0]["reason"] == "sl_price_missing"
record("1. malformed row identified (AAPL SELL, sl_price_missing)", ok1,
       f"{inelig}")

# 2) no R value fabricated — sl is None in-memory AND empty on disk
import csv
raw = list(csv.DictReader(open(CLOSED, encoding="utf-8")))
disk_row = [r for r in raw if r["symbol"] == "AAPL" and r["direction"] == "SELL"]
ok2 = (len(disk_row) == 1 and disk_row[0]["sl_price"] == ""
       and disk_row[0]["r_multiple"] == ""
       and inelig and inelig[0]["sl_price"] is None)
record("2. no R/SL fabricated (sl_price + r_multiple blank on disk)", ok2,
       f"disk sl_price={disk_row[0]['sl_price']!r} r_multiple={disk_row[0]['r_multiple']!r}")

# 3) valid trades unchanged — exactly the other 13 are R-eligible
eligible = [t for t in trades if lr.r_ineligibility_reason(t) is None]
ok3 = len(trades) == 14 and len(eligible) == 13
record("3. valid trades unchanged (13/14 eligible)", ok3,
       f"total={len(trades)} eligible={len(eligible)}")

# 4) deterministic + non-mutating: re-load + re-diagnose is identical, CSV untouched
trades2 = load_trades(CLOSED)
inelig2 = lr.r_ineligible_details(trades2)
pay1 = lr.compute_readiness(trades)
pay2 = lr.compute_readiness(trades2)
# compare everything except the timestamp
pay1.pop("generated_at_utc"); pay2.pop("generated_at_utc")
ok4 = (inelig == inelig2 and pay1 == pay2
       and _digest(CLOSED) == before_digest)
record("4. deterministic diagnostic + CSV not mutated", ok4,
       f"csv_unchanged={_digest(CLOSED) == before_digest}")

# 5) r_eligible == trades ONLY if a genuine SL is supplied.
#    (a) current data stays 13/14 — gate NOT satisfiable without real data.
pay_now = lr.compute_readiness(trades)
not_satisfiable = pay_now["r_eligible_trades"] != pay_now["trades"]
#    (b) supply a *real* SL to the offending trade -> eligibility rises to full.
fixed = copy.deepcopy(trades)
for t in fixed:
    if lr.r_ineligibility_reason(t) == "sl_price_missing" and t.direction == "SELL":
        t.sl_price = t.entry_price + 1.0  # a valid SELL stop ABOVE entry (real value)
pay_fixed = lr.compute_readiness(fixed)
becomes_full = pay_fixed["r_eligible_trades"] == pay_fixed["trades"] == 14
ok5 = not_satisfiable and becomes_full
record("5. coverage reaches full ONLY with a genuine SL value", ok5,
       f"now={pay_now['r_eligible_trades']}/{pay_now['trades']} "
       f"with_real_sl={pay_fixed['r_eligible_trades']}/{pay_fixed['trades']}")

# ===================================================================
# Stage: canonical readiness policy (legacy/manual cutoff)
# ===================================================================
import datetime as _dt
import json as _json
import stock_bot_1h as bot  # gate lives here (lazy Alpaca clients -> safe import)

NOW = _dt.datetime(2026, 6, 4, 12, 0, tzinfo=_dt.timezone.utc)
SINCE = _dt.datetime(2026, 4, 28, 0, 0, tzinfo=_dt.timezone.utc)
REASON = "Exclude pre-journaling/manual legacy trades."

legacy = [t for t in trades if lr.r_ineligibility_reason(t) == "sl_price_missing"]
pay = lr.compute_readiness(trades, canonical_since=SINCE,
                           canonical_since_reason=REASON, scope="canonical", now=NOW)

# 6) the AAPL legacy trade is excluded ONLY because it is before canonical_since
#    (proof: it closed before the cutoff, AND within-window R coverage is complete)
ok6 = (len(legacy) == 1 and legacy[0].closed_dt < SINCE
       and pay["r_eligible_trades"] == pay["trades"])
record("6. legacy AAPL excluded by date, not silently for R", ok6,
       f"legacy_closed={legacy[0].closed_dt.date()} < since; "
       f"in_window {pay['r_eligible_trades']}/{pay['trades']}")

# 7) excluded_pre_since_trades is counted (== number of pre-cutoff closed trades)
pre = [t for t in trades if t.closed_dt is not None and t.closed_dt < SINCE]
ok7 = pay["excluded_pre_since_trades"] == len(pre) and pay["excluded_pre_since_trades"] > 0
record("7. excluded_pre_since_trades counted", ok7,
       f"excluded={pay['excluded_pre_since_trades']} expected={len(pre)}")

# 8) the on-disk readiness file documents the exclusion
disk = _json.load(open("reports/live_readiness.json", encoding="utf-8"))
ok8 = (disk.get("scope") == "canonical"
       and bool(disk.get("canonical_since"))
       and isinstance(disk.get("canonical_since_reason"), str)
       and disk["canonical_since_reason"].strip() != ""
       and disk.get("excluded_pre_since_trades", 0) > 0)
record("8. readiness file documents the exclusion", ok8,
       f"scope={disk.get('scope')} excluded={disk.get('excluded_pre_since_trades')}")

# 9) a POST-cutoff trade lacking SL still fails the gate closed (no weakening
#    of R coverage inside the window)
import copy as _copy
mod = _copy.deepcopy(trades)
stripped = False
for t in mod:
    if t.closed_dt is not None and t.closed_dt >= SINCE and t.sl_price is not None:
        t.sl_price = None  # simulate an in-window trade with a missing SL
        stripped = True
        break
pay9 = lr.compute_readiness(mod, canonical_since=SINCE,
                            canonical_since_reason=REASON, scope="canonical", now=NOW)
g9_ok, g9_reasons = bot.evaluate_live_readiness(pay9, now=NOW)
ok9 = stripped and g9_ok is False and any("incomplete_r_coverage" in r for r in g9_reasons)
record("9. post-cutoff missing-SL -> gate still fails closed", ok9,
       f"in_window {pay9['r_eligible_trades']}/{pay9['trades']}")

# 10) remove canonical_since -> gate fails closed on incomplete R coverage
pay10 = lr.compute_readiness(trades, canonical_since=None, scope="full_history", now=NOW)
g10_ok, g10_reasons = bot.evaluate_live_readiness(pay10, now=NOW)
ok10 = g10_ok is False and any("incomplete_r_coverage" in r for r in g10_reasons)
record("10. no canonical_since -> incomplete_r_coverage blocks", ok10,
       f"full_history {pay10['r_eligible_trades']}/{pay10['trades']}")

# 11) sanity: the documented-exclusion policy itself is enforced —
#     excluded>0 with no reason fails closed
pay_noreason = lr.compute_readiness(trades, canonical_since=SINCE,
                                    canonical_since_reason="", scope="canonical", now=NOW)
g11_ok, g11_reasons = bot.evaluate_live_readiness(pay_noreason, now=NOW)
ok11 = g11_ok is False and any("reason" in r.lower() for r in g11_reasons)
record("11. excluded trades without a reason fail closed", ok11, f"{g11_reasons}")

print("\n=== R-coverage investigation verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
