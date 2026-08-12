"""Paper-trade local-state loader/saver + schema owner.

Extracted verbatim from stock_bot_1h.py (decomposition Stage 4). Owns the
on-disk paper-trade state file (paper_trade_state_stock_1h.json) and its
schema (_PAPER_STATE_SCHEMA). Fail-closed behavior is preserved exactly:
  - an UNREADABLE file degrades to untrusted in-memory defaults that are
    never saved and block new entries (_STATE_TRUSTED_KEY)
  - CORRUPT JSON / wrong-root-type is backed up before any overwrite, then
    the run continues on defaults (_backup_corrupt_state)
  - present-but-wrong-typed keys are coerced back to defaults
    (_ensure_paper_state_defaults)

queue_pending_paper_order writes the execution journal + projects setup
metadata, so this module imports those helpers from the sibling state
modules (state.journal / state.latest_signal), NOT from stock_bot_1h, so
there is no circular import. stock_bot_1h re-exports every name here, so the
internal call sites, verify_project_stage.py, and external importers keep
working unchanged.
"""
import datetime
import json
import os

from state.journal import append_execution_journal
from state.latest_signal import _metadata_journal_kwargs


PAPER_TRADE_STATE_FILE = "paper_trade_state_stock_1h.json"

# ================ PAPER TRADE STATE ================
# Schema for the paper-trade state file. Every top-level key maps to the
# Python type it must hold; all current keys are per-symbol dicts:
#   pending_orders               queued entries awaiting next-candle fill
#   last_processed_candle_time   last 1h bar processed per symbol (cooldown tick guard)
#   cooldown_remaining           post-exit cooldown bars remaining per symbol
#   buy_reset / sell_reset       direction re-arm flags per symbol
#   last_submitted_bar_time      dedup guard: last bar an order was submitted on
#   last_client_order_id         last client_order_id submitted per symbol
#   daily_guard                  {date, start_equity} for the daily drawdown kill switch
#   last_safety_stop_order_id    id of the most recent safety stop per symbol
#   active_tp_price              at-signal TP for legacy stop-only positions
# Extend this dict in lockstep with any new state key so load-time
# validation keeps protecting it.
_PAPER_STATE_SCHEMA = {
    "pending_orders": dict,
    "last_processed_candle_time": dict,
    "cooldown_remaining": dict,
    "buy_reset": dict,
    "sell_reset": dict,
    "last_submitted_bar_time": dict,
    "last_client_order_id": dict,
    "daily_guard": dict,
    "last_safety_stop_order_id": dict,
    "active_tp_price": dict,
    # P0 Phase 1: entries removed from pending_orders when the safety latch
    # engaged. They are NOT executable and are never auto-restored - a
    # replacement requires a fresh scheduling decision.
    "quarantined_orders": dict,
}


def _default_paper_state():
    """A fresh, schema-valid state with every key at its empty default."""
    return {key: typ() for key, typ in _PAPER_STATE_SCHEMA.items()}


def _backup_corrupt_state(path):
    """Copy a corrupt/invalid state file to a timestamped .corrupt backup.

    Returns the backup path, or None if the backup itself failed. Never
    raises — a failed backup must not block the trading run. The original
    file is COPIED (not moved) so it survives until the next successful
    atomic save overwrites it.
    """
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = f"{path}.corrupt.{ts}"
    try:
        with open(path, "rb") as src, open(backup, "wb") as dst:
            dst.write(src.read())
        return backup
    except OSError as e:
        print(f"[STATE] corrupt-state backup failed: {type(e).__name__}:{e}")
        return None


def _ensure_paper_state_defaults(state):
    """Validate + repair a loaded state IN PLACE and return it.

    - drops the legacy ``balance`` key (unchanged behavior)
    - adds any missing key at its default (unchanged behavior)
    - NEW: coerces a present-but-wrong-typed key back to its default and
      logs the repair, so a parseable-but-corrupt file can't feed e.g. a
      list where downstream code expects a dict.
    """
    if not isinstance(state, dict):
        # Defense-in-depth: load() backs up + diverts non-dict roots before
        # we get here, but guard anyway so a non-dict can never reach the
        # .pop/.setdefault below and raise AttributeError.
        print(f"[STATE] root_not_object type={type(state).__name__}; using default state")
        return _default_paper_state()

    state.pop("balance", None)

    repaired = []
    for key, typ in _PAPER_STATE_SCHEMA.items():
        if key not in state:
            state[key] = typ()
        elif not isinstance(state[key], typ):
            repaired.append(f"{key}({type(state[key]).__name__}->{typ.__name__})")
            state[key] = typ()

    if repaired:
        print(f"[STATE] schema_repaired keys={repaired}")

    return state


