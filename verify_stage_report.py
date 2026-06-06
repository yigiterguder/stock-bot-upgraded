"""Verify MAE/MFE report integration + human-readable readiness report.

Covers this stage's spec item 6:
  - missing candle data does not crash the report
  - MAE/MFE "unavailable" is not treated as zero
  - losing trades are diagnosed correctly
  - trades that reached +1R then reversed are detected (gave_back_winner)
  - the readiness report lists the exact failed gates
  - the report still says live blocked
  - old reports remain readable (existing report JSON schema unchanged)

Run:  python verify_stage_report.py    (exit 0 = all pass)
"""
import json
import os
import sys

from analysis.trade_loader import Trade
from analysis import mae_mfe, readiness_report

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


def mk(symbol, direction, entry, sl, exit_price, pnl, exit_reason, rank="A"):
    return Trade(opened_at="2026-05-01T14:00:00+00:00", closed_at="2026-05-01T18:00:00+00:00",
                 symbol=symbol, direction=direction, setup_rank=rank, qty=10,
                 entry_price=entry, exit_price=exit_price, sl_price=sl, tp_price=None,
                 exit_reason=exit_reason, realized_pnl=pnl, atr_at_signal=1.0,
                 hour_of_day=14, client_order_id="t")


def bars(seq):
    return [{"date": f"2026-05-01T{h:02d}:00:00+00:00", "high": hi, "low": lo,
             "open": (hi + lo) / 2, "close": (hi + lo) / 2} for h, hi, lo in seq]


CFG = json.load(open("strategy_config.json", encoding="utf-8"))

# trades: a winner (with candles), a stopped loser (with candles), a gave-back
# winner (with candles), and one trade whose symbol has NO candle data.
winner = mk("AAA", "BUY", 100, 98, 104, 40, "take_profit")
loser = mk("BBB", "BUY", 100, 98, 96, -40, "stop_loss")
giveback = mk("CCC", "BUY", 100, 98, 98, -20, "stop_loss")
nocandle = mk("ZZZ", "BUY", 100, 98, 104, 40, "take_profit")

candles_by_symbol = {
    "AAA": bars([(15, 101, 99), (16, 104, 100)]),         # MFE 2R, MAE 0.5R
    "BBB": bars([(15, 100.05, 97), (16, 100.1, 96)]),     # never positive, deep MAE
    "CCC": bars([(15, 103, 99), (16, 100, 98)]),          # 1.5R then stopped
    # ZZZ intentionally absent -> unavailable
}

summary = mae_mfe.summarize([winner, loser, giveback, nocandle], candles_by_symbol)
report = readiness_report.build_mae_report(summary)

# 1) missing candle data does not crash + is counted unavailable (not zero)
record("1. missing candle data handled (no crash)", isinstance(report, dict))
record("2. unavailable counted, not zeroed",
       report["unavailable"] == 1 and report["computed"] == 3
       and all(r["symbol"] != "ZZZ" for r in report["rows"]),
       f"computed={report['computed']} unavailable={report['unavailable']}")

# 3) losing trade diagnosed
row_loser = next(r for r in report["rows"] if r["symbol"] == "BBB")
record("3. loser diagnosed (never_positive/stopped_with_no_room)",
       any(t in row_loser["diagnosis_tags"] for t in ("never_positive", "stopped_with_no_room")),
       f"{row_loser['diagnosis_tags']}")

# 4) reached +1R then reversed
row_gb = next(r for r in report["rows"] if r["symbol"] == "CCC")
record("4. gave_back_winner detected", "gave_back_winner" in row_gb["diagnosis_tags"],
       f"{row_gb['diagnosis_tags']}")

# exact report field names present
needed = {"mae_r", "mfe_r", "reached_0_5r", "reached_1r", "reached_1_5r", "reached_2r",
          "time_to_mfe", "time_to_mae", "time_in_trade", "diagnosis_tags"}
record("5. report rows carry exact requested field names",
       needed.issubset(set(report["rows"][0].keys())))

# 6) readiness report lists EXACT failed gates + says blocked
payload = json.load(open("reports/live_readiness.json", encoding="utf-8"))
gate_reasons = [
    "trades=9 < required 100",
    "overall.profit_factor: current=0.254163 required=>= 1.25 -> raise profit factor",
    "overall.rank_ready[A]: ... -> A-tier not live-ready",
]
md = readiness_report.render_readiness_markdown(
    payload, CFG, gate_ok=False, gate_reasons=gate_reasons, mae_summary=summary)
record("6. report says LIVE BLOCKED", "LIVE BLOCKED" in md)
record("7. report lists every exact failed gate", all(r in md for r in gate_reasons))
record("8. report has all required sections",
       all(s in md for s in ("## Failed gates", "## Per-symbol readiness",
                             "## Per-setup-rank readiness", "## B-tier (observation-only)",
                             "## Status consistency", "## MAE / MFE excursion analysis")))

# 9) unavailable-only summary still renders (no crash, not zeroed)
md2 = readiness_report.render_readiness_markdown(
    payload, CFG, gate_ok=False, gate_reasons=[],
    mae_summary=mae_mfe.summarize([nocandle], {}))
record("9. all-unavailable MAE renders without crash + not zero",
       "unavailable" in md2 and isinstance(md2, str))

# 10) build_mae_report tolerates None summary (graceful)
none_rep = readiness_report.build_mae_report(None)
record("10. None summary -> available False, no rows (not zero rows)",
       none_rep["available"] is False and none_rep["rows"] == [])

# 11) old reports remain readable: existing readiness JSON keeps its core schema
record("11. existing live_readiness.json still has original keys",
       all(k in payload for k in ("trades", "expectancy_r", "max_drawdown_pct",
                                  "scope", "generated_at_utc")))

# 12) MAE sidecar written by the analyzer is valid + carries unavailable count
if os.path.exists("reports/mae_mfe.json"):
    disk = json.load(open("reports/mae_mfe.json", encoding="utf-8"))
    record("12. reports/mae_mfe.json valid (unavailable tracked)",
           "unavailable" in disk and "rows" in disk)
else:
    record("12. reports/mae_mfe.json valid (unavailable tracked)", False, "file missing")

print("\n=== MAE/MFE + readiness report verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
