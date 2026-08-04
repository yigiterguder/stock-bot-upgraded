"""Durable entry-generation barrier + submission-episode ledger.

P0 Phase 1 follow-up. Two pieces of durable state, both stored OUTSIDE the
repository (execution.broker_guard.state_dir) and, critically, OUTSIDE the
mutable paper-trade state file. That separation is the whole point: the reported
two-fault gap was "quarantine write fails, then the latch file is deleted, so old
on-disk pending entries become executable again". A barrier that lives in the
same file as the pending orders cannot close that gap.

  GENERATION BARRIER
    An opaque token, not a counter. Every queued pending entry is stamped with
    the token current at queue time; execution requires an EXACT match. Latch
    engagement advances the token BEFORE quarantine is attempted, so a failed
    quarantine write still leaves every pre-latch entry non-executable, and
    deleting the latch file cannot make one executable again.

  EPISODE LEDGER
    Records that a specific entry / protective-stop episode has been submitted,
    written atomically while the environment-wide mutation lock is held. This is
    the PRIMARY idempotency mechanism: the second process reads the ledger and
    returns an idempotent non-submission result. A duplicate-client_order_id
    rejection from the broker is a backstop, never the mechanism.

FAIL-CLOSED RULES (Decision 2):
  * A generation file that is missing-after-initialization, corrupt, malformed,
    or unreadable NEVER auto-advances. Auto-regeneration would hide durable-state
    loss and could permit new entries after an unexplained safety failure.
  * All such states block BOTH queueing and execution, emit a structured reason,
    and preserve a forensic copy rather than overwriting.
  * A durable initialization marker distinguishes a genuine clean install from a
    deleted generation file. Once bootstrapped, the marker exists forever, so
    deletion can never be mistaken for a first install.
  * bootstrap() and the corrupt path are DELIBERATELY separate functions. There
    is no recovery operation in Phase 1; Phase 3 must supply one for both the
    latch and this barrier.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import shutil
import tempfile
import uuid

from execution import broker_guard


GENERATION_FILENAME = "entry_generation.json"
INIT_MARKER_FILENAME = "entry_generation.initialized"
EPISODE_LEDGER_FILENAME = "submitted_episodes.json"
BARRIER_SCHEMA_VERSION = 1

STATUS_OK = "OK"
STATUS_MISSING_UNINITIALIZED = "GENERATION_MISSING_UNINITIALIZED"
STATUS_MISSING_AFTER_INIT = "GENERATION_MISSING_AFTER_INIT"
STATUS_PARTIAL_BOOTSTRAP = "GENERATION_PARTIAL_BOOTSTRAP"
STATUS_CORRUPT = "GENERATION_CORRUPT"
STATUS_UNREADABLE = "GENERATION_UNREADABLE"
STATUS_MARKER_CORRUPT = "INIT_MARKER_CORRUPT"

# Statuses that block scheduling AND execution and require a forensic preserve.
BLOCKING_STATUSES = frozenset({
    STATUS_MISSING_AFTER_INIT, STATUS_PARTIAL_BOOTSTRAP, STATUS_CORRUPT,
    STATUS_UNREADABLE, STATUS_MARKER_CORRUPT,
})

# ---- write-ahead submission states (entry episodes) ----------------------
# PREPARED is persisted BEFORE the broker is called, so a crash between the
# write and the acknowledgement is always discoverable on restart.
STATE_PREPARED = "PREPARED"
STATE_BROKER_SUBMITTED = "BROKER_SUBMITTED"
STATE_SUBMITTED_VERIFIED = "SUBMITTED_VERIFIED"
STATE_CONSUMED = "CONSUMED"
STATE_OUTCOME_UNKNOWN = "SUBMISSION_OUTCOME_UNKNOWN"

# Episode states that mean "this episode already reached the broker"; a restart
# must reconcile against the broker rather than resubmit.
IN_FLIGHT_STATES = frozenset({
    STATE_PREPARED, STATE_BROKER_SUBMITTED, STATE_OUTCOME_UNKNOWN,
})
RESOLVED_STATES = frozenset({STATE_SUBMITTED_VERIFIED, STATE_CONSUMED})

LEDGER_UNREADABLE = "UNREADABLE"


class GenerationUnavailable(RuntimeError):
    """The generation barrier could not be verified. Always fail closed."""

    def __init__(self, status, detail=""):
        super().__init__(f"{status}: {detail}")
        self.status = status
        self.detail = detail


def generation_path():
    return os.path.join(broker_guard.state_dir(), GENERATION_FILENAME)


def marker_path():
    return os.path.join(broker_guard.state_dir(), INIT_MARKER_FILENAME)


def ledger_path():
    return os.path.join(broker_guard.state_dir(), EPISODE_LEDGER_FILENAME)


def _utc_now(now=None):
    return (now or datetime.datetime.now(datetime.timezone.utc)).isoformat(
        timespec="seconds"
    )


def _write_atomic(path, payload):
    """Atomic JSON publish: tmp + fsync + os.replace. Raises on failure."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".barrier_", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _new_token():
    return uuid.uuid4().hex


