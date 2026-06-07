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
"""
import time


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


_DEAD_ORDER_STATUSES = {"canceled", "expired", "filled", "rejected"}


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


def recover_unprotected_position(symbol, position):
    """Attach an ATR-derived protective stop. Returns:
        (status_string, order_id_or_None)
    where status is one of "stop_only_attached" / "failed".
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

    candles = fetch_candles(symbol)
    atrs = calculate_atr_series(candles, _bot().ATR_PERIOD)

    atr = next((v for v in reversed(atrs) if v is not None and v > 0), None)

    if atr is None:
        return "failed", None

    sl_price, _ = _compute_sl_tp(direction, entry, atr)

    submitted = submit_stop_loss_order(symbol, position, sl_price)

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


def check_and_protect(symbol, position, orders, recovered_set):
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
      UNPROTECTED          -> run recovery (STOP attach -> flatten).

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

    state = _classify_protection(orders, position_qty=position_qty)

    if state == "FULLY_PROTECTED":
        return position, orders

    if state == "STOP_ONLY_PROTECTED":
        if symbol not in recovered_set:
            print(f"[SAFETY] STOP_ONLY_PROTECTION_ACTIVE: {symbol}")
            recovered_set.add(symbol)
        return position, orders

    side_norm = _enum_norm(getattr(position, "side", ""))
    direction = "BUY" if side_norm == "long" else (
        "SELL" if side_norm == "short" else ""
    )

    if state == "UNDERPROTECTED":
        if symbol in recovered_set:
            return position, orders
        recovered_set.add(symbol)

        stop_qty = _sum_stop_closing_qty(orders)
        print(
            f"[SAFETY] UNDERPROTECTED POSITION DETECTED: {symbol} "
            f"position_qty={position_qty} stop_qty={stop_qty}"
        )

        existing_sl = _existing_stop_price_from_orders(orders)
        cancel_open_orders_for_symbol(symbol)

        try:
            fresh_pos = get_open_position(symbol) or position
        except Exception:
            fresh_pos = position

        recovery_order_id = None
        if existing_sl is not None and existing_sl > 0:
            action = "reattach_existing_sl"
            submitted = submit_stop_loss_order(symbol, fresh_pos, existing_sl)
            recovery_order_id = submitted if isinstance(submitted, str) else None
            ok = bool(submitted)
        else:
            action = "atr_derived_sl"
            recover_status, recovery_order_id = recover_unprotected_position(
                symbol, fresh_pos
            )
            ok = recover_status in {"stop_only_attached", "fully_protected"}

        if not ok:
            print(f"[CRITICAL] {symbol} underprotected reattach failed; flattening")
            try:
                flatten_result = flatten_position_for_symbol(symbol)
                flatten_status = (
                    str(flatten_result.get("status", ""))
                    if isinstance(flatten_result, dict)
                    else "unknown"
                )
            except Exception as e:
                print(f"[CRITICAL] {symbol} flatten raised: {type(e).__name__}:{e}")
                flatten_status = f"exception:{type(e).__name__}"
            action = f"flatten:{flatten_status}"

        fresh_pos, fresh_orders, _status, _classification = _verify_recovery_and_journal(
            symbol,
            position,
            direction=direction,
            protection_status_before="UNDERPROTECTED",
            recovery_action_taken=action,
            recovery_order_id=recovery_order_id,
            reason_detail=f"position_qty={position_qty} stop_qty_before={stop_qty}",
        )
        return fresh_pos, fresh_orders

    # state == "UNPROTECTED"
    if symbol in recovered_set:
        return position, orders

    print(f"[SAFETY] UNPROTECTED POSITION DETECTED: {symbol}")
    recovered_set.add(symbol)

    recover_status, recovery_order_id = recover_unprotected_position(symbol, position)
    action = (
        "atr_derived_sl"
        if recover_status in {"stop_only_attached", "fully_protected"}
        else f"recover_failed:{recover_status}"
    )

    fresh_pos, fresh_orders, _status, _classification = _verify_recovery_and_journal(
        symbol,
        position,
        direction=direction,
        protection_status_before="UNPROTECTED",
        recovery_action_taken=action,
        recovery_order_id=recovery_order_id,
        reason_detail=f"position_qty={position_qty}",
    )
    return fresh_pos, fresh_orders
