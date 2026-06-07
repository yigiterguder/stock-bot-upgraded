"""Pure classifier for the final per-symbol decision written to latest_signal.

The bot's hot loop computes many intermediate facts (a setup preview, a free
text ``queue_skip_reason``, whether a pending order now exists, whether an
order was submitted this run). This module turns those facts into a single,
honest ``execution_status`` plus ``block_reason`` so latest_signal reflects the
REAL final decision rather than the optimistic "PENDING_NEXT_OPEN" preview.

Hard invariant (spec item 2): a QUEUED/SUBMITTED status is returned ONLY when a
real pending order exists in state["pending_orders"] (``pending_exists``) or an
order was actually submitted this run (``order_submitted``). No other path can
produce a queued/pending status.

Pure and broker-free: unit-testable without Alpaca or the loop.
"""
from __future__ import annotations

import datetime

# ---- execution_status values --------------------------------------------
NO_SETUP = "NO_SETUP"
SIGNAL_ONLY_B_TIER_DISABLED = "SIGNAL_ONLY_B_TIER_DISABLED"
# Symbol is on the config watch list: evaluated/logged, NEVER entered. A
# BUY/SELL signal_status may still be shown, but execution stays blocked.
WATCH_ONLY_BLOCKED = "WATCH_ONLY_BLOCKED"
# The signal artifact's timestamp is missing / null / malformed / too old, so
# we cannot trust it reflects the current bar -> fail closed, never executable.
STALE_UNKNOWN_BLOCKED = "STALE_UNKNOWN_BLOCKED"
BLOCKED_MARKET_CLOSED = "BLOCKED_MARKET_CLOSED"
BLOCKED_SESSION = "BLOCKED_SESSION"
BLOCKED_STALE_DATA = "BLOCKED_STALE_DATA"
BLOCKED_COOLDOWN = "BLOCKED_COOLDOWN"
BLOCKED_EXISTING_POSITION = "BLOCKED_EXISTING_POSITION"
BLOCKED_EXISTING_ORDER = "BLOCKED_EXISTING_ORDER"
BLOCKED_PORTFOLIO_CAP = "BLOCKED_PORTFOLIO_CAP"
BLOCKED_EXPOSURE_CAP = "BLOCKED_EXPOSURE_CAP"
BLOCKED_DIRTY_ACCOUNT = "BLOCKED_DIRTY_ACCOUNT"
BLOCKED_BUYING_POWER = "BLOCKED_BUYING_POWER"
BLOCKED_SETUP_GATE = "BLOCKED_SETUP_GATE"
BLOCKED_OTHER = "BLOCKED_OTHER"
QUEUED_NEXT_OPEN = "QUEUED_NEXT_OPEN"
SUBMITTED = "SUBMITTED"

# A status that implies a live/queued intent. latest_signal must only ever
# carry one of these when a real pending/submitted order backs it.
QUEUED_STATUSES = frozenset({QUEUED_NEXT_OPEN, SUBMITTED})

# The ONLY execution_status values that represent a real, executable order
# intent. Everything else (NO_SETUP, every BLOCKED_*, SIGNAL_ONLY_*,
# WATCH_ONLY_BLOCKED, STALE_UNKNOWN_BLOCKED) is non-executable. A raw BUY/SELL
# signal_status is NOT in here on purpose: a signal alone never implies a trade.
EXECUTABLE_STATUSES = frozenset({QUEUED_NEXT_OPEN, SUBMITTED})

# Every latest_signal_*.json artifact must carry these keys so a consumer never
# has to guess (and so a stale/partial file fails closed rather than looking
# executable). Enforced by the writer (state/latest_signal.py) and asserted by
# verify_report_signal_consistency.py.
LATEST_SIGNAL_REQUIRED_FIELDS = (
    "timestamp", "symbol", "signal_status", "setup_rank", "execution_status",
    "block_reason", "config_mode", "go_live", "b_tier_trade_enabled", "is_stale",
)

# A latest_signal whose timestamp is older than this is treated as stale (the
# bar it described is no longer current) and blocked. The live writer always
# stamps "now", so its own file is fresh; this guards CONSUMERS reading an old
# file, e.g. after the bot has been down.
DEFAULT_LATEST_SIGNAL_MAX_AGE_HOURS = 6


def signal_timestamp_is_stale(timestamp, *, now=None,
                              max_age_hours=DEFAULT_LATEST_SIGNAL_MAX_AGE_HOURS):
    """Pure, FAIL-CLOSED staleness check for a latest_signal timestamp.

    Returns True (stale) when the timestamp is missing / None / blank / not a
    string / unparseable / older than ``max_age_hours``. Handles both tz-aware
    and tz-naive ISO strings (the live writer emits naive local time). When in
    doubt, returns True so the caller blocks rather than trusts.
    """
    if not isinstance(timestamp, str) or not timestamp.strip():
        return True
    try:
        ts = datetime.datetime.fromisoformat(timestamp.strip())
    except (ValueError, TypeError):
        return True

    ref = now if now is not None else datetime.datetime.now()
    # Normalize both sides to the same awareness so subtraction can't raise.
    if ts.tzinfo is not None:
        ts = ts.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    if isinstance(ref, datetime.datetime) and ref.tzinfo is not None:
        ref = ref.astimezone(datetime.timezone.utc).replace(tzinfo=None)

    age_seconds = (ref - ts).total_seconds()
    return age_seconds > max_age_hours * 3600.0


