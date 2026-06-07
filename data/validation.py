"""Market-data dataframe validation (data layer).

Extracted from stock_bot_1h.py (decomposition Task 8). Owns the candle-schema
and ordering gate that every cache read and fresh fetch must pass:

  _validate_candles  list-of-dicts with the required OHLC + date keys, at least
                     MIN_CANDLES rows, strictly increasing & unique timestamps.

Fail-closed: anything that is not a long-enough list of well-formed,
chronologically-ordered candle dicts returns False. Behavior is preserved
verbatim; the only external dependency is the MIN_CANDLES threshold, which
remains owned by stock_bot_1h and is read through a thin lazy handle at call
time so the body stays identical and any override is honored. This module
submits no orders, imports no broker SDK, and is credential-free on import.
"""


def _bot():
    """Lazy handle to stock_bot_1h for the MIN_CANDLES threshold. Lazy import
    avoids a data<->bot cycle and keeps this module credential-free on import."""
    import stock_bot_1h as _b
    return _b


def _validate_candles(candles):
    MIN_CANDLES = _bot().MIN_CANDLES
    if not isinstance(candles, list) or len(candles) < MIN_CANDLES:
        return False
    required = {"date", "open", "high", "low", "close"}
    seen = set()
    prev = None
    for c in candles:
        if not isinstance(c, dict) or not required.issubset(c.keys()):
            return False
        d = c["date"]
        if d in seen or (prev is not None and d <= prev):
            return False
        seen.add(d)
        prev = d
    return True