def _preserve_corrupt(path, status):
    """Keep a forensic copy. NEVER silently overwrite damaged safety state."""
    if not os.path.exists(path):
        return None
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = f"{path}.{status}.{stamp}.bak"
    try:
        shutil.copy2(path, target)
        print(f"[ENTRY BARRIER] preserved forensic copy of damaged state: {target}")
        return target
    except Exception as e:
        print(f"[ENTRY BARRIER][WARN] could not preserve {path}: {type(e).__name__}:{e}")
        return None


def is_initialized():
    """True once the durable marker exists. It is never removed automatically."""
    return os.path.exists(marker_path())


def _read_marker():
    """Return (present, valid, detail) for the durable initialization marker."""
    path = marker_path()
    if not os.path.exists(path):
        return (False, False, "marker absent")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return (True, False, f"marker unreadable: {type(e).__name__}:{e}")
    if not isinstance(data, dict) or not data.get("initialized_at_utc"):
        return (True, False, "marker malformed")
    return (True, True, "")


def read_generation():
    """Return (token_or_None, status, detail). Never raises, never repairs.

    Crash-consistency matrix over the two durable files. The marker is written
    FIRST during bootstrap, so no interrupted bootstrap can ever look like a
    clean install:

      neither present ................ MISSING_UNINITIALIZED (bootstrap allowed)
      marker present, generation gone  MISSING_AFTER_INIT    (critical)
      generation present, no marker .. PARTIAL_BOOTSTRAP     (critical)
      marker corrupt ................. INIT_MARKER_CORRUPT   (critical)
      generation corrupt/unreadable .. GENERATION_CORRUPT / _UNREADABLE
      both valid ..................... OK
    """
    path = generation_path()
    marker_present, marker_valid, marker_detail = _read_marker()

    if marker_present and not marker_valid:
        return (None, STATUS_MARKER_CORRUPT, marker_detail)

    if not os.path.exists(path):
        if marker_present:
            return (None, STATUS_MISSING_AFTER_INIT,
                    f"{path} vanished after a successful initialization")
        return (None, STATUS_MISSING_UNINITIALIZED, f"{path} does not exist yet")

    if not marker_present:
        # A generation with no marker means bootstrap was interrupted (or the
        # marker was removed). Never auto-bootstrap over it.
        return (None, STATUS_PARTIAL_BOOTSTRAP,
                f"{path} exists but the durable init marker is absent; "
                f"bootstrap was interrupted or the marker was removed")

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        return (None, STATUS_CORRUPT, f"unparseable generation file: {e}")
    except Exception as e:
        return (None, STATUS_UNREADABLE, f"{type(e).__name__}:{e}")

    if not isinstance(data, dict):
        return (None, STATUS_CORRUPT, f"root is {type(data).__name__}, expected object")
    token = data.get("generation")
    if not isinstance(token, str) or not token.strip():
        return (None, STATUS_CORRUPT, "generation token missing or not a string")
    if data.get("schema_version") != BARRIER_SCHEMA_VERSION:
        return (None, STATUS_CORRUPT,
                f"unsupported schema_version={data.get('schema_version')!r}")
    return (token.strip(), STATUS_OK, "")


def require_generation():
    """Return the current token, or raise GenerationUnavailable (fail closed).

    A blocking status also preserves a forensic copy, so the damaged file is
    still there for the Phase 3 reconciliation-based recovery.
    """
    token, status, detail = read_generation()
    if status == STATUS_OK:
        return token
    if status in BLOCKING_STATUSES:
        # Preserve whichever durable file is damaged/partial. Never overwrite.
        _preserve_corrupt(generation_path(), status)
        if status in (STATUS_MARKER_CORRUPT, STATUS_PARTIAL_BOOTSTRAP):
            _preserve_corrupt(marker_path(), status)
    print(f"[ENTRY BARRIER][CRITICAL] {status}: {detail}; entries blocked")
    raise GenerationUnavailable(status, detail)