# Sentinel marking an in-memory state that could NOT be trusted because the
# on-disk file was unreadable (locked / IO / bad encoding) rather than
# missing or corrupt. A degraded state is FAIL-CLOSED for new entries: had
# we trusted the empty defaults, every symbol's buy_reset/sell_reset would
# read armed (.get default True) and cooldown_remaining would read 0, so the
# bot could open entries it had previously suppressed. It is also NOT saved,
# so a possibly-intact file is never overwritten with empty defaults.
# Protective stops, flatten, and exits are unaffected — those read broker
# state, not this file. The sentinel is transient: it is never written to
# disk because untrusted states are never saved, and trusted states never
# carry it.
_STATE_TRUSTED_KEY = "_state_trusted"


def state_is_trusted(state):
    """True unless the state was explicitly marked untrusted at load time."""
    return bool(isinstance(state, dict) and state.get(_STATE_TRUSTED_KEY, True))


def load_paper_trade_state():
    if not os.path.exists(PAPER_TRADE_STATE_FILE):
        print(f"[STATE] no state file at {PAPER_TRADE_STATE_FILE}; creating default state")
        return _default_paper_state()

    try:
        with open(PAPER_TRADE_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, UnicodeDecodeError) as e:
        # Unreadable (permissions / IO / bad encoding). Do NOT back up or
        # clobber — the file may be intact and merely locked. Degrade to
        # in-memory defaults but mark them UNTRUSTED: new entries are blocked
        # and the state is not saved this run, so the on-disk file is left
        # untouched for a later run to read.
        print(
            f"[STATE] state_untrusted: unreadable ({type(e).__name__}:{e}); "
            f"new entries blocked, on-disk file NOT overwritten this run"
        )
        st = _default_paper_state()
        st[_STATE_TRUSTED_KEY] = False
        return st
    except json.JSONDecodeError as e:
        # Corrupt JSON: preserve the bad file under a timestamped backup
        # BEFORE the next save overwrites it, then start from defaults so
        # the run can proceed.
        backup = _backup_corrupt_state(PAPER_TRADE_STATE_FILE)
        print(
            f"[STATE] corrupt JSON at line {e.lineno} col {e.colno}: {e.msg}; "
            f"backed up -> {backup}; using default state"
        )
        return _default_paper_state()

    if not isinstance(data, dict):
        # Valid JSON but wrong root type (list / string / number / null).
        backup = _backup_corrupt_state(PAPER_TRADE_STATE_FILE)
        print(
            f"[STATE] root_not_object type={type(data).__name__}; "
            f"backed up -> {backup}; using default state"
        )
        return _default_paper_state()

    return _ensure_paper_state_defaults(data)


def save_paper_trade_state(state):
    # Never persist a state that was loaded from an unreadable file: doing so
    # would overwrite the (possibly intact) on-disk file with empty defaults.
    if not state_is_trusted(state):
        print("[STATE] state_untrusted; skipping save to preserve the on-disk state file")
        return

    tmp = PAPER_TRADE_STATE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
            # Durability: flush Python + OS buffers to disk before the
            # rename, so a crash between write and replace can't leave a
            # truncated tmp that a future change might pick up.
            f.flush()
            os.fsync(f.fileno())
        # Atomic publish: os.replace is atomic on the same filesystem, so a
        # reader never observes a half-written state file.
        os.replace(tmp, PAPER_TRADE_STATE_FILE)
        return True
    except Exception as e:
        print(f"[DATA] paper_state_write_failed error={type(e).__name__}:{e}")
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def quarantine_pending_entries(state, reason, *, saver=None):
    """Move every pending entry out of executable state. Returns a result dict.

    Called when the safety latch engages. Pending entries created BEFORE the
    safety event must never fire afterwards - not when the latch is legitimately
    cleared, and not if someone deletes the latch file. Physically relocating
    them to ``quarantined_orders`` is what guarantees that: after this runs there
    is no executable pre-latch intent left to reactivate. A replacement entry
    requires a fresh scheduling decision through queue_pending_paper_order.

    Fail-closed: if the atomic state write does not succeed, ``persisted`` is
    False and the caller must keep entry execution blocked.
    """
    pending = dict(state.get("pending_orders") or {})
    quarantined = state.setdefault("quarantined_orders", {})
    stamp = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")

    for symbol, entry in pending.items():
        record = dict(entry)
        record["quarantined_at_utc"] = stamp
        record["quarantine_reason"] = str(reason)
        quarantined[f"{symbol}@{stamp}"] = record
        try:
            append_execution_journal(
                "PENDING_QUARANTINED", symbol,
                direction=entry.get("direction", ""),
                status="quarantined",
                setup_rank=entry.get("setup_rank", ""),
                atr_at_signal=entry.get("atr_at_signal", ""),
                signal_bar_time=entry.get("signal_date", ""),
                reason="safety_latch_engaged",
                reason_detail=str(reason),
            )
        except Exception as e:
            print(f"[JOURNAL WARN] PENDING_QUARANTINED {symbol}: {type(e).__name__}:{e}")

    state["pending_orders"] = {}
    persisted = bool((saver or save_paper_trade_state)(state))
    if not persisted:
        print(
            "[SAFETY LATCH][CRITICAL] pending-entry quarantine could NOT be "
            "persisted; entry execution must stay blocked"
        )
    print(
        f"[SAFETY LATCH] quarantined {len(pending)} pending entr"
        f"{'y' if len(pending) == 1 else 'ies'} ({sorted(pending)}) persisted={persisted}"
    )
    return {"quarantined": sorted(pending), "persisted": persisted, "reason": str(reason)}