def resolve_latest_signal_status(payload, *, now=None,
                                 max_age_hours=DEFAULT_LATEST_SIGNAL_MAX_AGE_HOURS):
    """Pure, FAIL-CLOSED resolver applied when READING a latest_signal payload.

    Returns ``(effective_execution_status, is_stale, executable)``:

      - timestamp missing/null/malformed/old -> (STALE_UNKNOWN_BLOCKED, True, False)
      - execution_status missing/empty/non-str -> (STALE_UNKNOWN_BLOCKED, is_stale, False)
        (we cannot confirm the decision, so we never call it executable)
      - otherwise -> (execution_status, is_stale, execution_status in EXECUTABLE_STATUSES)

    A BUY/SELL signal_status alone can never make ``executable`` True.
    """
    if not isinstance(payload, dict):
        return STALE_UNKNOWN_BLOCKED, True, False

    is_stale = signal_timestamp_is_stale(
        payload.get("timestamp"), now=now, max_age_hours=max_age_hours)
    if is_stale:
        return STALE_UNKNOWN_BLOCKED, True, False

    raw_exec = payload.get("execution_status")
    if not isinstance(raw_exec, str) or not raw_exec.strip():
        # Missing/blank execution_status -> fail closed (never executable).
        return STALE_UNKNOWN_BLOCKED, is_stale, False

    return raw_exec, is_stale, raw_exec in EXECUTABLE_STATUSES

# Ordered (prefix, status) mapping from the loop's free-text queue_skip_reason
# to a structured code. First match wins; checked against a lowercased reason.
# Mirrors the branch order in the hot loop so the code matches the real cause.
_REASON_MAP = (
    ("b-tier", SIGNAL_ONLY_B_TIER_DISABLED),
    ("market closed", BLOCKED_MARKET_CLOSED),
    ("no current-session", BLOCKED_SESSION),
    ("session", BLOCKED_SESSION),
    ("not valid", BLOCKED_STALE_DATA),
    ("not entry-safe", BLOCKED_STALE_DATA),
    ("stale", BLOCKED_STALE_DATA),
    ("already pending", QUEUED_NEXT_OPEN),
    ("position open", BLOCKED_EXISTING_POSITION),
    ("order working", BLOCKED_EXISTING_ORDER),
    ("cleanup mode", BLOCKED_DIRTY_ACCOUNT),
    ("dirty", BLOCKED_DIRTY_ACCOUNT),
    ("portfolio cap", BLOCKED_PORTFOLIO_CAP),
    ("exposure cap", BLOCKED_EXPOSURE_CAP),
    ("cooldown", BLOCKED_COOLDOWN),
    ("buying power", BLOCKED_BUYING_POWER),
    ("reset_ok", BLOCKED_SETUP_GATE),
    ("already submitted", BLOCKED_SETUP_GATE),
)


def finalize_status(execution_status, *, pending_exists, setup_present, block_reason=""):
    """Single chokepoint applied by BOTH artifact writers (latest_signal JSON
    and signals CSV) so they can never disagree on the final status.

    - None execution_status -> NO_SETUP (no setup) / BLOCKED_OTHER (otherwise).
    - QUEUED_NEXT_OPEN without a real backing pending order -> downgraded to
      BLOCKED_OTHER (the hard "never falsely queued" invariant, spec item 4).
      SUBMITTED is left intact (the pending was consumed at submission).
    Returns (status, block_reason).
    """
    eff = execution_status
    if eff is None:
        eff = NO_SETUP if not setup_present else BLOCKED_OTHER
    if eff == QUEUED_NEXT_OPEN and not pending_exists:
        eff = BLOCKED_OTHER
        block_reason = block_reason or "queued status without backing pending order (downgraded)"
    return eff, (block_reason or "")


def classify_execution_status(*, setup_present, order_submitted, pending_exists,
                              queue_skip_reason):
    """Return (execution_status, block_reason).

    Precedence (highest first):
      1. order_submitted      -> SUBMITTED
      2. pending_exists       -> QUEUED_NEXT_OPEN
      3. not setup_present    -> NO_SETUP
      4. map queue_skip_reason -> BLOCKED_* / SIGNAL_ONLY_B_TIER_DISABLED

    block_reason is "" for the non-blocked outcomes and otherwise carries the
    original human-readable reason for the report.
    """
    if order_submitted:
        return SUBMITTED, ""
    if pending_exists:
        return QUEUED_NEXT_OPEN, ""
    if not setup_present:
        return NO_SETUP, ""

    reason = (queue_skip_reason or "").strip()
    low = reason.lower()
    for needle, status in _REASON_MAP:
        if needle in low:
            # "already pending" maps to QUEUED only if a pending truly exists;
            # otherwise it is a stale reason string -> treat as OTHER (fail
            # honest, never fabricate a queue).
            if status in QUEUED_STATUSES and not pending_exists:
                return BLOCKED_OTHER, reason or "not queued"
            return status, ("" if status in QUEUED_STATUSES else reason)
    return BLOCKED_OTHER, reason or "not queued"
