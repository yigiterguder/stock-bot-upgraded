"""Alpaca order submission (execution layer).

Extracted from stock_bot_1h.py (decomposition — execution Stage 1). Owns the
four broker order-submission entry points:

  - normalize_order_price        tick-size rounding (pure)
  - submit_alpaca_market_order   plain market order
  - submit_alpaca_bracket_order  market parent + OCO TP/SL children
  - submit_stop_loss_order       protective stop with side/qty safety checks

Behavior is preserved verbatim. Two things are accessed through tiny lazy
indirections instead of module globals so this stays import-safe and testable:

  * _sdk()  -- imports the Alpaca request/enum classes ONLY when an order is
               actually built. Importing this module (and stock_bot_1h, the
               analytics tooling, and the pure verify_*.py suites) therefore
               never requires alpaca-py or any network/client init.
  * _bot()  -- lazy handle to stock_bot_1h for the runtime dependencies that
               remain the bot's responsibility at this stage: the live gate
               (assert_order_allowed / _live_trading_blocked), the lazy
               TradingClient factory (get_trading_client), and _enum_norm.
               Lazy so there is no import cycle (stock_bot_1h imports this
               module to re-export the order functions).

The live gate is unchanged: every real-money path still routes through the
bot's assert_order_allowed / _live_trading_blocked, so ALPACA_PAPER=False with
GO_LIVE=False blocks every order type exactly as before.
"""
import datetime
import hashlib
import math

from execution import broker_guard


_SDK_CACHE = None


def _sdk():
    """Lazily import + cache the Alpaca order SDK classes. See module docstring."""
    global _SDK_CACHE
    if _SDK_CACHE is None:
        from alpaca.trading.requests import (
            MarketOrderRequest, StopOrderRequest, TakeProfitRequest, StopLossRequest,
        )
        from alpaca.trading.enums import OrderSide, TimeInForce, OrderClass
        _SDK_CACHE = type("_OrderSDK", (), {
            "MarketOrderRequest": MarketOrderRequest,
            "StopOrderRequest": StopOrderRequest,
            "TakeProfitRequest": TakeProfitRequest,
            "StopLossRequest": StopLossRequest,
            "OrderSide": OrderSide,
            "TimeInForce": TimeInForce,
            "OrderClass": OrderClass,
        })
    return _SDK_CACHE


def _bot():
    """Lazy handle to stock_bot_1h for the live gate, the TradingClient factory,
    and _enum_norm. Lazy import avoids an order<->bot import cycle."""
    import stock_bot_1h as _b
    return _b


def normalize_order_price(price):
    if price >= 1.0:
        return round(price, 2)
    return round(price, 4)


def submit_alpaca_market_order(symbol, side, qty, client_order_id, *,
                               intent=None, guard=None):
    """Plain market order. ``side`` alone does not reveal intent, so an omitted
    ``intent`` normalizes to UNKNOWN and is BLOCKED at the boundary."""
    _b = _bot()
    s = _sdk()
    _b.assert_order_allowed(f"market order {symbol} {side} qty={qty}")

    req = s.MarketOrderRequest(
        symbol=symbol,
        qty=qty,
        side=s.OrderSide.BUY if side == "BUY" else s.OrderSide.SELL,
        time_in_force=s.TimeInForce.DAY,
        client_order_id=client_order_id,
    )

    return broker_guard.authorized_submit(
        intent, f"market order {symbol} {side} qty={qty}",
        lambda: _b.get_trading_client().submit_order(order_data=req),
        **(guard or {}),
    )


def submit_alpaca_bracket_order(
    symbol,
    side,
    qty,
    tp_price,
    sl_price,
    client_order_id,
    *,
    guard=None,
):
    """Submit a real Alpaca bracket order: market parent + OCO TP/SL children.

    The broker is the single source of truth for the take-profit; the
    in-process manage_stop_only_take_profit poll is no longer required for
    new entries. Children are auto-canceled OCO-style when one fills.

    Returns the parent order object (with `.legs` populated when
    `nested=True` is supported by the SDK / response). Raises on submit
    failure - the caller is expected to catch and abort the entry.
    """
    _b = _bot()
    s = _sdk()
    _b.assert_order_allowed(f"bracket order {symbol} {side} qty={qty}")

    if tp_price is None or sl_price is None:
        raise ValueError(
            f"bracket order requires both tp_price and sl_price; "
            f"got tp={tp_price} sl={sl_price}"
        )

    side_enum = s.OrderSide.BUY if side == "BUY" else s.OrderSide.SELL
    # Children are GTC so they survive across sessions if the parent fills
    # near the close - matches Alpaca's bracket recommendation.
    req = s.MarketOrderRequest(
        symbol=symbol,
        qty=qty,
        side=side_enum,
        time_in_force=s.TimeInForce.GTC,
        order_class=s.OrderClass.BRACKET,
        take_profit=s.TakeProfitRequest(
            limit_price=normalize_order_price(float(tp_price)),
        ),
        stop_loss=s.StopLossRequest(
            stop_price=normalize_order_price(float(sl_price)),
        ),
        client_order_id=client_order_id,
    )
    # RISK_INCREASING_ENTRY: the authoritative latch re-read happens inside the
    # account-scoped lock, immediately before this submit - not at the far-away
    # orchestration gate.
    return broker_guard.authorized_submit(
        broker_guard.RISK_INCREASING_ENTRY,
        f"bracket order {symbol} {side} qty={qty}",
        lambda: _b.get_trading_client().submit_order(order_data=req),
        **(guard or {}),
    )


