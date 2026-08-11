"""Prospective execution telemetry for the 1h stock bot (observational only).

PHASE 1A - instrumentation. This module records what happened to a trade after
it opened. It NEVER influences a trading decision:

  * it is called only from narrow try/except boundaries in the callers,
  * it returns no value any caller branches on,
  * it never raises out of :func:`safe_emit`,
  * a failure marks telemetry incomplete and warns; it never enables, disables,
    resizes, re-prices, delays or rolls back anything.

AUTHORITATIVE STATE
    ``execution_telemetry_stock_1h_v1.jsonl`` is the single source of truth.
    Active episodes are derived by REPLAYING the event log:

        ENTRY    opens an episode
        CLOSURE  closes an episode

    There is deliberately no sidecar index in Phase 1A. Event volume is small
    (one ENTRY, a handful of BAR_OBSERVATIONs and one CLOSURE per trade), so a
    full replay is cheap and removes an entire class of staleness bugs.

IDENTITY
    Every event binds the authoritative trade identity - ``client_order_id``
    primary, ``entry_order_id`` secondary. ``symbol`` is only ever a narrowing
    key, never an identity. A missing, ambiguous, stale or mismatched identity
    produces an INCOMPLETE event and NO observation - never a guessed binding.

PRICE SEMANTICS
    MAE/MFE come from COMPLETED 1h candle OHLC only - the same bars the bot has
    already fetched for its own signal evaluation. No extra market-data or
    broker call is ever made for telemetry. Every observation is therefore a
    bar-based approximation, labelled ``price_basis="bar_1h_ohlc"`` and
    ``approximation=true``. It is NOT tick-accurate: a level touched inside a
    bar is bounded by that bar's high/low, not resolved to a trade print.

PHYSICAL IDEMPOTENCY
    One deterministic ``event_id`` yields AT MOST ONE physical JSONL line,
    including under concurrent processes. :func:`append_event` performs the
    event-id lookup, the canonical payload comparison and the append inside a
    SINGLE critical section holding the cross-process lock:

        equivalent payload  -> nothing written, APPEND_SKIPPED_DUPLICATE
        different payload   -> nothing written, TelemetryConflictError
        unseen event_id     -> exactly one line, flush + fsync

    "First wins" is never used to paper over a write-time conflict.

FAIL-CLOSED ON A MALFORMED LOG
    If any nonblank existing record cannot be parsed or carries no event_id,
    the event-id set is unknowable, so the append fails closed with
    :class:`TelemetryCorruptLogError`. Nothing is written behind an untrusted
    log, and the log is never truncated or repaired automatically. Replay keeps
    its tolerant read-only diagnostics for inspection.

OPERATOR RECOVERY - ORPHAN APPEND LOCK
    A crashed writer can leave ``execution_telemetry_stock_1h_v1.jsonl.lock``
    behind. Nothing deletes it automatically: age, mtime and the recorded pid
    are heuristics, and breaking a lock on a guess admits two concurrent
    writers. Telemetry simply stops recording and warns; trading and the
    exporter are unaffected. To recover, MANUALLY:

      1. verify the ``Stock Bot 1H`` scheduled task is Disabled or not running,
      2. verify ``stock-bot-nightly`` is Disabled or not running,
      3. verify no StockBotControlPanel / bot / export / python process for
         this repository is running,
      4. inspect the lock file - it records the creating pid and a UTC
         timestamp purely as metadata for this step,
      5. only then delete the lock file,
      6. never delete it while ownership is uncertain.

    The lock holds no telemetry state: replay ignores it entirely, and a normal
    writer always removes its own lock in a ``finally``.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import time

SCHEMA_VERSION = "v1"
TELEMETRY_FILENAME = "execution_telemetry_stock_1h_v1.jsonl"

# Event kinds.
EVENT_ENTRY = "ENTRY"
EVENT_BAR_OBSERVATION = "BAR_OBSERVATION"
EVENT_CLOSURE = "CLOSURE"
EVENT_INCOMPLETE = "INCOMPLETE"

# Episode / telemetry status values.
STATUS_ACTIVE = "ACTIVE"
STATUS_CLOSED = "CLOSED"
STATUS_CONFLICTING_ENTRY = "CONFLICTING_ENTRY"
STATUS_COMPLETE = "COMPLETE"
STATUS_INCOMPLETE = "INCOMPLETE"
STATUS_INCOMPLETE_NO_ENTRY = "INCOMPLETE_NO_ENTRY_RECORD"

PRICE_BASIS = "bar_1h_ohlc"

# Matching tolerances between the broker position and the episode.
QTY_TOLERANCE = 1e-6
PRICE_TOLERANCE_ABS = 0.01
PRICE_TOLERANCE_REL = 0.0005

# Append lock. Bounded - never an indefinite wait.
#
# There is deliberately NO automatic stale-lock deletion. Age, mtime and the
# recorded pid are all heuristics that cannot prove ownership or liveness, and
# a wrong guess admits two concurrent writers. An orphan lock therefore
# disables telemetry until an operator clears it, which is the correct
# trade-off for an observational subsystem: trading is unaffected either way.
LOCK_SUFFIX = ".lock"
LOCK_TIMEOUT_SECONDS = 2.0
LOCK_POLL_SECONDS = 0.02


class TelemetryError(RuntimeError):
    """Telemetry could not be recorded. Always caught at the call boundary."""


class TelemetryLockError(TelemetryError):
    """The append lock could not be acquired within the bounded timeout.

    A crashed writer can leave an orphan lock. That is accepted: telemetry is
    observational and must fail independently of trading. Recovery is MANUAL -
    see the operator procedure in the module docstring. Nothing here deletes a
    lock it did not create.
    """


class TelemetryConflictError(TelemetryError):
    """An event_id already exists on disk carrying a DIFFERENT payload.

    Never resolved by "first wins": the write-time conflict is surfaced instead
    of being hidden, and nothing is appended.
    """


class TelemetryCorruptLogError(TelemetryError):
    """The existing log could not be parsed, so the event-id set is unknown.

    Appends fail CLOSED rather than writing behind an untrusted log state. The
    log is never modified, truncated or repaired automatically.
    """


# append_event outcomes.
APPEND_WRITTEN = "WRITTEN"
APPEND_SKIPPED_DUPLICATE = "SKIPPED_DUPLICATE"


# ---------------------------------------------------------------------------
# paths
# ---------------------------------------------------------------------------
def _default_telemetry_file():
    """Project-anchored default, independent of the working directory."""
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(os.path.dirname(here), TELEMETRY_FILENAME)


# THE redirect seam. Tests and any harness that must not touch the production
# artifact reassign this module global, exactly as they already do for
# state.journal.EXECUTION_LOG_FILE and paper_state.PAPER_TRADE_STATE_FILE.
# Production code always resolves the path through telemetry_path().
TELEMETRY_FILE = _default_telemetry_file()


def telemetry_path(root=None):
    """Absolute path of the telemetry log.

    Honours an explicit ``root``, otherwise the redirectable module global.
    Never derived from the current working directory.
    """
    if root:
        return os.path.join(str(root), TELEMETRY_FILENAME)
    return TELEMETRY_FILE


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def _num(value):
    """A finite float, or None. An explicit 0 stays 0.0 - never UNKNOWN."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if out != out or out in (float("inf"), float("-inf")):
        return None
    return out


