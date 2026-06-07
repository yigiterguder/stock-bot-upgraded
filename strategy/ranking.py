"""Strategy tier composition + setup-rank classification.

Extracted from stock_bot_1h.py (decomposition Task 7). Owns the B-tier and
C-tier evaluators, the tiered A->B fallthrough, and the A/B/Z rank label:

    _evaluate_b_tier               loose 'learning mode' fallback
    _evaluate_c_tier_continuation  momentum continuation (config-gated)
    _evaluate_signals_tiered       A first, then B fallthrough -> tier labels
    _classify_rank                 buy/sell tier -> "A" | "B" | "Z"

Behavior is preserved verbatim. The strict A-tier evaluator and the shared
entry filters are imported from strategy.signals. The strategy-tuning constants
and the config seam remain owned by stock_bot_1h and are bound at call time
through a lazy bot handle (see strategy/signals.py for the rationale), so the
moved bodies stay byte-for-byte identical below their prologue and any live
mutation / monkeypatching is honored. This module submits no orders, touches no
broker client, and is credential-free on import.
"""

from strategy.signals import (
    _evaluate_signals,
    is_distance_ok,
    is_rsi_ok_with_override,
)


def _bot():
    """Lazy handle to stock_bot_1h for the strategy-tuning constants and config
    seam. Lazy import avoids a ranking<->bot cycle and keeps this module
    credential-free on import."""
    import stock_bot_1h as _b
    return _b


def _evaluate_c_tier_continuation(candles, ema50s, ema200s, rsis, atrs, i):
    """Momentum-continuation tier. Returns (buy_signal, sell_signal, atr).

    Conceptually a "trade with the trend, no pullback required" entry. Gated
    on `execution.continuation_enabled` (default False) so default behavior
    is unchanged.

    Filters (BUY; SELL mirrors):
      - close > EMA50
      - EMA50 > EMA200
      - EMA50 slope positive over EMA_SLOPE_LOOKBACK
      - distance_ok (configurable mode)
      - RSI ok (with optional override)
    """
    _b = _bot()
    _cfg = _b._cfg
    USE_EMA_SLOPE_FILTER = _b.USE_EMA_SLOPE_FILTER
    EMA_SLOPE_LOOKBACK = _b.EMA_SLOPE_LOOKBACK
    MODE = _b.MODE
    if not _cfg("execution", "continuation_enabled", False):
        return False, False, atrs[i] if i < len(atrs) else None

    if i < 1:
        return False, False, atrs[i] if i < len(atrs) else None

    curr50, curr200 = ema50s[i], ema200s[i]
    if curr50 is None or curr200 is None:
        return False, False, None

    close = candles[i].get("adjusted_close", candles[i]["close"])
    atr = atrs[i]
    rsi = rsis[i]
    if atr is None or atr <= 0 or rsi is None:
        return False, False, atr

    uptrend = curr50 > curr200
    downtrend = curr50 < curr200

    slope_ok_buy = True
    slope_ok_sell = True
    if USE_EMA_SLOPE_FILTER:
        if i < EMA_SLOPE_LOOKBACK:
            return False, False, atr
        ema50_back = ema50s[i - EMA_SLOPE_LOOKBACK]
        if ema50_back is None:
            return False, False, atr
        slope_ok_buy = curr50 > ema50_back
        slope_ok_sell = curr50 < ema50_back

    distance_ok = is_distance_ok(close, curr50, atr)
    rsi_ok_buy, _ = is_rsi_ok_with_override("BUY", rsi, curr50, curr200, atr)
    rsi_ok_sell, _ = is_rsi_ok_with_override("SELL", rsi, curr50, curr200, atr)

    c_buy = (
        uptrend
        and close > curr50
        and slope_ok_buy
        and distance_ok
        and rsi_ok_buy
    )
    c_sell = (
        downtrend
        and close < curr50
        and slope_ok_sell
        and distance_ok
        and rsi_ok_sell
    )

    if MODE == "LONG_ONLY":
        c_sell = False
    elif MODE == "SHORT_ONLY":
        c_buy = False

    return c_buy, c_sell, atr


