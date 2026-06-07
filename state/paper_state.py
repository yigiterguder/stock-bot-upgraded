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
    except Exception as e:
        print(f"[DATA] paper_state_write_failed error={type(e).__name__}:{e}")
        try:
            os.remove(tmp)
        except OSError:
            pass


def queue_pending_paper_order(state, symbol, setup, signal_time):
    metadata = setup.get("metadata", {}) or {}
    state["pending_orders"][symbol] = {
        "direction": setup["direction"],
        "signal_date": signal_time,
        "atr_at_signal": setup["atr"],
        "modeled_entry": setup["entry"],
        "setup_rank": setup.get("setup_rank", ""),
        # Stage 4A: persist entry-time metadata so it survives the state
        # round-trip and can be carried onto ORDER_SUBMITTED at fill time.
        "metadata": metadata,
    }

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
        **_metadata_journal_kwargs(metadata),
    )
