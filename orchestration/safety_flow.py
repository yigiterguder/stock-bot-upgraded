"""Per-symbol SAFETY-flow helpers (orchestration layer).

Extracted from stock_bot_1h.py (decomposition Task 9). Owns the two run-loop
safety/management helpers invoked once per managed symbol BEFORE signal
evaluation:

  apply_recent_safety_stop_cooldown  if a safety_sl_* stop just filled, block
                                     immediate re-entry (cooldown + reset flags)
  manage_stop_only_take_profit       enforce a take-profit for legacy STOP-ONLY
                                     positions by polling price and flattening

Behavior is preserved verbatim. These helpers only coordinate already-existing
broker/journal helpers that remain owned by stock_bot_1h; every such dependency
(and the COOLDOWN_BARS_AFTER_LOSS constant + the OrderSide enum) is bound from a
thin lazy bot handle at the top of each function so the bodies stay identical
and any monkeypatching is honored. This module submits no NEW entry orders (TP
exits route through the existing cancel/flatten helpers and the live gate is
unchanged), never imports the Alpaca SDK at module load, and is credential-free
on import.
"""
import time


def _bot():
    """Lazy handle to stock_bot_1h for the broker/journal helpers, the
    COOLDOWN_BARS_AFTER_LOSS constant, and the OrderSide enum. Lazy import avoids
    an orchestration<->bot cycle and keeps this module credential-free."""
    import stock_bot_1h as _b
    return _b


def apply_recent_safety_stop_cooldown(state, symbol, lookback_limit=20):
    """
    If a safety_sl_* order was filled, block immediate re-entry on that symbol.
    This prevents: stop-loss hit -> bot instantly queues same symbol again.
    """
    _b = _bot()
    get_recent_closed_orders = _b.get_recent_closed_orders
    _order_sort_key = _b._order_sort_key
    _enum_norm = _b._enum_norm
    COOLDOWN_BARS_AFTER_LOSS = _b.COOLDOWN_BARS_AFTER_LOSS
    try:
        orders = get_recent_closed_orders(symbol, limit=lookback_limit)
    except Exception:
        return False

    for o in sorted(orders, key=_order_sort_key, reverse=True):
        client_id = str(getattr(o, "client_order_id", "") or "")
        status = _enum_norm(getattr(o, "status", None))
        oid = str(getattr(o, "id", "") or "")

        if not client_id.startswith(f"safety_sl_{symbol}_"):
            continue
        if status != "filled":
            continue
        if state["last_safety_stop_order_id"].get(symbol) == oid:
            return False

        side = _enum_norm(getattr(o, "side", None))

        state["cooldown_remaining"][symbol] = COOLDOWN_BARS_AFTER_LOSS

        # safety_sl SELL closes long => block next BUY until reset
        if side == "sell":
            state["buy_reset"][symbol] = False
        # safety_sl BUY closes short => block next SELL until reset
        elif side == "buy":
            state["sell_reset"][symbol] = False

        if symbol in state["pending_orders"]:
            del state["pending_orders"][symbol]

        state["last_safety_stop_order_id"][symbol] = oid

        print(
            f"[SAFETY STOP COOLDOWN] {symbol} safety stop filled; "
            f"cooldown={COOLDOWN_BARS_AFTER_LOSS}, pending cleared"
        )
        return True

    return False