def _iso(dt):
    if dt is None:
        return None
    if isinstance(dt, str):
        return dt
    return dt.isoformat()


def parse_dt(value):
    """ISO-8601 -> aware UTC datetime, or None. Never raises."""
    if isinstance(value, datetime.datetime):
        return value if value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        out = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return out if out.tzinfo else out.replace(tzinfo=datetime.timezone.utc)


def event_id(kind, *parts):
    """Deterministic event id: sha256 of the canonical, version-tagged string.

    Re-processing the same entry, completed bar or closure yields the same id,
    which is what makes the log idempotent.
    """
    canonical = "|".join([SCHEMA_VERSION, str(kind)] + [str(p or "") for p in parts])
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def entry_event_id(client_order_id, entry_order_id):
    return event_id(EVENT_ENTRY, client_order_id, entry_order_id)


def observation_event_id(client_order_id, bar_start):
    return event_id(EVENT_BAR_OBSERVATION, client_order_id, _iso(bar_start))


def closure_event_id(client_order_id, entry_order_id):
    """exit_order_id is deliberately NOT part of the identity.

    Its availability can change between exporter runs; including it would let
    one closure acquire a second identity and duplicate the event. It is
    carried in the payload instead.
    """
    return event_id(EVENT_CLOSURE, client_order_id, entry_order_id)


def incomplete_event_id(symbol, reason_code, bar_start):
    return event_id(EVENT_INCOMPLETE, symbol, reason_code, _iso(bar_start))


# ---------------------------------------------------------------------------
# bar semantics
# ---------------------------------------------------------------------------
def normalize_bar(raw_timestamp, bar_semantics):
    """(bar_start, bar_close) from the candle's own label semantics.

    start-labelled : start = label,         close = label + 1h
    close-labelled : start = label - 1h,    close = label

    The actual observed candle grid is used - no wall-clock hour rounding and
    no assumption that bars align to integer UTC hours.
    """
    label = parse_dt(raw_timestamp)
    if label is None:
        return None, None
    hour = datetime.timedelta(hours=1)
    if str(bar_semantics) == "close":
        return label - hour, label
    return label, label + hour


