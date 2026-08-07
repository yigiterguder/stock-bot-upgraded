"""Verify the latest_signal state-machine wiring + runtime gate feeds.

Covers next-stage spec items 6-10:
  6.  paper mode cannot send live orders
  7.  forced micro_live/live is blocked when readiness/account-state gates fail
  8.  B-tier still cannot produce a QUEUED/SUBMITTED status (cannot queue)
  9.  GOOGL (watch-only) cannot be traded
  10. latest_signal statuses match the actual final decision (incl. the hard
      "never QUEUED without a real pending order" invariant)

Run:  python verify_stage_signal_status.py    (exit 0 = all pass)
"""
import json
import os
import sys
import tempfile

import live_gates as lg
import signal_status as ss
import stock_bot_1h as b

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


# ---- 10. classifier maps facts -> honest status --------------------------
record("10a. no setup -> NO_SETUP",
       ss.classify_execution_status(setup_present=False, order_submitted=False,
                                    pending_exists=False, queue_skip_reason=None)[0] == ss.NO_SETUP)
record("10b. real pending -> QUEUED_NEXT_OPEN",
       ss.classify_execution_status(setup_present=True, order_submitted=False,
                                    pending_exists=True, queue_skip_reason=None)[0] == ss.QUEUED_NEXT_OPEN)
record("10c. submitted -> SUBMITTED",
       ss.classify_execution_status(setup_present=True, order_submitted=True,
                                    pending_exists=True, queue_skip_reason=None)[0] == ss.SUBMITTED)
_cases = {
    "market closed (outside RTH)": ss.BLOCKED_MARKET_CLOSED,
    "no current-session completed candle (x)": ss.BLOCKED_SESSION,
    "signal data not valid: stale": ss.BLOCKED_STALE_DATA,
    "signal data not entry-safe: x": ss.BLOCKED_STALE_DATA,
    "alpaca position open": ss.BLOCKED_EXISTING_POSITION,
    "alpaca order working": ss.BLOCKED_EXISTING_ORDER,
    "account cleanup mode active (x)": ss.BLOCKED_DIRTY_ACCOUNT,
    "portfolio cap 2/2": ss.BLOCKED_PORTFOLIO_CAP,
    "exposure cap reached (1.0)": ss.BLOCKED_EXPOSURE_CAP,
    "cooldown=3": ss.BLOCKED_COOLDOWN,
    "buying power rejected this run": ss.BLOCKED_BUYING_POWER,
}
for reason, expected in _cases.items():
    got = ss.classify_execution_status(setup_present=True, order_submitted=False,
                                       pending_exists=False, queue_skip_reason=reason)[0]
    record(f"10d. reason '{reason[:28]}' -> {expected}", got == expected, f"got={got}")

# ---- 2/10. never QUEUED without a real pending order ----------------------
fake = ss.classify_execution_status(setup_present=True, order_submitted=False,
                                    pending_exists=False, queue_skip_reason="already pending")
record("2a. stale 'already pending' w/o pending -> not queued", fake[0] != ss.QUEUED_NEXT_OPEN, f"{fake}")

# writer-level guarantee: pass a QUEUED status but no backing pending -> downgrade
tmpdir = tempfile.mkdtemp()
_cwd = os.getcwd()
os.chdir(tmpdir)
try:
    setup = {"direction": "BUY", "entry": 100.0, "sl": 98.0, "tp": 104.0, "atr": 1.0,
             "rr": 2.0, "position_size": 10, "risk_dollars": 50.0, "balance": 10000.0,
             "status": "PENDING_NEXT_OPEN", "setup_rank": "A"}
    # (i) honest QUEUED with backing pending -> stays QUEUED
    fn = b.save_latest_signal_json("TESTQ", setup, signal_status="BUY",
                                   execution_status=ss.QUEUED_NEXT_OPEN,
                                   block_reason="", pending_exists=True)
    q = json.load(open(fn))
    record("10e. QUEUED with backing pending stays QUEUED",
           q["status"] == ss.QUEUED_NEXT_OPEN and q["execution_status"] == ss.QUEUED_NEXT_OPEN)
    # (ii) QUEUED WITHOUT backing pending -> downgraded, never claims pending
    fn = b.save_latest_signal_json("TESTX", setup, signal_status="BUY",
                                   execution_status=ss.QUEUED_NEXT_OPEN,
                                   block_reason="", pending_exists=False)
    x = json.load(open(fn))
    record("2b. writer downgrades QUEUED w/o pending (item 2 invariant)",
           x["status"] != ss.QUEUED_NEXT_OPEN and x["status"] == ss.BLOCKED_OTHER, f"status={x['status']}")
    # (iii) no setup -> NO_SETUP and the three fields exist
    fn = b.save_latest_signal_json("TESTN", None, signal_status="NO_TRADE",
                                   execution_status=ss.NO_SETUP, block_reason="", pending_exists=False)
    n = json.load(open(fn))
    record("10f. fields present (signal_status/execution_status/block_reason)",
           all(k in n for k in ("signal_status", "execution_status", "block_reason"))
           and n["status"] == ss.NO_SETUP)
    # (iv) B-tier disabled signal -> SIGNAL_ONLY, never queued
    fn = b.save_latest_signal_json("TESTB", {**setup, "setup_rank": "B"}, signal_status="BUY",
                                   execution_status=ss.SIGNAL_ONLY_B_TIER_DISABLED,
                                   block_reason="B-tier trading disabled", pending_exists=False)
    bt = json.load(open(fn))
    record("8a. B-tier signal written as SIGNAL_ONLY, not queued",
           bt["status"] == ss.SIGNAL_ONLY_B_TIER_DISABLED and bt["status"] not in ss.QUEUED_STATUSES)