def queue_pending_paper_order(state, symbol, setup, signal_time, *,
                              strategy_epoch_id="",
                              strategy_epoch_since_utc="",
                              strategy_epoch_config_identity="",
                              pending_session_close_utc=""):
    """Queue a pending entry ATOMICALLY with the latch + generation state.

    P0-B: the latch check, the generation read, the pending creation and the
    durable save all happen inside ONE environment-mutation-lock critical
    section. Previously they were separate, so a latch engaged by a peer between
    the check and the write left an executable queued entry behind.

    Broker account identity is deliberately NOT required to queue - the
    environment lock is sufficient, and an engaged identity-less or foreign
    latch still blocks fail-closed via entry_block_reasons().

    STRATEGY SNAPSHOT (Stage 2A blocker 2): the epoch identity is SUPPLIED BY
    THE CALLER and frozen into the pending record here. This module is the
    persistence layer; it deliberately never reads the strategy configuration
    and never imports the config seam - it persists exactly what it was handed,
    nothing more. Omitting the snapshot yields blanks, which match no epoch
    (fail closed for readiness membership) and never inherit whatever config
    happens to be current later.
    """
    from execution import broker_guard
    with broker_guard.mutation_lock(broker_guard._safe_environment()):
        return _queue_pending_paper_order_locked(
            state, symbol, setup, signal_time,
            strategy_epoch_id=strategy_epoch_id,
            strategy_epoch_since_utc=strategy_epoch_since_utc,
            strategy_epoch_config_identity=strategy_epoch_config_identity,
            pending_session_close_utc=pending_session_close_utc,
        )


