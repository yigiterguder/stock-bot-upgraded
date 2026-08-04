"""Runtime safety latch — explicit, persistent, fail-closed block on NEW entries.

Added by the P0 protection patch. When ``execution.protection`` finishes an
UNPROTECTED position without being able to VERIFY, at the broker, either
(a) adequate protective-stop coverage or (b) that the position is gone, the bot
does not know what real exposure the account is carrying. The only safe answer
is to stop opening new risk until a human looks. This module owns that state so
the decision is explicit and durable instead of an implicit "maybe next run".

Design rules — every one of them fails closed:

  * ENGAGING is durable. The in-process record is stored FIRST, so a failed
    disk write can never un-latch the run. A persistence failure is recorded on
    the returned record (``persisted=False``) and printed loudly; it is never
    swallowed into a silent success.
  * A present-but-UNREADABLE / malformed latch file counts as ENGAGED. A latch
    we cannot parse is not a latch we may ignore.
  * A MISSING latch file counts as not engaged — the normal, clean state.
  * CLEARING is operator-only: ``clear(operator_ack=True)``. No code path in the
    bot clears the latch automatically, and there is no expiry.

The latch blocks NEW ENTRIES ONLY. Protective-stop attachment, flatten, and
every exit path deliberately do NOT consult it — latching must never trap the
account in a position it is then forbidden to protect or close.

Scope: this module submits no orders, imports no broker SDK, reads no
credentials, touches no strategy / risk / config value, and never contacts the
network. Every function takes an explicit ``path``, and the in-process mirror is
keyed by resolved path, so tests drive it entirely inside ``tmp_path`` without
colliding with each other or with the production latch file.
"""
from __future__ import annotations

import datetime
import json
import os
import tempfile
import uuid

from execution import broker_guard


LATCH_FILENAME = "runtime_safety_latch.json"
LATCH_SCHEMA_VERSION = 1

# Repo root == parent of the `execution` package directory. Phase 1 moved the
# live latch OUT of the repo (broker_guard.state_dir), but a pre-existing
# in-repo latch must never be silently ignored - see _legacy_verdict.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LEGACY_LATCH_PATH = os.path.join(_REPO_ROOT, LATCH_FILENAME)


def default_latch_path():
    """Production latch path: outside the repo, outside VCS, cwd-independent."""
    return os.path.join(broker_guard.state_dir(), LATCH_FILENAME)


# The reason protection.py latches with. Kept here so both sides agree.
REASON_CRITICAL_UNRESOLVED = "CRITICAL_UNRESOLVED"
REASON_FILE_UNREADABLE = "LATCH_FILE_UNREADABLE"
REASON_FILE_MALFORMED = "LATCH_FILE_MALFORMED"
REASON_LEGACY_UNKNOWN_IDENTITY = "LEGACY_UNKNOWN_IDENTITY"
REASON_FOREIGN_ACCOUNT = "FOREIGN_ACCOUNT_LATCH"
REASON_ENVIRONMENT_MISMATCH = "ENVIRONMENT_MISMATCH_LATCH"
REASON_IDENTITY_UNVERIFIABLE = "IDENTITY_UNVERIFIABLE"

CLEAR_UNAVAILABLE = "CLEAR_UNAVAILABLE_PENDING_RECONCILIATION_IMPLEMENTATION"

# In-process mirror of the engaged latch, keyed by resolved path. Survives a
# disk-write failure and makes the latch instantaneous for the rest of the run.
_ENGAGED_BY_PATH: dict = {}


def _resolve_path(path=None) -> str:
    """Absolute path of the latch file (default: the out-of-repo runtime latch)."""
    return os.path.abspath(path or default_latch_path())


_RUN_ID = uuid.uuid4().hex[:12]


def _utc_now_iso(now=None) -> str:
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return now.isoformat(timespec="seconds")


