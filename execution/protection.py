"""Protection / reconciliation layer.

Extracted from stock_bot_1h.py (execution Stage 2). Owns stop/bracket
PROTECTION VERIFICATION and UNPROTECTED-POSITION RECOVERY:

  classification (pure, operate on broker order/position objects):
    get_active_protective_stop        largest live stop / stop-leg, or None
    summarize_position_protection     exposure / risk-to-stop / active-stop view
    _sum_stop_closing_qty             total live stop-side closing qty
    _sum_pending_close_market_qty     total in-flight opposite-side market close
    _classify_protection              FULLY / STOP_ONLY / UNDER / UNPROTECTED
    _existing_stop_price_from_orders  reattach level for an underprotected repair

  recovery (broker-acting):
    _verify_recovery_and_journal      re-poll, re-classify, journal the outcome
    recover_unprotected_position      attach an ATR-derived protective stop
    _poll_broker_protection           bounded re-query of position + stop orders
    _poll_position_gone               bounded re-query of "is the position gone"
    resolve_unprotected_position      UNPROTECTED -> ONE verified terminal outcome
    check_and_protect                 detect + recover (reattach / flatten)

Behavior is preserved verbatim. Every runtime dependency that remains the
bot's responsibility (broker reads/exits, journaling, the gated stop submit,
data + ATR helpers, _enum_norm/_fmt_num) is reached through a thin lazy
delegator that forwards to stock_bot_1h, so the moved bodies are unchanged and
there is no import cycle (stock_bot_1h imports this module to re-export these
functions). The protective-stop submit still routes through the bot's live
gate (execution.orders.submit_stop_loss_order), so the live switch is intact.

Protection classification (drives whether recovery runs at all):
  FULLY_PROTECTED      has both stop-side and limit-side closing orders
  STOP_ONLY_PROTECTED  has stop-side only - acceptable, log once, move on
  UNDERPROTECTED       stop covers fewer shares than the live position
  UNPROTECTED          has no stop-side - critical, run recovery

P0 SAFETY INVARIANT (UNPROTECTED branch, resolve_unprotected_position):
When this module finishes processing an open UNPROTECTED position, EXACTLY ONE
of these verified terminal outcomes holds - there is no other exit:

  1. FULLY_PROTECTED / STOP_ONLY_PROTECTED - the position still exists at the
     broker AND a re-query of the broker showed stop coverage >= position qty.
  2. FLAT_VERIFIED - a re-query of the broker showed the position is gone.
  3. CRITICAL_UNRESOLVED - neither could be verified. An explicit, persistent
     runtime safety latch (execution.safety_latch) is engaged, which blocks ALL
     subsequent new entries until an operator clears it.

An UNKNOWN classification, a raised exception, a failed stop attach, or a failed
flatten can NEVER produce a "normal success" - every one of those routes to
flatten-and-verify and, failing that, to CRITICAL_UNRESOLVED + latch. There is
no silent fallback.

Testability: the UNPROTECTED path resolves every broker/journal call through
_op(broker, name), so a test injects a fake broker object (``broker=``) and
drives the whole state machine with no network, no Alpaca SDK, no credentials,
and no writes to the real execution journal. With ``broker=None`` (production)
_op resolves to the module-level delegators below, i.e. behavior is unchanged.
"""
import time

from execution import broker_guard, safety_latch
from state import entry_barrier


def _bot():
    """Lazy handle to stock_bot_1h. Lazy import avoids a protection<->bot cycle."""
    import stock_bot_1h as _b
    return _b


# ---- thin delegators so the moved bodies stay verbatim -------------------
# (utility + broker/journal/data dependencies that remain in stock_bot_1h)
def _enum_norm(v):
    return _bot()._enum_norm(v)


def _fmt_num(v):
    return _bot()._fmt_num(v)


def get_open_position(symbol):
    return _bot().get_open_position(symbol)


def get_orders_for_protection(symbol):
    return _bot().get_orders_for_protection(symbol)


def append_execution_journal(*args, **kwargs):
    return _bot().append_execution_journal(*args, **kwargs)


def submit_stop_loss_order(*args, **kwargs):
    return _bot().submit_stop_loss_order(*args, **kwargs)


def fetch_candles(*args, **kwargs):
    return _bot().fetch_candles(*args, **kwargs)


def calculate_atr_series(*args, **kwargs):
    return _bot().calculate_atr_series(*args, **kwargs)


def _compute_sl_tp(*args, **kwargs):
    return _bot()._compute_sl_tp(*args, **kwargs)


def cancel_open_orders_for_symbol(symbol):
    return _bot().cancel_open_orders_for_symbol(symbol)


def flatten_position_for_symbol(symbol):
    return _bot().flatten_position_for_symbol(symbol)


def get_order_by_id(order_id):
    """Re-read ONE broker order. Used to revalidate before an exact cancel."""
    return _bot().get_trading_client().get_order_by_id(order_id)


def cancel_order_by_id(order_id):
    """Cancel ONE exact broker order. Never symbol-wide."""
    return _bot().get_trading_client().cancel_order_by_id(order_id)


_DEAD_ORDER_STATUSES = {"canceled", "expired", "filled", "rejected"}


# ---- dependency-injected broker port -------------------------------------
# Names the UNPROTECTED recovery path may take from an injected broker object.
# Anything the injected object does not provide falls back to the module-level
# delegator of the same name (which forwards to stock_bot_1h), so production
# behavior with broker=None is byte-for-byte what it was. Resolution happens at
# call time via globals(), so existing monkeypatching of these module
# attributes keeps working.
_BROKER_OPS = (
    "get_open_position",
    "get_orders_for_protection",
    "flatten_position_for_symbol",
    "cancel_open_orders_for_symbol",
    "submit_stop_loss_order",
    "append_execution_journal",
    "fetch_candles",
    "calculate_atr_series",
    "_compute_sl_tp",
    "get_order_by_id",
    "cancel_order_by_id",
)

# ---- broker stop capability (P0-C) ---------------------------------------
# NEVER assume the broker accepts a second stop alongside an existing one.
# The default is CAPABILITY_UNKNOWN: we try additively, and a rejection is
# classified as evidence, not as failure or success.
CAP_ADDITIVE_SUPPORTED = "ADDITIVE_STOP_SUPPORTED"
CAP_ATOMIC_REPLACE_SUPPORTED = "ATOMIC_REPLACE_SUPPORTED"
CAP_ADDITIVE_REJECTED = "ADDITIVE_STOP_REJECTED"
CAP_UNKNOWN = "CAPABILITY_UNKNOWN"
STOP_CAPABILITIES = frozenset({
    CAP_ADDITIVE_SUPPORTED, CAP_ATOMIC_REPLACE_SUPPORTED,
    CAP_ADDITIVE_REJECTED, CAP_UNKNOWN,
})


def _stop_capability(broker):
    """Declared broker stop capability. Unknown unless explicitly stated."""
    if broker is not None:
        v = getattr(broker, "STOP_CAPABILITY", None)
        if v in STOP_CAPABILITIES:
            return v
    return CAP_UNKNOWN


class _PartialPosition:
    """A position view carrying ONLY the uncovered quantity.

    submit_stop_loss_order derives the stop qty from the position it is given,
    so covering just the gap means handing it a view whose qty is the gap. Every
    other attribute is copied from the real position.
    """

    def __init__(self, position, qty):
        self.side = getattr(position, "side", None)
        self.qty = qty
        self.avg_entry_price = getattr(position, "avg_entry_price", 0)
        self.current_price = getattr(position, "current_price", 0)


def _op(broker, name):
    """Resolve one dependency: injected broker port first, module delegator otherwise."""
    if broker is not None:
        fn = getattr(broker, name, None)
        if callable(fn):
            return fn
    return globals()[name]


def _atr_period(broker):
    """ATR period for the recovery stop. Injected broker may override it."""
    if broker is not None:
        v = getattr(broker, "ATR_PERIOD", None)
        if v is not None:
            return v
    return _bot().ATR_PERIOD


# ---- verified terminal outcomes (see the P0 invariant in the docstring) ----
OUTCOME_FULLY_PROTECTED = "FULLY_PROTECTED"
OUTCOME_STOP_ONLY_PROTECTED = "STOP_ONLY_PROTECTED"
OUTCOME_FLAT_VERIFIED = "FLAT_VERIFIED"
OUTCOME_CRITICAL_UNRESOLVED = "CRITICAL_UNRESOLVED"