def bar_is_eligible(bar_start, bar_close, entry_timestamp, run_time_utc):
    """Is this completed bar eligible as a post-entry observation?

    Eligible iff the bar began strictly AFTER the entry fill and has already
    closed by run time. The entry-containing candle is therefore always
    excluded: part of its range predates the fill, so counting it would
    attribute pre-entry excursion to the trade.
    """
    if None in (bar_start, bar_close, entry_timestamp, run_time_utc):
        return False
    return bar_start > entry_timestamp and bar_close <= run_time_utc


def first_full_bar_start_after_entry(bars, entry_timestamp, bar_semantics):
    """Earliest normalized bar_start strictly after the entry fill, or None.

    Derived from the observed grid in ``bars`` rather than computed, so an
    irregular or shifted session grid stays correct.
    """
    entry = parse_dt(entry_timestamp)
    if entry is None:
        return None
    starts = []
    for bar in bars or []:
        start, _close = normalize_bar(bar.get("date"), bar_semantics)
        if start is not None and start > entry:
            starts.append(start)
    return min(starts) if starts else None


# ---------------------------------------------------------------------------
# excursion math
# ---------------------------------------------------------------------------
def bar_excursion(side, entry_fill, risk_per_share, high, low):
    """Per-bar adverse/favourable excursion.

    Returns a dict with adverse/favourable prices and R values. ``mae_r`` is
    <= 0 (against the position) and ``mfe_r`` is >= 0 (in favour). A bar that
    never traded against the position yields a REAL 0.0, not UNKNOWN.
    Any missing input yields None throughout - never a fabricated zero.
    """
    entry = _num(entry_fill)
    rps = _num(risk_per_share)
    hi = _num(high)
    lo = _num(low)
    out = {"mae_price": None, "mfe_price": None, "mae_r": None, "mfe_r": None,
           "mae_dollars_per_share": None, "mfe_dollars_per_share": None}
    if entry is None or hi is None or lo is None:
        return out

    long_side = str(side).upper() in ("BUY", "LONG")
    if long_side:
        adverse_price, favourable_price = lo, hi
        adverse = min(0.0, lo - entry)          # negative when below entry
        favourable = max(0.0, hi - entry)
    else:
        adverse_price, favourable_price = hi, lo
        adverse = min(0.0, entry - hi)
        favourable = max(0.0, entry - lo)

    out["mae_price"] = adverse_price
    out["mfe_price"] = favourable_price
    out["mae_dollars_per_share"] = round(adverse, 6)
    out["mfe_dollars_per_share"] = round(favourable, 6)
    if rps is not None and rps > 0:
        out["mae_r"] = round(adverse / rps, 6)
        out["mfe_r"] = round(favourable / rps, 6)
    return out


# ---------------------------------------------------------------------------
# append lock + atomic append
# ---------------------------------------------------------------------------
def _acquire_lock(lock_path, timeout=LOCK_TIMEOUT_SECONDS):
    """Bounded exclusive lock via O_CREAT|O_EXCL. Raises on timeout.

    Windows-safe: relies only on the atomicity of exclusive create, not on
    fcntl. Never waits indefinitely.

    An existing lock is NEVER removed here, whatever its age, mtime or recorded
    pid. Those are heuristics, not proof of ownership or liveness, and breaking
    a lock on a guess admits two concurrent writers. If the lock is still held
    when the timeout expires this raises TelemetryLockError and leaves the lock
    untouched; recovery is manual (see the module docstring).

    The pid and timestamp written into the lock are METADATA for an operator to
    inspect. No code path reads them to make a decision.
    """
    deadline = time.monotonic() + float(timeout)
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                stamp = "%d %s" % (
                    os.getpid(),
                    datetime.datetime.now(datetime.timezone.utc).isoformat())
                os.write(fd, stamp.encode("ascii", "ignore"))
            finally:
                os.close(fd)
            return
        except (FileExistsError, PermissionError):
            # PermissionError is the Windows delete-pending race: another
            # process is unlinking the lock as we try to create it. Treat it
            # exactly like "already held" and retry within the bounded window.
            if time.monotonic() >= deadline:
                raise TelemetryLockError(
                    "telemetry append lock held for >%.1fs (%s); telemetry is "
                    "skipped - trading is unaffected. If this persists, follow "
                    "the manual lock-recovery procedure."
                    % (float(timeout), lock_path))
            time.sleep(LOCK_POLL_SECONDS)


def _release_lock(lock_path):
    try:
        os.unlink(lock_path)
    except OSError:
        pass


