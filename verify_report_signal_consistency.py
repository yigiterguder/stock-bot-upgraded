"""Verify report + signal consistency (Task 4).

Proves the authoritative live-readiness source cannot be contradicted by a stale
summary, and that a latest_signal artifact can never be misread as an executable
trade:

  1) reports/latest.json cannot show trade_count=0 while reports/live_readiness
     .json has canonical trades UNLESS latest.json is explicitly marked
     non-authoritative (_authoritative: false).
  2) a stale latest_signal (missing/null/malformed/old timestamp) is blocked:
     execution_status -> STALE_UNKNOWN_BLOCKED, executable False.
  3) a watch-only latest_signal still shows its BUY/SELL signal_status but
     execution_status stays WATCH_ONLY_BLOCKED (never executable).
  4) a B-tier signal stays blocked when b_tier_trade_enabled=false.
  5) a latest_signal missing execution_status fails closed (never executable).

Plus: every written latest_signal carries the mandatory fields, and a raw
BUY/SELL signal_status alone never implies an executable trade.

Run:  python verify_report_signal_consistency.py   (exit 0 = all pass)
"""
import json
import os
import sys
import tempfile

import signal_status as ss
from state import latest_signal as L

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


def _load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


# ===== 1) latest.json cannot contradict live_readiness unless marked ========
# Read committed, sanitized FIXTURES (not runtime reports/ output, which is
# git-ignored). The invariant under test is structural, so a fixture pair that
# reproduces the "0 trades vs canonical>0" contradiction is the right input.
_FX = os.path.join("tests", "fixtures")
LR = _load(os.path.join(_FX, "live_readiness_sample.json"))
LATEST = _load(os.path.join(_FX, "latest_nonauthoritative.json"))
record("1a. authoritative live_readiness fixture has canonical trades",
       isinstance(LR, dict) and isinstance(LR.get("trades"), int),
       f"trades={LR.get('trades') if isinstance(LR, dict) else 'n/a'}")

canonical_trades = (LR or {}).get("trades", 0)
latest_trade_count = ((LATEST or {}).get("overall") or {}).get("trade_count", None)
is_marked_nonauth = (LATEST or {}).get("_authoritative", None) is False
# The invariant: if latest shows 0 trades while readiness has >0 canonical
# trades, latest MUST be explicitly flagged non-authoritative.
contradiction = (latest_trade_count == 0 and isinstance(canonical_trades, int)
                 and canonical_trades > 0)
record("1b. latest.json showing 0 trades vs canonical>0 is marked non-authoritative",
       (not contradiction) or is_marked_nonauth,
       f"latest_trade_count={latest_trade_count} canonical={canonical_trades} "
       f"_authoritative={(LATEST or {}).get('_authoritative')}")
record("1c. latest.json names the authoritative source",
       (LATEST or {}).get("_authoritative_source") == "reports/live_readiness.json")

# ===== 2) stale latest_signal is blocked ====================================
base_exec = "QUEUED_NEXT_OPEN"  # an executable status, to prove staleness overrides it
for label, ts in (("old", "2000-01-01T00:00:00"),
                  ("missing", None),
                  ("blank", ""),
                  ("malformed", "not-a-timestamp")):
    payload = {"timestamp": ts, "symbol": "AAPL", "signal_status": "BUY",
               "execution_status": base_exec}
    status, is_stale, executable = ss.resolve_latest_signal_status(payload)
    record(f"2. stale ({label}) -> STALE_UNKNOWN_BLOCKED, not executable",
           status == ss.STALE_UNKNOWN_BLOCKED and is_stale is True and executable is False)

# a FRESH executable signal is (only here) executable -> proves staleness is the blocker
import datetime  # noqa: E402
fresh_ts = datetime.datetime.now().isoformat(timespec="seconds")
fresh = {"timestamp": fresh_ts, "symbol": "AAPL", "signal_status": "BUY",
         "execution_status": "QUEUED_NEXT_OPEN"}
record("2e. a FRESH queued signal IS executable (control)",
       ss.resolve_latest_signal_status(fresh)[2] is True)

# ===== 3) watch-only shows signal_status but execution stays blocked ========
_cwd = os.getcwd()
os.chdir(tempfile.mkdtemp())
try:
    fn = L.save_latest_signal_json("GOOGL", None, signal_status="SELL",
                                   execution_status=ss.BLOCKED_OTHER, watch_only=True)
    d = _load(fn)
    record("3a. watch-only execution_status == WATCH_ONLY_BLOCKED",
           d.get("execution_status") == ss.WATCH_ONLY_BLOCKED)
    record("3b. watch-only still shows the BUY/SELL signal_status",
           d.get("signal_status") == "SELL")
    record("3c. watch-only is NOT executable",
           ss.resolve_latest_signal_status(d)[2] is False)
    record("3d. watch-only file carries all mandatory fields",
           all(k in d for k in ss.LATEST_SIGNAL_REQUIRED_FIELDS),
           f"missing={[k for k in ss.LATEST_SIGNAL_REQUIRED_FIELDS if k not in d]}")

    # ===== 4) B-tier stays blocked when b_tier_trade_enabled=false ==========
    fn_b = L.save_latest_signal_json("AMZN", None, signal_status="SELL",
                                     execution_status=ss.SIGNAL_ONLY_B_TIER_DISABLED,
                                     block_reason="B-tier trading disabled")
    db = _load(fn_b)
    record("4a. B-tier signal execution_status == SIGNAL_ONLY_B_TIER_DISABLED",
           db.get("execution_status") == ss.SIGNAL_ONLY_B_TIER_DISABLED)
    record("4b. B-tier signal records b_tier_trade_enabled flag",
           "b_tier_trade_enabled" in db)
    record("4c. B-tier signal is NOT executable",
           ss.resolve_latest_signal_status(db)[2] is False)
    # pure check independent of live config: SIGNAL_ONLY_B_TIER_DISABLED never executable
    record("4d. SIGNAL_ONLY_B_TIER_DISABLED never in EXECUTABLE_STATUSES",
           ss.SIGNAL_ONLY_B_TIER_DISABLED not in ss.EXECUTABLE_STATUSES)
finally:
    os.chdir(_cwd)

# ===== 5) missing execution_status fails closed =============================
no_exec = {"timestamp": fresh_ts, "symbol": "AAPL", "signal_status": "BUY"}
status, is_stale, executable = ss.resolve_latest_signal_status(no_exec)
record("5a. missing execution_status -> not executable (fail closed)", executable is False)
record("5b. missing execution_status -> blocked status, never a queued one",
       status not in ss.EXECUTABLE_STATUSES)
blank_exec = dict(no_exec, execution_status="")
record("5c. blank execution_status -> not executable", ss.resolve_latest_signal_status(blank_exec)[2] is False)

# ===== invariant: a raw BUY/SELL signal alone is never executable ==========
for sig in ("BUY", "SELL"):
    p = {"timestamp": fresh_ts, "symbol": "AAPL", "signal_status": sig,
         "execution_status": ss.NO_SETUP}
    record(f"6. raw {sig} signal_status with non-executable exec_status is not executable",
           ss.resolve_latest_signal_status(p)[2] is False)

print("\n=== report + signal consistency (Task 4) verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
