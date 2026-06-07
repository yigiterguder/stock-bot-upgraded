"""Strategy signal generation (A-tier) + entry-filter primitives.

Extracted from stock_bot_1h.py (decomposition Task 7). Owns the price-action
confirmation primitives, the configurable entry filters, the strict A-tier
signal evaluator, and the diagnostic conditions dump:

  primitives (pure):
    _confirmation_subs_buy / _confirmation_subs_sell
    _confirmation_ok_buy   / _confirmation_ok_sell
  entry filters (config-driven):
    _candle_filter, is_pullback_ok, is_distance_ok, is_rsi_ok_with_override
  evaluation:
    _evaluate_signals          strict A-tier buy/sell decision
    debug_live_conditions      per-condition diagnostic dict
    is_trend_clean             trailing trend-cleanliness check

Behavior is preserved verbatim. The strategy-tuning constants and the config
seam remain OWNED by stock_bot_1h: some (e.g. ENTRY_MODE) are mutated there at
runtime by the comparison backtest, and others are read by code that stays in
the bot. Each moved body therefore binds the module-level names it needs from
the bot through a thin lazy handle at the top of the function, so:

  * the function body below the prologue stays byte-for-byte identical,
  * live mutation of those globals (ENTRY_MODE) and any monkeypatching are
    honored exactly as before extraction, and
  * importing this module never initializes Alpaca or requires credentials, and
    there is no import cycle (stock_bot_1h imports this module to re-export).

This module submits no orders and touches no broker client.
"""


def _bot():
    """Lazy handle to stock_bot_1h for the strategy-tuning constants and the
    config seam (_cfg, RSI bands, EMA-filter flags). Lazy import avoids a
    signals<->bot cycle and keeps this module credential-free on import."""
    import stock_bot_1h as _b
    return _b


# ================ STRATEGY EVALUATION ================
def _confirmation_subs_buy(curr, prev):
    """Return the three long-side confirmation subconditions as a dict.

    Mirror of _confirmation_subs_sell — kept structurally parallel so the two
    sides cannot drift out of symmetry.
    """
    open_p = curr["open"]
    high = curr["high"]
    low = curr["low"]
    close = curr.get("adjusted_close", curr["close"])
    prev_high = prev["high"]
    prev_low = prev["low"]
    prev_close = prev["close"]

    body = abs(close - open_p)
    rng = high - low

    # A) bullish rejection candle: close > open, lower wick > body, close in upper half.
    bullish = close > open_p
    lower_wick = min(open_p, close) - low
    upper_half = (close - low) >= (rng / 2.0) if rng > 0 else False
    reject_candle = bullish and lower_wick > body and upper_half

    # B) micro bullish reclaim: close > previous high AND bullish body.
    #    The bullish-body requirement prevents a wick-driven close above the
    #    prior high (with a bearish body) from passing as a long confirmation.
    micro_reclaim = (close > prev_high) and (close > open_p)

    # C) sweep-and-reclaim: low pierces prev low, close recovers above prev close,
    #    bullish body.
    sweep_reclaim = (low < prev_low) and (close > prev_close) and (close > open_p)

    return {
        "reject_candle_buy": reject_candle,
        "micro_reclaim_buy": micro_reclaim,
        "sweep_reclaim_buy": sweep_reclaim,
    }


def _confirmation_subs_sell(curr, prev):
    """Return the three short-side confirmation subconditions as a dict.

    Mirror of _confirmation_subs_buy. Each subcondition is structurally
    inverted (bullish->bearish, lower->upper, prev_high->prev_low, etc.).
    """
    open_p = curr["open"]
    high = curr["high"]
    low = curr["low"]
    close = curr.get("adjusted_close", curr["close"])
    prev_high = prev["high"]
    prev_low = prev["low"]
    prev_close = prev["close"]

    body = abs(close - open_p)
    rng = high - low

    # A) bearish rejection candle: close < open, upper wick > body, close in lower half.
    bearish = close < open_p
    upper_wick = high - max(open_p, close)
    lower_half = (high - close) >= (rng / 2.0) if rng > 0 else False
    reject_candle = bearish and upper_wick > body and lower_half

    # B) micro bearish reclaim: close < previous low AND bearish body.
    #    The bearish-body requirement prevents a wick-driven close below the
    #    prior low (with a bullish body) from passing as a short confirmation,
    #    which is what previously made this side over-fire.
    micro_reclaim = (close < prev_low) and (close < open_p)

    # C) sweep-and-reclaim: high pierces prev high, close rejects below prev close,
    #    bearish body.
    sweep_reclaim = (high > prev_high) and (close < prev_close) and (close < open_p)

    return {
        "reject_candle_sell": reject_candle,
        "micro_reclaim_sell": micro_reclaim,
        "sweep_reclaim_sell": sweep_reclaim,
    }