def _existing_canonical_for(path, event_id):
    """Canonical payload already recorded for ``event_id``, or None.

    MUST be called while holding the append lock. Fails CLOSED: any nonblank
    line that cannot be parsed, is not an object, or carries no event_id makes
    the event-id set unknowable, so this raises rather than letting a caller
    append behind an untrusted log. The log is never modified here.
    """
    if not os.path.isfile(path):
        return None
    try:
        handle = open(path, "r", encoding="utf-8")
    except OSError as e:
        raise TelemetryCorruptLogError(
            "existing telemetry log is unreadable (%s)" % type(e).__name__)
    with handle:
        for line_no, raw in enumerate(handle, 1):
            text = raw.strip()
            if not text:
                continue
            try:
                existing = json.loads(text)
            except json.JSONDecodeError:
                raise TelemetryCorruptLogError(
                    "existing telemetry log is malformed at line %d; refusing "
                    "to append behind an untrusted log (no automatic repair)"
                    % line_no)
            if not isinstance(existing, dict) or not existing.get("event_id"):
                raise TelemetryCorruptLogError(
                    "existing telemetry log has an unkeyable record at line %d; "
                    "refusing to append behind an untrusted log" % line_no)
            if existing.get("event_id") == event_id:
                return _canonical(existing)
    return None


def append_event(path, record):
    """Append at most ONE physical line for a deterministic event_id.

    Under a single critical section, holding the cross-process lock:

      1. the existing authoritative log is scanned for this event_id,
      2. an equivalent payload -> nothing is written, APPEND_SKIPPED_DUPLICATE,
      3. a DIFFERENT payload   -> nothing is written, TelemetryConflictError,
      4. an unseen event_id    -> exactly one line, flushed and fsynced.

    Lookup and append are therefore indivisible: two concurrent processes
    emitting the same event produce exactly one physical line.

    A linear scan is deliberate for Phase 1A - the log holds one ENTRY, a few
    observations and one CLOSURE per trade - and avoids introducing a second,
    non-authoritative index that could disagree with the log.

    Raises TelemetryError (or a subclass) on any failure so the caller's narrow
    exception boundary can warn without affecting trading behaviour.
    """
    if not isinstance(record, dict) or not record.get("event_id"):
        raise TelemetryError("refusing to append a record without an event_id")
    try:
        line = json.dumps(record, sort_keys=True, separators=(",", ":"),
                          default=str) + "\n"
    except (TypeError, ValueError) as e:
        raise TelemetryError("record is not JSON-serialisable: %s" % type(e).__name__)

    directory = os.path.dirname(os.path.abspath(path))
    if directory and not os.path.isdir(directory):
        raise TelemetryError("telemetry directory does not exist: %s" % directory)

    event = record["event_id"]
    # Key-order and whitespace insensitive, volatile emitted_at excluded.
    canon = _canonical(record)

    lock_path = path + LOCK_SUFFIX
    _acquire_lock(lock_path)
    try:
        # ---- ONE critical section: lookup, compare, decide, append --------
        existing_canon = _existing_canonical_for(path, event)
        if existing_canon is not None:
            if existing_canon == canon:
                return APPEND_SKIPPED_DUPLICATE       # nothing written
            raise TelemetryConflictError(
                "event_id %s already recorded with a different payload; "
                "nothing appended" % event)
        try:
            # One complete write in append mode, then flush + fsync before the
            # lock is released, so a reader never sees a partial line.
            with open(path, "ab") as handle:
                handle.write(line.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as e:
            raise TelemetryError("telemetry append failed: %s" % type(e).__name__)
    finally:
        _release_lock(lock_path)
    return APPEND_WRITTEN


def safe_emit(path, record, warn=print):
    """Append, swallowing every failure. True when the log holds the event.

    THE boundary. No caller branches on the result for any trading decision;
    it exists so tests can assert the failure path.

    True covers both APPEND_WRITTEN and APPEND_SKIPPED_DUPLICATE - in each case
    the event is recorded exactly once. A conflict, corrupt log or held lock
    returns False after a [TELEMETRY WARN].
    """
    try:
        append_event(path, record)
        return True
    except Exception as e:                       # noqa: BLE001 - observational
        try:
            warn("[TELEMETRY WARN] %s: %s" % (type(e).__name__, e))
        except Exception:
            pass
        return False


# ---------------------------------------------------------------------------
# replay
# ---------------------------------------------------------------------------
def _canonical(record):
    """Payload-equivalence key, ignoring key order and volatile wall clock."""
    body = {k: v for k, v in record.items() if k not in ("emitted_at",)}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)


