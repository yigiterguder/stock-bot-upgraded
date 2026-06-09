"""Broker/local reconciliation regression coverage (audit-only) — fakes only.

Drives the pure reconciliation core of export_closed_trades.py with SYNTHETIC,
Alpaca-shaped order objects (no SDK, no network, no credentials) and asserts
the round-trip pairing, exit-reason classification, R-multiple math, dedup, and
the BRACKET_EXIT_RECONCILED journal contract all stay correct. It places no
orders and reads no real broker state; every file write is confined to a
throwaway temp directory.

Design principle (matches the codebase): the BROKER is the source of truth for
fills. This script proves the reconciler turns broker order objects into
closed_trades rows deterministically, so a regression in the pairing/exit-reason
logic is caught offline before it can corrupt analytics.

Covers:
  1. Bracket parent + filled TP leg            -> take_profit, correct pnl/R.
  2. Bracket parent + filled SL leg (short)    -> stop_loss, negative R.
  3. Stop-only entry closed by safety stop     -> stop_loss, clean -1R.
  4. Flatten reaching the 2R target            -> take_profit (sl recovered
     from the canceled safety stop).
  5. Flatten NOT reaching 2R                   -> manual_flatten.
  6. Working/non-filled bracket exit           -> exit_pending, NO row.
  7. Dedup: a key already in closed_trades.csv -> already_in_csv, no re-emit
     and no duplicate BRACKET_EXIT_RECONCILED event.
  8. only_symbol filter scopes reconciliation to one symbol.
  9. Exit fill with no matching entry          -> no_matching_entry, NO row.
 10. BRACKET_EXIT_RECONCILED append: event_type/reason/symbol/setup_rank and
     timestamp == broker exit fill time (closed_at), not wall-clock now.
 11. _build_journal_lookup pairs PENDING_QUEUED setup_rank to ORDER_SUBMITTED
     and back-derives atr_at_signal from |entry - sl| / STOP_LOSS_ATR_MULT.
 12. The whole audit pulls in no alpaca-py / broker SDK (sys.modules) and
     creates no repo-local files (all writes land in a temp dir).

Run:  python verify_reconciliation.py     (exit 0 = all pass)
"""
from __future__ import annotations

import csv
import datetime
import os
import sys
import tempfile
import types

import export_closed_trades as ex


results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


def _emit_and_exit():
    print("\n=== broker/local reconciliation regression coverage ===")
    all_ok = True
    for name, ok, detail in results:
        all_ok = all_ok and ok
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
    print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
    sys.exit(0 if all_ok else 1)


def _approx(a, b, tol=1e-6):
    try:
        return abs(float(a) - float(b)) <= tol
    except (TypeError, ValueError):
        return False


# ---- synthetic Alpaca-shaped order objects --------------------------------
# The reconciler reads attributes via getattr(o, name, default), so a plain
# namespace with only the relevant fields faithfully mimics an alpaca-py order.
# _enum_str() lowercases str(getattr(v, "value", v)), so passing plain lowercase
# strings for side/status/order_type/order_class is exactly what the SDK enums
# reduce to.

_T0 = datetime.datetime(2026, 6, 9, 14, 0, 0, tzinfo=datetime.timezone.utc)


def _o(**kw):
    return types.SimpleNamespace(**kw)


def _mins(n):
    return _T0 + datetime.timedelta(minutes=n)


# ===== Scenario 1: bracket parent + filled TP leg (long) ===================
def _bracket_tp():
    tp_leg = _o(order_type="limit", status="filled", filled_avg_price="104",
                limit_price="104", filled_at=_mins(30), id="tp1")
    sl_leg = _o(order_type="stop", status="canceled", stop_price="97",
                limit_price=None, filled_avg_price=None, filled_at=None, id="sl1")
    return _o(order_class="bracket", side="buy", status="filled",
              symbol="AAPL", filled_avg_price="100", filled_qty="10", qty="10",
              filled_at=_T0, submitted_at=_T0, client_order_id="c1", id="p1",
              legs=[tp_leg, sl_leg])


# ===== Scenario 2: bracket parent + filled SL leg (short) ==================
def _bracket_sl_short():
    sl_leg = _o(order_type="stop", status="filled", filled_avg_price="102",
                stop_price="103", limit_price=None, filled_at=_mins(20), id="sl2")
    tp_leg = _o(order_type="limit", status="canceled", limit_price="94",
                stop_price=None, filled_avg_price=None, filled_at=None, id="tp2")
    return _o(order_class="bracket", side="sell", status="filled",
              symbol="MSFT", filled_avg_price="100", filled_qty="5", qty="5",
              filled_at=_T0, submitted_at=_T0, client_order_id="c2", id="p2",
              legs=[sl_leg, tp_leg])