def manage_stop_only_take_profit(symbol, position, orders, state=None):
    """If a position has only a STOP (no TP), manually handle TP.

    Backtest-vs-live note: backtests simulate SL/TP exits at signal time.
    Live/paper enters at market then attaches a stop-only protection;
    take-profit for those stop-only positions is enforced here by polling
    current price against the at-signal target and flattening when reached.

    Target source priority:
      1. `state["active_tp_price"][symbol]` - the TP computed at signal
         time and persisted on ORDER_SUBMITTED. This matches what the
         journal recorded as `tp` and what the user expects to see honored.
      2. Fallback `avg_entry_price ± 2 * |avg_entry - stop_price|`. Used
         only for positions opened before this code shipped, where the
         persisted TP is missing.

    Safety: if the US market is closed when TP triggers, do NOT cancel the
    stop and do NOT submit the flatten. A market order placed while closed
    sits NEW until the next open, leaving the position unprotected in the
    meantime. Defer the TP exit and keep the existing stop active instead.

    On a confirmed close-out, the persisted TP is cleared so a fresh
    entry on the same symbol gets its own target.
    """
    _b = _bot()
    _enum_norm = _b._enum_norm
    OrderSide = _b.OrderSide
    is_us_market_open_now = _b.is_us_market_open_now
    append_execution_journal = _b.append_execution_journal
    cancel_open_orders_for_symbol = _b.cancel_open_orders_for_symbol
    flatten_position_for_symbol = _b.flatten_position_for_symbol
    get_open_position = _b.get_open_position
    get_trading_client = _b.get_trading_client
    if position is None:
        # Position is gone - clear any stale persisted TP for this symbol.
        if state is not None:
            state.get("active_tp_price", {}).pop(symbol, None)
        return

    def _otype(o):
        return _enum_norm(
            getattr(o, "order_type", None) or getattr(o, "type", None)
        )

    has_stop = False
    has_tp = False

    for o in orders:
        otype = _otype(o)
        if "stop" in otype:
            has_stop = True
        elif "limit" in otype:
            has_tp = True

    # Only act on STOP-ONLY positions
    if not has_stop or has_tp:
        return

    try:
        entry_price = float(position.avg_entry_price)
        current_price = float(position.current_price)
    except Exception:
        return

    stop_order = next((o for o in orders if "stop" in _otype(o)), None)
    if stop_order is None:
        return

    try:
        stop_price = float(getattr(stop_order, "stop_price", 0) or 0)
    except (TypeError, ValueError):
        return

    risk_per_share = abs(entry_price - stop_price)
    if risk_per_share <= 0:
        return

    pos_side = _enum_norm(getattr(position, "side", None))

    persisted_tp = None
    if state is not None:
        try:
            v = state.get("active_tp_price", {}).get(symbol)
            persisted_tp = float(v) if v is not None else None
        except (TypeError, ValueError):
            persisted_tp = None

    if pos_side == "long":
        fallback_tp = entry_price + 2 * risk_per_share
        tp_price = persisted_tp if persisted_tp is not None else fallback_tp
        tp_source = "persisted" if persisted_tp is not None else "fallback_2R_from_fill"
        hit = current_price >= tp_price
        close_side = OrderSide.SELL
    elif pos_side == "short":
        fallback_tp = entry_price - 2 * risk_per_share
        tp_price = persisted_tp if persisted_tp is not None else fallback_tp
        tp_source = "persisted" if persisted_tp is not None else "fallback_2R_from_fill"
        hit = current_price <= tp_price
        close_side = OrderSide.BUY
    else:
        print(f"[TP MANAGER] {symbol} unknown side={pos_side}, skipping")
        return

    print(
        f"[TP MANAGER] {symbol} side={pos_side} entry={entry_price:.2f} "
        f"stop={stop_price:.2f} current={current_price:.2f} "
        f"tp_target={tp_price:.2f} ({tp_source}) hit={hit}"
    )

    if not hit:
        return

    print(
        f"[TP MANAGER] {symbol} TP reached manually @ {current_price:.2f} "
        f"(close_side={close_side})"
    )

    try:
        pos_qty = abs(int(float(getattr(position, "qty", 0))))
    except (TypeError, ValueError):
        pos_qty = ""

    market_open, _clock_reason = is_us_market_open_now()
    if not market_open:
        print(
            f"[TP MANAGER] {symbol} TP reached but market closed; keeping stop active"
        )
        append_execution_journal(
            "TP_HIT_MARKET_CLOSED",
            symbol,
            direction=pos_side,
            status="deferred_market_closed",
            qty=pos_qty,
            reason="tp_hit_market_closed_stop_kept",
        )
        return

    try:
        cancel_open_orders_for_symbol(symbol)
    except Exception as e:
        print(f"[TP MANAGER] cancel failed: {e}")
        return

    time.sleep(1)

    try:
        flatten_result = flatten_position_for_symbol(symbol) or {}
    except Exception as e:
        print(f"[TP MANAGER] flatten failed: {e}")
        return

    flatten_status = flatten_result.get("status")
    flatten_order_id = flatten_result.get("order_id")

    # Only declare "closed at TP" once the position is actually gone or the
    # close order reports filled. Otherwise it's still pending - log it so
    # the next pass can see the in-flight exit.
    time.sleep(2)
    closed = False
    order_status = None

    if get_open_position(symbol) is None:
        closed = True
    elif flatten_order_id is not None:
        try:
            latest = get_trading_client().get_order_by_id(flatten_order_id)
            order_status = _enum_norm(getattr(latest, "status", None))
            if order_status == "filled":
                closed = True
        except Exception as e:
            print(
                f"[TP MANAGER] {symbol} flatten poll failed: "
                f"{type(e).__name__}:{e}"
            )

    if closed:
        if state is not None:
            state.get("active_tp_price", {}).pop(symbol, None)
        print(f"[TP MANAGER] {symbol} position closed at TP")
        return

    print(
        f"[TP MANAGER] {symbol} TP exit submitted but not yet filled "
        f"(flatten_status={flatten_status} order_status={order_status})"
    )
    append_execution_journal(
        "TP_EXIT_PENDING",
        symbol,
        direction=pos_side,
        status=order_status or flatten_status or "pending",
        qty=pos_qty,
        reason="tp_exit_submitted_not_filled",
    )
