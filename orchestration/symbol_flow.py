"""Per-symbol PRESCAN flow (orchestration layer).

Extracted from stock_bot_1h.py (decomposition Task 9). Owns the per-symbol
pre-pass the run loop runs over the managed universe BEFORE the entry pass:

  prescan_symbol  fetch the broker position + protection-aware orders, run the
                  safety sweep (stop cooldown, unprotected-position recovery,
                  stop-only TP management), then snapshot the live setup rank
                  (and the legacy-extras comparison rank) for the symbol.

This is the exact body of the former inline ``for symbol in live_symbols``
prescan loop in main(), moved verbatim into a function that returns the same
``prescan[symbol]`` dict it used to assign. It only coordinates already-extracted
data / signal / protection / safety helpers — no new behavior. Every dependency
remains owned by stock_bot_1h (or its re-exports) and is bound from a thin lazy
bot handle per call, so behavior is identical and any monkeypatching is honored.
A symbol whose data is missing ranks "Z" (fail-closed, no entry). This module
submits no orders, imports no Alpaca SDK at module load, and is credential-free
on import.
"""


def _bot():
    """Lazy handle to stock_bot_1h for the broker/data/signal/protection/safety
    helpers and the ATR_PERIOD constant. Lazy import avoids an
    orchestration<->bot cycle and keeps this module credential-free."""
    import stock_bot_1h as _b
    return _b


def prescan_symbol(state, symbol, recovered_this_run):
    """Return the prescan record {pos, orders, rank, rank_legacy_extras} for
    one managed symbol. Side effects (safety cooldown, protection recovery, TP
    management) are delegated to the existing helpers exactly as the inline loop
    did."""
    _b = _bot()
    get_open_position = _b.get_open_position
    get_orders_for_protection = _b.get_orders_for_protection
    apply_recent_safety_stop_cooldown = _b.apply_recent_safety_stop_cooldown
    check_and_protect = _b.check_and_protect
    manage_stop_only_take_profit = _b.manage_stop_only_take_profit
    fetch_candles = _b.fetch_candles
    calculate_ema_series = _b.calculate_ema_series
    calculate_rsi_series = _b.calculate_rsi_series
    calculate_atr_series = _b.calculate_atr_series
    ATR_PERIOD = _b.ATR_PERIOD
    _evaluate_signals_tiered = _b._evaluate_signals_tiered
    _classify_rank = _b._classify_rank

    pos = get_open_position(symbol)
    # Use the protection-aware fetcher so still-live bracket OCO
    # legs of a filled parent are visible to check_and_protect /
    # _classify_protection. Without this, HELD SL legs are absent
    # from the OPEN list and the position is misclassified as
    # UNPROTECTED, producing a duplicate safety-stop submit the
    # broker rejects (qty already held_for_orders by the bracket).
    ords = get_orders_for_protection(symbol)

    apply_recent_safety_stop_cooldown(state, symbol)

    # SAFETY: detect unprotected positions (open position + no open
    # orders) and re-attach TP/SL or flatten. Runs after the
    # position/order fetch and before signal evaluation, exactly where
    # downstream logic begins to assume the broker state is consistent.
    # `state` is threaded in so that a CRITICAL_UNRESOLVED latch can quarantine
    # this run's pending entries in the same step that engages the latch.
    pos, ords = check_and_protect(symbol, pos, ords, recovered_this_run, state=state)
    manage_stop_only_take_profit(symbol, pos, ords, state=state)

    candles = fetch_candles(symbol)
    if not candles:
        rank = "Z"
        rank_legacy_extras = "Z"
    else:
        prices = [c.get("adjusted_close", c["close"]) for c in candles]
        ema50s = calculate_ema_series(prices, 50)
        ema200s = calculate_ema_series(prices, 200)
        rsis = calculate_rsi_series(prices, 14)
        atrs = calculate_atr_series(candles, ATR_PERIOD)

        i = len(candles) - 2
        _, _, _, buy_tier, sell_tier = _evaluate_signals_tiered(
            candles, ema50s, ema200s, rsis, atrs, i
        )
        rank = _classify_rank(buy_tier, sell_tier)

        # Comparison rank using the legacy B-tier extras (distance and
        # 2*ATR gates). Used only by [ENTRY DIAGNOSTIC] to surface when
        # the toggle would change the outcome - never feeds the live
        # signal flow.
        _, _, _, buy_tier_legacy, sell_tier_legacy = _evaluate_signals_tiered(
            candles, ema50s, ema200s, rsis, atrs, i,
            apply_legacy_extras=True,
        )
        rank_legacy_extras = _classify_rank(buy_tier_legacy, sell_tier_legacy)

    return {
        "pos": pos,
        "orders": ords,
        "rank": rank,
        "rank_legacy_extras": rank_legacy_extras,
    }