def _confirmation_ok_buy(curr, prev):
    return any(_confirmation_subs_buy(curr, prev).values())


def _confirmation_ok_sell(curr, prev):
    return any(_confirmation_subs_sell(curr, prev).values())


def _candle_filter(close, open_p, curr50, mode=None):
    """Return (candle_ok_buy, candle_ok_sell) under the requested ENTRY_MODE.

    Single source of truth for the entry-candle rule so that
    _evaluate_signals (live/backtest decision) and debug_live_conditions
    (diagnostic) cannot drift apart. Pass mode=None to use the module-level
    ENTRY_MODE; pass an explicit mode string for ad-hoc comparison.
    """
    ENTRY_MODE = _bot().ENTRY_MODE
    m = mode if mode is not None else ENTRY_MODE
    if m == "STRICT":
        return ((close > open_p) and (close >= curr50),
                (close < open_p) and (close <= curr50))
    if m == "AGGRESSIVE":
        return (close >= curr50, close <= curr50)
    raise ValueError(f"Unknown ENTRY_MODE: {m!r}")


# ---- configurable filter primitives --------------------------------------
# Each helper has a pure default branch that reproduces the pre-v2 behavior
# verbatim. New behavior is opt-in via strategy_config.json keys. These are
# read every call (cheap) so a config reload does not require a process
# restart.

def is_pullback_ok(direction, close, curr50, low, high, atr):
    """Pullback test for A/B tier entries.

    Modes
    -----
    "touch_reclaim" (default, pre-v2):
        BUY  : low <= EMA50 AND close > EMA50      (real touch + reclaim)
        SELL : high >= EMA50 AND close < EMA50

    "atr_zone":
        BUY  : close > EMA50 AND |close-EMA50| <= mult * ATR
        SELL : close < EMA50 AND |close-EMA50| <= mult * ATR
    """
    _cfg = _bot()._cfg
    mode = _cfg("filters", "pullback_mode", "touch_reclaim")
    if mode == "atr_zone":
        if atr is None or atr <= 0:
            return False
        zone = _cfg("filters", "pullback_atr_zone_mult", 0.75) * atr
        if direction == "BUY":
            return close > curr50 and abs(close - curr50) <= zone
        return close < curr50 and abs(close - curr50) <= zone
    # touch_reclaim (default)
    if direction == "BUY":
        return (low <= curr50) and (close > curr50)
    return (high >= curr50) and (close < curr50)


def is_distance_ok(close, curr50, atr):
    """Distance-from-EMA50 gate.

    Modes
    -----
    "pct" (default, pre-v2): |close - EMA50| / EMA50 < MAX_DISTANCE_PCT_FROM_EMA50
    "atr"                  : |close - EMA50|         <= mult * ATR
    """
    _b = _bot()
    _cfg = _b._cfg
    MAX_DISTANCE_PCT_FROM_EMA50 = _b.MAX_DISTANCE_PCT_FROM_EMA50
    mode = _cfg("filters", "distance_mode", "pct")
    if mode == "atr":
        if atr is None or atr <= 0:
            return False
        return abs(close - curr50) <= _cfg("filters", "max_distance_atr_mult", 1.5) * atr
    # pct (default)
    if curr50 <= 0:
        return False
    return abs(close - curr50) / curr50 < MAX_DISTANCE_PCT_FROM_EMA50