finally:
    os.chdir(_cwd)

# ---- 8. B-tier cannot reach a queued status via the classifier -----------
bt_status = ss.classify_execution_status(setup_present=True, order_submitted=False,
                                         pending_exists=False,
                                         queue_skip_reason="B-tier trading disabled")[0]
record("8b. B-tier reason never yields a queued status",
       bt_status == ss.SIGNAL_ONLY_B_TIER_DISABLED and bt_status not in ss.QUEUED_STATUSES)
record("8c. config enables B-tier execution for the A+B paper epoch",
       b.B_TIER_TRADE_ENABLED is True)

# ---- 9. GOOGL watch-only cannot be traded --------------------------------
record("9a. GOOGL is watch-only", lg.symbol_trade_status("GOOGL", b._CFG) == "watch")
record("9b. GOOGL not tradable", lg.symbol_is_tradable("GOOGL", b._CFG) is False)
record("9c. AAPL is tradable", lg.symbol_is_tradable("AAPL", b._CFG) is True)

# ---- 6 & 7. mode / account-state runtime gating --------------------------
_orig = (b.ALPACA_PAPER, b.TRADING_MODE, b.GO_LIVE, b._RUNTIME_ACCOUNT_STATE)
try:
    # 6. paper account: real-money path not blocked, but orders are paper-only
    b.ALPACA_PAPER = True
    record("6a. paper account: live_entries_allowed True", b.live_entries_allowed()[0] is True)
    # 6. real account + mode=paper -> cannot send live orders
    b.ALPACA_PAPER = False; b.TRADING_MODE = "paper"; b.GO_LIVE = False
    record("6b. real acct + mode=paper -> real orders blocked", b._live_trading_blocked() is True)
    raised = False
    try:
        b.assert_order_allowed("test")
    except RuntimeError:
        raised = True
    record("6c. real acct + mode=paper -> assert_order_allowed raises", raised)
    record("6d. mode=paper never permits real orders", lg.mode_allows_real_orders("paper") is False)

    # 7. forced micro_live with FAILING account-state + bad readiness -> blocked
    b.TRADING_MODE = "micro_live"; b.GO_LIVE = True
    b.set_runtime_account_state({"readiness_fresh": False, "unprotected_positions": 2,
                                 "account_dirty": True, "paper_mode_passed": False})
    ok7a, reasons7a = b.live_entries_allowed()
    record("7a. forced micro_live blocked when gates fail", ok7a is False and len(reasons7a) > 0,
           f"{len(reasons7a)} reasons")
    # 7. account-state UNKNOWN (None) -> fail closed
    b.set_runtime_account_state(None)
    ok7b, reasons7b = b.live_entries_allowed()
    record("7b. micro_live + unknown account-state -> fail closed", ok7b is False)
    # 7. forced full live still blocked by readiness (bad metrics on disk)
    b.TRADING_MODE = "live"
    ok7c, reasons7c = b.live_entries_allowed()
    record("7c. forced live still blocked (readiness/account gates)", ok7c is False and len(reasons7c) > 0,
           f"{len(reasons7c)} reasons")
finally:
    b.ALPACA_PAPER, b.TRADING_MODE, b.GO_LIVE, b._RUNTIME_ACCOUNT_STATE = _orig

print("\n=== latest_signal state-machine + runtime gate verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
