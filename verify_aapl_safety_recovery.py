"""AAPL-focused safety-recovery verifier — no network, no creds, stdlib only.

A read-only companion to ``verify_safety_recovery_audit.py``. Where that audit
proves the *whole* execution-safety surface reconciles, this one zooms in on the
single most conspicuous figure ``run_analysis.py`` surfaces:

    AAPL SAFETY_RECOVERY = 7

``SAFETY_RECOVERY_AUDIT.md`` explains that the AAPL cluster is **one** position
re-detected across consecutive pre-refactor runs (the "flood of duplicates" the
verified-recovery refactor was built to stop), *not* seven distinct unprotected
positions. This verifier turns that narrative into enforced invariants, all
re-derived from the live journal (nothing hard-coded), so the claim cannot quietly
go stale:

  A. Every AAPL ``SAFETY_RECOVERY`` row carries the recognized detection reason
     ``unprotected_position`` (AAPL's documented reason; ``underprotected`` was AMZN).
  B. AAPL has ZERO ``SAFETY_RECOVERY_STILL_UNPROTECTED`` rows — the genuine
     verified-recovery flag era (AMZN/GOOGL, 2026-05-07) never involved AAPL.
  C. Duplicate-flood signature: every AAPL ``SAFETY_RECOVERY`` row shares ONE
     position qty, consistent with a single position re-detected — not N distinct
     unprotected positions.
  D. Era split: no AAPL plain ``SAFETY_RECOVERY`` row is newer than the start of
     the verified-recovery era (the current code path emits no plain
     ``SAFETY_RECOVERY`` — all AAPL rows must be legacy).
  E. No AAPL position open/unprotected now: no AAPL pending order locally and
     every AAPL ``closed_trades`` row has a close.
  F. Fail-closed posture: GO_LIVE is False.

If the runtime journal is absent (clean checkout), the verifier reports SKIP and
exits 0 — there is nothing to verify.

Run:  python verify_aapl_safety_recovery.py     (exit 0 = all pass)
"""
import csv
import json
import os
import sys

REPO = os.path.dirname(os.path.abspath(__file__))
JOURNAL = os.path.join(REPO, "execution_journal_stock_1h_v1.csv")
CLOSED = os.path.join(REPO, "closed_trades.csv")
PAPER_STATE = os.path.join(REPO, "paper_trade_state_stock_1h.json")

SYMBOL = "AAPL"
KNOWN_RECOVERY_REASONS = {"unprotected_position", "underprotected_position"}
# AAPL's documented detection reason; the lone underprotected event was AMZN.
EXPECTED_AAPL_REASON = "unprotected_position"
# Event types the current verified-recovery code path emits (none is a plain
# SAFETY_RECOVERY). Their earliest timestamp marks the start of the current era.
VERIFIED_RECOVERY_EVENTS = {
    "SAFETY_RECOVERY_OK",
    "SAFETY_RECOVERY_STILL_UNPROTECTED",
    "SAFETY_RECOVERY_FAILED",
}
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
    print("\n=== AAPL safety-recovery verifier ===")
    all_ok = True
    for name, ok, detail in results:
        all_ok = all_ok and ok
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
    print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
    sys.exit(0 if all_ok else 1)


# ----- clean-checkout skip -------------------------------------------------
if not os.path.exists(JOURNAL):
    print("[SKIP] no runtime journal present (clean checkout); nothing to verify")
    sys.exit(0)

journal = list(csv.DictReader(open(JOURNAL, encoding="utf-8")))
closed = list(csv.DictReader(open(CLOSED, encoding="utf-8"))) if os.path.exists(CLOSED) else []


def _sym(r):
    return (r.get("symbol") or "").upper()


def _etype(r):
    return (r.get("event_type") or "").strip()


aapl_recoveries = [r for r in journal
                   if _etype(r) == "SAFETY_RECOVERY" and _sym(r) == SYMBOL]
aapl_still_unprot = [r for r in journal
                     if _etype(r) == "SAFETY_RECOVERY_STILL_UNPROTECTED" and _sym(r) == SYMBOL]