def advance_generation(reason, *, now=None):
    """Atomically move to a NEW token. Returns the token, or None on failure.

    Called when the safety latch engages, BEFORE quarantine is attempted, so a
    failed quarantine write cannot leave the barrier down.

    ONLY advances from STATUS_OK. Damaged barrier state (corrupt, unreadable,
    missing-after-init, partial-bootstrap, marker-corrupt) is NEVER overwritten:
    advancing over it would destroy the evidence and silently convert a critical
    unknown into a healthy-looking barrier. Damaged state already blocks every
    entry, so refusing here keeps the deployment fail-closed and leaves the
    original bytes for the Phase 3 reconciliation-based recovery.
    STATUS_MISSING_UNINITIALIZED is likewise not permission to initialize -
    bootstrap() is the only clean-install path.
    """
    previous, status, detail = read_generation()
    if status != STATUS_OK:
        if status in BLOCKING_STATUSES:
            _preserve_corrupt(generation_path(), status)
            if status in (STATUS_MARKER_CORRUPT, STATUS_PARTIAL_BOOTSTRAP):
                _preserve_corrupt(marker_path(), status)
        print(
            f"[ENTRY BARRIER][CRITICAL] refusing to advance the generation over "
            f"{status} ({detail}); the damaged state is preserved and entries "
            f"stay blocked by it plus the safety latch"
        )
        return None

    token = _new_token()
    payload = {
        "schema_version": BARRIER_SCHEMA_VERSION,
        "generation": token,
        "advanced_at_utc": _utc_now(now),
        "reason": str(reason),
        "previous_generation": previous or "",
        "previous_status": status,
    }
    try:
        _write_atomic(generation_path(), payload)
    except Exception as e:
        print(
            f"[ENTRY BARRIER][CRITICAL] could not advance the generation "
            f"({type(e).__name__}:{e}); entry execution must stay blocked"
        )
        return None
    print(f"[ENTRY BARRIER] generation advanced to {token[:8]} reason={reason}")
    return token


def bootstrap(state=None, *, journal=None, now=None):
    """CLEAN-INSTALL initialization ONLY. Never a corruption-recovery path.

    Takes the environment-wide mutation lock itself (re-entrant, so an outer
    holder is fine), so the "no valid generation exists" check and the atomic
    creation cannot race another process. Refuses if a valid generation already
    exists, or if the state is damaged (that is a critical condition for Phase 3
    to resolve, not something to bootstrap over).

    Every pre-existing pending entry is treated as stale and non-executable: the
    new token is established first, so those entries can never match even if the
    quarantine write below fails.
    """
    with broker_guard.mutation_lock(broker_guard._safe_environment()):
        return _bootstrap_locked(state, journal=journal, now=now)


def _bootstrap_locked(state, *, journal=None, now=None):
    token, status, detail = read_generation()
    if status == STATUS_OK:
        return {"bootstrapped": False, "status": "ALREADY_INITIALIZED",
                "generation": token}
    if status != STATUS_MISSING_UNINITIALIZED:
        _preserve_corrupt(generation_path(), status)
        print(
            f"[ENTRY BARRIER][CRITICAL] refusing to bootstrap over damaged state "
            f"({status}: {detail}); this needs explicit reconciliation-based recovery"
        )
        return {"bootstrapped": False, "status": status, "detail": detail,
                "generation": None}

    new_token = _new_token()
    try:
        deployment = broker_guard._default_deployment()
    except Exception:
        deployment = "unknown"
    payload = {
        "schema_version": BARRIER_SCHEMA_VERSION,
        "initialized": True,
        "generation": new_token,
        "created_at_utc": _utc_now(now),
        "advanced_at_utc": _utc_now(now),
        "deployment": deployment,
        "environment": broker_guard._safe_environment(),
        "reason": "clean_install_bootstrap",
        "previous_generation": "",
        "previous_status": status,
    }
    try:
        # MARKER FIRST, generation second. Crash-consistency argument: dying
        # between the two writes leaves marker-without-generation, which
        # read_generation() reports as MISSING_AFTER_INIT - a critical,
        # entry-blocking state. The reverse order would leave a valid
        # generation with no marker, and a later deletion of that generation
        # would then be indistinguishable from a clean install. Fail closed.
        _write_atomic(marker_path(), {
            "initialized_at_utc": _utc_now(now),
            "schema_version": BARRIER_SCHEMA_VERSION,
            "deployment": deployment,
        })
        _write_atomic(generation_path(), payload)
    except Exception as e:
        print(f"[ENTRY BARRIER][CRITICAL] bootstrap write failed: {type(e).__name__}:{e}")
        return {"bootstrapped": False, "status": "BOOTSTRAP_WRITE_FAILED",
                "detail": f"{type(e).__name__}:{e}", "generation": None}

    legacy = sorted((state or {}).get("pending_orders", {}) or {})
    _journal = journal or _default_journal
    _journal("ENTRY_BARRIER_BOOTSTRAP", "", status="initialized",
             reason="clean_install_bootstrap",
             reason_detail=f"generation={new_token[:8]} legacy_pending={legacy}")
    for symbol in legacy:
        _journal("PENDING_REJECTED_STALE_GENERATION", symbol,
                 status="rejected_unstamped", reason="clean_install_bootstrap",
                 reason_detail="pre-barrier pending entry is not executable")

    quarantined = None
    if state is not None and legacy:
        # Best effort. Safety does NOT depend on it: none of these entries can
        # match the new generation, so they are already non-executable.
        from state import paper_state
        quarantined = paper_state.quarantine_pending_entries(
            state, f"entry_barrier_bootstrap:{new_token[:8]}"
        )

    print(f"[ENTRY BARRIER] bootstrapped generation={new_token[:8]} "
          f"legacy_pending_rejected={legacy}")
    return {"bootstrapped": True, "status": "OK", "generation": new_token,
            "legacy_pending": legacy, "quarantine": quarantined}


