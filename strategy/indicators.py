"""Pure technical indicators (EMA / RSI / ATR).

Extracted verbatim from stock_bot_1h.py (decomposition Stage 1). These are
fully pure — list/dict in, list out — with no config, broker, state, or I/O
dependencies, which makes them the lowest-risk extraction and trivially
unit-testable. stock_bot_1h.py re-exports them so every existing call site and
external importer keeps working unchanged.

Conventions (unchanged):
  - calculate_ema_series(prices, period): SMA-seeded EMA; first period-1 are None.
  - calculate_rsi_series(prices, period=14): Wilder smoothing; first `period` None.
  - calculate_atr_series(candles, period=14): Wilder smoothing over true range;
    candles are dicts with "high"/"low"/"close".
"""


def calculate_ema_series(prices, period):
    if len(prices) < period:
        return [None] * len(prices)
    k = 2 / (period + 1)
    emas = [None] * (period - 1)
    ema = sum(prices[:period]) / period
    emas.append(ema)
    for price in prices[period:]:
        ema = price * k + ema * (1 - k)
        emas.append(ema)
    return emas


def calculate_rsi_series(prices, period=14):
    if len(prices) < period + 1:
        return [None] * len(prices)
    deltas = [prices[i] - prices[i - 1] for i in range(1, len(prices))]
    gains = [max(d, 0) for d in deltas]
    losses = [abs(min(d, 0)) for d in deltas]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    rsis = [None] * (period)
    rs = avg_gain / avg_loss if avg_loss != 0 else float("inf")
    rsis.append(100 - 100 / (1 + rs))
    for i in range(period, len(deltas)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        rs = avg_gain / avg_loss if avg_loss != 0 else float("inf")
        rsis.append(100 - 100 / (1 + rs))
    return rsis


def calculate_atr_series(candles, period=14):
    if len(candles) < period + 1:
        return [None] * len(candles)
    trs = [None]
    for i in range(1, len(candles)):
        high = candles[i]["high"]
        low  = candles[i]["low"]
        prev_close = candles[i - 1]["close"]
        trs.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    atrs = [None] * period
    atr = sum(trs[1:period + 1]) / period
    atrs.append(atr)
    for i in range(period + 1, len(candles)):
        atr = (atr * (period - 1) + trs[i]) / period
        atrs.append(atr)
    return atrs