# Classifications that count as "the position is adequately protected".
PROTECTED_STATES = frozenset({OUTCOME_FULLY_PROTECTED, OUTCOME_STOP_ONLY_PROTECTED})
# The complete, closed set of outcomes resolve_unprotected_position may return.
TERMINAL_OUTCOMES = frozenset(
    PROTECTED_STATES | {OUTCOME_FLAT_VERIFIED, OUTCOME_CRITICAL_UNRESOLVED}
)

# recover_unprotected_position statuses that mean "the position has a stop".
# already_protected == the in-lock re-query found sufficient coverage, so no
# duplicate was submitted; that is a success, not a failure.
_ATTACH_OK_STATUSES = frozenset({
    "stop_only_attached", "fully_protected", "already_protected",
})
# flatten_position_for_symbol statuses that mean "the close was accepted".
# flatten_already_working == an equivalent close is in flight; the post-flatten
# verification still has to confirm the terminal broker state.
# Everything else (submit_failed / bad_qty / bad_side / live_blocked_* /
# exception:* / unknown) is a flatten failure.
_FLATTEN_OK_STATUSES = frozenset({
    "submitted", "no_position", "flatten_already_working",
})


def get_active_protective_stop(orders, position_qty=None):
    """Return the currently-active protective stop for the position, or None.

    Picks the active stop / stop-leg with the largest qty. Canceled,
    expired, rejected, and filled orders are excluded so a historical
    canceled stop never masquerades as the live protection.
    """
    if not orders:
        return None

    candidates = []

    for o in orders:
        status = _enum_norm(getattr(o, "status", None))
        otype = _enum_norm(
            getattr(o, "order_type", None) or getattr(o, "type", None)
        )
        # Standalone stops only count when the parent itself is alive.
        # Bracket legs are inspected separately below: a bracket parent
        # whose entry has filled is itself "filled" while the OCO TP/SL
        # legs remain active (TP=NEW, SL=HELD), so we must not gate
        # leg iteration on the parent status.
        if status not in _DEAD_ORDER_STATUSES and "stop" in otype:
            try:
                qty = float(getattr(o, "qty", 0) or 0)
            except (TypeError, ValueError):
                qty = 0.0
            sp = getattr(o, "stop_price", None)
            try:
                sp = float(sp) if sp is not None else None
            except (TypeError, ValueError):
                sp = None
            candidates.append({
                "order_id": str(getattr(o, "id", "") or ""),
                "client_order_id": str(getattr(o, "client_order_id", "") or ""),
                "side": _enum_norm(getattr(o, "side", None)),
                "qty": qty,
                "stop_price": sp,
                "status": status,
                "is_leg": False,
            })
        for leg in (getattr(o, "legs", None) or []):
            leg_status = _enum_norm(getattr(leg, "status", None))
            leg_type = _enum_norm(
                getattr(leg, "order_type", None) or getattr(leg, "type", None)
            )
            if leg_status in _DEAD_ORDER_STATUSES:
                continue
            if "stop" not in leg_type:
                continue
            try:
                qty = float(getattr(leg, "qty", 0) or 0)
            except (TypeError, ValueError):
                qty = 0.0
            sp = getattr(leg, "stop_price", None) or getattr(leg, "limit_price", None)
            try:
                sp = float(sp) if sp is not None else None
            except (TypeError, ValueError):
                sp = None
            candidates.append({
                "order_id": str(getattr(leg, "id", "") or ""),
                "client_order_id": str(getattr(leg, "client_order_id", "") or ""),
                "side": _enum_norm(getattr(leg, "side", None)),
                "qty": qty,
                "stop_price": sp,
                "status": leg_status,
                "is_leg": True,
            })

    if not candidates:
        return None

    candidates.sort(key=lambda c: c["qty"], reverse=True)
    return candidates[0]


def summarize_position_protection(symbol, position, orders):
    """Print and return separated exposure / risk-to-stop / active-stop fields.

    Replaces the conflated `legacy_risk_field` log line. `risk_to_stop` is
    only populated when an active protective stop is found; otherwise it's
    None and the caller can decide whether to flag the position.
    """
    if position is None:
        return {
            "symbol": symbol,
            "position_exposure": 0.0,
            "risk_to_stop": None,
            "stop_price": None,
            "stop_qty": None,
            "active_stop_order_id": None,
        }

    try:
        qty = abs(float(getattr(position, "qty", 0) or 0))
    except (TypeError, ValueError):
        qty = 0.0
    try:
        current_price = float(getattr(position, "current_price", 0) or 0)
    except (TypeError, ValueError):
        current_price = 0.0
    try:
        entry_price = float(getattr(position, "avg_entry_price", 0) or 0)
    except (TypeError, ValueError):
        entry_price = 0.0

    exposure = qty * current_price

    active_stop = get_active_protective_stop(orders, position_qty=qty)
    if active_stop is not None and active_stop["stop_price"] is not None and entry_price > 0:
        risk_to_stop = abs(entry_price - active_stop["stop_price"]) * min(qty, active_stop["qty"] or qty)
        stop_price = active_stop["stop_price"]
        stop_qty = active_stop["qty"]
        stop_order_id = active_stop["order_id"]
    else:
        risk_to_stop = None
        stop_price = None
        stop_qty = None
        stop_order_id = None

    if active_stop is None:
        prot_label = "MISSING"
    elif stop_qty is not None and qty > 0 and stop_qty + 1e-9 < qty:
        prot_label = f"PARTIAL stop_qty={stop_qty:.4f} < pos_qty={qty:.4f}"
    elif active_stop.get("is_leg"):
        prot_label = "OK_BRACKET"
    else:
        prot_label = "OK"

    print(
        f"[POSITION SUMMARY] {symbol} qty={qty} entry={_fmt_num(entry_price)} "
        f"current={_fmt_num(current_price)} position_exposure={exposure:.2f} "
        f"risk_to_stop={'n/a' if risk_to_stop is None else f'{risk_to_stop:.2f}'} "
        f"stop_price={_fmt_num(stop_price)} stop_qty={stop_qty if stop_qty is not None else 'n/a'} "
        f"active_stop_order_id={stop_order_id or 'n/a'} protection={prot_label}"
    )

    return {
        "symbol": symbol,
        "position_qty": qty,
        "entry_price": entry_price,
        "current_price": current_price,
        "position_exposure": exposure,
        "risk_to_stop": risk_to_stop,
        "stop_price": stop_price,
        "stop_qty": stop_qty,
        "active_stop_order_id": stop_order_id,
        "protection": prot_label,
    }


def _sum_stop_closing_qty(orders):
    """Sum qty across all active stop-side closing orders / stop legs.

    Ignores canceled, expired, rejected and filled orders. Returns a float
    so partial-share fills survive arithmetic comparison with the live
    position qty.
    """
    if not orders:
        return 0.0

    total = 0.0

    for o in orders:
        status = _enum_norm(getattr(o, "status", None))
        otype = _enum_norm(
            getattr(o, "order_type", None) or getattr(o, "type", None)
        )

        if status not in _DEAD_ORDER_STATUSES and "stop" in otype:
            try:
                total += float(getattr(o, "qty", 0) or 0)
            except (TypeError, ValueError):
                pass

        legs = getattr(o, "legs", None) or []
        for leg in legs:
            leg_status = _enum_norm(getattr(leg, "status", None))
            leg_type = _enum_norm(
                getattr(leg, "order_type", None) or getattr(leg, "type", None)
            )
            if leg_status in _DEAD_ORDER_STATUSES:
                continue
            if "stop" in leg_type:
                try:
                    total += float(getattr(leg, "qty", 0) or 0)
                except (TypeError, ValueError):
                    pass

    return float(total)


def _sum_pending_close_market_qty(orders, position_side):
    """Sum qty across active opposite-side MARKET orders that close the position.

    A pending market close (e.g. a SELL MARKET status=NEW against a long
    position) reserves the entire position qty as held_for_orders. Trying
    to attach a fresh stop in that state will be rejected by Alpaca for
    insufficient available qty. Treat the in-flight exit as protection
    intent rather than an unprotected position.

    Stop and stop-limit orders are excluded — those are stop protection,
    handled by ``_sum_stop_closing_qty``. Limit orders are excluded — a
    pending limit close is not a market exit and the standard protection
    flow handles it.
    """
    if not orders or not position_side:
        return 0.0

    pos_side = _enum_norm(position_side)
    if pos_side == "long":
        opposing = "sell"
    elif pos_side == "short":
        opposing = "buy"
    else:
        return 0.0

    total = 0.0

    for o in orders:
        status = _enum_norm(getattr(o, "status", None))
        if status in _DEAD_ORDER_STATUSES:
            continue

        otype = _enum_norm(
            getattr(o, "order_type", None) or getattr(o, "type", None)
        )
        if "stop" in otype or "limit" in otype:
            continue
        if "market" not in otype:
            continue

        side = _enum_norm(getattr(o, "side", None))
        if side != opposing:
            continue

        try:
            total += float(getattr(o, "qty", 0) or 0)
        except (TypeError, ValueError):
            pass

    return float(total)