def _queue_pending_paper_order_locked(state, symbol, setup, signal_time, *,
                                      strategy_epoch_id="",
                                      strategy_epoch_since_utc="",
                                      strategy_epoch_config_identity="",
                                      pending_session_close_utc=""):
    # Never schedule a future entry while the safety latch is engaged.
    # Scheduling is a risk-increasing act even though no order reaches the
    # broker yet, because the intent persists across restarts. Re-read from
    # disk here, holding the lock - this is the authoritative check.
    from execution import safety_latch
    _latch = safety_latch.entry_block_reasons()
    if _latch:
        print(f"[ENTRY BLOCK] {symbol} pending entry NOT queued: {_latch[0]}")
        append_execution_journal(
            "PENDING_BLOCKED_LATCH", symbol,
            direction=setup.get("direction", ""), status="rejected_safety_latch",
            setup_rank=setup.get("setup_rank", ""),
            reason="safety_latch_engaged", reason_detail=_latch[0],
        )
        return False

    # Durable generation barrier: every queued entry is stamped with the token
    # current at queue time, and execution requires an exact match. A missing /
    # corrupt / unreadable barrier blocks scheduling outright (fail closed).
    from state import entry_barrier
    try:
        generation = entry_barrier.require_generation()
    except entry_barrier.GenerationUnavailable as e:
        print(f"[ENTRY BLOCK] {symbol} pending entry NOT queued: {e}")
        append_execution_journal(
            "PENDING_BLOCKED_GENERATION", symbol,
            direction=setup.get("direction", ""), status="rejected_generation_state",
            setup_rank=setup.get("setup_rank", ""),
            reason=e.status, reason_detail=e.detail,
        )
        return False

    metadata = setup.get("metadata", {}) or {}
    # Immutable strategy identity, frozen at QUEUE time from the caller-supplied
    # snapshot. A pending order can live up to max_pending_age_hours before it
    # fills; reading the epoch at fill time would stamp the trade with whatever
    # config happened to be current THEN, even though it was planned under the
    # old one. Epoch membership is fixed by the plan, never inferred later.
    epoch_id = str(strategy_epoch_id or "")
    epoch_since = str(strategy_epoch_since_utc or "")
    epoch_config_identity = str(strategy_epoch_config_identity or "")
    state["pending_orders"][symbol] = {
        "direction": setup["direction"],
        "signal_date": signal_time,
        "atr_at_signal": setup["atr"],
        "modeled_entry": setup["entry"],
        "setup_rank": setup.get("setup_rank", ""),
        # Stage 4A: persist entry-time metadata so it survives the state
        # round-trip and can be carried onto ORDER_SUBMITTED at fill time.
        "metadata": metadata,
        # P0: generation barrier stamp. Execution requires an EXACT match, so an
        # entry queued before a safety event can never fire after one.
        "entry_generation": generation,
        # ---- frozen strategy identity (descriptive; never an execution gate) --
        # strategy_epoch_since_utc is the EPOCH ACTIVATION time (when the
        # strategy identity began); strategy_epoch_queued_at_utc is when THIS
        # record was queued. They are different timestamps and must not be
        # conflated.
        "strategy_epoch_id": epoch_id,
        "strategy_epoch_since_utc": epoch_since,
        "strategy_epoch_config_identity": epoch_config_identity,
        "strategy_epoch_queued_at_utc": datetime.datetime.now(
            datetime.timezone.utc).isoformat(timespec="seconds"),
        # ---- same-session ownership --------------------------------------
        # Close instant of the regular trading session that owns this pending,
        # supplied by the caller from the authoritative broker calendar. A
        # pending may only ever fill inside THIS session; once the session
        # changes the intent is stale and is expired rather than carried
        # forward. Blank when the caller could not establish it, which the
        # fill path treats as unprovable ownership and expires fail-closed -
        # it is never back-filled from whatever session happens to be current
        # later.
        "pending_session_close_utc": str(pending_session_close_utc or ""),
    }

    # Durably persist BEFORE releasing the lock. A pending entry that exists
    # only in memory is not a queued entry: a crash would lose it, and a peer
    # process would not see it. On failure roll the in-memory entry back so no
    # executable intent survives, and never emit PENDING_QUEUED.
    if not save_paper_trade_state(state):
        state["pending_orders"].pop(symbol, None)
        print(f"[ENTRY BLOCK] {symbol} pending entry NOT queued: the paper "
              f"state could not be persisted; in-memory entry rolled back")
        append_execution_journal(
            "PENDING_QUEUE_PERSIST_FAILED", symbol,
            direction=setup.get("direction", ""), status="rejected_persist_failed",
            setup_rank=setup.get("setup_rank", ""),
            reason="paper_state_persist_failed",
            reason_detail="pending entry rolled back; not queued",
        )
        return False

    append_execution_journal(
        "PENDING_QUEUED",
        symbol,
        direction=setup["direction"],
        status="queued",
        entry=setup["entry"],
        sl=setup["sl"],
        tp=setup["tp"],
        qty=setup["position_size"],
        risk_amount=setup["risk_dollars"],
        reason=f"setup_rank={setup.get('setup_rank', '')}",
        # From the FROZEN snapshot above, never re-read from current config, so
        # PENDING_QUEUED and the eventual ORDER_SUBMITTED always agree.
        strategy_epoch_id=epoch_id,
        # Persisted here as well as in the pending record: the pending is
        # DELETED when the order fills, so without this row the frozen identity
        # would become unrecoverable the moment a trade succeeds.
        strategy_epoch_config_identity=epoch_config_identity,
        # Same reasoning for the owning session: the pending record is the only
        # other place it lives, and that record is deleted at fill or expiry.
        pending_session_close_utc=str(pending_session_close_utc or ""),
        **_metadata_journal_kwargs(metadata),
    )
    return True
