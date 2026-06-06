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

# ---- execution_status values --------------------------------------------
NO_SETUP = "NO_SETUP"
SIGNAL_ONLY_B_TIER_DISABLED = "SIGNAL_ONLY_B_TIER_DISABLED"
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