def _write_atomic(path: str, record: dict) -> None:
    """Write the latch JSON atomically (tmp file + os.replace)."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".runtime_safety_latch_", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(record, f, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def engage(symbol, reason=REASON_CRITICAL_UNRESOLVED, *, detail="", path=None,
           now=None, identity=None) -> dict:
    """Engage the latch. Returns the active latch record (always engaged).

    Idempotent per path: a repeat engagement keeps the FIRST record (the
    original cause) and records the repeat, so the operator sees when the
    latch was actually tripped rather than the most recent re-trip.

    ``identity`` (broker_guard.resolve_identity output) stamps the record so a
    later reader can tell a same-account latch from a foreign-account or
    environment-mismatched one. A latch engaged WITHOUT identity is still a
    latch: it is written with a blank fingerprint and read back as
    LEGACY_UNKNOWN_IDENTITY, i.e. blocking.
    """
    resolved = _resolve_path(path)
    symbol = str(symbol or "")
    reason = str(reason or REASON_CRITICAL_UNRESOLVED)
    detail = str(detail or "")
    identity = identity or {}

    record = _ENGAGED_BY_PATH.get(resolved)
    if record is None:
        record = {
            "schema_version": LATCH_SCHEMA_VERSION,
            "engaged": True,
            "engaged_at_utc": _utc_now_iso(now),
            "account_id": str(identity.get("account_id", "") or ""),
            "account_fingerprint": str(identity.get("fingerprint", "") or ""),
            "environment": str(identity.get("environment", "") or ""),
            "deployment": str(identity.get("deployment", "") or ""),
            "run_id": _RUN_ID,
            "symbol": symbol,
            "reason": reason,
            "detail": detail,
            "blocks": "new_entries",
            "cleared_by": CLEAR_UNAVAILABLE,
            "repeat_count": 0,
            "symbols": [symbol] if symbol else [],
            "persisted": False,
        }
        # In-process FIRST: a disk failure below must not be able to un-latch.
        _ENGAGED_BY_PATH[resolved] = record
    else:
        record["repeat_count"] = int(record.get("repeat_count", 0) or 0) + 1
        symbols = record.setdefault("symbols", [])
        if symbol and symbol not in symbols:
            symbols.append(symbol)
        record["last_repeat_utc"] = _utc_now_iso(now)

    try:
        _write_atomic(resolved, record)
        record["persisted"] = True
        record.pop("persist_error", None)
    except Exception as e:  # noqa: BLE001 - persistence must never unlatch
        record["persisted"] = False
        record["persist_error"] = f"{type(e).__name__}:{e}"
        print(
            f"[SAFETY LATCH][CRITICAL] {symbol} latch could NOT be persisted to "
            f"{resolved} ({type(e).__name__}:{e}); the in-process latch stays "
            f"ENGAGED and new entries remain blocked for this run"
        )

    print(
        f"[SAFETY LATCH] ENGAGED symbol={record['symbol']} reason={record['reason']} "
        f"detail={record['detail']} persisted={record['persisted']} path={resolved}"
    )
    return dict(record)


def active_latch(*, path=None):
    """Return the active latch record, or None when no latch is engaged.

    Fail-closed: a latch file that exists but cannot be read or parsed is
    reported as an ENGAGED latch, because an unreadable safety record is not
    evidence that the account is safe.
    """
    resolved = _resolve_path(path)

    record = _ENGAGED_BY_PATH.get(resolved)
    if record is not None:
        return dict(record)

    if not os.path.exists(resolved):
        return None

    try:
        with open(resolved, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:  # noqa: BLE001 - unreadable == engaged
        return {
            "engaged": True,
            "reason": REASON_FILE_UNREADABLE,
            "detail": f"{type(e).__name__}:{e}",
            "symbol": "",
            "blocks": "new_entries",
            "path": resolved,
        }

    if not isinstance(data, dict):
        return {
            "engaged": True,
            "reason": REASON_FILE_MALFORMED,
            "detail": f"latch file is {type(data).__name__}, expected object",
            "symbol": "",
            "blocks": "new_entries",
            "path": resolved,
        }

    # Only an explicit `engaged: false` counts as cleared. Missing/garbage
    # values stay engaged.
    if data.get("engaged") is False:
        return None

    data.setdefault("engaged", True)
    data.setdefault("reason", REASON_CRITICAL_UNRESOLVED)
    data.setdefault("symbol", "")
    data.setdefault("blocks", "new_entries")
    data["path"] = resolved
    return data


def is_engaged(*, path=None) -> bool:
    """True when new entries are latched off."""
    return active_latch(path=path) is not None


def _legacy_verdict():
    """A pre-Phase-1 in-repo latch has no identity and must never be ignored."""
    if not os.path.exists(LEGACY_LATCH_PATH):
        return None
    return (
        f"{REASON_LEGACY_UNKNOWN_IDENTITY}: a legacy in-repository latch exists "
        f"at {LEGACY_LATCH_PATH} with no verifiable account/environment "
        f"identity; ALL new entries are blocked. It is deliberately NOT deleted "
        f"automatically - reconcile the broker account it refers to first."
    )


def entry_verdict(identity=None, *, path=None):
    """None => new entries permitted. A string => the fail-closed block reason.

    This is the authoritative check, called at the submission boundary while
    holding the account-scoped lock. It blocks on every one of: a legacy in-repo
    latch, an engaged latch, a latch with no/old identity schema, a latch
    belonging to another account or another environment, an unverifiable caller
    identity, and a corrupt/unreadable latch file.
    """
    legacy = _legacy_verdict()
    if legacy is not None:
        return legacy

    record = active_latch(path=path)
    if record is None:
        return None

    reason = record.get("reason", REASON_CRITICAL_UNRESOLVED)
    where = f"symbol={record.get('symbol') or 'n/a'} at={record.get('engaged_at_utc', 'unknown')}"

    if (record.get("schema_version") != LATCH_SCHEMA_VERSION
            or not record.get("account_fingerprint")):
        # Includes unreadable/malformed records, which carry neither field.
        return (
            f"{REASON_LEGACY_UNKNOWN_IDENTITY}: latch ({reason}) carries no "
            f"verifiable identity; treated as engaged ({where})"
        )
    if not identity or not identity.get("fingerprint"):
        return (
            f"{REASON_IDENTITY_UNVERIFIABLE}: a latch is engaged ({reason}) but "
            f"the caller's broker identity could not be verified ({where})"
        )
    if record.get("environment") != identity.get("environment"):
        return (
            f"{REASON_ENVIRONMENT_MISMATCH}: latch environment="
            f"{record.get('environment') or 'n/a'} vs runtime="
            f"{identity.get('environment')} ({where})"
        )
    if record.get("account_fingerprint") != identity.get("fingerprint"):
        return (
            f"{REASON_FOREIGN_ACCOUNT}: latch belongs to another account "
            f"({where}); refusing to trade against an unreconciled latch"
        )
    return (
        f"safety latch ENGAGED (reason={reason} {where}): ALL new entries "
        f"blocked; clearing requires the Phase 3 broker reconciliation"
    )


def entry_block_reasons(*, path=None, identity=None) -> list:
    """Advisory orchestration-level gate. Empty list == no latch.

    A superset of entry_verdict's blocking conditions (it blocks whenever any
    latch is present, identity or not), so an early gate can never be more
    permissive than the authoritative boundary check.
    """
    verdict = entry_verdict(identity, path=path)
    return [verdict] if verdict else []


def critical_entry_block(symbol, reason, detail, *, state=None, path=None,
                         identity=None, journal=None, event_type=None) -> dict:
    """THE single safety-critical entry-block transition. Do not duplicate it.

    Used by every path that concludes new entries must stop:
      * protection CRITICAL_UNRESOLVED,
      * entry SUBMISSION_OUTCOME_UNKNOWN,
      * bracket post-fill critical_protection_unresolved.

    Sequence (each step independent, none able to veto the others):
      1. engage the in-process + persistent latch,
      2. invalidate the entry generation - WITHOUT overwriting damaged
         generation state (advance_generation refuses on non-OK status; the
         damage plus the latch keep the deployment fail-closed),
      3. quarantine every pending entry in the supplied runtime paper-state,
      4. persist that state,
      5. journal each affected pending entry and the terminal critical event,
      6. return a structured result the caller can report and assert on.

    ``state`` is the runtime paper-state DICT. Passing anything else (notably a
    classification string) is a bug; quarantine is skipped rather than raising.
    """
    latch = engage(symbol, reason, detail=detail, path=path, identity=identity)

    from state import entry_barrier
    generation = entry_barrier.advance_generation(f"{reason}:{symbol}")

    quarantine = None
    if isinstance(state, dict):
        from state import paper_state
        quarantine = paper_state.quarantine_pending_entries(
            state, f"{reason}:{symbol}"
        )
    elif state is not None:
        print(f"[SAFETY LATCH][WARN] {symbol} state is "
              f"{type(state).__name__}, not the runtime dict; quarantine skipped")

    result = {
        "reason": reason,
        "detail": str(detail),
        "latched": True,
        "latch_persisted": bool(latch.get("persisted")),
        "generation_invalidated": generation is not None,
        "generation": generation,
        "quarantine_attempted": quarantine is not None,
        "quarantine_persisted": bool(quarantine and quarantine.get("persisted")),
        "quarantined": list((quarantine or {}).get("quarantined", [])),
    }

    # Distinct event type so this shared row never collides with the caller's
    # own terminal verdict row (e.g. protection's CRITICAL_UNRESOLVED).
    _emit = journal or _default_journal
    try:
        _emit(event_type or "CRITICAL_ENTRY_BLOCK", symbol, status=reason,
              reason="critical_entry_block", reason_detail=str(detail))
    except Exception as e:
        print(f"[JOURNAL WARN] critical_entry_block {symbol}: {type(e).__name__}:{e}")

    print(
        f"[SAFETY LATCH] CRITICAL_ENTRY_BLOCK {symbol} reason={reason} "
        f"latch_persisted={result['latch_persisted']} "
        f"generation_invalidated={result['generation_invalidated']} "
        f"quarantine_persisted={result['quarantine_persisted']} "
        f"quarantined={result['quarantined']}"
    )
    return result


def _default_journal(event_type, symbol, **fields):
    from state.journal import append_execution_journal
    append_execution_journal(event_type, symbol, **fields)


def clear(*, path=None, operator_ack=False) -> dict:
    """Phase 1: clearing is NOT implemented and ALWAYS refuses.

    ``operator_ack=True`` is deliberately not sufficient authorization - a
    boolean from the caller proves nothing about broker state. Phase 3 replaces
    this with a clear that itself performs a fresh broker reconciliation.

    Returns a structured refusal; read ``["cleared"]`` (the dict is truthy).
    """
    resolved = _resolve_path(path)
    print(
        f"[SAFETY LATCH] clear REFUSED ({CLEAR_UNAVAILABLE}) for {resolved}: "
        f"operator_ack is not sufficient authorization"
    )
    return {
        "cleared": False,
        "status": CLEAR_UNAVAILABLE,
        "path": resolved,
        "detail": (
            "Phase 1 provides no supported clear operation. Deleting the latch "
            "file is NOT a supported procedure; pending entries are quarantined "
            "at engagement so deletion cannot reactivate them."
        ),
    }