def _classify_protection(orders, position_qty=None):
    """Return FULLY_PROTECTED | STOP_ONLY_PROTECTED | UNDERPROTECTED | UNPROTECTED.

    Quantity-aware. Stop-existence alone is no longer enough: a stop sized
    to fewer shares than the position holds (e.g. a partial fill that
    later finished filling) leaves the remainder exposed and is reported
    as UNDERPROTECTED. Caller passes ``position_qty`` so this function
    can detect that gap. Without ``position_qty`` we fall back to the old
    presence-only behavior.
    """
    has_limit = False

    if orders:
        for o in orders:
            otype = _enum_norm(
                getattr(o, "order_type", None) or getattr(o, "type", None)
            )
            status = _enum_norm(getattr(o, "status", None))

            if status not in _DEAD_ORDER_STATUSES and "limit" in otype and "stop" not in otype:
                has_limit = True

            legs = getattr(o, "legs", None) or []
            for leg in legs:
                leg_type = _enum_norm(
                    getattr(leg, "order_type", None) or getattr(leg, "type", None)
                )
                leg_status = _enum_norm(getattr(leg, "status", None))

                if leg_status in _DEAD_ORDER_STATUSES:
                    continue

                if "limit" in leg_type and "stop" not in leg_type:
                    has_limit = True

    stop_qty = _sum_stop_closing_qty(orders)

    if stop_qty <= 0:
        return "UNPROTECTED"

    # Underprotection: stop covers less than the visible position.
    # 1e-9 epsilon shields against fractional-share rounding noise.
    if (
        position_qty is not None
        and position_qty > 0
        and stop_qty + 1e-9 < float(position_qty)
    ):
        return "UNDERPROTECTED"

    if has_limit:
        return "FULLY_PROTECTED"
    return "STOP_ONLY_PROTECTED"


def _verify_recovery_and_journal(
    symbol,
    position,
    *,
    direction,
    protection_status_before,
    recovery_action_taken,
    recovery_order_id,
    reason_detail,
    max_poll_attempts=3,
    poll_sleep_seconds=1.0,
):
    """Re-classify protection after a recovery action and emit the verified
    journal event. Returns (fresh_pos, fresh_orders, status, classification).

    The pre-existing flow journaled `SAFETY_RECOVERY` based on the local
    Python success of the submit call alone, which produced a flood of
    duplicate events when Alpaca was eventually-consistent on
    get_open_orders. The verifier polls the broker up to
    `max_poll_attempts` times (with `poll_sleep_seconds` between) until
    classification reaches a decided state, then writes one of:
      SAFETY_RECOVERY_OK
      SAFETY_RECOVERY_STILL_UNPROTECTED
      SAFETY_RECOVERY_FAILED
    """
    fresh_pos = position
    fresh_orders = []
    classification = "UNKNOWN"
    polls = 0

    for attempt in range(1, max_poll_attempts + 1):
        polls = attempt
        try:
            fresh_pos = get_open_position(symbol) or position
        except Exception:
            fresh_pos = position
        try:
            fresh_orders = get_orders_for_protection(symbol)
        except Exception:
            fresh_orders = []

        try:
            pos_qty_now = abs(float(getattr(fresh_pos, "qty", 0) or 0)) if fresh_pos else 0.0
        except (TypeError, ValueError):
            pos_qty_now = 0.0

        classification = _classify_protection(fresh_orders, position_qty=pos_qty_now)

        if classification in {"FULLY_PROTECTED", "STOP_ONLY_PROTECTED"}:
            break
        if fresh_pos is None:
            # Position is gone (flatten path). Treat as decided.
            classification = classification or "NO_POSITION"
            break
        if attempt < max_poll_attempts:
            time.sleep(poll_sleep_seconds)

    # Build active-stop fields from the latest order list.
    active_stop = get_active_protective_stop(
        fresh_orders,
        position_qty=(
            abs(float(getattr(fresh_pos, "qty", 0) or 0)) if fresh_pos else 0.0
        ),
    )
    active_stop_qty = active_stop["qty"] if active_stop else ""
    active_stop_price = (
        active_stop["stop_price"] if active_stop and active_stop.get("stop_price") is not None else ""
    )
    if not recovery_order_id and active_stop:
        # If the caller didn't capture the order id (e.g. recovery via
        # ATR-derived path that returns only a status string), prefer the
        # observed active stop's id.
        recovery_order_id = active_stop.get("order_id", "") or ""

    if fresh_pos is None and recovery_action_taken.startswith("flatten"):
        status = "SAFETY_RECOVERY_OK"  # flatten succeeded; nothing left to protect
    elif classification in {"FULLY_PROTECTED", "STOP_ONLY_PROTECTED"}:
        status = "SAFETY_RECOVERY_OK"
    elif classification == "UNDERPROTECTED":
        status = "SAFETY_RECOVERY_STILL_UNPROTECTED"
    elif classification == "UNPROTECTED":
        status = "SAFETY_RECOVERY_STILL_UNPROTECTED"
    else:
        status = "SAFETY_RECOVERY_FAILED"

    try:
        position_qty_str = (
            f"{abs(float(getattr(fresh_pos, 'qty', 0) or 0)):.6f}"
            if fresh_pos is not None
            else "0"
        )
    except (TypeError, ValueError):
        position_qty_str = "0"

    try:
        append_execution_journal(
            status,
            symbol,
            direction=direction,
            status=status,
            position_qty=position_qty_str,
            active_stop_qty=active_stop_qty,
            active_stop_price=active_stop_price,
            protection_status_before=protection_status_before,
            protection_status_after=classification,
            recovery_action_taken=recovery_action_taken,
            recovery_order_id=recovery_order_id or "",
            broker_poll_attempts=polls,
            reason_detail=reason_detail,
        )
    except Exception as e:
        print(f"[JOURNAL WARN] {status} write failed: {type(e).__name__}:{e}")

    return fresh_pos, fresh_orders, status, classification