def is_rsi_ok_with_override(direction, rsi, curr50, curr200, atr):
    """RSI filter with an optional strong-trend override.

    Pre-v2 (default): pure band check, no override.
        BUY  : RSI_BUY_LOW  <= rsi <= RSI_BUY_HIGH
        SELL : RSI_SELL_LOW <= rsi <= RSI_SELL_HIGH

    With `filters.rsi_momentum_override_enabled = True`, an RSI reading
    *outside the band on the trend-aligned side* is allowed when the EMA
    spread is large relative to ATR - i.e. a confirmed strong trend.
    Returns (ok: bool, override_used: bool).
    """
    _b = _bot()
    _cfg = _b._cfg
    RSI_BUY_LOW = _b.RSI_BUY_LOW
    RSI_BUY_HIGH = _b.RSI_BUY_HIGH
    RSI_SELL_LOW = _b.RSI_SELL_LOW
    RSI_SELL_HIGH = _b.RSI_SELL_HIGH
    if direction == "BUY":
        in_band = RSI_BUY_LOW <= rsi <= RSI_BUY_HIGH
    else:
        in_band = RSI_SELL_LOW <= rsi <= RSI_SELL_HIGH
    if in_band:
        return True, False

    if not _cfg("filters", "rsi_momentum_override_enabled", False):
        return False, False
    if atr is None or atr <= 0:
        return False, False

    ema_gap = abs(curr50 - curr200)
    if ema_gap < _cfg("filters", "rsi_momentum_min_ema_gap_atr", 2.0) * atr:
        return False, False

    # Only override when the trend is aligned with the trade direction *and*
    # RSI is on the correct side of the band (BUY: high; SELL: low). This
    # prevents the override from flipping clearly bad-direction trades.
    if direction == "BUY" and curr50 > curr200 and rsi > RSI_BUY_HIGH:
        return True, True
    if direction == "SELL" and curr50 < curr200 and rsi < RSI_SELL_LOW:
        return True, True
    return False, False


