"""Account EXPOSURE / state calculations (risk layer).

Extracted from stock_bot_1h.py (decomposition — Task 6). Owns the portfolio
exposure and account-state checks that gate new entries:

  pure:
    is_account_dirty               open positions / working orders -> block view
    position_slots_exhausted       open+pending slot cap predicate
    projected_exposure_exceeds_cap total-notional exposure cap predicate

  broker-reading (transitional):
    estimate_total_open_exposure   sum(|qty| * current_price) over all positions

Behavior is preserved verbatim. The single broker read
(estimate_total_open_exposure) reaches the TradingClient through a thin lazy
delegator into stock_bot_1h rather than constructing a client here, so:

  * importing this module never initializes Alpaca or requires credentials, and
  * there is no import cycle (stock_bot_1h imports this module to re-export
    these functions).

This module submits no orders.
"""


def _bot():
    """Lazy handle to stock_bot_1h for the TradingClient factory. Lazy import
    avoids a risk<->bot import cycle and keeps this module credential-free on
    import. Transitional: the broker read below still lives behind the bot's
    get_trading_client; the pure predicates need no broker at all."""
    import stock_bot_1h as _b
    return _b


def estimate_total_open_exposure():
    """
    Açık pozisyonların yaklaşık toplam notional exposure'ını hesaplar.
    """
    try:
        positions = _bot().get_trading_client().get_all_positions()
    except Exception as e:
        print(f"[ALPACA] get_all_positions failed: {type(e).__name__}:{e}")
        return None

    total = 0.0
    for p in positions:
        try:
            qty = abs(float(p.qty))
            price = float(p.current_price)
            total += qty * price
        except Exception:
            continue
    return total


def is_account_dirty(prescan):
    """
    Hesapta eski açık pozisyon / working order varsa yeni entry'leri blokla.
    """
    open_positions = []
    working_orders = []

    for symbol, item in prescan.items():
        pos = item.get("pos")
        ords = item.get("orders", [])

        if pos is not None:
            open_positions.append(symbol)

        if ords:
            working_orders.append(symbol)

    dirty = bool(open_positions or working_orders)

    return {
        "dirty": dirty,
        "open_positions": open_positions,
        "working_orders": working_orders,
    }


def position_slots_exhausted(slots_used, max_open_plus_pending):
    """True when the open+pending position budget is full (no entry slot left).

    Encodes the exact entry-slot cap used by the live loop:
    ``slots_used >= max_open_plus_pending``. Pure predicate; no broker.
    """
    return slots_used >= max_open_plus_pending


def projected_exposure_exceeds_cap(total_open_exposure, incoming_notional,
                                   equity, max_total_exposure_pct):
    """True when adding ``incoming_notional`` would breach the portfolio cap.

    Encodes the exact entry-time exposure check used by the live loop:
    ``(total_open_exposure + incoming_notional) > equity * max_total_exposure_pct``.
    Pure predicate; no broker.
    """
    return (total_open_exposure + incoming_notional) > equity * max_total_exposure_pct