def recover_unprotected_position(symbol, position, broker=None, *, identity=None,
                                 guard=None):
    """Attach an ATR-derived protective stop. Returns:
        (status_string, order_id_or_None)
    where status is one of "stop_only_attached" / "already_protected" /
    "no_position" / "failed".

    The submit runs inside the environment-wide mutation lock together with an
    authoritative coverage re-query, so two concurrent recovery processes that
    take the lock one after the other submit AT MOST ONE stop.

    ``broker`` is the optional injected port (see _op). Default None keeps the
    production path and the existing 2-arg call sites unchanged.
    """
    if position is None:
        return "failed", None

    pos_side = _enum_norm(getattr(position, "side", ""))

    if pos_side == "long":
        direction = "BUY"
    elif pos_side == "short":
        direction = "SELL"
    else:
        return "failed", None

    try:
        entry = float(position.avg_entry_price)
    except Exception:
        return "failed", None

    candles = _op(broker, "fetch_candles")(symbol)
    atrs = _op(broker, "calculate_atr_series")(candles, _atr_period(broker))

    atr = next((v for v in reversed(atrs) if v is not None and v > 0), None)

    if atr is None:
        return "failed", None

    sl_price, _ = _op(broker, "_compute_sl_tp")(direction, entry, atr)

    def _reconcile_coverage():
        """Authoritative in-lock duplicate check for the protective stop.

        Re-queries the broker (position + protective orders) and returns
        ALREADY_PROTECTED when coverage is already sufficient, so a second
        process that acquires the lock right after the first does NOT submit a
        duplicate stop. Serialization alone would not prevent that.
        """
        try:
            fresh_pos = _op(broker, "get_open_position")(symbol)
        except Exception as e:
            # Fail closed: unverifiable broker state is not a licence to submit.
            return f"reconcile_failed:{type(e).__name__}"
        if fresh_pos is None:
            return "no_position"
        try:
            fresh_orders = _op(broker, "get_orders_for_protection")(symbol) or []
        except Exception as e:
            return f"reconcile_failed:{type(e).__name__}"
        try:
            live_qty = abs(float(getattr(fresh_pos, "qty", 0) or 0))
        except (TypeError, ValueError):
            live_qty = 0.0
        covered = _sum_stop_closing_qty(fresh_orders)
        if live_qty > 0 and covered + 1e-9 >= live_qty:
            print(f"[SAFETY] ALREADY_PROTECTED: {symbol} covered={covered} "
                  f"position_qty={live_qty}; no duplicate stop submitted")
            return "already_protected"
        return None

    # The protection episode is resolved INSIDE the lock, and only after the
    # coverage re-query has already declined to short-circuit. An unreadable
    # ledger therefore can never masquerade as "already protected": coverage is
    # decided by BROKER evidence first, and a missing episode only costs us the
    # persisted id (we fall back to a deterministic, clock-free one).
    episode_box = {}

    def _submit_stop():
        if entry_barrier.protection_episode_was_submitted(symbol, position):
            # A stop was already submitted under the stored episode, yet the
            # coverage re-query above found the position still uncovered. The
            # stored episode has no proven continuity with real protection
            # (typically its client_order_id was rejected as a duplicate), so
            # rotate it rather than replay a rejection forever.
            episode = entry_barrier.rotate_protection_episode(
                symbol, position, "coverage_insufficient_after_prior_submit"
            )
        else:
            episode = entry_barrier.protection_episode_id(symbol, position)
        if episode is None:
            print(f"[SAFETY] {symbol} episode ledger unavailable; using a "
                  f"deterministic clock-free fallback client_order_id")
        episode_box["episode_id"] = episode
        result = _op(broker, "submit_stop_loss_order")(
            symbol, position, sl_price, episode_id=episode
        )
        if episode is not None:
            entry_barrier.mark_protection_submitted(symbol, position, episode)
        return result

    submitted = broker_guard.authorized_submit(
        broker_guard.PROTECTIVE_ORDER, f"protective stop {symbol}",
        _submit_stop,
        identity=identity, reconcile=_reconcile_coverage, **(guard or {}),
    )
    episode_id = episode_box.get("episode_id")

    if submitted == "already_protected":
        return "already_protected", episode_id
    if isinstance(submitted, str) and submitted.startswith("reconcile_failed"):
        return "failed", None
    if submitted == "no_position":
        return "no_position", None

    if submitted:
        print(f"[SAFETY] STOP_ONLY_PROTECTION_ACTIVE: {symbol} sl={sl_price:.2f}")
        order_id = submitted if isinstance(submitted, str) else None
        return "stop_only_attached", order_id

    return "failed", None


def _existing_stop_price_from_orders(orders):
    """Return the stop_price of the first active stop-side order/leg, or None.

    Used when repairing an UNDERPROTECTED position: we want to reattach
    at the same level the partial stop was already at, rather than
    drifting the stop on the trader.
    """
    if not orders:
        return None

    for o in orders:
        status = _enum_norm(getattr(o, "status", None))
        otype = _enum_norm(
            getattr(o, "order_type", None) or getattr(o, "type", None)
        )
        if status not in _DEAD_ORDER_STATUSES and "stop" in otype:
            sp = getattr(o, "stop_price", None)
            try:
                if sp is not None:
                    return float(sp)
            except (TypeError, ValueError):
                pass

        legs = getattr(o, "legs", None) or []
        for leg in legs:
            leg_status = _enum_norm(getattr(leg, "status", None))
            leg_type = _enum_norm(
                getattr(leg, "order_type", None) or getattr(leg, "type", None)
            )
            if leg_status in _DEAD_ORDER_STATUSES:
                continue
            if "stop" in leg_type:
                sp = getattr(leg, "stop_price", None) or getattr(leg, "limit_price", None)
                try:
                    if sp is not None:
                        return float(sp)
                except (TypeError, ValueError):
                    pass

    return None


def _poll_broker_protection(symbol, *, broker=None, max_attempts=3,
                            sleep_seconds=1.0):
    """Bounded re-query of BOTH the position and its protective orders.

    Fail-closed reporting: anything we could not read stays explicitly UNKNOWN
    (``position_known`` / ``orders_known`` False) instead of being defaulted to
    a value that would read as "safe". A caller may only conclude "protected"
    when BOTH reads succeeded and the classification says so.
    """
    get_pos = _op(broker, "get_open_position")
    get_ords = _op(broker, "get_orders_for_protection")

    out = {
        "position": None,
        "orders": [],
        "classification": "UNKNOWN",
        "position_known": False,
        "orders_known": False,
        "position_qty": 0.0,
        "attempts": 0,
        "errors": [],
    }

    attempts = max(1, int(max_attempts))
    for attempt in range(1, attempts + 1):
        out["attempts"] = attempt
        out["position_known"] = False
        out["orders_known"] = False
        out["classification"] = "UNKNOWN"

        try:
            out["position"] = get_pos(symbol)
            out["position_known"] = True
        except Exception as e:
            out["position"] = None
            out["errors"].append(f"position:{type(e).__name__}:{e}")

        if out["position_known"] and out["position"] is None:
            # Nothing at the broker -> no protection to classify.
            out["orders"] = []
            out["orders_known"] = True
            out["position_qty"] = 0.0
            out["classification"] = "NO_POSITION"
            break

        try:
            out["orders"] = get_ords(symbol) or []
            out["orders_known"] = True
        except Exception as e:
            out["orders"] = []
            out["errors"].append(f"orders:{type(e).__name__}:{e}")

        if out["position_known"] and out["orders_known"]:
            try:
                out["position_qty"] = abs(
                    float(getattr(out["position"], "qty", 0) or 0)
                )
            except (TypeError, ValueError):
                out["position_qty"] = 0.0
            out["classification"] = _classify_protection(
                out["orders"], position_qty=out["position_qty"]
            )
            if out["classification"] in PROTECTED_STATES:
                break

        if attempt < attempts:
            time.sleep(sleep_seconds)

    return out


def _poll_position_gone(symbol, *, broker=None, max_attempts=3,
                        sleep_seconds=1.0):
    """Bounded re-query of JUST the position, after a flatten was submitted.

    ``gone`` is tri-state on purpose:
      True  - the broker confirmed no (non-zero) position remains.
      False - the broker confirmed the position is still there.
      None  - the broker could not be read; the state is UNVERIFIED. The caller
              MUST treat None exactly like False (CRITICAL_UNRESOLVED).
    """
    get_pos = _op(broker, "get_open_position")
    out = {"gone": None, "position": None, "attempts": 0, "errors": []}

    attempts = max(1, int(max_attempts))
    for attempt in range(1, attempts + 1):
        out["attempts"] = attempt
        try:
            pos = get_pos(symbol)
        except Exception as e:
            out["errors"].append(f"position:{type(e).__name__}:{e}")
            out["gone"] = None
        else:
            out["position"] = pos
            if pos is None:
                out["gone"] = True
                break
            try:
                qty = abs(float(getattr(pos, "qty", 0) or 0))
            except (TypeError, ValueError):
                qty = 0.0
            if qty <= 0:
                out["gone"] = True
                break
            out["gone"] = False

        if attempt < attempts:
            time.sleep(sleep_seconds)

    return out


def _reconcile_flatten(symbol, broker):
    """Authoritative in-lock duplicate check for the flatten.

    Returns None only when a NEW close is genuinely required:
      {"status": "no_position"}            -> already flat, nothing to submit
      {"status": "flatten_already_working"} -> an equivalent close/reduce order
                                               is already working at the broker
      {"status": "reconcile_failed:..."}   -> broker unreadable; fail closed,
                                               never reported as verified
    """
    try:
        pos = _op(broker, "get_open_position")(symbol)
    except Exception as e:
        return {"status": f"reconcile_failed:{type(e).__name__}"}
    if pos is None:
        return {"status": "no_position"}

    try:
        orders = _op(broker, "get_orders_for_protection")(symbol) or []
    except Exception as e:
        return {"status": f"reconcile_failed:{type(e).__name__}"}

    try:
        live_qty = abs(float(getattr(pos, "qty", 0) or 0))
    except (TypeError, ValueError):
        live_qty = 0.0

    # An opposite-side market close already in flight covers the position: a
    # second one would double-close (and Alpaca would reject it for held qty).
    pending_close = _sum_pending_close_market_qty(orders, getattr(pos, "side", None))
    if live_qty > 0 and pending_close + 1e-9 >= live_qty:
        print(f"[SAFETY] FLATTEN_ALREADY_WORKING: {symbol} "
              f"working_close_qty={pending_close} position_qty={live_qty}")
        return {"status": "flatten_already_working", "qty": pending_close}
    return None