def _evaluate_signals(candles, ema50s, ema200s, rsis, atrs, i):
    """Return (buy_signal, sell_signal, atr_at_bar)."""
    _b = _bot()
    TREND_MIN_ATR_MULT = _b.TREND_MIN_ATR_MULT
    USE_EMA_SLOPE_FILTER = _b.USE_EMA_SLOPE_FILTER
    EMA_SLOPE_LOOKBACK = _b.EMA_SLOPE_LOOKBACK
    MAX_DISTANCE_PCT_FROM_EMA50 = _b.MAX_DISTANCE_PCT_FROM_EMA50
    USE_EMA_RETEST_FILTER = _b.USE_EMA_RETEST_FILTER
    USE_ATR_REGIME_FILTER = _b.USE_ATR_REGIME_FILTER
    ATR_REGIME_MA = _b.ATR_REGIME_MA
    ATR_REGIME_MIN_RATIO = _b.ATR_REGIME_MIN_RATIO
    ATR_REGIME_MAX_RATIO = _b.ATR_REGIME_MAX_RATIO
    RSI_BUY_LOW = _b.RSI_BUY_LOW
    RSI_BUY_HIGH = _b.RSI_BUY_HIGH
    RSI_SELL_LOW = _b.RSI_SELL_LOW
    RSI_SELL_HIGH = _b.RSI_SELL_HIGH
    USE_CONFIRM_BODY_FILTER = _b.USE_CONFIRM_BODY_FILTER
    CONFIRM_BODY_ATR_MULT = _b.CONFIRM_BODY_ATR_MULT
    USE_PA_CONFIRMATION = _b.USE_PA_CONFIRMATION
    MODE = _b.MODE
    if i < 1:
        return False, False, atrs[i] if i < len(atrs) else None

    curr50, curr200 = ema50s[i], ema200s[i]
    if curr50 is None or curr200 is None:
        return False, False, None

    close = candles[i].get("adjusted_close", candles[i]["close"])
    open_p = candles[i]["open"]
    high = candles[i]["high"]
    low  = candles[i]["low"]
    prev_high = candles[i - 1]["high"]
    prev_low  = candles[i - 1]["low"]
    rsi = rsis[i]
    atr = atrs[i]

    if atr is None or atr <= 0 or rsi is None:
        return False, False, atr

    uptrend   = curr50 > curr200
    downtrend = curr50 < curr200
    trend_strong = abs(curr50 - curr200) >= TREND_MIN_ATR_MULT * atr

    trend_clean = False
    if i >= 49:
        valid = 0
        checked = 0

        for j in range(i - 49, i + 1):
            if ema50s[j] is None or ema200s[j] is None or atrs[j] is None:
                continue

            ema_gap = abs(ema50s[j] - ema200s[j])
            atr_j = atrs[j]

            if atr_j > 0:
                checked += 1
                if (ema_gap / atr_j) > 0.25:
                    valid += 1

        trend_clean = checked > 0 and (valid / checked) > 0.6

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

    # CHANGED: pullback now requires a real touch of EMA50 intrabar AND a
    # reclaim at close — replaces the old "close within N*ATR of EMA50"
    # band that let chase-trades through.
    pullback_buy = (low <= curr50) and (close > curr50)
    pullback_sell = (high >= curr50) and (close < curr50)

    # NEW: distance-from-EMA50 filter. Even if everything else passes,
    # reject when price is already too far extended from the mean.
    distance_pct = abs(close - curr50) / curr50 if curr50 > 0 else float("inf")
    distance_ok_buy  = distance_pct < MAX_DISTANCE_PCT_FROM_EMA50
    distance_ok_sell = distance_pct < MAX_DISTANCE_PCT_FROM_EMA50

    retest_ok_buy = True
    retest_ok_sell = True
    if USE_EMA_RETEST_FILTER:
        retest_ok_buy = (
            ((low <= curr50) or (abs(close - curr50) <= 0.5 * atr))
            and (close > curr200)
        )
        retest_ok_sell = (
            ((high >= curr50) or (abs(close - curr50) <= 0.5 * atr))
            and (close < curr200)
        )

    atr_regime_ok = True
    if USE_ATR_REGIME_FILTER:
        if i < ATR_REGIME_MA - 1:
            return False, False, atr
        window = atrs[i - (ATR_REGIME_MA - 1):i + 1]
        if any(v is None for v in window):
            return False, False, atr
        atr_ma = sum(window) / ATR_REGIME_MA
        atr_regime_ok = (
            atr >= ATR_REGIME_MIN_RATIO * atr_ma
            and atr <= ATR_REGIME_MAX_RATIO * atr_ma
        )

    rsi_ok_buy  = RSI_BUY_LOW  <= rsi <= RSI_BUY_HIGH
    rsi_ok_sell = RSI_SELL_LOW <= rsi <= RSI_SELL_HIGH

    candle_ok_buy, candle_ok_sell = _candle_filter(close, open_p, curr50)

    body_ok_buy = True
    body_ok_sell = True
    if USE_CONFIRM_BODY_FILTER:
        body_ok_buy  = (close > open_p) and ((close - open_p) >= CONFIRM_BODY_ATR_MULT * atr)
        body_ok_sell = (close < open_p) and ((open_p - close) >= CONFIRM_BODY_ATR_MULT * atr)

    confirmation_ok_buy = True
    confirmation_ok_sell = True
    if USE_PA_CONFIRMATION:
        prev = candles[i - 1]
        confirmation_ok_buy  = _confirmation_ok_buy(candles[i], prev)
        confirmation_ok_sell = _confirmation_ok_sell(candles[i], prev)

    buy_signal = (
        uptrend and trend_strong and trend_clean and slope_ok_buy and
        pullback_buy and distance_ok_buy and retest_ok_buy and atr_regime_ok and
        rsi_ok_buy and candle_ok_buy and body_ok_buy and confirmation_ok_buy
    )
    sell_signal = (
        downtrend and trend_strong and trend_clean and slope_ok_sell and
        pullback_sell and distance_ok_sell and retest_ok_sell and atr_regime_ok and
        rsi_ok_sell and candle_ok_sell and body_ok_sell and confirmation_ok_sell
    )

    if MODE == "LONG_ONLY":
        sell_signal = False
    elif MODE == "SHORT_ONLY":
        buy_signal = False

    return buy_signal, sell_signal, atr