# ENTRY fields that define the trade. A later ENTRY differing on any of these
# is a genuine conflict, not a duplicate.
_ENTRY_IDENTITY_FIELDS = ("client_order_id", "entry_order_id", "symbol", "side",
                          "qty", "entry_fill", "sl", "tp", "risk_per_share")


def replay(path):
    """Rebuild episode state from the authoritative event log. Never writes.

    Returns a dict with:
      active            client_order_id -> episode (open, observable)
      closed            client_order_id -> episode
      conflicting       client_order_id -> reason
      corrupt_lines     [{line_no, error}]
      duplicate_events  count of idempotent re-appends skipped
      conflicting_event_ids  [{event_id, line_no}]
      counts            per-kind event counts
    """
    result = {"active": {}, "closed": {}, "conflicting": {}, "corrupt_lines": [],
              "duplicate_events": 0, "conflicting_event_ids": [],
              "counts": {}, "total_lines": 0}
    if not os.path.isfile(path):
        return result

    seen = {}                                    # event_id -> canonical payload
    try:
        handle = open(path, "r", encoding="utf-8")
    except OSError as e:
        result["corrupt_lines"].append({"line_no": 0,
                                        "error": "unreadable: %s" % type(e).__name__})
        return result

    with handle:
        for line_no, raw in enumerate(handle, 1):
            text = raw.strip()
            if not text:
                continue
            result["total_lines"] += 1
            try:
                record = json.loads(text)
            except json.JSONDecodeError as e:
                # A corrupt or truncated line - typically a torn tail - is
                # reported and skipped. Every valid earlier record is kept.
                result["corrupt_lines"].append(
                    {"line_no": line_no, "error": "invalid JSON at col %s" % e.colno})
                continue
            if not isinstance(record, dict):
                result["corrupt_lines"].append(
                    {"line_no": line_no, "error": "record is not an object"})
                continue

            eid = record.get("event_id")
            kind = record.get("event")
            if not eid or not kind:
                result["corrupt_lines"].append(
                    {"line_no": line_no, "error": "missing event_id or event"})
                continue

            canon = _canonical(record)
            if eid in seen:
                if seen[eid] == canon:
                    result["duplicate_events"] += 1      # idempotent re-append
                else:
                    result["conflicting_event_ids"].append(
                        {"event_id": eid, "line_no": line_no})
                continue
            seen[eid] = canon
            result["counts"][kind] = result["counts"].get(kind, 0) + 1

            coid = record.get("client_order_id")
            if kind == EVENT_ENTRY:
                if not coid:
                    result["corrupt_lines"].append(
                        {"line_no": line_no, "error": "ENTRY without client_order_id"})
                    continue
                _apply_entry(result, coid, record)
            elif kind == EVENT_BAR_OBSERVATION:
                _apply_observation(result, coid, record)
            elif kind == EVENT_CLOSURE:
                _apply_closure(result, coid, record)
            # INCOMPLETE events are counted only - they bind no episode.
    return result


def _entry_identity(record):
    return {k: record.get(k) for k in _ENTRY_IDENTITY_FIELDS}


def _apply_entry(result, coid, record):
    existing = result["active"].get(coid) or result["closed"].get(coid)
    if existing is not None:
        if _entry_identity(existing.get("entry", {})) != _entry_identity(record):
            # Never guess which ENTRY is authoritative.
            result["conflicting"][coid] = "CONFLICTING_ENTRY"
            existing["status"] = STATUS_CONFLICTING_ENTRY
            result["active"].pop(coid, None)
        return
    if coid in result["conflicting"]:
        return
    result["active"][coid] = {
        "client_order_id": coid,
        "entry_order_id": record.get("entry_order_id"),
        "symbol": record.get("symbol"),
        "side": record.get("side"),
        "qty": record.get("qty"),
        "entry_fill": record.get("entry_fill"),
        "sl": record.get("sl"),
        "tp": record.get("tp"),
        "risk_per_share": record.get("risk_per_share"),
        "entry_timestamp": record.get("entry_timestamp"),
        "status": STATUS_ACTIVE,
        "entry": record,
        "observations": 0,
        "first_observation": None,
        "last_observation": None,
        "observed_bar_starts": [],
        "high": None, "low": None,
        "mae_price": None, "mfe_price": None,
        "mae_r": None, "mfe_r": None,
        "mae_at": None, "mfe_at": None,
        "overnight_boundary": False,
    }