def _journal(broker, event_type, symbol, **fields):
    """Journal one recovery action / terminal verification. Never raises.

    Journaling must never be able to break the safety path, and a journal
    failure must never be mistaken for a recovery failure (or vice versa).
    """
    try:
        _op(broker, "append_execution_journal")(event_type, symbol, **fields)
    except Exception as e:
        print(f"[JOURNAL WARN] {event_type} write failed: {type(e).__name__}:{e}")


def _qty_str(value):
    try:
        return f"{abs(float(value or 0)):.6f}"
    except (TypeError, ValueError):
        return "0"


def resolve_unprotected_position(
    symbol,
    position,
    orders=None,
    *,
    direction="",
    position_qty=None,
    recovered_set=None,
    broker=None,
    latch_path=None,
    identity=None,
    state=None,
    guard=None,
    repair=None,
    protection_status_before="UNPROTECTED",
    max_verify_attempts=3,
    verify_sleep_seconds=1.0,
    max_flatten_verify_attempts=3,
    flatten_verify_sleep_seconds=1.0,
):
    """Drive one UNPROTECTED position to ONE verified terminal outcome.

    Sequence (see the P0 SAFETY INVARIANT in the module docstring):

      1. Run the existing ATR-derived stop recovery (recover_unprotected_position).
      2. Re-query the broker for BOTH the position and its protective orders.
      3. Stop coverage sufficient  -> FULLY_PROTECTED / STOP_ONLY_PROTECTED.
         Position already gone     -> FLAT_VERIFIED.
      4. Otherwise (attach failed, coverage short, or the broker could not be
         read) -> flatten_position_for_symbol(symbol), then re-query the
         position with bounded retries.
      5. Position confirmed gone   -> FLAT_VERIFIED.
      6. Still there, or unverifiable -> CRITICAL_UNRESOLVED + engage the
         runtime safety latch that blocks all subsequent new entries.

    Step 3 is decided by the BROKER re-query, not by the local return value of
    the stop submit: a bracket child stop that only becomes visible after the
    submit "failed" (the documented eventual-consistency false negative in
    SAFETY_RECOVERY_AUDIT.md) is real protection, and flattening a genuinely
    protected position would be its own safety incident. The converse never
    holds - a successful-looking submit is never trusted without the re-query.

    ``recovered_set`` is the run-scoped idempotency set already threaded through
    check_and_protect. This function additionally reserves the namespaced keys
    ``recover:<symbol>`` / ``flatten:<symbol>`` in it so neither a duplicate
    recovery order nor a duplicate flatten order can be submitted for the same
    symbol within one run.

    Returns a result dict; ``result["outcome"]`` is always one of
    TERMINAL_OUTCOMES. This function submits no NEW entry orders.
    """
    result = {
        "symbol": symbol,
        # Fail-closed default: anything that does not explicitly reach a
        # verified good outcome below stays CRITICAL_UNRESOLVED.
        "outcome": OUTCOME_CRITICAL_UNRESOLVED,
        "protection_status_before": protection_status_before,
        "protection_status_after": "UNKNOWN",
        "attach_status": "",
        "recovery_action": "",
        "recovery_order_id": "",
        "flatten_called": False,
        "flatten_status": "",
        "position": position,
        "orders": list(orders or []),
        "latched": False,
        "latch": None,
        "verify_attempts": 0,
        "flatten_verify_attempts": 0,
        "detail": "",
    }

    if identity is None:
        # Best-effort: a latch stamped with no identity reads back as
        # LEGACY_UNKNOWN_IDENTITY, which still blocks. Never fatal here.
        # An INJECTED broker is the entire broker surface: if it exposes no
        # get_account we leave identity unknown rather than falling through to
        # the real Alpaca account API (which would break test hermeticity).
        reader = getattr(broker, "get_account", None) if broker is not None else None
        if broker is None or reader is not None:
            try:
                identity = broker_guard.resolve_identity(account_reader=reader)
            except Exception:
                identity = None

    try:
        _resolve_unprotected_position(
            result,
            symbol,
            position,
            direction=direction,
            position_qty=position_qty,
            recovered_set=recovered_set,
            broker=broker,
            latch_path=latch_path,
            identity=identity,
            state=state,
            guard=guard,
            repair=repair,
            protection_status_before=protection_status_before,
            max_verify_attempts=max_verify_attempts,
            verify_sleep_seconds=verify_sleep_seconds,
            max_flatten_verify_attempts=max_flatten_verify_attempts,
            flatten_verify_sleep_seconds=flatten_verify_sleep_seconds,
        )
    except Exception as e:
        # An exception anywhere in the recovery machinery is a failure to
        # verify, not a success. Fall through to the fail-closed finalizer.
        print(
            f"[CRITICAL] {symbol} protection resolution raised: "
            f"{type(e).__name__}:{e}"
        )
        result["outcome"] = OUTCOME_CRITICAL_UNRESOLVED
        result["detail"] = (
            f"{result.get('detail', '')} resolver_exception={type(e).__name__}:{e}"
        ).strip()

    if result["outcome"] not in TERMINAL_OUTCOMES:
        # Defensive: an outcome outside the closed set is itself unresolved.
        result["detail"] = (
            f"{result.get('detail', '')} "
            f"non_terminal_outcome={result['outcome']!r}"
        ).strip()
        result["outcome"] = OUTCOME_CRITICAL_UNRESOLVED

    if result["outcome"] == OUTCOME_CRITICAL_UNRESOLVED and not result["latched"]:
        # Every CRITICAL_UNRESOLVED latches, including the ones that got here
        # via an exception rather than the normal path.
        _latch_critical(result, symbol, direction, broker, latch_path, identity, state)

    return result


def _latch_critical(result, symbol, direction, broker, latch_path, identity=None,
                    state=None):
    """Engage the runtime safety latch and journal the CRITICAL_UNRESOLVED verdict.

    Also quarantines every pending entry: an entry queued BEFORE this safety
    event must never fire afterwards, including if someone deletes the latch
    file. If the quarantine cannot be persisted we say so loudly and record it
    on the result - the latch itself stays engaged regardless.
    """
    detail = result.get("detail", "") or (
        f"attach={result.get('attach_status', '')} "
        f"flatten={result.get('flatten_status', '')}"
    )
    print(
        f"[CRITICAL] {symbol} CRITICAL_UNRESOLVED: protection and flatten could "
        f"NOT be verified ({detail}); engaging runtime safety latch - all new "
        f"entries blocked"
    )
    # THE shared critical-entry-block transition (latch + generation
    # invalidation + pending quarantine + journaling). Deliberately not
    # reimplemented here - see safety_latch.critical_entry_block.
    block = safety_latch.critical_entry_block(
        symbol,
        safety_latch.REASON_CRITICAL_UNRESOLVED,
        detail,
        state=state,
        path=latch_path,
        identity=identity,
        journal=lambda e, s, **f: _journal(broker, e, s, **f),
    )
    result["latched"] = True
    result["latch"] = block
    result["critical_block"] = block
    result["generation"] = block["generation"]
    result["quarantine"] = {
        "quarantined": block["quarantined"],
        "persisted": block["quarantine_persisted"],
    }
    result["protection_status_after"] = OUTCOME_CRITICAL_UNRESOLVED

    _journal(
        broker,
        OUTCOME_CRITICAL_UNRESOLVED,
        symbol,
        direction=direction,
        status=OUTCOME_CRITICAL_UNRESOLVED,
        position_qty=_qty_str(getattr(result.get("position"), "qty", 0)),
        # Read from the result: _latch_critical is also reachable from the
        # fail-closed finalizer, which has no local classification in scope.
        protection_status_before=result.get("protection_status_before",
                                            "UNPROTECTED"),
        protection_status_after=OUTCOME_CRITICAL_UNRESOLVED,
        recovery_action_taken=result.get("recovery_action", "")
        or f"flatten:{result.get('flatten_status', '')}",
        recovery_order_id=result.get("recovery_order_id", "") or "",
        broker_poll_attempts=result.get("flatten_verify_attempts", 0)
        or result.get("verify_attempts", 0),
        reason="critical_unresolved_new_entries_latched",
        reason_detail=detail,
    )