def _default_journal(event_type, symbol, **fields):
    try:
        from state.journal import append_execution_journal
        append_execution_journal(event_type, symbol, **fields)
    except Exception as e:
        print(f"[JOURNAL WARN] {event_type}: {type(e).__name__}:{e}")


# ---- submission-episode ledger -------------------------------------------
def _read_ledger():
    path = ledger_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        # Fail closed, but INTENT-SPECIFICALLY (the caller decides): a
        # risk-increasing entry blocks because it cannot prove non-duplication;
        # a protective stop / flatten falls through to BROKER evidence and must
        # never read this as "already protected" or "already flat".
        print(f"[EPISODE LEDGER][CRITICAL] unreadable ({type(e).__name__}:{e}); "
              f"entries block, protective/exit paths fall back to broker evidence")
        return None
    return data if isinstance(data, dict) else None


def ledger_readable():
    """True when the episode ledger can be parsed (or is legitimately absent)."""
    return _read_ledger() is not None


def ledger_present_but_unreadable():
    """Distinguish ABSENT (fine, initialize empty) from PRESENT-BUT-DAMAGED.

    Only the second case forbids writing: a damaged ledger must be preserved,
    not silently replaced with an empty one.
    """
    return os.path.exists(ledger_path()) and _read_ledger() is None


def episode_status(episode_id):
    """Return the recorded status for an episode, LEDGER_UNREADABLE, or None.

    None means "provably not recorded". LEDGER_UNREADABLE means we cannot prove
    anything - and what that implies is INTENT-SPECIFIC, so this function does
    not decide it:
      * a risk-increasing entry must BLOCK (it cannot prove non-duplication),
      * a protective stop / flatten must fall through to BROKER evidence and
        must never read an unreadable ledger as "already protected" or
        "already flat".
    """
    ledger = _read_ledger()
    if ledger is None:
        return LEDGER_UNREADABLE
    entry = ledger.get(str(episode_id))
    if isinstance(entry, dict):
        return str(entry.get("status", STATE_BROKER_SUBMITTED))
    return None


def episode_record(episode_id):
    """Full ledger record for an episode, or None. LEDGER_UNREADABLE -> None."""
    ledger = _read_ledger()
    if ledger is None:
        return None
    record = ledger.get(str(episode_id))
    return record if isinstance(record, dict) else None


def record_episode(key, status, *, now=None, **meta):
    """Persist an episode transition atomically. Returns True on success.

    ``key`` is the ledger key (an episode id, or a protection-episode lookup
    key). Callers MUST hold the environment-wide mutation lock and MUST check
    the return value: an unpersisted transition is not a completed transition.

    A present-but-UNREADABLE ledger is never replaced. Writing a fresh empty
    ledger over it would destroy the whole idempotency history - every prior
    episode would read as "never submitted" and become resubmittable. A
    legitimately ABSENT ledger still initializes as empty; the two cases are
    distinguished explicitly by _read_ledger.
    """
    if ledger_present_but_unreadable():
        _preserve_corrupt(ledger_path(), "EPISODE_LEDGER_UNREADABLE")
        print(
            f"[EPISODE LEDGER][CRITICAL] refusing to overwrite an unreadable "
            f"ledger for {key}; the transition is NOT persisted and "
            f"risk-increasing entries stay blocked"
        )
        return False

    ledger = _read_ledger()
    if ledger is None:
        # Defensive: unreachable given the check above, but never write blind.
        return False
    record = {"status": str(status), "at_utc": _utc_now(now)}
    record.update({k: str(v) for k, v in meta.items()})
    ledger[str(key)] = record
    try:
        _write_atomic(ledger_path(), ledger)
        return True
    except Exception as e:
        print(f"[EPISODE LEDGER][CRITICAL] could not persist {key}: "
              f"{type(e).__name__}:{e}")
        return False


