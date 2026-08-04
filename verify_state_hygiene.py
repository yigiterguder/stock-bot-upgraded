"""Runtime state hygiene audit (audit-only) — no credentials, network, or SDK.

Audits paper_trade_state_stock_1h.json (the execution-authoritative local state
the 1h bot loads) for stale or unsafe state, and fails CLOSED on anything
unknown / dirty / future-dated. It changes no bot behavior.

Design principle (matches the codebase): the BROKER is the source of truth for
positions, open orders, and protective coverage. This local file only sequences
the bot (dedup, cooldown, daily-drawdown guard, queued entries). So this audit
distinguishes EXECUTION-AUTHORITATIVE fields (which gate new entries this run)
from AUDIT/HISTORY fields (references to past actions that are NOT order or
protection authority), and never assumes a position is protected from local
state alone.

Checks:
  0. field classification covers the live schema exactly (exec vs audit) and is
     the basis for check 5.
  1. pending_orders is empty (no actionable queued entry); non-empty fails
     closed (there is no "non-actionable" marker in the schema).
  2. daily_guard.date is today (authoritative) or in the past (stale -> the bot
     re-initialises it, so it is non-authoritative). A FUTURE date / malformed
     guard fails closed (clock skew / tampering / corruption).
  3. last_client_order_id is reported as stale AUDIT metadata relative to the
     latest processed session bar — never treated as active order authority.
  4. no local field claims a position is protected without broker reconciliation
     (protection authority is broker-side; this offline audit cannot and must
     not assume coverage).
  5. execution-authoritative fields are clearly distinguishable from
     audit/history fields (the two sets are disjoint and printed).
  6. unknown top-level keys, wrong-typed schema keys, a persisted untrusted
     sentinel, or an unreadable/corrupt file all fail closed.
  7. the audit pulls in no alpaca-py / broker SDK (verified via sys.modules).

Run:  python verify_state_hygiene.py     (exit 0 = all pass)
"""
import datetime
import json
import os
import re
import sys

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


# ---- field classification (this audit is the spec) -------------------------
# EXECUTION-AUTHORITATIVE: read this run to gate/sequence new entries.
EXECUTION_AUTHORITATIVE = {
    "pending_orders",             # queues a next-candle fill -> actionable
    "last_processed_candle_time", # cooldown tick guard
    "cooldown_remaining",         # suppresses entries post-exit
    "buy_reset",                  # direction re-arm flag
    "sell_reset",                 # direction re-arm flag
    "last_submitted_bar_time",    # per-bar submit dedup guard
    "daily_guard",                # daily drawdown kill switch {date,start_equity}
    "active_tp_price",            # legacy stop-only TP target used at runtime
}
# AUDIT/HISTORY: a record of past actions. The BROKER, not these ids, is the
# authority for whether an order/stop is actually live.
AUDIT_HISTORY = {
    "last_client_order_id",       # last submitted coid per symbol (reference)
    "last_safety_stop_order_id",  # last safety stop id per symbol (reference)
    # P0 Phase 1: pending entries removed from executable state when the safety
    # latch engaged. Deliberately AUDIT, not execution-authoritative - nothing
    # reads it to decide an action, and it must never become executable again.
    "quarantined_orders",
}
# Present-on-disk but not in the live schema and unreferenced by code: legacy
# residue we tolerate (it is inert) but never treat as authoritative.
KNOWN_LEGACY_IGNORED = {"last_entry_direction"}
# In-memory only; must NEVER be persisted to disk (load() sets it on degraded
# states, save() refuses to write them).
RUNTIME_SENTINEL = "_state_trusted"

# Markers that would wrongly assert protection from local state alone.
FORBIDDEN_PROTECTION_MARKERS = (
    "is_protected", "protected", "has_stop", "has_bracket",
    "fully_protected", "stop_attached", "bracket_attached",
)


def _emit_and_exit():
    print("\n=== runtime state hygiene audit ===")
    all_ok = True
    for name, ok, detail in results:
        all_ok = all_ok and ok
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
    print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
    sys.exit(0 if all_ok else 1)


# ---- pull the live schema + file path (pure import, no SDK) -----------------
try:
    import state.paper_state as ps
    SCHEMA = dict(ps._PAPER_STATE_SCHEMA)
    STATE_FILE = ps.PAPER_TRADE_STATE_FILE