def _resolve_unprotected_position(
    result,
    symbol,
    position,
    *,
    direction,
    position_qty,
    recovered_set,
    broker,
    latch_path,
    identity,
    state,
    guard,
    repair,
    protection_status_before,
    max_verify_attempts,
    verify_sleep_seconds,
    max_flatten_verify_attempts,
    flatten_verify_sleep_seconds,
):
    """Body of resolve_unprotected_position; mutates ``result`` in place."""
    run_guard = recovered_set if recovered_set is not None else set()
    recover_key = f"recover:{symbol}"
    flatten_key = f"flatten:{symbol}"

    if position_qty is None:
        try:
            position_qty = abs(float(getattr(position, "qty", 0) or 0))
        except (TypeError, ValueError):
            position_qty = 0.0

    # ---- 1. ATR-derived stop recovery (unchanged operation) ---------------
    recovery_order_id = None
    if recover_key in run_guard:
        attach_status = "skipped_already_attempted_this_run"
    else:
        run_guard.add(recover_key)
        try:
            if repair is not None:
                # UNDERPROTECTED: cancel the partial stop and reattach for the
                # FULL position qty. Same terminal-state engine either way.
                attach_status, recovery_order_id = repair()
            else:
                attach_status, recovery_order_id = recover_unprotected_position(
                    symbol, position, broker=broker
                )
        except Exception as e:
            attach_status = f"exception:{type(e).__name__}"
            recovery_order_id = None
            print(
                f"[CRITICAL] {symbol} protective-stop attach raised: "
                f"{type(e).__name__}:{e}"
            )

    attach_ok = attach_status in _ATTACH_OK_STATUSES
    recovery_action = (
        "atr_derived_sl" if attach_ok else f"recover_failed:{attach_status}"
    )
    result["attach_status"] = attach_status
    result["recovery_action"] = recovery_action
    result["recovery_order_id"] = recovery_order_id or ""

    _journal(
        broker,
        "SAFETY_RECOVERY_ATTEMPT",
        symbol,
        direction=direction,
        status=attach_status,
        position_qty=_qty_str(position_qty),
        protection_status_before=protection_status_before,
        recovery_action_taken=recovery_action,
        recovery_order_id=recovery_order_id or "",
        reason="unprotected_position",
        reason_detail=f"position_qty={position_qty} attach_status={attach_status}",
    )

    # ---- 2. Re-query the broker: position AND protective orders -----------
    poll = _poll_broker_protection(
        symbol,
        broker=broker,
        max_attempts=max_verify_attempts,
        sleep_seconds=verify_sleep_seconds,
    )
    result["verify_attempts"] = poll["attempts"]
    result["protection_status_after"] = poll["classification"]
    if poll["position_known"]:
        result["position"] = poll["position"]
    if poll["orders_known"]:
        result["orders"] = list(poll["orders"])

    # ---- 3a. Position already gone at the broker -> FLAT_VERIFIED ---------
    if poll["position_known"] and poll["position"] is None:
        result["outcome"] = OUTCOME_FLAT_VERIFIED
        result["protection_status_after"] = OUTCOME_FLAT_VERIFIED
        result["position"] = None
        result["orders"] = []
        result["detail"] = "position_absent_at_broker_before_flatten"
        print(f"[SAFETY] FLAT_VERIFIED: {symbol} no position at broker")
        _journal(
            broker,
            OUTCOME_FLAT_VERIFIED,
            symbol,
            direction=direction,
            status=OUTCOME_FLAT_VERIFIED,
            position_qty="0",
            protection_status_before=protection_status_before,
            protection_status_after=OUTCOME_FLAT_VERIFIED,
            recovery_action_taken=recovery_action,
            recovery_order_id=recovery_order_id or "",
            broker_poll_attempts=poll["attempts"],
            reason="unprotected_position",
            reason_detail=result["detail"],
        )
        return

    # ---- 3b. Broker-verified adequate stop coverage -> protected ----------
    if (
        poll["position_known"]
        and poll["orders_known"]
        and poll["classification"] in PROTECTED_STATES
    ):
        active_stop = get_active_protective_stop(
            poll["orders"], position_qty=poll["position_qty"]
        )
        result["outcome"] = poll["classification"]
        result["protection_status_after"] = poll["classification"]
        result["detail"] = (
            f"broker_verified stop_qty={_sum_stop_closing_qty(poll['orders'])} "
            f"position_qty={poll['position_qty']}"
        )
        if not recovery_order_id and active_stop:
            result["recovery_order_id"] = active_stop.get("order_id", "") or ""
        print(
            f"[SAFETY] {poll['classification']}: {symbol} verified at broker "
            f"after recovery (attach={attach_status})"
        )
        _journal(
            broker,
            "SAFETY_RECOVERY_OK",
            symbol,
            direction=direction,
            status="SAFETY_RECOVERY_OK",
            position_qty=_qty_str(poll["position_qty"]),
            active_stop_qty=(active_stop["qty"] if active_stop else ""),
            active_stop_price=(
                active_stop["stop_price"]
                if active_stop and active_stop.get("stop_price") is not None
                else ""
            ),
            protection_status_before=protection_status_before,
            protection_status_after=poll["classification"],
            recovery_action_taken=recovery_action,
            recovery_order_id=result["recovery_order_id"],
            broker_poll_attempts=poll["attempts"],
            reason="unprotected_position",
            reason_detail=result["detail"],
        )
        return

    # ---- 4. Could not verify protection -> flatten ------------------------
    unverified_detail = (
        f"attach={attach_status} classification={poll['classification']} "
        f"position_known={poll['position_known']} "
        f"orders_known={poll['orders_known']}"
    )
    if poll["errors"]:
        unverified_detail += f" broker_errors={'|'.join(poll['errors'][:3])}"
    print(
        f"[CRITICAL] {symbol} protection NOT verified ({unverified_detail}); "
        f"flattening"
    )

    if flatten_key in run_guard:
        flatten_status = "skipped_already_flattened_this_run"
    else:
        run_guard.add(flatten_key)
        result["flatten_called"] = True
        try:
            # EMERGENCY_FLATTEN: never latch-blocked, but held under the
            # environment-wide mutation lock together with an authoritative
            # re-query, so a second process that acquires the lock right after
            # the first does not submit a second close. A LockUnavailable lands
            # in the except below and is NEVER reported as a verified flatten.
            flatten_result = broker_guard.authorized_submit(
                broker_guard.EMERGENCY_FLATTEN, f"flatten {symbol}",
                lambda: _op(broker, "flatten_position_for_symbol")(symbol),
                identity=identity,
                reconcile=lambda: _reconcile_flatten(symbol, broker),
                **(guard or {}),
            )
        except Exception as e:
            flatten_status = f"exception:{type(e).__name__}"
            print(
                f"[CRITICAL] {symbol} flatten raised: {type(e).__name__}:{e}"
            )
        else:
            if isinstance(flatten_result, dict):
                flatten_status = str(flatten_result.get("status", "") or "unknown")
            elif flatten_result is None:
                flatten_status = "unknown"
            else:
                flatten_status = str(flatten_result)

    result["flatten_status"] = flatten_status
    result["recovery_action"] = f"flatten:{flatten_status}"

    _journal(
        broker,
        "SAFETY_FLATTEN_SUBMITTED",
        symbol,
        direction=direction,
        status=flatten_status,
        position_qty=_qty_str(position_qty),
        protection_status_before=protection_status_before,
        protection_status_after=poll["classification"],
        recovery_action_taken=f"flatten:{flatten_status}",
        recovery_order_id=recovery_order_id or "",
        broker_poll_attempts=poll["attempts"],
        reason="unprotected_position",
        reason_detail=unverified_detail,
    )

    # ---- 5. Re-query the position with bounded retries --------------------
    gone = _poll_position_gone(
        symbol,
        broker=broker,
        max_attempts=max_flatten_verify_attempts,
        sleep_seconds=flatten_verify_sleep_seconds,
    )
    result["flatten_verify_attempts"] = gone["attempts"]

    if gone["gone"] is True:
        result["outcome"] = OUTCOME_FLAT_VERIFIED
        result["protection_status_after"] = OUTCOME_FLAT_VERIFIED
        result["position"] = None
        result["orders"] = []
        result["detail"] = (
            f"flatten_verified flatten_status={flatten_status} "
            f"{unverified_detail}"
        )
        print(f"[SAFETY] FLAT_VERIFIED: {symbol} position gone after flatten")
        _journal(
            broker,
            OUTCOME_FLAT_VERIFIED,
            symbol,
            direction=direction,
            status=OUTCOME_FLAT_VERIFIED,
            position_qty="0",
            protection_status_before=protection_status_before,
            protection_status_after=OUTCOME_FLAT_VERIFIED,
            recovery_action_taken=f"flatten:{flatten_status}",
            recovery_order_id=recovery_order_id or "",
            broker_poll_attempts=gone["attempts"],
            reason="unprotected_position",
            reason_detail=result["detail"],
        )
        return

    # ---- 6. Still there, or unverifiable -> CRITICAL_UNRESOLVED + latch ---
    if gone["position"] is not None:
        result["position"] = gone["position"]
    still_present = "still_present" if gone["gone"] is False else "unverifiable"
    result["detail"] = (
        f"flatten_status={flatten_status} position={still_present} "
        f"{unverified_detail}"
    )
    if gone["errors"]:
        result["detail"] += f" flatten_verify_errors={'|'.join(gone['errors'][:3])}"
    result["outcome"] = OUTCOME_CRITICAL_UNRESOLVED
    _latch_critical(result, symbol, direction, broker, latch_path, identity, state)


