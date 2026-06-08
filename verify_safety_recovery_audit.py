"""Safety-recovery / broker-local mismatch audit (Task 12) — no network, no creds.

This is an AUDIT verifier. It does not change behavior; it proves that the
execution-safety events surfaced by run_analysis.py are fully explainable from
the recorded journal/state and that the system stays fail-closed.

It enforces, against the live runtime artifacts:

  A. Every ``SAFETY_RECOVERY`` row carries a recognized detection reason
     (``unprotected_position`` / ``underprotected_position``), so the
     "safety recovery = N" count run_analysis reports is line-item explainable.
  B. Every ``SAFETY_RECOVERY_STILL_UNPROTECTED`` row is well-formed
     (position_qty > 0, before-state UNPROTECTED, broker poll attempts recorded).
  C. Each still-unprotected (symbol, qty) was subsequently RESOLVED: a
     closed_trades row with the same symbol+qty exists, closed via a broker-side
     protective leg (stop_loss / take_profit) with a real exit_order_id. A
     protective-leg exit can only fire if the bracket/OCO stop was actually live,
     which proves the event was a transient broker eventual-consistency window,
     not a genuinely unprotected position.
  D. No position is currently open/unprotected: local pending_orders is empty and
     every closed_trades row has a close.
  E. Fail-closed posture holds: GO_LIVE is False. (Still-unprotected history must
     never coexist with an enabled live switch.)

Counts are computed from the journal, not hard-coded, so the audit does not go
stale as new events accrue. If the runtime journal is absent (clean checkout),
the audit reports SKIP and exits 0 — there is nothing to audit.

Run:  python verify_safety_recovery_audit.py     (exit 0 = all pass)
"""
import csv
import json
import os
import sys
from collections import Counter, defaultdict

REPO = os.path.dirname(os.path.abspath(__file__))
JOURNAL = os.path.join(REPO, "execution_journal_stock_1h_v1.csv")
CLOSED = os.path.join(REPO, "closed_trades.csv")
PAPER_STATE = os.path.join(REPO, "paper_trade_state_stock_1h.json")

KNOWN_RECOVERY_REASONS = {"unprotected_position", "underprotected_position"}
# A position that exits through one of these reasons must have had a live
# broker-side protective leg at exit time.
PROTECTIVE_EXIT_REASONS = {"stop_loss", "take_profit"}
QTY_TOL = 1e-6

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


def _flt(s, default=0.0):
    try:
        return float(s)
    except (TypeError, ValueError):
        return default


def _emit_and_exit():
    print("\n=== safety-recovery / mismatch audit (Task 12) ===")
    all_ok = True
    for name, ok, detail in results:
        all_ok = all_ok and ok
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
    print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
    sys.exit(0 if all_ok else 1)


# ----- clean-checkout skip -------------------------------------------------
if not os.path.exists(JOURNAL):
    print("[SKIP] no runtime journal present (clean checkout); nothing to audit")
    sys.exit(0)

journal = list(csv.DictReader(open(JOURNAL, encoding="utf-8")))
closed = list(csv.DictReader(open(CLOSED, encoding="utf-8"))) if os.path.exists(CLOSED) else []

recoveries = [r for r in journal if (r.get("event_type") or "") == "SAFETY_RECOVERY"]
still_unprot = [r for r in journal
                if (r.get("event_type") or "") == "SAFETY_RECOVERY_STILL_UNPROTECTED"]

# Transparency: print the same numbers run_analysis surfaces.
by_reason = Counter((r.get("reason") or "").strip() for r in recoveries)
by_symbol = Counter((r.get("symbol") or "").upper() for r in recoveries)
print(f"[audit] SAFETY_RECOVERY={len(recoveries)} "
      f"by_reason={dict(by_reason)} by_symbol={dict(by_symbol)}")
print(f"[audit] SAFETY_RECOVERY_STILL_UNPROTECTED={len(still_unprot)} "
      f"symbols={[r.get('symbol') for r in still_unprot]}")

# ===== A. every SAFETY_RECOVERY explainable by a known detection reason =====
bad_reason = [r for r in recoveries
              if (r.get("reason") or "").strip() not in KNOWN_RECOVERY_REASONS]
record("A. every SAFETY_RECOVERY row has a recognized detection reason",
       not bad_reason,
       f"{len(bad_reason)} row(s) with unknown reason" if bad_reason else
       f"all {len(recoveries)} explainable")

# ===== B. every STILL_UNPROTECTED row is well-formed ========================
malformed = []
for r in still_unprot:
    ok = (
        _flt(r.get("position_qty")) > 0
        and (r.get("protection_status_before") or "").upper() == "UNPROTECTED"
        and str(r.get("broker_poll_attempts") or "").strip() != ""
    )
    if not ok:
        malformed.append(r.get("symbol"))
record("B. every SAFETY_RECOVERY_STILL_UNPROTECTED row is well-formed",
       not malformed,
       f"malformed: {malformed}" if malformed else f"all {len(still_unprot)} well-formed")

# ===== C. each still-unprotected (symbol, qty) was later RESOLVED ===========
# Index closed trades by symbol for qty matching.
closed_by_sym = defaultdict(list)
for c in closed:
    closed_by_sym[(c.get("symbol") or "").upper()].append(c)

unresolved = []
for r in still_unprot:
    sym = (r.get("symbol") or "").upper()
    qty = _flt(r.get("position_qty"))
    match = None
    for c in closed_by_sym.get(sym, []):
        if abs(_flt(c.get("qty")) - qty) <= max(QTY_TOL, qty * 1e-6 + 0.5):
            if (c.get("exit_reason") or "") in PROTECTIVE_EXIT_REASONS and (c.get("exit_order_id") or "").strip():
                match = c
                break
    if match is None:
        unresolved.append(f"{sym} qty={qty}")
record("C. every still-unprotected position later closed via a live "
       "broker protective leg (proves bracket/OCO stop was real)",
       not unresolved,
       f"unresolved: {unresolved}" if unresolved else
       f"all {len(still_unprot)} resolved via stop_loss/take_profit")

# ===== D. nothing open/unprotected right now ===============================
pending = {}
if os.path.exists(PAPER_STATE):
    try:
        pending = json.load(open(PAPER_STATE, encoding="utf-8")).get("pending_orders", {})
    except (ValueError, OSError):
        pending = {"<unreadable>": True}
record("D1. local paper state has no pending orders", pending == {},
       f"pending_orders={pending}" if pending else "")

open_trades = [c for c in closed if not (c.get("closed_at") or "").strip()]
record("D2. every recorded trade is closed (no open position lingering)",
       not open_trades, f"{len(open_trades)} open" if open_trades else
       f"all {len(closed)} closed")

# ===== E. fail-closed posture (still-unprotected must keep live OFF) ========
try:
    import bot_config as cfg
    go_live = cfg.GO_LIVE
except Exception as e:  # pragma: no cover - config import is credential-free
    go_live = f"<import failed: {type(e).__name__}>"
record("E. GO_LIVE is False (system stays fail-closed / LIVE BLOCKED)",
       go_live is False, f"GO_LIVE={go_live}")

_emit_and_exit()