# ===== Scenario 3: plain stop-only entry closed by a safety stop ===========
def _stop_only_pair():
    entry = _o(order_class="simple", side="buy", status="filled", order_type="market",
               symbol="NVDA", filled_avg_price="50", filled_qty="20", qty="20",
               filled_at=_T0, submitted_at=_T0, client_order_id="e3", id="e3id")
    stop = _o(side="sell", status="filled", order_type="stop",
              symbol="NVDA", filled_avg_price="48", stop_price="48",
              filled_at=_mins(40), submitted_at=_mins(5),
              client_order_id="safety_sl_e3", id="s3id")
    return [entry, stop]


# ===== Scenario 4/5: flatten exit with recovered SL from canceled stop =====
def _flatten_pair(symbol, flatten_fill, coid):
    entry = _o(order_class="simple", side="buy", status="filled", order_type="market",
               symbol=symbol, filled_avg_price="100", filled_qty="10", qty="10",
               filled_at=_T0, submitted_at=_T0, client_order_id=coid, id=coid + "_id")
    canceled_stop = _o(side="sell", status="canceled", order_type="stop",
                       symbol=symbol, stop_price="97", filled_avg_price=None,
                       filled_at=None, submitted_at=_mins(2),
                       client_order_id="safety_sl_" + coid, id=coid + "_s")
    flatten = _o(side="sell", status="filled", order_type="market",
                 symbol=symbol, filled_avg_price=str(flatten_fill),
                 filled_at=_mins(50), submitted_at=_mins(50),
                 client_order_id="flatten_" + coid, id=coid + "_f")
    return [entry, canceled_stop, flatten]


def _rows_by_symbol(rows):
    return {r["symbol"]: r for r in rows}


# ---- run all scenarios inside a throwaway temp dir ------------------------
_repo = os.path.dirname(os.path.abspath(__file__))
_repo_listing_before = set(os.listdir(_repo))
_tmp = tempfile.mkdtemp(prefix="recon_verify_")

# Journal lookup the reconciler joins against (coid -> entry metadata). Mirrors
# what _build_journal_lookup would produce from the execution journal.
journal_lookup = {
    "c1": {"setup_rank": "A", "atr_at_signal": 2.0, "sl": 97.0, "tp": 104.0,
           "entry": 100.0, "qty": 10.0, "signal_bar_time": "2026-06-09T13:00:00+00:00"},
    "c2": {"setup_rank": "A", "atr_at_signal": 2.0, "sl": 103.0, "tp": 94.0,
           "entry": 100.0, "qty": 5.0, "signal_bar_time": ""},
}

# ---- Scenario 1 ----
skip = ex._Skip()
journal_path = os.path.join(_tmp, "exec_journal.csv")
rows = ex._reconcile(
    closed_orders=[_bracket_tp()],
    open_orders_by_symbol={},
    journal_lookup=journal_lookup,
    seen_keys=set(),
    only_symbol=None,
    skip=skip,
    journal_path=journal_path,
)
r1 = _rows_by_symbol(rows).get("AAPL")
record("1a. bracket TP fill -> exactly one closed row", len(rows) == 1 and r1 is not None)
record("1b. bracket TP exit_reason=take_profit", bool(r1) and r1["exit_reason"] == "take_profit")
record("1c. bracket TP realized_pnl=(104-100)*10=40", bool(r1) and _approx(r1["realized_pnl"], 40.0))
record("1d. bracket TP r_multiple=40/(3*10)=1.3333", bool(r1) and _approx(r1["r_multiple"], 1.3333, 1e-3))
record("1e. bracket TP carries sl=97 / tp=104 from legs",
       bool(r1) and _approx(r1["sl_price"], 97.0) and _approx(r1["tp_price"], 104.0))
record("1f. bracket TP closed_at = exit-leg fill time (not now)",
       bool(r1) and r1["closed_at"] == ex._iso(_mins(30)))
record("1g. bracket TP setup_rank joined from journal", bool(r1) and r1["setup_rank"] == "A")