def check_and_protect(symbol, position, orders, recovered_set, *, broker=None,
                      latch_path=None, state=None, guard=None):
    """Detect and recover positions whose stop coverage is missing or short.

    Hook point: called inside the prescan after position/order fetch, before
    signal evaluation. Idempotent within a single run via `recovered_set` so
    a recovery attempt is never repeated (avoids submit storms).

    Behavior by classification:
      FULLY_PROTECTED      -> silent return.
      STOP_ONLY_PROTECTED  -> log STOP_ONLY_PROTECTION_ACTIVE once, return.
                              Critical: do NOT try to add a TP. The stop
                              already holds the qty.
      UNDERPROTECTED       -> cancel partial stop, reattach for full qty;
                              flatten if reattach fails.
      UNPROTECTED          -> resolve_unprotected_position: attach an
                              ATR-derived stop, VERIFY at the broker, else
                              flatten and VERIFY, else CRITICAL_UNRESOLVED +
                              engage the runtime safety latch. Exactly one
                              verified terminal outcome; never a silent
                              fallback (see the P0 invariant in the module
                              docstring).

    ``broker`` / ``latch_path`` are test seams only: broker=None (the
    production default) resolves every broker call to the module delegators,
    and latch_path=None uses the real runtime latch file.

    Returns (position, orders) - refreshed if a recovery action ran.
    """
    if position is None:
        return position, orders

    try:
        position_qty = abs(float(position.qty))
    except (TypeError, ValueError):
        position_qty = 0.0

    # In-flight market exit short-circuit. If the full position qty is
    # already covered by a pending opposite-side MARKET close order, the
    # broker is already exiting the position and held_for_orders == qty.
    # Attempting to attach a new stop would be rejected by Alpaca for
    # insufficient qty, and canceling the market close would leave us
    # genuinely unprotected. Skip the protection cycle and let the close
    # flow finish.
    pending_close_qty = _sum_pending_close_market_qty(
        orders, getattr(position, "side", None)
    )
    if (
        position_qty > 0
        and pending_close_qty + 1e-9 >= position_qty
    ):
        if symbol not in recovered_set:
            print(
                f"[SAFETY] EXIT_ORDER_PENDING_PROTECTION_SKIPPED: {symbol} "
                f"position_qty={position_qty} pending_market_close_qty={pending_close_qty}"
            )
            recovered_set.add(symbol)
        return position, orders

    # NOTE: deliberately NOT named `state`. `state` is the caller's runtime
    # paper-state dict, which the latch/quarantine path needs intact; binding
    # the classification string to it made quarantine raise
    # AttributeError: 'str' object has no attribute 'get'.
    protection_state = _classify_protection(orders, position_qty=position_qty)

    if protection_state == "FULLY_PROTECTED":
        return position, orders

    if protection_state == "STOP_ONLY_PROTECTED":
        if symbol not in recovered_set:
            print(f"[SAFETY] STOP_ONLY_PROTECTION_ACTIVE: {symbol}")
            recovered_set.add(symbol)
        return position, orders

    side_norm = _enum_norm(getattr(position, "side", ""))
    direction = "BUY" if side_norm == "long" else (
        "SELL" if side_norm == "short" else ""
    )

    if symbol in recovered_set:
        return position, orders
    recovered_set.add(symbol)

    repair = None
    if protection_state == "UNDERPROTECTED":
        stop_qty = _sum_stop_closing_qty(orders)
        print(
            f"[SAFETY] UNDERPROTECTED POSITION DETECTED: {symbol} "
            f"position_qty={position_qty} stop_qty={stop_qty}"
        )
        # UNDERPROTECTED runs through the SAME verified terminal-state engine as
        # UNPROTECTED (see the P0 invariant); only the minimum safe repair
        # differs. The legacy path could finish
        # SAFETY_RECOVERY_STILL_UNPROTECTED with the position still open and no
        # latch - i.e. fail-open. It no longer exists.
        repair = _underprotected_repair(symbol, position, orders, broker=broker,
                                        identity=None, guard=guard)
        # NOTE: the repair no longer cancels anything up front. It reconciles
        # and mutates inside the environment lock and only ever ADDS coverage
        # before verification - see repair_underprotected_position.
    else:
        print(f"[SAFETY] UNPROTECTED POSITION DETECTED: {symbol}")

    # The position must not be left in an unverified state. This returns exactly
    # one of FULLY_PROTECTED / STOP_ONLY_PROTECTED / FLAT_VERIFIED /
    # CRITICAL_UNRESOLVED, journals every action and the terminal verdict, and
    # on CRITICAL_UNRESOLVED engages the latch, advances the entry generation,
    # and quarantines the pending entries in ``state`` (the runtime dict).
    outcome = resolve_unprotected_position(
        symbol,
        position,
        orders,
        direction=direction,
        position_qty=position_qty,
        recovered_set=recovered_set,
        broker=broker,
        latch_path=latch_path,
        state=state,
        guard=guard,
        repair=repair,
        protection_status_before=protection_state,
    )
    return outcome["position"], outcome["orders"]


def _atr_stop_price(symbol, position, broker):
    """ATR-derived protective stop level, or None. No broker mutation."""
    side = _enum_norm(getattr(position, "side", ""))
    direction = "BUY" if side == "long" else ("SELL" if side == "short" else "")
    if not direction:
        return None
    try:
        entry = float(position.avg_entry_price)
    except Exception:
        return None
    try:
        candles = _op(broker, "fetch_candles")(symbol)
        atrs = _op(broker, "calculate_atr_series")(candles, _atr_period(broker))
    except Exception:
        return None
    atr = next((v for v in reversed(atrs or []) if v is not None and v > 0), None)
    if atr is None:
        return None
    try:
        sl_price, _tp = _op(broker, "_compute_sl_tp")(direction, entry, atr)
    except Exception:
        return None
    return sl_price


def _live_stop_orders(orders):
    """(order_id, qty, stop_price) for every ACTIVE stop-side order/leg."""
    out = []
    for o in orders or []:
        status = _enum_norm(getattr(o, "status", None))
        otype = _enum_norm(getattr(o, "order_type", None) or getattr(o, "type", None))
        if status in _DEAD_ORDER_STATUSES or "stop" not in otype:
            continue
        try:
            qty = float(getattr(o, "qty", 0) or 0)
        except (TypeError, ValueError):
            qty = 0.0
        try:
            sp = getattr(o, "stop_price", None)
            sp = float(sp) if sp is not None else None
        except (TypeError, ValueError):
            sp = None
        out.append((str(getattr(o, "id", "") or ""), qty, sp))
    return out