def debug_live_conditions(candles, ema50s, ema200s, rsis, atrs, i):
    _b = _bot()
    TREND_MIN_ATR_MULT = _b.TREND_MIN_ATR_MULT
    USE_EMA_SLOPE_FILTER = _b.USE_EMA_SLOPE_FILTER
    EMA_SLOPE_LOOKBACK = _b.EMA_SLOPE_LOOKBACK
    MAX_DISTANCE_PCT_FROM_EMA50 = _b.MAX_DISTANCE_PCT_FROM_EMA50
    USE_EMA_RETEST_FILTER = _b.USE_EMA_RETEST_FILTER
    USE_ATR_REGIME_FILTER = _b.USE_ATR_REGIME_FILTER
    ATR_REGIME_MA = _b.ATR_REGIME_MA
    ATR_REGIME_MIN_RATIO = _b.ATR_REGIME_MIN_RATIO
    ATR_REGIME_MAX_RATIO = _b.ATR_REGIME_MAX_RATIO
    RSI_BUY_LOW = _b.RSI_BUY_LOW
    RSI_BUY_HIGH = _b.RSI_BUY_HIGH
    RSI_SELL_LOW = _b.RSI_SELL_LOW
    RSI_SELL_HIGH = _b.RSI_SELL_HIGH
    USE_CONFIRM_BODY_FILTER = _b.USE_CONFIRM_BODY_FILTER
    CONFIRM_BODY_ATR_MULT = _b.CONFIRM_BODY_ATR_MULT
    USE_PA_CONFIRMATION = _b.USE_PA_CONFIRMATION
    ENTRY_MODE = _b.ENTRY_MODE
    DEBUG_CANDLES = _b.DEBUG_CANDLES
    if i < 1:
        return {"error": "Not enough bars"}

    curr50, curr200 = ema50s[i], ema200s[i]
    if curr50 is None or curr200 is None:
        return {"error": "EMA data missing"}

    close = candles[i].get("adjusted_close", candles[i]["close"])
    open_p = candles[i]["open"]
    high = candles[i]["high"]
    low  = candles[i]["low"]
    prev_high = candles[i - 1]["high"]
    prev_low  = candles[i - 1]["low"]
    rsi = rsis[i]
    atr = atrs[i]

    if atr is None or atr <= 0 or rsi is None:
        return {"error": "ATR or RSI missing"}

    uptrend = curr50 > curr200
    downtrend = curr50 < curr200
    trend_strong = abs(curr50 - curr200) >= TREND_MIN_ATR_MULT * atr

    trend_clean = False
    if i >= 49:
        valid = 0
        checked = 0

        for j in range(i - 49, i + 1):
            if ema50s[j] is None or ema200s[j] is None or atrs[j] is None:
                continue

            ema_gap = abs(ema50s[j] - ema200s[j])
            atr_j = atrs[j]

            if atr_j > 0:
                checked += 1
                if (ema_gap / atr_j) > 0.25:
                    valid += 1

        trend_clean = checked > 0 and (valid / checked) > 0.6

    slope_ok_buy = True
    slope_ok_sell = True
    if USE_EMA_SLOPE_FILTER:
        if i >= EMA_SLOPE_LOOKBACK and ema50s[i - EMA_SLOPE_LOOKBACK] is not None:
            ema50_back = ema50s[i - EMA_SLOPE_LOOKBACK]
            slope_ok_buy  = curr50 > ema50_back
            slope_ok_sell = curr50 < ema50_back
        else:
            slope_ok_buy = False
            slope_ok_sell = False

    # Mirrors _evaluate_signals: touch EMA50 intrabar AND reclaim at close.
    pullback_buy = (low <= curr50) and (close > curr50)
    pullback_sell = (high >= curr50) and (close < curr50)

    # Mirrors _evaluate_signals: distance-from-EMA50 gate.
    distance_pct = abs(close - curr50) / curr50 if curr50 > 0 else float("inf")
    distance_ok_buy  = distance_pct < MAX_DISTANCE_PCT_FROM_EMA50
    distance_ok_sell = distance_pct < MAX_DISTANCE_PCT_FROM_EMA50

    retest_ok_buy = True
    retest_ok_sell = True
    if USE_EMA_RETEST_FILTER:
        retest_ok_buy = (
            ((low <= curr50) or (abs(close - curr50) <= 0.5 * atr))
            and (close > curr200)
        )
        retest_ok_sell = (
            ((high >= curr50) or (abs(close - curr50) <= 0.5 * atr))
            and (close < curr200)
        )

    atr_regime_ok = True
    if USE_ATR_REGIME_FILTER:
        if i >= ATR_REGIME_MA - 1:
            window = atrs[i - (ATR_REGIME_MA - 1):i + 1]
            if all(v is not None for v in window):
                atr_ma = sum(window) / ATR_REGIME_MA
                atr_regime_ok = (
                    atr >= ATR_REGIME_MIN_RATIO * atr_ma
                    and atr <= ATR_REGIME_MAX_RATIO * atr_ma
                )
            else:
                atr_regime_ok = False
        else:
            atr_regime_ok = False

    rsi_ok_buy  = RSI_BUY_LOW  <= rsi <= RSI_BUY_HIGH
    rsi_ok_sell = RSI_SELL_LOW <= rsi <= RSI_SELL_HIGH

    candle_ok_buy, candle_ok_sell = _candle_filter(close, open_p, curr50)

    body_ok_buy = True
    body_ok_sell = True
    if USE_CONFIRM_BODY_FILTER:
        body_ok_buy  = (close > open_p) and ((close - open_p) >= CONFIRM_BODY_ATR_MULT * atr)
        body_ok_sell = (close < open_p) and ((open_p - close) >= CONFIRM_BODY_ATR_MULT * atr)

    sub_buy = {}
    sub_sell = {}
    confirmation_ok_buy = True
    confirmation_ok_sell = True

    if USE_PA_CONFIRMATION:
        prev_candle = candles[i - 1]
        sub_buy = _confirmation_subs_buy(candles[i], prev_candle)
        sub_sell = _confirmation_subs_sell(candles[i], prev_candle)
        confirmation_ok_buy = any(sub_buy.values())
        confirmation_ok_sell = any(sub_sell.values())

    out = {
        "uptrend": uptrend,
        "downtrend": downtrend,
        "trend_strong": trend_strong,
        "trend_clean": trend_clean,
        "slope_ok_buy": slope_ok_buy,
        "slope_ok_sell": slope_ok_sell,
        "pullback_buy": pullback_buy,
        "pullback_sell": pullback_sell,
        "distance_pct": distance_pct,
        "distance_ok_buy": distance_ok_buy,
        "distance_ok_sell": distance_ok_sell,
        "retest_ok_buy": retest_ok_buy,
        "retest_ok_sell": retest_ok_sell,
        "atr_regime_ok": atr_regime_ok,
        "rsi_ok_buy": rsi_ok_buy,
        "rsi_ok_sell": rsi_ok_sell,
        "candle_ok_buy": candle_ok_buy,
        "candle_ok_sell": candle_ok_sell,
        "body_ok_buy": body_ok_buy,
        "body_ok_sell": body_ok_sell,
    }

    if uptrend:
        out["confirmation_ok_buy"] = confirmation_ok_buy
        if USE_PA_CONFIRMATION:
            out.update(sub_buy)
    elif downtrend:
        out["confirmation_ok_sell"] = confirmation_ok_sell
        if USE_PA_CONFIRMATION:
            out.update(sub_sell)

    if DEBUG_CANDLES:
        print(
            f"[DEBUG candle] mode={ENTRY_MODE} open={open_p} close={close} "
            f"curr50={curr50} buy_ok={candle_ok_buy} sell_ok={candle_ok_sell}"
        )
    return out


def is_trend_clean(ema50s, ema200s, atrs, lookback=50):
    if len(ema50s) < lookback:
        return False

    valid = 0
    checked = 0

    for i in range(-lookback, 0):
        if ema50s[i] is None or ema200s[i] is None or atrs[i] is None:
            continue

        ema_gap = abs(ema50s[i] - ema200s[i])
        atr = atrs[i]

        if atr > 0:
            checked += 1
            if (ema_gap / atr) > 0.25:
                valid += 1

    if checked == 0:
        return False

    return (valid / checked) > 0.6
