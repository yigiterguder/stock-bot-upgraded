"""Verify MAE/MFE excursion math and diagnostic classification.

Run:  python verify_mae_mfe.py    (exit 0 = all pass)
"""
import sys

from analysis.trade_loader import Trade
from analysis import mae_mfe

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


def mk_trade(direction, entry, sl, exit_price, pnl, exit_reason, rank="A", qty=10):
    return Trade(
        opened_at="2026-05-01T14:00:00+00:00",
        closed_at="2026-05-01T18:00:00+00:00",
        symbol="TEST", direction=direction, setup_rank=rank, qty=qty,
        entry_price=entry, exit_price=exit_price, sl_price=sl, tp_price=None,
        exit_reason=exit_reason, realized_pnl=pnl, atr_at_signal=1.0,
        hour_of_day=14, client_order_id="t1",
    )


def bars(seq):
    """seq: list of (hour, high, low) -> candle dicts within the window."""
    return [{"date": f"2026-05-01T{h:02d}:00:00+00:00", "high": hi, "low": lo,
             "open": (hi + lo) / 2, "close": (hi + lo) / 2} for h, hi, lo in seq]


# 1) clean 2R winner: entry 100, sl 98 (risk 2). High 104 => MFE 2R; low 99 => MAE 0.5R
t = mk_trade("BUY", 100, 98, 104, 40, "take_profit")
res = mae_mfe.compute_trade_mae_mfe(t, bars([(15, 101, 99), (16, 104, 100), (17, 103, 101)]))
record("1. long MFE=2R, MAE=0.5R",
       res["mfe_r"] == 2.0 and res["mae_r"] == 0.5 and res["reached_2r"] and res["reached_1r"],
       f"mfe={res['mfe_r']} mae={res['mae_r']}")
record("2. max favorable/adverse prices captured",
       res["max_favorable_price"] == 104.0 and res["max_adverse_price"] == 99.0)
record("3. time fields present", res["time_in_trade_h"] == 4.0 and res["time_to_mfe_h"] == 2.0)

# 2) gave-back winner: reached 1.5R (high 103) then stopped at 98 for a loss
t2 = mk_trade("BUY", 100, 98, 98, -20, "stop_loss")
res2 = mae_mfe.compute_trade_mae_mfe(t2, bars([(15, 103, 99), (16, 100, 98)]))
tags2 = mae_mfe.classify_excursion(res2)
record("4. gave_back_winner + tp_unreachable tagged",
       "gave_back_winner" in tags2 and "tp_unreachable" in tags2, f"{tags2}")

# 3) never positive: high barely above entry, deep adverse
t3 = mk_trade("BUY", 100, 98, 96, -40, "stop_loss")
res3 = mae_mfe.compute_trade_mae_mfe(t3, bars([(15, 100.05, 97), (16, 100.1, 96)]))
tags3 = mae_mfe.classify_excursion(res3)
record("5. never_positive tagged", "never_positive" in tags3, f"mfe={res3['mfe_r']} {tags3}")

# 4) short mirror: entry 100 sl 102 (risk 2). Low 96 => MFE 2R; high 101 => MAE 0.5R
t4 = mk_trade("SELL", 100, 102, 96, 40, "take_profit")
res4 = mae_mfe.compute_trade_mae_mfe(t4, bars([(15, 101, 98), (16, 100, 96)]))
record("6. short MFE=2R, MAE=0.5R", res4["mfe_r"] == 2.0 and res4["mae_r"] == 0.5,
       f"mfe={res4['mfe_r']} mae={res4['mae_r']}")

# 5) honest None: missing SL cannot be computed (no fabrication)
t5 = mk_trade("BUY", 100, None, 104, 40, "take_profit")
record("7. missing SL -> None (no fabricated excursion)",
       mae_mfe.compute_trade_mae_mfe(t5, bars([(15, 104, 99)])) is None)

# 6) no overlapping bars -> None
t6 = mk_trade("BUY", 100, 98, 104, 40, "take_profit")
record("8. no overlapping bars -> None",
       mae_mfe.compute_trade_mae_mfe(t6, bars([(20, 104, 99)])) is None)

# 7) summarize aggregates + counts uncomputable
summ = mae_mfe.summarize([t, t2, t3, t5], {"TEST": bars([(15, 104, 96), (16, 103, 97)])})
record("9. summarize counts computed vs uncomputable",
       summ["computed"] == 3 and summ["uncomputable"] == 1, f"{summ['computed']}/{summ['uncomputable']}")

print("\n=== MAE/MFE verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