# Transparency: mirror the "AAPL SAFETY_RECOVERY = N" figure run_analysis prints.
print(f"[verify] AAPL SAFETY_RECOVERY={len(aapl_recoveries)} "
      f"SAFETY_RECOVERY_STILL_UNPROTECTED={len(aapl_still_unprot)}")

# ===== A. every AAPL SAFETY_RECOVERY carries the expected detection reason ===
bad_reason = [r for r in aapl_recoveries
              if (r.get("reason") or "").strip() != EXPECTED_AAPL_REASON]
record(f"A. every AAPL SAFETY_RECOVERY row has reason '{EXPECTED_AAPL_REASON}'",
       not bad_reason,
       f"{len(bad_reason)} row(s) with other reason" if bad_reason else
       f"all {len(aapl_recoveries)} rows '{EXPECTED_AAPL_REASON}'")

# ===== B. AAPL never reached the genuine still-unprotected era ===============
record("B. AAPL has zero SAFETY_RECOVERY_STILL_UNPROTECTED rows "
       "(verified-recovery flag era never involved AAPL)",
       not aapl_still_unprot,
       f"{len(aapl_still_unprot)} unexpected AAPL still-unprotected row(s)"
       if aapl_still_unprot else "none, as documented")

# ===== C. duplicate-flood signature: a single re-detected position qty =======
qtys = sorted({_flt(r.get("qty")) for r in aapl_recoveries})
single_qty = len(qtys) <= 1
record("C. all AAPL SAFETY_RECOVERY rows share one position qty "
       "(one position re-detected, not N distinct unprotected positions)",
       single_qty,
       f"qty={qtys[0]:g} across {len(aapl_recoveries)} rows" if single_qty and qtys
       else (f"multiple distinct qtys: {[f'{q:g}' for q in qtys]}" if not single_qty
             else "no AAPL recovery rows"))

# ===== D. era split: no current-era plain SAFETY_RECOVERY for AAPL ===========
verified_ts = sorted((r.get("timestamp") or "") for r in journal
                     if _etype(r) in VERIFIED_RECOVERY_EVENTS and (r.get("timestamp") or ""))
if verified_ts:
    era_start = verified_ts[0]
    leaked = [r.get("timestamp") for r in aapl_recoveries
              if (r.get("timestamp") or "") >= era_start]
    record("D. every AAPL SAFETY_RECOVERY predates the verified-recovery era "
           "(current code path emits no plain SAFETY_RECOVERY)",
           not leaked,
           f"{len(leaked)} AAPL row(s) at/after era start {era_start}" if leaked
           else f"all before era start {era_start}")
else:
    record("D. every AAPL SAFETY_RECOVERY predates the verified-recovery era",
           True, "no verified-recovery-era events present to bound against")

# ===== E. no AAPL position open/unprotected right now ========================
pending = {}
if os.path.exists(PAPER_STATE):
    try:
        pending = json.load(open(PAPER_STATE, encoding="utf-8")).get("pending_orders", {})
    except (ValueError, OSError):
        pending = {"<unreadable>": True}
aapl_pending = [k for k in pending if str(k).upper() == SYMBOL]
record("E1. no AAPL pending order in local paper state", not aapl_pending,
       f"pending: {aapl_pending}" if aapl_pending else "")

aapl_open = [c for c in closed
             if _sym(c) == SYMBOL and not (c.get("closed_at") or "").strip()]
aapl_closed_total = sum(1 for c in closed if _sym(c) == SYMBOL)
record("E2. every recorded AAPL trade is closed (no lingering open position)",
       not aapl_open,
       f"{len(aapl_open)} open" if aapl_open else f"all {aapl_closed_total} AAPL trades closed")

# ===== F. fail-closed posture ===============================================
try:
    import bot_config as cfg
    go_live = cfg.GO_LIVE
except Exception as e:  # pragma: no cover - config import is credential-free
    go_live = f"<import failed: {type(e).__name__}>"
record("F. GO_LIVE is False (system stays fail-closed / LIVE BLOCKED)",
       go_live is False, f"GO_LIVE={go_live}")

_emit_and_exit()
