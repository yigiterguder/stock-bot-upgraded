"""Verify status CONSISTENCY across latest_signal JSON and signals_*.csv.

Covers this stage's spec item 7:
  - B-tier disabled cannot write pending/queued in latest_signal or signals CSV
  - GOOGL watch-only cannot write pending/queued
  - market-closed valid A-tier queues ONLY if a real pending order exists
  - if the pending write fails, final status downgrades to blocked (never queued)
  - latest_signal JSON and signals CSV agree on final_execution_status + block_reason
  - legacy signals CSV files are not rewritten (history preserved); their status
    column carries the FINAL status (not the misleading preview)

Run:  python verify_stage_status_consistency.py    (exit 0 = all pass)
"""
import csv
import json
import os
import sys
import tempfile

import signal_status as ss
import stock_bot_1h as b

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


VER = b.STRATEGY_VERSION.lower()
CANDLES = [{"close": 100.0, "adjusted_close": 100.0}]
S1 = [100.0]
RSI = [50.0]
ATR = [1.0]


def base_setup(rank="A"):
    return {"status": "PENDING_NEXT_OPEN", "direction": "BUY", "entry": 100.0,
            "sl": 98.0, "tp": 104.0, "atr": 1.0, "rr": 2.0, "position_size": 10,
            "risk_dollars": 50.0, "balance": 10000.0, "setup_rank": rank,
            "metadata": {}}


def write_both(symbol, setup, *, signal_status, execution_status, block_reason,
               pending_exists, pending_key=""):
    """Write both artifacts the same way the hot loop does; return (json, csv_row)."""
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
    # 1) B-tier disabled: SIGNAL_ONLY, never pending/queued, both artifacts agree
    j, c = write_both("BTEST", base_setup("B"), signal_status="BUY",
                      execution_status=ss.SIGNAL_ONLY_B_TIER_DISABLED,
                      block_reason="B-tier trading disabled", pending_exists=False)
    record("1a. B-tier latest_signal not queued",
           j["status"] == ss.SIGNAL_ONLY_B_TIER_DISABLED and j["status"] not in ss.QUEUED_STATUSES)
    record("1b. B-tier signals CSV not queued",
           c["final_execution_status"] == ss.SIGNAL_ONLY_B_TIER_DISABLED
           and c["status"] not in ss.QUEUED_STATUSES and c["pending_exists"] == "false")
    record("1c. B-tier JSON/CSV agree",
           j["execution_status"] == c["final_execution_status"]
           and (j["block_reason"] or "") == (c["block_reason"] or ""))

    # 2) GOOGL watch-only: even if a QUEUED status is mistakenly passed, no real
    #    pending exists -> both downgrade, never queued
    j, c = write_both("GOOGL", base_setup("A"), signal_status="BUY",
                      execution_status=ss.QUEUED_NEXT_OPEN, block_reason="",
                      pending_exists=False)
    record("2a. GOOGL latest_signal not queued (downgraded)", j["status"] not in ss.QUEUED_STATUSES)
    record("2b. GOOGL signals CSV not queued (downgraded)",
           c["final_execution_status"] not in ss.QUEUED_STATUSES and c["pending_exists"] == "false")
    record("2c. GOOGL JSON/CSV agree", j["execution_status"] == c["final_execution_status"])

    # 3) market-closed valid A-tier: blocked, not queued
    j, c = write_both("ATEST", base_setup("A"), signal_status="BUY",
                      execution_status=ss.BLOCKED_MARKET_CLOSED,
                      block_reason="market closed (outside RTH)", pending_exists=False)
    record("3a. market-closed A-tier blocked, not queued",
           j["status"] == ss.BLOCKED_MARKET_CLOSED and c["final_execution_status"] == ss.BLOCKED_MARKET_CLOSED
           and c["status"] not in ss.QUEUED_STATUSES)

    # 4) valid A-tier WITH a real pending -> QUEUED in both, with pending_key
    j, c = write_both("ATEST2", base_setup("A"), signal_status="BUY",
                      execution_status=ss.QUEUED_NEXT_OPEN, block_reason="",
                      pending_exists=True, pending_key="ATEST2")
    record("4a. A-tier with real pending -> QUEUED in both",
           j["status"] == ss.QUEUED_NEXT_OPEN and c["final_execution_status"] == ss.QUEUED_NEXT_OPEN
           and c["pending_exists"] == "true" and c["pending_key"] == "ATEST2")

    # 5) pending write failed (no pending in state) but classifier had QUEUED ->
    #    finalize downgrades to BLOCKED_OTHER in BOTH artifacts
    j, c = write_both("FAILQ", base_setup("A"), signal_status="BUY",
                      execution_status=ss.QUEUED_NEXT_OPEN,
                      block_reason="", pending_exists=False)
    record("5a. failed pending write -> downgraded (not queued)",
           j["status"] == ss.BLOCKED_OTHER and c["final_execution_status"] == ss.BLOCKED_OTHER)
    record("5b. downgrade carries an explanatory block_reason",
           bool(j["block_reason"]) and j["block_reason"] == c["block_reason"])

    # 6) preview vs final are distinct columns (preview kept, final corrected)
    record("6a. CSV keeps preview_signal_status separate from final",
           c["preview_signal_status"] == "BUY" and c["final_execution_status"] == ss.BLOCKED_OTHER)

    # 7) legacy CSV (old header) is not rewritten; status column = FINAL status
    legacy = f"signals_LEG_{VER}.csv"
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
    record("7a. legacy header unchanged", after[0] == before[0])
    record("7b. legacy data row intact (no backfill/rewrite)", after[1] == before[1])
    record("7c. legacy new row aligned (not ragged)", len(rd[-1]) == 15 and None not in rd[-1])
    record("7d. legacy status column = FINAL (not preview)",
           rd[-1]["status"] == ss.SIGNAL_ONLY_B_TIER_DISABLED)
finally:
    os.chdir(_cwd)

print("\n=== status-consistency verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