def _evaluate_b_tier(candles, ema50s, ema200s, rsis, atrs, i,
                     apply_legacy_extras=None):
    """Aggressive 'learning mode' fallback used when the strict A-tier stack
    in _evaluate_signals fails. Returns (buy_signal, sell_signal, atr).

    B-tier rules (per user spec):
      BUY : uptrend AND close > EMA50 AND slope_ok_buy AND rsi_ok_buy
      SELL: downtrend AND close < EMA50 AND slope_ok_sell AND rsi_ok_sell

    Pullback / retest / candle / body / confirmation / distance filters are
    intentionally dropped. Position sizing is halved at fill time by
    B_TIER_SIZE_MULT to compensate for the weaker setup quality.

    The `apply_legacy_extras` toggle controls a previously-introduced pair of
    additional filters (distance_pct < MAX_DISTANCE_PCT_FROM_EMA50 and
    |close-EMA50| < 2*ATR) that contradicted the docstring above and made
    B-tier silently non-firing in strong trends. Default behavior is now to
    skip them. When None, the value is read from
    `filters.b_tier_apply_legacy_extras` (default False) so the live signal
    flow matches the documented spec while a config flip can re-enable the
    legacy gate. The diagnostic logger passes True explicitly to compute the
    legacy rank for comparison.
    """
    _b = _bot()
    _cfg = _b._cfg
    USE_EMA_SLOPE_FILTER = _b.USE_EMA_SLOPE_FILTER
    EMA_SLOPE_LOOKBACK = _b.EMA_SLOPE_LOOKBACK
    RSI_BUY_LOW = _b.RSI_BUY_LOW
    RSI_BUY_HIGH = _b.RSI_BUY_HIGH
    RSI_SELL_LOW = _b.RSI_SELL_LOW
    RSI_SELL_HIGH = _b.RSI_SELL_HIGH
    MAX_DISTANCE_PCT_FROM_EMA50 = _b.MAX_DISTANCE_PCT_FROM_EMA50
    MODE = _b.MODE
    if i < 1:
        return False, False, atrs[i] if i < len(atrs) else None

    curr50, curr200 = ema50s[i], ema200s[i]
    if curr50 is None or curr200 is None:
        return False, False, None

    close = candles[i].get("adjusted_close", candles[i]["close"])
    atr = atrs[i]
    rsi = rsis[i]
    if atr is None or atr <= 0 or rsi is None:
        return False, False, atr

    uptrend = curr50 > curr200
    downtrend = curr50 < curr200

    slope_ok_buy = True
    slope_ok_sell = True
    if USE_EMA_SLOPE_FILTER:
        if i < EMA_SLOPE_LOOKBACK:
            return False, False, atr
        ema50_back = ema50s[i - EMA_SLOPE_LOOKBACK]
        if ema50_back is None:
            return False, False, atr
        slope_ok_buy  = curr50 > ema50_back
        slope_ok_sell = curr50 < ema50_back

    rsi_ok_buy  = RSI_BUY_LOW  <= rsi <= RSI_BUY_HIGH
    rsi_ok_sell = RSI_SELL_LOW <= rsi <= RSI_SELL_HIGH

    if apply_legacy_extras is None:
        apply_legacy_extras = _cfg(
            "filters", "b_tier_apply_legacy_extras", False
        )

    extras_ok = True
    if apply_legacy_extras:
        distance_pct = abs(close - curr50) / curr50 if curr50 > 0 else float("inf")
        extras_ok = (
            abs(close - curr50) < 2 * atr
            and distance_pct < MAX_DISTANCE_PCT_FROM_EMA50
        )

    b_buy = (
        uptrend and
        close > curr50 and
        slope_ok_buy and
        rsi_ok_buy and
        extras_ok
    )

    b_sell = (
        downtrend and
        close < curr50 and
        slope_ok_sell and
        rsi_ok_sell and
        extras_ok
    )

    if MODE == "LONG_ONLY":
        b_sell = False
    elif MODE == "SHORT_ONLY":
        b_buy = False

    return b_buy, b_sell, atr


def _evaluate_signals_tiered(candles, ema50s, ema200s, rsis, atrs, i,
                             apply_legacy_extras=None):
    """Return (buy_signal, sell_signal, atr, buy_tier, sell_tier).

    Tier is "A" if the strict _evaluate_signals passed, "B" if only the
    loose _evaluate_b_tier passed, or None. A-tier short-circuits: if the
    strict path already fires, we never fall through to B-tier.

    `apply_legacy_extras` is forwarded to `_evaluate_b_tier`. When None, the
    config-driven default applies. The diagnostic comparison passes True/False
    explicitly to compute the rank under each rule set.
    """
    a_buy, a_sell, atr = _evaluate_signals(candles, ema50s, ema200s, rsis, atrs, i)
    if a_buy or a_sell:
        return (
            a_buy, a_sell, atr,
            "A" if a_buy else None,
            "A" if a_sell else None,
        )

    b_buy, b_sell, _ = _evaluate_b_tier(
        candles, ema50s, ema200s, rsis, atrs, i,
        apply_legacy_extras=apply_legacy_extras,
    )
    return (
        b_buy, b_sell, atr,
        "B" if b_buy else None,
        "B" if b_sell else None,
    )


def _classify_rank(buy_tier, sell_tier):
    if buy_tier == "A" or sell_tier == "A":
        return "A"
    if buy_tier == "B" or sell_tier == "B":
        return "B"
    return "Z"