def _apply_observation(result, coid, record):
    ep = result["active"].get(coid)
    if ep is None or ep.get("status") == STATUS_CONFLICTING_ENTRY:
        return
    ep["observations"] += 1
    bar_start = record.get("bar_start")
    ep["observed_bar_starts"].append(bar_start)
    if ep["first_observation"] is None:
        ep["first_observation"] = bar_start
    ep["last_observation"] = bar_start

    high, low = _num(record.get("high")), _num(record.get("low"))
    if high is not None:
        ep["high"] = high if ep["high"] is None else max(ep["high"], high)
    if low is not None:
        ep["low"] = low if ep["low"] is None else min(ep["low"], low)

    mae_r, mfe_r = _num(record.get("bar_mae_r")), _num(record.get("bar_mfe_r"))
    if mae_r is not None and (ep["mae_r"] is None or mae_r < ep["mae_r"]):
        ep["mae_r"] = mae_r
        ep["mae_price"] = _num(record.get("bar_mae_price"))
        ep["mae_at"] = bar_start
    if mfe_r is not None and (ep["mfe_r"] is None or mfe_r > ep["mfe_r"]):
        ep["mfe_r"] = mfe_r
        ep["mfe_price"] = _num(record.get("bar_mfe_price"))
        ep["mfe_at"] = bar_start
    if record.get("overnight_boundary") is True:
        ep["overnight_boundary"] = True


def _apply_closure(result, coid, record):
    ep = result["active"].pop(coid, None)
    if ep is None:
        ep = {"client_order_id": coid, "status": STATUS_CLOSED,
              "entry": None, "observations": 0}
    ep["status"] = STATUS_CLOSED
    ep["closure"] = record
    result["closed"][coid] = ep


# ---------------------------------------------------------------------------
# active-episode matching
# ---------------------------------------------------------------------------
def match_active_episode(active, symbol, position_qty, position_avg_entry,
                         position_side):
    """Bind a verified broker position to exactly one active episode.

    ``symbol`` narrows the candidate set; it is never the identity. Returns
    ``(episode, None)`` on an unambiguous match, otherwise ``(None, reason)``.
    Any ambiguity means NO observation is written and nothing is fabricated.
    """
    candidates = [ep for ep in active.values()
                  if ep.get("symbol") == symbol
                  and ep.get("status") == STATUS_ACTIVE]
    if not candidates:
        return None, "NO_ACTIVE_EPISODE"
    if len(candidates) > 1:
        return None, "MULTIPLE_ACTIVE_EPISODES"

    ep = candidates[0]
    if not ep.get("client_order_id"):
        return None, "MISSING_CLIENT_ORDER_ID"
    if not ep.get("entry_order_id"):
        return None, "MISSING_ENTRY_ORDER_ID"

    qty = _num(position_qty)
    ep_qty = _num(ep.get("qty"))
    if qty is None or ep_qty is None:
        return None, "MISSING_QTY"
    if abs(abs(qty) - abs(ep_qty)) > QTY_TOLERANCE:
        return None, "QTY_MISMATCH"

    avg = _num(position_avg_entry)
    ep_entry = _num(ep.get("entry_fill"))
    if avg is None or ep_entry is None:
        return None, "MISSING_ENTRY_PRICE"
    tolerance = max(PRICE_TOLERANCE_ABS, abs(ep_entry) * PRICE_TOLERANCE_REL)
    if abs(avg - ep_entry) > tolerance:
        return None, "ENTRY_PRICE_MISMATCH"

    # Position.side is required and authoritative in the installed alpaca-py
    # model (PositionSide: 'long' | 'short'), so side is verified, not inferred.
    broker_side = _normalize_side(position_side)
    episode_side = _normalize_side(ep.get("side"))
    if broker_side is None:
        return None, "MISSING_SIDE"
    if episode_side is None or broker_side != episode_side:
        return None, "SIDE_MISMATCH"
    return ep, None


def _normalize_side(value):
    text = str(getattr(value, "value", value) or "").strip().upper()
    if text in ("BUY", "LONG", "POSITIONSIDE.LONG"):
        return "LONG"
    if text in ("SELL", "SHORT", "POSITIONSIDE.SHORT"):
        return "SHORT"
    return None