# ---- Scenario 10: BRACKET_EXIT_RECONCILED event written for scenario 1 ----
def _read_journal(path):
    if not os.path.isfile(path):
        return []
    with open(path, "r", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


jrows = _read_journal(journal_path)
record("10a. one BRACKET_EXIT_RECONCILED event appended", len(jrows) == 1)
jr = jrows[0] if jrows else {}
record("10b. event_type=BRACKET_EXIT_RECONCILED", jr.get("event_type") == "BRACKET_EXIT_RECONCILED")
record("10c. event timestamp = broker exit fill time (closed_at)",
       jr.get("timestamp") == ex._iso(_mins(30)))
record("10d. event reason mirrors exit_reason=take_profit", jr.get("reason") == "take_profit")
record("10e. event symbol/setup_rank carried", jr.get("symbol") == "AAPL" and jr.get("setup_rank") == "A")
record("10f. reconciler counted one event written", skip.bracket_exit_events_written == 1)

# ---- Scenario 7: dedup — same key already present, re-run, no re-emit ----
skip2 = ex._Skip()
seen = {"c1"}  # entry client_order_id already in closed_trades.csv
rows_dup = ex._reconcile(
    closed_orders=[_bracket_tp()],
    open_orders_by_symbol={},
    journal_lookup=journal_lookup,
    seen_keys=seen,
    only_symbol=None,
    skip=skip2,
    journal_path=journal_path,
)
record("7a. dedup: already-seen key yields no new row", rows_dup == [])
record("7b. dedup: already_in_csv counter incremented", skip2.already_in_csv == 1)
record("7c. dedup: no duplicate BRACKET_EXIT_RECONCILED appended",
       len(_read_journal(journal_path)) == 1 and skip2.bracket_exit_events_written == 0)

# ---- Scenario 2: bracket SL on a short ----
skip = ex._Skip()
rows = ex._reconcile([_bracket_sl_short()], {}, journal_lookup, set(), None, skip)
r2 = _rows_by_symbol(rows).get("MSFT")
record("2a. bracket SL fill -> one closed row", len(rows) == 1 and r2 is not None)
record("2b. bracket SL exit_reason=stop_loss", bool(r2) and r2["exit_reason"] == "stop_loss")
record("2c. bracket SL (short) realized_pnl=(100-102)*5=-10", bool(r2) and _approx(r2["realized_pnl"], -10.0))
record("2d. bracket SL r_multiple=-10/(3*5)=-0.6667", bool(r2) and _approx(r2["r_multiple"], -0.6667, 1e-3))

# ---- Scenario 3: stop-only entry + safety stop ----
skip = ex._Skip()
rows = ex._reconcile(_stop_only_pair(), {}, {}, set(), None, skip)
r3 = _rows_by_symbol(rows).get("NVDA")
record("3a. stop-only entry + safety stop -> one closed row", len(rows) == 1 and r3 is not None)
record("3b. stop-only exit_reason=stop_loss", bool(r3) and r3["exit_reason"] == "stop_loss")
record("3c. stop-only sl recovered from safety stop_price=48", bool(r3) and _approx(r3["sl_price"], 48.0))
record("3d. stop-only realized_pnl=(48-50)*20=-40", bool(r3) and _approx(r3["realized_pnl"], -40.0))
record("3e. stop-only clean -1R", bool(r3) and _approx(r3["r_multiple"], -1.0, 1e-6))

# ---- Scenario 4: flatten reaching 2R -> take_profit ----
skip = ex._Skip()
rows = ex._reconcile(_flatten_pair("TSLA", 106, "e4"), {}, {}, set(), None, skip)
r4 = _rows_by_symbol(rows).get("TSLA")
record("4a. flatten at 2R -> one closed row", len(rows) == 1 and r4 is not None)
record("4b. flatten reaching 2R classified take_profit", bool(r4) and r4["exit_reason"] == "take_profit")
record("4c. flatten recovered sl=97 from canceled safety stop", bool(r4) and _approx(r4["sl_price"], 97.0))
record("4d. flatten 2R r_multiple=60/(3*10)=2.0", bool(r4) and _approx(r4["r_multiple"], 2.0, 1e-6))

# ---- Scenario 5: flatten NOT reaching 2R -> manual_flatten ----
skip = ex._Skip()
rows = ex._reconcile(_flatten_pair("AMZN", 101, "e5"), {}, {}, set(), None, skip)
r5 = _rows_by_symbol(rows).get("AMZN")
record("5a. flatten below 2R -> one closed row", len(rows) == 1 and r5 is not None)
record("5b. flatten below 2R classified manual_flatten", bool(r5) and r5["exit_reason"] == "manual_flatten")
record("5c. flatten below 2R realized_pnl=(101-100)*10=10", bool(r5) and _approx(r5["realized_pnl"], 10.0))

# ---- Scenario 6: bracket parent filled, no leg filled, exit working -> exit_pending ----
skip = ex._Skip()
parent_pending = _bracket_tp()
parent_pending.legs = [
    _o(order_type="limit", status="new", limit_price="104", filled_avg_price=None,
       stop_price=None, filled_at=None, id="tpw"),
    _o(order_type="stop", status="new", stop_price="97", limit_price=None,
       filled_avg_price=None, filled_at=None, id="slw"),
]
working_exit = _o(side="sell", status="new", order_type="limit", symbol="AAPL",
                  filled_avg_price=None, filled_at=None, submitted_at=_mins(1),
                  client_order_id="exitw", id="exitw")
rows = ex._reconcile([parent_pending], {"AAPL": [working_exit]}, journal_lookup,
                     set(), None, skip)
record("6a. unfilled bracket with working exit -> no closed row", rows == [])
record("6b. unfilled bracket with working exit counted exit_pending", skip.exit_pending == 1)
record("6c. no spurious no_filled_exit while exit is working", skip.no_filled_exit == 0)

# ---- Scenario 8: only_symbol filter ----
skip = ex._Skip()
rows = ex._reconcile([_bracket_tp(), _bracket_sl_short()], {}, journal_lookup,
                     set(), "AAPL", skip)
syms = {r["symbol"] for r in rows}
record("8a. only_symbol=AAPL returns only AAPL rows", syms == {"AAPL"})
record("8b. only_symbol scoped to one row", len(rows) == 1)

# ---- Scenario 9: exit fill with no matching entry ----
skip = ex._Skip()
orphan_stop = _o(side="sell", status="filled", order_type="stop", symbol="GOOGL",
                 filled_avg_price="48", stop_price="48", filled_at=_mins(40),
                 submitted_at=_mins(5), client_order_id="safety_sl_orphan", id="orph")
rows = ex._reconcile([orphan_stop], {}, {}, set(), None, skip)
record("9a. orphan safety-stop fill -> no closed row", rows == [])
record("9b. orphan exit counted no_matching_entry", skip.no_matching_entry == 1)

# ---- Scenario 11: _build_journal_lookup pairing + atr derivation ----
jcsv = os.path.join(_tmp, "execution_journal_synthetic_v1.csv")
jfields = ["timestamp", "event_type", "symbol", "direction", "reason",
           "client_order_id", "entry", "sl", "tp", "qty", "setup_rank",
           "atr_at_signal", "signal_bar_time"]
with open(jcsv, "w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=jfields)
    w.writeheader()
    # PENDING_QUEUED carries setup_rank in reason but no coid.
    w.writerow({"timestamp": "2026-06-09T13:00:00+00:00", "event_type": "PENDING_QUEUED",
                "symbol": "AAPL", "direction": "BUY", "reason": "setup_rank=A"})
    # ORDER_SUBMITTED carries the coid; atr column blank -> derived from entry/sl.
    w.writerow({"timestamp": "2026-06-09T13:05:00+00:00", "event_type": "ORDER_SUBMITTED",
                "symbol": "AAPL", "direction": "BUY", "client_order_id": "jc1",
                "entry": "100", "sl": "97", "tp": "104", "qty": "10",
                "signal_bar_time": "2026-06-09T13:00:00+00:00"})
lk = ex._build_journal_lookup(jcsv)
jentry = lk.get("jc1", {})
record("11a. journal lookup binds PENDING_QUEUED rank to ORDER_SUBMITTED",
       jentry.get("setup_rank") == "A")
# atr = |100-97| / STOP_LOSS_ATR_MULT (1.5) = 2.0
record("11b. atr_at_signal back-derived from |entry-sl|/mult",
       _approx(jentry.get("atr_at_signal"), 3.0 / ex.STOP_LOSS_ATR_MULT))
record("11c. journal lookup carries sl/tp/entry", _approx(jentry.get("sl"), 97.0)
       and _approx(jentry.get("tp"), 104.0) and _approx(jentry.get("entry"), 100.0))

# ===== Scenario 12: no SDK pulled in, no repo files written ================
record("12a. reconciliation audit uses no alpaca-py / broker SDK",
       "alpaca" not in sys.modules,
       "alpaca present in sys.modules" if "alpaca" in sys.modules else "")
_new_repo_files = [f for f in (set(os.listdir(_repo)) - _repo_listing_before)
                   if "__pycache__" not in f and not f.endswith(".pyc")]
record("12b. audit created no repo-local files (writes confined to temp dir)",
       not _new_repo_files, f"new={_new_repo_files}" if _new_repo_files else "")

_emit_and_exit()