def _digest(*parts):
    return hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()


def entry_episode_id(strategy_version, symbol, direction, signal_time,
                     candle_time, generation):
    """Deterministic, retry-stable id for ONE entry attempt.

    Same pending entry re-read by another process on the same bar under the same
    generation -> identical id. A different signal time, bar, or generation ->
    different id.
    """
    return "E-" + _digest(strategy_version, symbol, direction, signal_time,
                          candle_time, generation)[:16]


def protection_episode_key(symbol, position):
    """Lookup key for ONE position episode (not the episode id itself)."""
    side = str(getattr(position, "side", "") or "").lower()
    try:
        entry_px = round(float(getattr(position, "avg_entry_price", 0) or 0), 4)
    except (TypeError, ValueError):
        entry_px = 0.0
    try:
        qty = round(abs(float(getattr(position, "qty", 0) or 0)), 6)
    except (TypeError, ValueError):
        qty = 0.0
    return "PK-" + _digest(symbol, side, entry_px, qty)[:16]


def rotate_protection_episode(symbol, position, reason):
    """Mint a FRESH protection episode for a position whose stored episode has
    no proven continuity with current broker protection.

    A stored episode that was already submitted while broker coverage is STILL
    insufficient is evidence the stop did not take (typically a duplicate
    client-order-id rejection). Reusing its id would reproduce the same
    rejection forever, so the episode is rotated and the next submit carries a
    genuinely new client_order_id. A duplicate-coid rejection is a
    reconciliation signal, never proof of protection.
    """
    key = protection_episode_key(symbol, position)
    episode_id = "P-" + uuid.uuid4().hex[:16]
    if not record_episode(key, "PROTECTION_EPISODE_OPEN", episode_id=episode_id,
                          symbol=symbol, rotated_from_reason=str(reason),
                          submitted="0"):
        return None
    print(f"[SAFETY] protection episode rotated for {symbol}: {episode_id} "
          f"(reason={reason})")
    return episode_id


def mark_protection_submitted(symbol, position, episode_id):
    """Record that a stop was submitted for this episode (not that it worked)."""
    key = protection_episode_key(symbol, position)
    return record_episode(key, "PROTECTION_STOP_SUBMITTED", episode_id=episode_id,
                          symbol=symbol, submitted="1")


def protection_episode_was_submitted(symbol, position):
    """True when a stop has already been submitted under the stored episode."""
    ledger = _read_ledger()
    if ledger is None:
        return False
    record = ledger.get(protection_episode_key(symbol, position))
    return isinstance(record, dict) and str(record.get("submitted", "0")) == "1"


def protection_episode_id(symbol, position, *, create=True):
    """Stable protection-episode id for a position, persisted before first use.

    Deliberately NOT derived from (symbol, side, qty, stop price) alone: those
    values can recur on a completely separate future position. The id is a random
    token created ONCE per position episode and persisted, so it is stable across
    retries and process restarts, independent of wall-clock time, and different
    for a later position episode. Cleared by clear_protection_episode() when the
    position is verified flat, so a future position never inherits it.

    Returns None when it does not exist and ``create`` is False, or when the
    ledger cannot be read or the new episode cannot be persisted (fail closed:
    the caller must not submit without a persisted episode id).
    """
    key = protection_episode_key(symbol, position)
    ledger = _read_ledger()
    if ledger is None:
        return None
    existing = ledger.get(key)
    if isinstance(existing, dict) and existing.get("episode_id"):
        return str(existing["episode_id"])
    if not create:
        return None
    episode_id = "P-" + uuid.uuid4().hex[:16]
    if not record_episode(key, "PROTECTION_EPISODE_OPEN", episode_id=episode_id,
                          symbol=symbol):
        return None
    return episode_id


def clear_protection_episode(symbol, position):
    """Retire a position episode once the position is verified flat."""
    key = protection_episode_key(symbol, position)
    ledger = _read_ledger()
    if ledger is None or key not in ledger:
        return False
    ledger.pop(key, None)
    try:
        _write_atomic(ledger_path(), ledger)
        return True
    except Exception as e:
        print(f"[EPISODE LEDGER][WARN] could not clear {key}: {type(e).__name__}:{e}")
        return False