def submit_stop_loss_order(symbol, position, sl_price, *, guard=None,
                           episode_id=None):
    _b = _bot()
    s = _sdk()
    # Live gate: no order type may bypass the live switch. Returns None
    # (failure) rather than raising so existing `if submit_stop_loss_order(...)`
    # callers degrade gracefully. With ALPACA_PAPER=False and GO_LIVE=False
    # the bot is fully off, so no live position can exist to need a stop.
    if _b._live_trading_blocked():
        print(f"[LIVE BLOCK] {symbol} safety stop blocked: ALPACA_PAPER=False and GO_LIVE=False")
        return None

    pos_side = _b._enum_norm(getattr(position, "side", None))

    # Whole-share-only: floor a possibly-fractional position qty so we never
    # submit a stop for more than we hold. Bail out if there's nothing to
    # protect (qty<1 means a fractional remainder we can't stop on).
    try:
        raw_qty = abs(float(position.qty))
    except (TypeError, ValueError) as e:
        print(f"[STOP ERROR] {symbol} bad qty: {type(e).__name__}:{e}")
        return False

    qty = math.floor(raw_qty)
    if qty < 1:
        print(f"[STOP ERROR] {symbol} qty<1 (raw={raw_qty}); cannot attach stop")
        return False

    if pos_side == "long":
        close_side = s.OrderSide.SELL
    elif pos_side == "short":
        close_side = s.OrderSide.BUY
    else:
        print(f"[STOP ERROR] {symbol} unknown side={pos_side}")
        return False

    # Sanity: a wrong-sided stop fires instantly. Reject before submit.
    try:
        ref_price = float(
            getattr(position, "current_price", None)
            or getattr(position, "avg_entry_price", None)
            or 0.0
        )
    except (TypeError, ValueError):
        ref_price = 0.0

    if ref_price > 0:
        if pos_side == "long" and sl_price >= ref_price:
            print(
                f"[STOP ERROR] {symbol} long stop {sl_price:.4f} not below "
                f"ref price {ref_price:.4f}; refusing to submit"
            )
            return False
        if pos_side == "short" and sl_price <= ref_price:
            print(
                f"[STOP ERROR] {symbol} short stop {sl_price:.4f} not above "
                f"ref price {ref_price:.4f}; refusing to submit"
            )
            return False

    # Retry-stable, episode-scoped id. A wall-clock stamp made two processes a
    # second apart produce DIFFERENT ids, so the broker accepted both and the
    # position ended up with two live stops. The episode id comes from a
    # position-protection episode persisted under the mutation lock, so it is
    # stable across retries and restarts for THIS position and different for a
    # later position that happens to share symbol/side/qty/price.
    # No episode id (a direct caller) still gets a deterministic id rather than
    # a clock stamp, but callers on the recovery path always supply one.
    if episode_id:
        client_order_id = f"safety_sl_{symbol}_{episode_id}"
    else:
        _fallback = hashlib.sha256(
            f"{symbol}|{pos_side}|{qty}|{normalize_order_price(sl_price)}".encode()
        ).hexdigest()[:16]
        client_order_id = f"safety_sl_{symbol}_u{_fallback}"

    req = s.StopOrderRequest(
        symbol=symbol,
        qty=qty,
        side=close_side,
        time_in_force=s.TimeInForce.GTC,
        stop_price=normalize_order_price(sl_price),
        client_order_id=client_order_id,
    )

    try:
        # PROTECTIVE_ORDER: never latch-blocked, but still serialized on the
        # account lock so two concurrent recovery runs cannot double-attach.
        order = broker_guard.authorized_submit(
            broker_guard.PROTECTIVE_ORDER, f"protective stop {symbol}",
            lambda: _b.get_trading_client().submit_order(order_data=req),
            **(guard or {}),
        )
        print(
            f"[STOP ATTACHED] {symbol} raw_position_qty={raw_qty} "
            f"stop_qty={qty} sl={sl_price:.2f} id={order.id}"
        )
        # Return the new stop order id so callers (notably the safety-recovery
        # verifier) can record it in the journal. Truthy on success, None on
        # failure - existing `if submit_stop_loss_order(...)` callers still work.
        return getattr(order, "id", None) or True
    except Exception as e:
        print(f"[STOP ERROR] {symbol} failed: {type(e).__name__}:{e}")
        return None
