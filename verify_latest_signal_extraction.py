"""Verify Stage 2 extraction: state/latest_signal.py.

Proves the move is behavior-preserving and the artifacts stay consistent:
  - stock_bot_1h re-exports the SAME function objects as state.latest_signal
  - append_signal_journal / save_latest_signal_json still work
  - latest_signal JSON and signals CSV agree on final_execution_status + block_reason
  - B-tier disabled never writes pending/queued
  - GOOGL watch-only never writes pending/queued
  - QUEUED_NEXT_OPEN only when pending_exists=true AND a pending_key exists
  - legacy CSV headers remain readable (history preserved)

Run:  python verify_latest_signal_extraction.py   (exit 0 = all pass)
"""
import csv
import json
import os
import sys
import tempfile

import signal_status as ss
import stock_bot_1h as b
from state import latest_signal as ls

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


# ---- 1) re-export identity (single source) -------------------------------
for n in ("save_latest_signal_json", "append_signal_journal", "save_live_state_json",
          "_read_csv_header", "_signal_bar_close_time", "_metadata_journal_kwargs",
          "SIGNAL_JOURNAL_FIELDS"):
    record(f"1. bot.{n} IS state.latest_signal.{n}", getattr(b, n) is getattr(ls, n))

CANDLES = [{"close": 100.0, "adjusted_close": 100.0}]
S1 = [100.0]
RSI = [50.0]
ATR = [1.0]


def base_setup(rank="A"):
    return {"status": "PENDING_NEXT_OPEN", "direction": "BUY", "entry": 100.0,
            "sl": 98.0, "tp": 104.0, "atr": 1.0, "rr": 2.0, "position_size": 10,
            "risk_dollars": 50.0, "balance": 10000.0, "setup_rank": rank, "metadata": {}}


def write_both(symbol, setup, *, signal_status, execution_status, block_reason,
               pending_exists, pending_key=""):
    jf = b.save_latest_signal_json(symbol, setup, signal_status=signal_status,
                                   execution_status=execution_status,
                                   block_reason=block_reason, pending_exists=pending_exists)
    cf = b.append_signal_journal(symbol, CANDLES, S1, S1, RSI, ATR, setup,
                                 signal_status=signal_status, execution_status=execution_status,
                                 block_reason=block_reason, pending_exists=pending_exists,
                                 pending_key=pending_key)
    j = json.load(open(jf, encoding="utf-8"))
    crow = list(csv.DictReader(open(cf, encoding="utf-8")))[-1]
    return j, crow


_cwd = os.getcwd()
os.chdir(tempfile.mkdtemp())
try:
    # 2) both writers still work + agree (valid queued A-tier with real pending)
    j, c = write_both("AAPL", base_setup("A"), signal_status="BUY",
                      execution_status=ss.QUEUED_NEXT_OPEN, block_reason="",
                      pending_exists=True, pending_key="AAPL")
    record("2a. append_signal_journal + save_latest_signal_json work", j and c)
    record("2b. JSON/CSV agree on final_execution_status + block_reason",
           j["execution_status"] == c["final_execution_status"]
           and (j["block_reason"] or "") == (c["block_reason"] or ""))
    record("3. QUEUED only with pending_exists=true AND pending_key",
           c["final_execution_status"] == ss.QUEUED_NEXT_OPEN
           and c["pending_exists"] == "true" and c["pending_key"] == "AAPL")

    # 4) B-tier disabled never pending/queued
    j, c = write_both("META", base_setup("B"), signal_status="BUY",
                      execution_status=ss.SIGNAL_ONLY_B_TIER_DISABLED,
                      block_reason="B-tier trading disabled", pending_exists=False)
    record("4a. B-tier latest_signal not queued",
           j["status"] == ss.SIGNAL_ONLY_B_TIER_DISABLED and j["status"] not in ss.QUEUED_STATUSES)
    record("4b. B-tier signals CSV not queued",
           c["final_execution_status"] not in ss.QUEUED_STATUSES and c["pending_exists"] == "false")

    # 5) GOOGL watch-only never pending/queued (queued status w/o pending -> downgrade)
    j, c = write_both("GOOGL", base_setup("A"), signal_status="BUY",
                      execution_status=ss.QUEUED_NEXT_OPEN, block_reason="",
                      pending_exists=False)
    record("5a. GOOGL latest_signal downgraded (not queued)", j["status"] not in ss.QUEUED_STATUSES)
    record("5b. GOOGL signals CSV downgraded (not queued)",
           c["final_execution_status"] not in ss.QUEUED_STATUSES and c["pending_key"] == "")

    # 6) legacy CSV (old header) preserved + status column = final
    legacy = f"signals_LEG_{b.STRATEGY_VERSION.lower()}.csv"
    old_header = ("timestamp,symbol,strategy_version,status,direction,current_price,"
                  "ema50,ema200,rsi,atr,indicative_entry,stop_loss,take_profit,"
                  "position_size,setup_rank\n")
    legacy_row = "2020-01-01T00:00:00,LEG,X,PENDING_NEXT_OPEN,BUY,1,1,1,1,1,1,1,1,1,A\n"
    with open(legacy, "w", newline="", encoding="utf-8") as f:
        f.write(old_header + legacy_row)
    before = open(legacy, encoding="utf-8").readlines()
    b.append_signal_journal("LEG", CANDLES, S1, S1, RSI, ATR, base_setup("B"),
                            signal_status="BUY", execution_status=ss.SIGNAL_ONLY_B_TIER_DISABLED,
                            block_reason="B-tier trading disabled", pending_exists=False)
    after = open(legacy, encoding="utf-8").readlines()
    rd = list(csv.DictReader(open(legacy, encoding="utf-8")))
    record("6a. legacy header unchanged", after[0] == before[0])
    record("6b. legacy data row intact", after[1] == before[1])
    record("6c. legacy new row aligned + status=FINAL",
           len(rd[-1]) == 15 and None not in rd[-1]
           and rd[-1]["status"] == ss.SIGNAL_ONLY_B_TIER_DISABLED)

    # 7) save_live_state_json still works
    lf = b.save_live_state_json("AAPL", CANDLES, S1, S1, RSI, ATR, "BUY", {"x": 1})
    record("7. save_live_state_json works", json.load(open(lf, encoding="utf-8"))["symbol"] == "AAPL")
finally:
    os.chdir(_cwd)

print("\n=== latest_signal extraction (Stage 2) verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