except Exception as e:  # noqa: BLE001 - schema must be importable to audit
    record("import state.paper_state schema", False, f"{type(e).__name__}: {e}")
    _emit_and_exit()

REPO = os.path.dirname(os.path.abspath(__file__))
# Default to the authoritative on-disk state. An optional path argument lets the
# audit run against an alternate/crafted file (used by negative tests) WITHOUT
# touching the real state file.
STATE_PATH = sys.argv[1] if len(sys.argv) > 1 else os.path.join(REPO, STATE_FILE)

# ===== 7. no broker SDK pulled in by this audit ============================
record("7. audit uses no alpaca-py / broker SDK",
       "alpaca" not in sys.modules,
       "alpaca present in sys.modules" if "alpaca" in sys.modules else "")

# ===== 0. classification covers the live schema exactly ====================
classified = EXECUTION_AUTHORITATIVE | AUDIT_HISTORY
schema_keys = set(SCHEMA)
record("0. exec/audit classification matches live schema",
       classified == schema_keys,
       f"unclassified={sorted(schema_keys - classified)} "
       f"extra={sorted(classified - schema_keys)}"
       if classified != schema_keys else "")
record("5. execution-authoritative fields are disjoint from audit fields",
       EXECUTION_AUTHORITATIVE.isdisjoint(AUDIT_HISTORY),
       f"overlap={sorted(EXECUTION_AUTHORITATIVE & AUDIT_HISTORY)}"
       if not EXECUTION_AUTHORITATIVE.isdisjoint(AUDIT_HISTORY) else
       f"exec={len(EXECUTION_AUTHORITATIVE)} audit={len(AUDIT_HISTORY)}")

# ---- load the on-disk authoritative state ---------------------------------
if not os.path.exists(STATE_PATH):
    # Fresh environment: no state file means no stale/unsafe state to carry.
    record(f"state file present ({STATE_FILE})", True, "absent -> fresh/default, nothing stale")
    _emit_and_exit()

try:
    with open(STATE_PATH, "r", encoding="utf-8") as f:
        state = json.load(f)
except (OSError, UnicodeDecodeError) as e:
    record("6. state file readable (else fail closed)", False,
           f"unreadable {type(e).__name__}: {e}")
    _emit_and_exit()
except json.JSONDecodeError as e:
    record("6. state file is valid JSON (else fail closed)", False,
           f"corrupt JSON line {e.lineno} col {e.colno}: {e.msg}")
    _emit_and_exit()

if not isinstance(state, dict):
    record("6. state root is an object (else fail closed)", False,
           f"root type={type(state).__name__}")
    _emit_and_exit()

# ===== 6. no unknown keys / no persisted sentinel / correct types ==========
known = schema_keys | KNOWN_LEGACY_IGNORED
unknown = sorted(k for k in state if k not in known and k != RUNTIME_SENTINEL)
record("6a. no unknown top-level keys (else fail closed)", not unknown,
       f"unknown={unknown}" if unknown else "")

record("6b. no persisted _state_trusted sentinel (must be in-memory only)",
       RUNTIME_SENTINEL not in state,
       "sentinel found on disk" if RUNTIME_SENTINEL in state else "")

mistyped = [
    f"{k}({type(state[k]).__name__}!={typ.__name__})"
    for k, typ in SCHEMA.items()
    if k in state and not isinstance(state[k], typ)
]
record("6c. schema keys are correctly typed (else fail closed)", not mistyped,
       f"mistyped={mistyped}" if mistyped else "")

# ===== 1. pending orders empty (or non-actionable) =========================
pending = state.get("pending_orders", {})
record("1. pending_orders empty / no actionable queued entry",
       isinstance(pending, dict) and len(pending) == 0,
       f"actionable queued entries: {sorted(pending)}" if pending else "")

# ===== 2. daily_guard date today, or past=stale; future/malformed=closed ===
guard = state.get("daily_guard", {})
today = datetime.date.today()
if not isinstance(guard, dict) or not guard:
    # empty default guard is safe: the bot initialises it on the next run.
    record("2. daily_guard is today or treated as stale", True,
           "empty -> initialised on next run")