# ---------------------------------------------------------------------------
# record builders
# ---------------------------------------------------------------------------
def _base(kind, eid):
    return {
        "schema_version": SCHEMA_VERSION,
        "event": kind,
        "event_id": eid,
        "emitted_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }


def build_entry_record(*, client_order_id, entry_order_id, symbol, side, qty,
                       entry_fill, sl, tp, risk_per_share, entry_timestamp,
                       signal_timestamp=None, setup_rank=None, atr_at_signal=None,
                       atr_regime=None, data_source=None, data_freshness=None,
                       session_bucket=None, strategy_epoch=None,
                       strategy_epoch_since=None,
                       strategy_epoch_config_identity=None,
                       tp_order_id=None, sl_order_id=None):
    record = _base(EVENT_ENTRY, entry_event_id(client_order_id, entry_order_id))
    record.update({
        "client_order_id": client_order_id,
        "entry_order_id": entry_order_id,
        "tp_order_id": tp_order_id,
        "sl_order_id": sl_order_id,
        "symbol": symbol,
        "side": side,
        "setup_rank": setup_rank,
        "qty": _num(qty),
        "entry_fill": _num(entry_fill),
        "sl": _num(sl),
        "tp": _num(tp),
        "risk_per_share": _num(risk_per_share),
        "initial_total_risk": (
            None if _num(risk_per_share) is None or _num(qty) is None
            else round(abs(_num(risk_per_share) * _num(qty)), 6)),
        "atr_at_signal": _num(atr_at_signal),
        "atr_regime": atr_regime,
        "signal_timestamp": _iso(signal_timestamp),
        "entry_timestamp": _iso(entry_timestamp),
        "data_source": data_source,
        "data_freshness": data_freshness,
        "session_bucket": session_bucket,
        # Immutable strategy identity for this trade. Fixed at the OPEN, so a
        # trade can never migrate between epochs by closing later.
        "strategy_epoch": strategy_epoch,
        "strategy_epoch_id": strategy_epoch,
        "strategy_epoch_since_utc": strategy_epoch_since,
        # Config identity FROZEN at queue time, supplied by the caller from the
        # pending record. Never computed here. It participates in _canonical(),
        # so re-emitting the same event_id with a different identity is a
        # genuine CONFLICT rather than an idempotent duplicate.
        "strategy_epoch_config_identity": strategy_epoch_config_identity,
        "price_basis": PRICE_BASIS,
        "approximation": True,
    })
    return record


def build_observation_record(*, episode, bar_start, bar_close, open_, high, low,
                             close, data_source=None, data_freshness=None,
                             overnight_boundary=None, running=None):
    coid = episode.get("client_order_id")
    record = _base(EVENT_BAR_OBSERVATION, observation_event_id(coid, bar_start))
    per_bar = bar_excursion(episode.get("side"), episode.get("entry_fill"),
                            episode.get("risk_per_share"), high, low)
    record.update({
        "client_order_id": coid,
        "entry_order_id": episode.get("entry_order_id"),
        "symbol": episode.get("symbol"),
        "side": episode.get("side"),
        "bar_start": _iso(bar_start),
        "bar_close_time": _iso(bar_close),
        "open": _num(open_),
        "high": _num(high),
        "low": _num(low),
        "close": _num(close),
        "price_basis": PRICE_BASIS,
        "approximation": True,
        "data_source": data_source,
        "data_freshness": data_freshness,
        "overnight_boundary": overnight_boundary,
        "bar_mae_price": per_bar["mae_price"],
        "bar_mfe_price": per_bar["mfe_price"],
        "bar_mae_r": per_bar["mae_r"],
        "bar_mfe_r": per_bar["mfe_r"],
        "bar_mae_dollars_per_share": per_bar["mae_dollars_per_share"],
        "bar_mfe_dollars_per_share": per_bar["mfe_dollars_per_share"],
    })
    if running:
        record["running"] = running
    return record


def build_incomplete_record(*, symbol, reason_code, bar_start=None, detail=None,
                            client_order_id=None):
    record = _base(EVENT_INCOMPLETE,
                   incomplete_event_id(symbol, reason_code, bar_start))
    record.update({
        "symbol": symbol,
        "reason_code": reason_code,
        "bar_start": _iso(bar_start),
        "detail": detail,
        "client_order_id": client_order_id,
        "telemetry_status": STATUS_INCOMPLETE,
    })
    return record


def build_closure_record(*, client_order_id, entry_order_id, episode=None,
                         exit_order_id=None, exit_timestamp=None, exit_reason=None,
                         exit_fill=None, sl=None, tp=None, qty=None,
                         realized_pnl=None, realized_r=None, opened_at=None,
                         warnings=None):
    """Finalize a trade. exit_order_id is payload-only, never in the identity."""
    record = _base(EVENT_CLOSURE, closure_event_id(client_order_id, entry_order_id))
    warn = list(warnings or [])

    # The expected trigger is READ from the persisted bracket levels; it is
    # never invented. Anything other than a bracket exit has no trigger, so
    # slippage stays null rather than being measured against a guess.
    reason = str(exit_reason or "").strip().lower()
    trigger = None
    if reason == "stop_loss":
        trigger = _num(sl)
    elif reason == "take_profit":
        trigger = _num(tp)

    side = _normalize_side((episode or {}).get("side"))
    fill = _num(exit_fill)
    rps = _num((episode or {}).get("risk_per_share"))
    slip_per_share = slip_total = slip_r = None
    if trigger is not None and fill is not None and side is not None:
        # Signed so that NEGATIVE always means "filled worse than intended".
        slip_per_share = round(fill - trigger, 6) if side == "LONG" else \
            round(trigger - fill, 6)
        q = _num(qty)
        if q is not None:
            slip_total = round(slip_per_share * abs(q), 6)
        if rps is not None and rps > 0:
            slip_r = round(slip_per_share / rps, 6)
    elif trigger is None and reason:
        warn.append("no_expected_trigger_for_exit_reason:%s" % reason)

    # Gap classification requires an OBSERVED bar open covering the exit. It is
    # never inferred from slippage alone, and no extra data call is made.
    gap_through_stop = None
    gap_amount = None
    gap_amount_r = None
    exit_bar_open = _num((episode or {}).get("exit_bar_open"))
    if trigger is not None and exit_bar_open is not None and side is not None:
        if side == "LONG":
            gap_through_stop = exit_bar_open < trigger
            gap_amount = round(exit_bar_open - trigger, 6) if gap_through_stop else 0.0
        else:
            gap_through_stop = exit_bar_open > trigger
            gap_amount = round(trigger - exit_bar_open, 6) if gap_through_stop else 0.0
        if rps is not None and rps > 0 and gap_amount is not None:
            gap_amount_r = round(gap_amount / rps, 6)
    else:
        warn.append("exit_bar_open_unavailable")

    if episode is None:
        status = STATUS_INCOMPLETE_NO_ENTRY
    elif episode.get("observations"):
        status = STATUS_COMPLETE
    else:
        status = STATUS_INCOMPLETE

    record.update({
        "client_order_id": client_order_id,
        "entry_order_id": entry_order_id,
        "exit_order_id": exit_order_id,
        "symbol": (episode or {}).get("symbol"),
        "side": (episode or {}).get("side"),
        "opened_at": _iso(opened_at),
        "exit_timestamp": _iso(exit_timestamp),
        "exit_reason": exit_reason,
        "expected_exit_trigger": trigger,
        "exit_fill": fill,
        "exit_slippage_per_share": slip_per_share,
        "exit_slippage_total": slip_total,
        "exit_slippage_r": slip_r,
        "gap_through_stop": gap_through_stop,
        "gap_amount": gap_amount,
        "gap_amount_r": gap_amount_r,
        "realized_pnl": _num(realized_pnl),
        "realized_r": _num(realized_r),
        "mae_price": (episode or {}).get("mae_price"),
        "mfe_price": (episode or {}).get("mfe_price"),
        "mae_r": (episode or {}).get("mae_r"),
        "mfe_r": (episode or {}).get("mfe_r"),
        "mae_at": (episode or {}).get("mae_at"),
        "mfe_at": (episode or {}).get("mfe_at"),
        "highest_observed": (episode or {}).get("high"),
        "lowest_observed": (episode or {}).get("low"),
        "observation_count": (episode or {}).get("observations", 0),
        "first_observation": (episode or {}).get("first_observation"),
        "last_observation": (episode or {}).get("last_observation"),
        "overnight_boundary_occurred": (episode or {}).get("overnight_boundary"),
        "telemetry_status": status,
        "price_basis": PRICE_BASIS,
        "approximation": True,
        "warnings": warn,
    })
    return record


# ---------------------------------------------------------------------------
# read-only completeness summary (no recommendations, no verdicts)
# ---------------------------------------------------------------------------
def completeness_summary(path):
    """Descriptive counts only. Never computes a strategy recommendation."""
    state = replay(path)
    closed = list(state["closed"].values())
    complete = [e for e in closed
                if (e.get("closure") or {}).get("telemetry_status") == STATUS_COMPLETE]
    with_excursion = [e for e in closed if (e.get("closure") or {}).get("mae_r") is not None]
    gaps = [e for e in closed if (e.get("closure") or {}).get("gap_through_stop") is True]
    slips = [(e.get("closure") or {}).get("exit_slippage_r") for e in closed]
    slips = [s for s in slips if isinstance(s, (int, float))]
    return {
        "telemetry_schema_version": SCHEMA_VERSION,
        "telemetry_file_exists": os.path.isfile(path),
        "instrumented_closed_trades": len(closed),
        "complete_telemetry_trades": len(complete),
        "incomplete_telemetry_trades": len(closed) - len(complete),
        "trades_with_mae_mfe": len(with_excursion),
        "trades_with_overnight_gaps": len(gaps),
        "mean_stop_slippage_r": (round(sum(slips) / len(slips), 6) if slips else None),
        "active_episodes": len(state["active"]),
        "conflicting_episodes": len(state["conflicting"]),
        "corrupt_lines": len(state["corrupt_lines"]),
        "duplicate_events": state["duplicate_events"],
    }