def _cancel_exact_stale_orders(symbol, targets, broker):
    """Cancel ONLY the exact revalidated order ids in ``targets``.

    Each order is RE-READ immediately before its cancel and must still look
    like the order reconciliation identified (same id, same qty, still alive).
    Anything that changed is left alone and reported, so a concurrent process's
    fresh protection can never be destroyed by our stale view. Symbol-wide
    cancellation is deliberately never used on this path, so take-profit and
    unrelated exit orders are untouched.
    """
    canceled, refused = [], []
    for order_id, expected_qty in targets:
        if not order_id:
            refused.append((order_id, "no_order_id"))
            continue
        try:
            live = _op(broker, "get_order_by_id")(order_id)
        except Exception as e:
            refused.append((order_id, f"reread_failed:{type(e).__name__}"))
            continue
        if live is None:
            refused.append((order_id, "vanished"))
            continue
        status = _enum_norm(getattr(live, "status", None))
        try:
            live_qty = float(getattr(live, "qty", 0) or 0)
        except (TypeError, ValueError):
            live_qty = -1.0
        if status in _DEAD_ORDER_STATUSES:
            refused.append((order_id, f"already_{status}"))
            continue
        if abs(live_qty - float(expected_qty)) > 1e-9:
            refused.append((order_id, f"changed_qty:{live_qty}!={expected_qty}"))
            continue
        try:
            _op(broker, "cancel_order_by_id")(order_id)
            canceled.append(order_id)
        except Exception as e:
            refused.append((order_id, f"cancel_failed:{type(e).__name__}"))
    if refused:
        print(f"[SAFETY] {symbol} exact-cancel refused for {refused}")
    return canceled, refused


def repair_underprotected_position(symbol, position, orders, *, broker=None,
                                   identity=None, guard=None):
    """Coverage-preserving UNDERPROTECTED repair. Returns (status, order_id).

    P0-C invariant: effective broker-side stop coverage is NEVER intentionally
    reduced before replacement coverage is verified. The whole reconcile-and-
    mutate sequence runs inside the environment-wide broker-mutation lock, so a
    concurrent process cannot have its fresh protection cancelled by our stale
    view.

    Sequence, all under the lock:
      1-2. re-query the position and its protective orders,
      3-4. classify each live stop and compute effective coverage,
      5.   coverage already sufficient -> return protected, NO cancel, NO submit,
      6.   otherwise submit a stop for ONLY the uncovered quantity, adding to -
           never replacing - existing coverage,
      7.   re-query and recompute total coverage,
      8.   only once full coverage is broker-verified, cancel strictly redundant
           stops by exact revalidated id,
      9.   re-query again and confirm coverage survived the cleanup,
      10.  if additive protection is impossible: atomic replace when the broker
           declares it, else reduce only the uncovered exposure, else flatten,
      11.  anything unverifiable -> "failed", which routes the caller to
           flatten-and-verify and ultimately CRITICAL_UNRESOLVED.
    """
    env = (identity or {}).get("environment") or broker_guard._safe_environment()
    with broker_guard.mutation_lock(env):
        return _repair_underprotected_locked(
            symbol, position, orders, broker=broker, identity=identity, guard=guard
        )


def _repair_underprotected_locked(symbol, position, orders, *, broker, identity,
                                  guard):
    def _snapshot():
        """(position, orders, qty, coverage) or None when unreadable."""
        try:
            pos = _op(broker, "get_open_position")(symbol)
        except Exception as e:
            print(f"[CRITICAL] {symbol} repair position read failed: "
                  f"{type(e).__name__}:{e}")
            return None
        if pos is None:
            return (None, [], 0.0, 0.0)
        try:
            live_orders = _op(broker, "get_orders_for_protection")(symbol) or []
        except Exception as e:
            print(f"[CRITICAL] {symbol} repair order read failed: "
                  f"{type(e).__name__}:{e}")
            return None
        try:
            qty = abs(float(getattr(pos, "qty", 0) or 0))
        except (TypeError, ValueError):
            qty = 0.0
        return (pos, live_orders, qty, _sum_stop_closing_qty(live_orders))

    snap = _snapshot()
    if snap is None:
        return "failed", None                      # unreadable -> never cancel
    pos, live_orders, qty, coverage = snap
    if pos is None:
        return "no_position", None
    if qty <= 0:
        return "no_position", None

    # 5. already sufficient -> nothing to do. No cancel, no submit.
    if coverage + 1e-9 >= qty:
        print(f"[SAFETY] ALREADY_PROTECTED: {symbol} coverage={coverage} qty={qty}; "
              f"repair made no broker change")
        return "already_protected", None

    uncovered = qty - coverage
    capability = _stop_capability(broker)
    sl_price = (_existing_stop_price_from_orders(live_orders)
                or _atr_stop_price(symbol, pos, broker))
    if not sl_price or sl_price <= 0:
        print(f"[CRITICAL] {symbol} no usable stop level for the repair")
        return "failed", None

    print(f"[SAFETY] UNDERPROTECTED REPAIR {symbol} qty={qty} covered={coverage} "
          f"uncovered={uncovered} capability={capability}")

    # 6. ADDITIVE first - existing coverage is never touched here.
    order_id = None
    if capability in (CAP_ADDITIVE_SUPPORTED, CAP_UNKNOWN):
        try:
            submitted = _op(broker, "submit_stop_loss_order")(
                symbol, _PartialPosition(pos, uncovered), sl_price
            )
            if not submitted:
                capability = CAP_ADDITIVE_REJECTED
            elif isinstance(submitted, str):
                order_id = submitted
        except Exception as e:
            print(f"[SAFETY] {symbol} additive stop rejected: {type(e).__name__}:{e}")
            capability = CAP_ADDITIVE_REJECTED

    # 7. re-query and recompute total coverage.
    snap = _snapshot()
    if snap is None:
        return "failed", None
    pos, live_orders, qty, coverage = snap
    if pos is None:
        return "no_position", None

    if coverage + 1e-9 >= qty:
        # 8. Full coverage verified -> now, and only now, clean up strictly
        # redundant stops by exact id. A stop is redundant only if coverage
        # WITHOUT it still covers the position.
        stale = [(oid, q) for oid, q, _sp in _live_stop_orders(live_orders)
                 if q > 0 and (coverage - q) + 1e-9 >= qty]
        if stale:
            _cancel_exact_stale_orders(symbol, stale, broker)
            # 9. verify coverage survived the cleanup.
            snap = _snapshot()
            if snap is None:
                return "failed", None
            pos, live_orders, qty, coverage = snap
            if pos is None:
                return "no_position", None
            if coverage + 1e-9 < qty:
                print(f"[CRITICAL] {symbol} coverage dropped after cleanup "
                      f"({coverage} < {qty}); routing to flatten")
                return "failed", None
        return "stop_only_attached", order_id

    # 10. Additive protection did not achieve full coverage.
    if capability == CAP_ATOMIC_REPLACE_SUPPORTED:
        replace = getattr(broker, "replace_stop_order", None) if broker else None
        existing = _live_stop_orders(live_orders)
        if callable(replace) and existing:
            try:
                replace(existing[0][0], qty, sl_price)
            except Exception as e:
                print(f"[SAFETY] {symbol} atomic replace raised: "
                      f"{type(e).__name__}:{e}")
            snap = _snapshot()
            if snap is None:
                return "failed", None
            pos, live_orders, qty, coverage = snap
            if pos is None:
                return "no_position", None
            # The broker re-query is the ONLY proof; a returned handle is not.
            if coverage + 1e-9 >= qty:
                return "stop_only_attached", None
            print(f"[CRITICAL] {symbol} atomic replace left coverage {coverage} "
                  f"< {qty}")
            return "failed", None

    # Reduce ONLY the uncovered exposure, preserving the protected part.
    reduce_fn = getattr(broker, "reduce_position_for_symbol", None) if broker else None
    if callable(reduce_fn):
        try:
            reduce_fn(symbol, qty - coverage)
        except Exception as e:
            print(f"[SAFETY] {symbol} partial reduce raised: {type(e).__name__}:{e}")
        snap = _snapshot()
        if snap is None:
            return "failed", None
        pos, live_orders, qty, coverage = snap
        if pos is None:
            return "no_position", None
        if coverage + 1e-9 >= qty:
            print(f"[SAFETY] {symbol} uncovered exposure reduced; remaining "
                  f"qty={qty} fully covered={coverage}")
            return "already_protected", None
        print(f"[CRITICAL] {symbol} partial reduce unverified "
              f"(qty={qty} coverage={coverage}); routing to flatten")

    # Smallest safe action left: hand back to the caller's flatten-and-verify.
    return "failed", None


def _underprotected_repair(symbol, position, orders, *, broker=None,
                           identity=None, guard=None):
    """Zero-arg adapter with the recover_unprotected_position contract."""
    def _repair():
        return repair_underprotected_position(
            symbol, position, orders, broker=broker, identity=identity, guard=guard
        )
    return _repair