else:
    date_str = guard.get("date")
    parsed = None
    if isinstance(date_str, str):
        try:
            parsed = datetime.date.fromisoformat(date_str)
        except ValueError:
            parsed = None
    if parsed is None:
        record("2. daily_guard is today or treated as stale", False,
               f"malformed daily_guard.date={date_str!r} -> fail closed")
    elif parsed > today:
        record("2. daily_guard is today or treated as stale", False,
               f"FUTURE date {date_str} > today {today} -> clock skew/dirty, fail closed")
    elif "start_equity" not in guard:
        record("2. daily_guard is today or treated as stale", False,
               "daily_guard has date but no start_equity -> dirty, fail closed")
    elif parsed == today:
        record("2. daily_guard is today or treated as stale", True,
               f"date={date_str} == today (authoritative)")
    else:
        record("2. daily_guard is today or treated as stale", True,
               f"date={date_str} < today {today} -> stale; bot re-initialises (non-authoritative)")

# ===== 3. last_client_order_id = stale AUDIT metadata, not authority ========
def _iso(ts):
    try:
        return datetime.datetime.fromisoformat(str(ts))
    except (ValueError, TypeError):
        return None


def _coid_bar(coid):
    """Extract the bar datetime embedded in a client_order_id, or None."""
    m = re.search(r"bar(\d{8})T(\d{6})", str(coid))
    if not m:
        return None
    try:
        return datetime.datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
    except ValueError:
        return None


lpct = state.get("last_processed_candle_time", {}) or {}
latest_bars = [b for b in (_iso(v) for v in lpct.values()) if b is not None]
# Compare naive vs aware safely: reduce everything to naive UTC wall clock.
latest_session = None
if latest_bars:
    latest_session = max(
        (b.replace(tzinfo=None) if b.tzinfo else b) for b in latest_bars
    )

coids = state.get("last_client_order_id", {}) or {}
stale_coids = []
for sym, coid in coids.items():
    bar = _coid_bar(coid)
    if bar is not None and latest_session is not None and bar < latest_session:
        stale_coids.append(f"{sym}@{bar.isoformat()}")
# This field is classified AUDIT (check 0/5), so it is never order authority.
# The check passes as long as that classification holds; staleness is reported.
record("3. last_client_order_id is audit-only (stale entries reported, not authority)",
       "last_client_order_id" in AUDIT_HISTORY,
       f"stale audit entries vs latest session "
       f"{latest_session.isoformat() if latest_session else 'n/a'}: "
       f"{len(stale_coids)}/{len(coids)} {stale_coids}" if coids else "none recorded")

# ===== 4. no local 'assumed protected' claim ===============================
def _scan_markers(obj, path=""):
    hits = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if any(mark in kl for mark in FORBIDDEN_PROTECTION_MARKERS) and v:
                hits.append(f"{path}{k}={v!r}")
            hits += _scan_markers(v, f"{path}{k}.")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            hits += _scan_markers(v, f"{path}{i}.")
    return hits


protection_claims = _scan_markers(state)
record("4. no local field assumes protection without broker reconciliation",
       not protection_claims,
       f"forbidden protection markers: {protection_claims}"
       if protection_claims else
       "protection authority is broker-side; no local 'protected' claim present")

# Informational: surface the audit-only protection references that exist
# (these are NOT coverage confirmations).
_tp = state.get("active_tp_price", {}) or {}
_safety = state.get("last_safety_stop_order_id", {}) or {}
print(f"[audit] protection references (broker-confirmed only, not coverage proof): "
      f"active_tp_price={sorted(_tp)} last_safety_stop_order_id={sorted(_safety)}")

# Informational: legacy/daily state file is NOT loaded by the 1h bot.
_legacy = os.path.join(REPO, "paper_trade_state_stock.json")
if os.path.exists(_legacy):
    try:
        lp = json.load(open(_legacy, encoding="utf-8")).get("pending_orders", {})
    except Exception:  # noqa: BLE001
        lp = "<unreadable>"
    print(f"[audit] legacy non-authoritative file paper_trade_state_stock.json present "
          f"(not loaded by the 1h bot); its pending_orders={lp}")

_emit_and_exit()
