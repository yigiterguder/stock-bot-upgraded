"""Daily stock trading bot — derived from the forex bot architecture.

V1 scope: daily timeframe, no broker API, no intraday logic, long + short via
the same signal logic, paper trading only. Execution model mirrors the forex
bot: signals queue pending orders, fills happen at the NEXT candle open with
a slippage buffer, and same-candle reprocessing is blocked by state.
"""
from alpaca.trading.client import TradingClient
from alpaca.trading.requests import MarketOrderRequest, TakeProfitRequest, StopLossRequest, GetOrdersRequest
from alpaca.trading.enums import OrderSide, TimeInForce, OrderClass, QueryOrderStatus
import csv
import datetime
import json
import math
import os
import yfinance as yf

STRATEGY_VERSION = "STOCK_DAILY_V1"
PAPER_TRADE_STATE_FILE = "paper_trade_state_stock.json"

# ================ ALPACA EXECUTION ================
ALPACA_API_KEY = os.environ.get("ALPACA_API_KEY", "")
ALPACA_API_SECRET = os.environ.get("ALPACA_API_SECRET", "")
ALPACA_PAPER = True

_trading_client = None


def get_trading_client():
    global _trading_client
    if _trading_client is None:
        if not ALPACA_API_KEY or not ALPACA_API_SECRET:
            raise RuntimeError(
                "Alpaca credentials missing: set ALPACA_API_KEY and "
                "ALPACA_API_SECRET environment variables."
            )
        _trading_client = TradingClient(ALPACA_API_KEY, ALPACA_API_SECRET, paper=ALPACA_PAPER)
    return _trading_client


def normalize_order_price(price):
    if price >= 1.0:
        return round(price, 2)
    return round(price, 4)


def get_alpaca_equity():
    acct = get_trading_client().get_account()
    return float(acct.equity)


def has_open_position(symbol):
    try:
        get_trading_client().get_open_position(symbol)
        return True
    except Exception as e:
        status = getattr(e, "status_code", None)
        msg = str(e).lower()
        if status == 404 or "position does not exist" in msg or "not found" in msg:
            return False
        print(f"[ALPACA] get_open_position failed: {type(e).__name__}:{e}")
        return True


def has_open_order(symbol):
    try:
        req = GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol])
        orders = get_trading_client().get_orders(filter=req)
    except Exception as e:
        print(f"[ALPACA] get_orders failed: {type(e).__name__}:{e}")
        return True
    return len(orders) > 0


# ================ P0 PHASE 1 FREEZE ================
# This bot has its own order-submission and pending-entry machinery that does
# NOT route through the shared safety boundary (broker identity, account lock,
# order-intent authorization, safety latch). Until Phase 2 integrates it, every
# risk-increasing capability here is refused AT RUNTIME - not by config, not by
# a comment, and not by ALPACA_PAPER. Read-only analysis / backtest paths are
# unaffected because they never call these functions.
PHASE1_ENTRY_FREEZE = True
_FREEZE_REASON = (
    "stock_bot_daily is FROZEN (P0 Phase 1): it does not route through the "
    "shared broker-identity / account-lock / order-intent / safety-latch "
    "boundary. Entry submission and pending-entry handling are refused until "
    "Phase 2 integration."
)


class DailyBotFrozen(RuntimeError):
    """Raised whenever the frozen daily bot attempts a risk-increasing action."""


def _refuse_frozen(action):
    """Explicit, logged, journaled, fail-closed refusal."""
    print(f"[DAILY FREEZE] {action} REFUSED: {_FREEZE_REASON}")
    try:
        from state.journal import append_execution_journal
        append_execution_journal(
            "DAILY_BOT_FROZEN", "", status="refused_phase1_freeze",
            reason="daily_bot_phase1_freeze", reason_detail=f"{action}: {_FREEZE_REASON}",
        )
    except Exception as e:
        print(f"[JOURNAL WARN] DAILY_BOT_FROZEN: {type(e).__name__}:{e}")
    raise DailyBotFrozen(f"{action}: {_FREEZE_REASON}")


def submit_alpaca_bracket_order(symbol, side, qty, tp_price, sl_price, client_order_id):
    if PHASE1_ENTRY_FREEZE:
        _refuse_frozen(f"bracket order {symbol} {side} qty={qty}")
    req = MarketOrderRequest(
        symbol=symbol,
        qty=qty,
        side=OrderSide.BUY if side == "BUY" else OrderSide.SELL,
        time_in_force=TimeInForce.DAY,
        order_class=OrderClass.BRACKET,
        take_profit=TakeProfitRequest(limit_price=normalize_order_price(tp_price)),
        stop_loss=StopLossRequest(stop_price=normalize_order_price(sl_price)),
        client_order_id=client_order_id,
    )
    return get_trading_client().submit_order(order_data=req)


# ================ LOGGING / DEBUG ================
def log_data(symbol, cache, api_called, **extra):
    parts = [f"symbol={symbol}", f"cache={cache}", f"api_called={api_called}"]
    for k, v in extra.items():
        parts.append(f"{k}={v}")
    print(f"[DATA] {' '.join(parts)}")

# ================ STRATEGY PARAMETERS ================
# Stock execution buffer (replaces FX HALF_SPREAD).
SLIPPAGE_PCT = 0.0005
MIN_SLIPPAGE = 0.01


def get_execution_buffer(price):
    """Price-dependent slippage buffer for stock fills."""
    return max(MIN_SLIPPAGE, price * SLIPPAGE_PCT)


# ATR-based risk.
STOP_LOSS_ATR_MULT = 1.2
TAKE_PROFIT_ATR_MULT = 2.2
COOLDOWN_CANDLES = 10

# Outcome-aware cooldown (overrides COOLDOWN_CANDLES when enabled).
USE_OUTCOME_COOLDOWN = False
COOLDOWN_BARS_AFTER_WIN = COOLDOWN_CANDLES
COOLDOWN_BARS_AFTER_LOSS = 20

# Risk-based sizing.
# NOTE: ACCOUNT_BALANCE is only used as a fallback when Alpaca equity cannot be
# fetched (network error, missing credentials). For live runs, Alpaca equity is
# the source of truth — see main() / fill_pending_paper_order().
ACCOUNT_BALANCE = 10000.0
RISK_PER_TRADE = 0.01

# Trend-strength filter: |EMA50 - EMA200| must be >= this * ATR.
TREND_MIN_ATR_MULT = 0.15

# Pullback entry zone: close within this * ATR of EMA50 on trend side.
PULLBACK_ATR_MULT = 2.5

# Late-entry zone (informational only).
LATE_ZONE_ATR_MULT = 1.3

# EMA50 slope quality filter.
USE_EMA_SLOPE_FILTER = True
EMA_SLOPE_LOOKBACK = 3

# EMA retest filter.
USE_EMA_RETEST_FILTER = False

# ATR regime filter: current ATR within [min, max] * SMA(ATR, N).
USE_ATR_REGIME_FILTER = True
ATR_REGIME_MA = 20
ATR_REGIME_MIN_RATIO = 0.8
ATR_REGIME_MAX_RATIO = 1.8

# Confirmation candle body filter.
USE_CONFIRM_BODY_FILTER = False
CONFIRM_BODY_ATR_MULT = 0.3

# Trade management.
USE_BE_AT_1R = False
USE_PARTIAL_AT_1_5R = False
BE_SPREAD_BUFFER_MULT = 1.0
PARTIAL_CLOSE_FRACTION = 0.5

# RSI continuation bands.
RSI_BUY_LOW, RSI_BUY_HIGH = 30.0, 75.0
RSI_SELL_LOW, RSI_SELL_HIGH = 25.0, 60.0

# Early-exit thresholds.
EARLY_EXIT_RSI_BUY  = -1
EARLY_EXIT_RSI_SELL = 999

MODE = "LONG_ONLY"   # LONG_ONLY / SHORT_ONLY / LONG_SHORT

# ================ INDICATORS ================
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


# ================ STRATEGY EVALUATION ================
def _evaluate_signals(candles, ema50s, ema200s, rsis, atrs, i):
    """Return (buy_signal, sell_signal, atr_at_bar)."""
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

    pullback_buy  = (close >= curr50) and (close - curr50 <= PULLBACK_ATR_MULT * atr)
    pullback_sell = (close <= curr50) and (curr50 - close <= PULLBACK_ATR_MULT * atr)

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

    candle_ok_buy  = close > prev_high
    candle_ok_sell = close < prev_low

    body_ok_buy = True
    body_ok_sell = True
    if USE_CONFIRM_BODY_FILTER:
        body_ok_buy  = (close > open_p) and ((close - open_p) >= CONFIRM_BODY_ATR_MULT * atr)
        body_ok_sell = (close < open_p) and ((open_p - close) >= CONFIRM_BODY_ATR_MULT * atr)

    buy_signal = (
        uptrend and trend_strong and trend_clean and slope_ok_buy and
        pullback_buy and retest_ok_buy and atr_regime_ok and
        rsi_ok_buy and candle_ok_buy and body_ok_buy
    )
    sell_signal = (
        downtrend and trend_strong and trend_clean and slope_ok_sell and
        pullback_sell and retest_ok_sell and atr_regime_ok and
        rsi_ok_sell and candle_ok_sell and body_ok_sell
    )

    if MODE == "LONG_ONLY":
        sell_signal = False
    elif MODE == "SHORT_ONLY":
        buy_signal = False

    return buy_signal, sell_signal, atr


def debug_live_conditions(candles, ema50s, ema200s, rsis, atrs, i):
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

    pullback_buy  = (close >= curr50) and (close - curr50 <= PULLBACK_ATR_MULT * atr)
    pullback_sell = (close <= curr50) and (curr50 - close <= PULLBACK_ATR_MULT * atr)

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

    candle_ok_buy  = close > prev_high
    candle_ok_sell = close < prev_low

    body_ok_buy = True
    body_ok_sell = True
    if USE_CONFIRM_BODY_FILTER:
        body_ok_buy  = (close > open_p) and ((close - open_p) >= CONFIRM_BODY_ATR_MULT * atr)
        body_ok_sell = (close < open_p) and ((open_p - close) >= CONFIRM_BODY_ATR_MULT * atr)

    return {
        "uptrend": uptrend,
        "downtrend": downtrend,
        "trend_strong": trend_strong,
        "trend_clean": trend_clean,
        "slope_ok_buy": slope_ok_buy,
        "slope_ok_sell": slope_ok_sell,
        "pullback_buy": pullback_buy,
        "pullback_sell": pullback_sell,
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

def rank_setup(direction, close, ema50, ema200, atr):
    if atr is None or atr <= 0 or ema50 is None or ema200 is None:
        return "C"

    ema_gap_atr = abs(ema50 - ema200) / atr
    dist_atr = abs(close - ema50) / atr

    if ema_gap_atr >= 0.35 and dist_atr <= 1.25:
        return "A"
    if ema_gap_atr >= 0.15 and dist_atr <= PULLBACK_ATR_MULT:
        return "B"
    return "C"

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

# ================ RISK / POSITION SIZING ================
def _cooldown_after_exit(pnl_dollars):
    if not USE_OUTCOME_COOLDOWN:
        return COOLDOWN_CANDLES
    return COOLDOWN_BARS_AFTER_WIN if pnl_dollars > 0 else COOLDOWN_BARS_AFTER_LOSS


def _compute_sl_tp(direction, entry_price, atr):
    if direction == "BUY":
        sl = entry_price - atr * STOP_LOSS_ATR_MULT
        tp = entry_price + atr * TAKE_PROFIT_ATR_MULT
    else:
        sl = entry_price + atr * STOP_LOSS_ATR_MULT
        tp = entry_price - atr * TAKE_PROFIT_ATR_MULT
    return sl, tp


def _early_exit_reason(direction, curr50, curr200, rsi):
    return None


def _finalize_trade(pos, exit_price, exit_date, exit_idx, result, balance):
    if pos["direction"] == "BUY":
        price_move = exit_price - pos["entry_price"]
    else:
        price_move = pos["entry_price"] - exit_price
    pnl_dollars = price_move * pos["position_size"]
    new_balance = balance + pnl_dollars
    balance_before = pos["balance_before"]
    original_risk = pos.get("original_risk_dollars", pos["risk_dollars"])
    r_multiple = (pnl_dollars / original_risk) if original_risk > 0 else 0.0
    pnl_pct = (pnl_dollars / balance_before * 100) if balance_before > 0 else 0.0
    trade = {
        "direction": pos["direction"],
        "signal_date": pos["signal_date"],
        "entry_date": pos["entry_date"],
        "exit_date": exit_date,
        "entry_price": pos["entry_price"],
        "exit_price": exit_price,
        "sl_price": pos["sl_price"],
        "tp_price": pos["tp_price"],
        "atr_at_entry": pos["atr_at_entry"],
        "position_size": pos["position_size"],
        "risk_dollars": pos["risk_dollars"],
        "pnl_dollars": pnl_dollars,
        "pnl_pct": pnl_pct,
        "r_multiple": r_multiple,
        "duration_candles": exit_idx - pos["entry_idx"],
        "balance_before": balance_before,
        "balance_after": new_balance,
        "result": result,
        "be_triggered": pos.get("be_triggered", False),
        "partial_taken": pos.get("partial_taken", False),
        "setup_rank": pos.get("setup_rank", ""),
    }
    return trade, new_balance


# ================ BACKTEST ENGINE ================
def _tally_filter_rejects(counts, candles, ema50s, ema200s, rsis, atrs, i):
    dbg = debug_live_conditions(candles, ema50s, ema200s, rsis, atrs, i)
    if not isinstance(dbg, dict) or "error" in dbg:
        return

    if dbg["uptrend"]:
      checks = [
        ("trend_strong", "trend_strong"),
        ("trend_clean", "trend_clean"),
        ("slope_ok_buy", "slope"),
        ("pullback_buy", "pullback"),
        ("retest_ok_buy", "retest"),
        ("atr_regime_ok", "atr_regime"),
        ("rsi_ok_buy", "rsi"),
        ("candle_ok_buy", "candle"),
        ("body_ok_buy", "body"),
    ]
    elif dbg["downtrend"]:
      checks = [
        ("trend_strong", "trend_strong"),
        ("trend_clean", "trend_clean"),
        ("slope_ok_sell", "slope"),
        ("pullback_sell", "pullback"),
        ("retest_ok_sell", "retest"),
        ("atr_regime_ok", "atr_regime"),
        ("rsi_ok_sell", "rsi"),
        ("candle_ok_sell", "candle"),
        ("body_ok_sell", "body"),
    ]
    else:
        counts["no_trend"] += 1
        return

    for key, label in checks:
        if not dbg.get(key, True):
            counts[label] += 1


def backtest(candles, ema50s, ema200s, rsis, atrs):
    trades = []
    trade_events = []
    position = None
    pending = None
    cooldown_remaining = 0
    buy_reset = True
    sell_reset = True
    balance = ACCOUNT_BALANCE
    buy_signals = 0
    sell_signals = 0

    filter_rejects = {
    "no_trend": 0,
    "trend_strong": 0,
    "trend_clean": 0,
    "slope": 0,
    "pullback": 0,
    "retest": 0,
    "atr_regime": 0,
    "rsi": 0,
    "candle": 0,
    "body": 0,
}

    valid_points = sum(
        1 for a, b in zip(ema50s, ema200s) if a is not None and b is not None
    )

    for i in range(1, len(candles)):
        c = candles[i]
        curr50, curr200 = ema50s[i], ema200s[i]
        prev50, prev200 = ema50s[i - 1], ema200s[i - 1]
        if None in (prev50, prev200, curr50, curr200):
            continue

        open_p = c["open"]
        high, low, close, d = c["high"], c["low"], c.get("adjusted_close", c["close"]), c["date"]
        rsi = rsis[i]

        if cooldown_remaining > 0:
            cooldown_remaining -= 1

        if not buy_reset and close > curr50 * 1.002:
            buy_reset = True
        if not sell_reset and close < curr50 * 0.998:
            sell_reset = True

        # 1. Fill any pending order at this candle's OPEN.
        if pending is not None:
            direction = pending["direction"]
            atr_sig = pending["atr_at_signal"]
            setup_rank = pending.get("setup_rank", "A")
            modeled_entry = pending.get("modeled_entry")

            can_fill = (
                position is None
                and cooldown_remaining == 0
                and atr_sig is not None
                and atr_sig > 0
                and ((direction == "BUY" and buy_reset) or
                     (direction == "SELL" and sell_reset))
            )

            if can_fill:
                gap_action = "full"
                size_mult = 1.0

                if modeled_entry is not None:
                    gap_size = abs(open_p - modeled_entry)

                    if gap_size > 0.35 * atr_sig:
                        pending = None
                        continue
                    elif gap_size > 0.20 * atr_sig:
                        gap_action = "half"
                        size_mult = 0.5

                if setup_rank == "B":
                    size_mult *= 0.5

                buf = get_execution_buffer(open_p)
                if direction == "BUY":
                    entry_price = open_p + buf
                else:
                    entry_price = open_p - buf

                sl_price, tp_price = _compute_sl_tp(direction, entry_price, atr_sig)

                risk_per_unit = abs(entry_price - sl_price)
                risk_dollars = balance * RISK_PER_TRADE * size_mult
                position_size = risk_dollars / risk_per_unit if risk_per_unit > 0 else 0.0

                position = {
                    "direction": direction,
                    "entry_price": entry_price,
                    "entry_date": d,
                    "entry_idx": i,
                    "signal_date": pending["signal_date"],
                    "sl_price": sl_price,
                    "tp_price": tp_price,
                    "atr_at_entry": atr_sig,
                    "position_size": position_size,
                    "original_size": position_size,
                    "risk_dollars": risk_dollars,
                    "original_risk_dollars": risk_dollars,
                    "risk_per_unit": risk_per_unit,
                    "balance_before": balance,
                    "be_triggered": False,
                    "partial_taken": False,
                    "setup_rank": setup_rank,
                    "modeled_entry": modeled_entry,
                    "actual_open": open_p,
                    "gap_action": gap_action,
                }

            pending = None

        # 2. SL/TP check.
        if position is not None and position["entry_idx"] != i:
            pos = position
            if pos["direction"] == "BUY":
                sl_hit = low <= pos["sl_price"]
                tp_hit = high >= pos["tp_price"]
            else:
                sl_hit = high >= pos["sl_price"]
                tp_hit = low <= pos["tp_price"]

            if sl_hit or tp_hit:
                if sl_hit:
                    result = "SL"
                    raw_exit = pos["sl_price"]
                else:
                    result = "TP"
                    raw_exit = pos["tp_price"]

                buf = get_execution_buffer(raw_exit)
                if pos["direction"] == "BUY":
                    exit_price = raw_exit - buf
                else:
                    exit_price = raw_exit + buf

                trade, balance = _finalize_trade(pos, exit_price, d, i, result, balance)
                trades.append(trade)
                closed_dir = pos["direction"]
                position = None
                cooldown_remaining = _cooldown_after_exit(trade["pnl_dollars"])
                if closed_dir == "BUY":
                    buy_reset = False
                else:
                    sell_reset = False

        # 2b. Early exit.
        if position is not None and position["entry_idx"] != i:
            pos = position
            reason = _early_exit_reason(pos["direction"], curr50, curr200, rsi)
            if reason is not None:
                buf = get_execution_buffer(close)
                if pos["direction"] == "BUY":
                    exit_price = close - buf
                else:
                    exit_price = close + buf
                trade, balance = _finalize_trade(
                    pos, exit_price, d, i, f"early_{reason}", balance
                )
                trades.append(trade)
                closed_dir = pos["direction"]
                position = None
                cooldown_remaining = COOLDOWN_CANDLES
                if closed_dir == "BUY":
                    buy_reset = False
                else:
                    sell_reset = False

        # 2c. Trade management: BE at +1R / partial close at +1.5R.
        if position is not None and position["entry_idx"] != i \
                and (USE_BE_AT_1R or USE_PARTIAL_AT_1_5R):
            pos = position
            rpu = pos["risk_per_unit"]
            if rpu > 0:
                if pos["direction"] == "BUY":
                    r_reached = (high - pos["entry_price"]) / rpu
                else:
                    r_reached = (pos["entry_price"] - low) / rpu

                if USE_PARTIAL_AT_1_5R and not pos["partial_taken"] and r_reached >= 1.5:
                    if pos["direction"] == "BUY":
                        target = pos["entry_price"] + 1.5 * rpu
                        buf = get_execution_buffer(target)
                        partial_exit = target - buf
                        price_move = partial_exit - pos["entry_price"]
                    else:
                        target = pos["entry_price"] - 1.5 * rpu
                        buf = get_execution_buffer(target)
                        partial_exit = target + buf
                        price_move = pos["entry_price"] - partial_exit

                    partial_size = pos["original_size"] * PARTIAL_CLOSE_FRACTION
                    partial_pnl = price_move * partial_size
                    balance_before_partial = balance
                    balance += partial_pnl
                    orig_risk = pos["original_risk_dollars"]
                    partial_r = partial_pnl / orig_risk if orig_risk > 0 else 0.0
                    trade_events.append({
                        "event": "partial_tp",
                        "direction": pos["direction"],
                        "signal_date": pos["signal_date"],
                        "entry_date": pos["entry_date"],
                        "event_date": d,
                        "entry_price": pos["entry_price"],
                        "event_price": partial_exit,
                        "position_size": partial_size,
                        "risk_dollars": orig_risk * PARTIAL_CLOSE_FRACTION,
                        "pnl_dollars": partial_pnl,
                        "r_multiple": partial_r,
                        "balance_before": balance_before_partial,
                        "balance_after": balance,
                    })
                    pos["position_size"] -= partial_size
                    pos["risk_dollars"] *= (1 - PARTIAL_CLOSE_FRACTION)
                    pos["partial_taken"] = True
                    be_buf = get_execution_buffer(pos["entry_price"])
                    if pos["direction"] == "BUY":
                        pos["sl_price"] = pos["entry_price"] + BE_SPREAD_BUFFER_MULT * be_buf
                    else:
                        pos["sl_price"] = pos["entry_price"] - BE_SPREAD_BUFFER_MULT * be_buf
                    pos["be_triggered"] = True
                elif USE_BE_AT_1R and not pos["be_triggered"] and r_reached >= 1.0:
                    be_buf = get_execution_buffer(pos["entry_price"])
                    if pos["direction"] == "BUY":
                        pos["sl_price"] = pos["entry_price"] + BE_SPREAD_BUFFER_MULT * be_buf
                    else:
                        pos["sl_price"] = pos["entry_price"] - BE_SPREAD_BUFFER_MULT * be_buf
                    pos["be_triggered"] = True

        # 3. Detect signal; queue pending for next candle's open.
        buy_signal, sell_signal, atr_now = _evaluate_signals(
            candles, ema50s, ema200s, rsis, atrs, i
        )
        if buy_signal:
            buy_signals += 1
        if sell_signal:
            sell_signals += 1
        if not buy_signal and not sell_signal:
            _tally_filter_rejects(
                filter_rejects, candles, ema50s, ema200s, rsis, atrs, i
            )

        if position is None and pending is None and i + 1 < len(candles):
            if buy_signal and cooldown_remaining == 0 and buy_reset:
                rank = rank_setup("BUY", close, curr50, curr200, atr_now)
                if rank != "C":
                    buf = get_execution_buffer(close)
                    modeled_entry = close + buf
                    pending = {
                        "direction": "BUY",
                        "signal_date": d,
                        "signal_idx": i,
                        "atr_at_signal": atr_now,
                        "setup_rank": rank,
                        "modeled_entry": modeled_entry,
                    }

            elif sell_signal and cooldown_remaining == 0 and sell_reset:
                rank = rank_setup("SELL", close, curr50, curr200, atr_now)
                if rank != "C":
                    buf = get_execution_buffer(close)
                    modeled_entry = close - buf
                    pending = {
                        "direction": "SELL",
                        "signal_date": d,
                        "signal_idx": i,
                        "atr_at_signal": atr_now,
                        "setup_rank": rank,
                        "modeled_entry": modeled_entry,
                    }

    # Force-close any still-open position at the last candle's close.
    if position is not None:
        last = candles[-1]
        last_close = last["close"]
        pos = position
        buf = get_execution_buffer(last_close)
        if pos["direction"] == "BUY":
            exit_price = last_close - buf
        else:
            exit_price = last_close + buf
        trade, balance = _finalize_trade(
            pos, exit_price, last["date"], len(candles) - 1, "forced_close", balance
        )
        trades.append(trade)

    return trades, trade_events, buy_signals, sell_signals, valid_points, filter_rejects


# ================ REPORTING / METRICS ================
def compute_metrics(trades, trade_events=None):
    if not trades:
        return None
    
    if trade_events is None:
        trade_events = []
    wins = sum(1 for t in trades if t["pnl_dollars"] > 0)
    losses = len(trades) - wins
    win_rate = wins / len(trades) * 100

    win_pnls  = [t["pnl_dollars"] for t in trades if t["pnl_dollars"] > 0]
    loss_pnls = [t["pnl_dollars"] for t in trades if t["pnl_dollars"] <= 0]
    avg_win_dollars  = sum(win_pnls)  / len(win_pnls)  if win_pnls  else 0.0
    avg_loss_dollars = sum(loss_pnls) / len(loss_pnls) if loss_pnls else 0.0
    gross_profit = sum(win_pnls)
    gross_loss   = abs(sum(loss_pnls))
    profit_factor = gross_profit / gross_loss if gross_loss != 0 else float("inf")

    total_pnl_dollars = sum(t["pnl_dollars"] for t in trades)
    starting_balance = trades[0]["balance_before"]
    ending_balance = trades[-1]["balance_after"]
    total_return_pct = (ending_balance / starting_balance - 1) * 100 if starting_balance > 0 else 0.0

    r_multiples = [t["r_multiple"] for t in trades]
    avg_r = sum(r_multiples) / len(r_multiples)
    if len(r_multiples) > 1:
        var = sum((r - avg_r) ** 2 for r in r_multiples) / (len(r_multiples) - 1)
        std = math.sqrt(var)
        sharpe_like = (avg_r / std) if std > 0 else 0.0
    else:
        sharpe_like = 0.0

    peak = starting_balance
    max_dd_dollars = 0.0
    max_dd_pct = 0.0
    for t in trades:
        bal = t["balance_after"]
        if bal > peak:
            peak = bal
        dd = peak - bal
        if dd > max_dd_dollars:
            max_dd_dollars = dd
        pct = (dd / peak * 100) if peak > 0 else 0.0
        if pct > max_dd_pct:
            max_dd_pct = pct

    best_win_streak = best_loss_streak = cur_win = cur_loss = 0
    for t in trades:
        if t["pnl_dollars"] > 0:
            cur_win += 1
            cur_loss = 0
        else:
            cur_loss += 1
            cur_win = 0
        best_win_streak  = max(best_win_streak,  cur_win)
        best_loss_streak = max(best_loss_streak, cur_loss)

    exit_breakdown = {}
    for t in trades:
        exit_breakdown[t["result"]] = exit_breakdown.get(t["result"], 0) + 1

    monthly = {}
    for t in trades:
        key = t["entry_date"][:7]
        m = monthly.setdefault(key, {"trades": 0, "wins": 0, "pnl_dollars": 0.0})
        m["trades"] += 1
        m["pnl_dollars"] += t["pnl_dollars"]
        if t["pnl_dollars"] > 0:
            m["wins"] += 1

    be_triggered_count = sum(1 for t in trades if t.get("be_triggered"))
    partial_close_count = sum(1 for e in trade_events if e.get("event") == "partial_tp")

    return {
        "wins": wins,
        "losses": losses,
        "win_rate": win_rate,
        "total_pnl_dollars": total_pnl_dollars,
        "starting_balance": starting_balance,
        "ending_balance": ending_balance,
        "total_return_pct": total_return_pct,
        "avg_win_dollars": avg_win_dollars,
        "avg_loss_dollars": avg_loss_dollars,
        "profit_factor": profit_factor,
        "avg_r_multiple": avg_r,
        "expectancy_r": avg_r,
        "sharpe_like": sharpe_like,
        "max_drawdown_dollars": max_dd_dollars,
        "max_drawdown_pct": max_dd_pct,
        "best_win_streak": best_win_streak,
        "best_loss_streak": best_loss_streak,
        "exit_breakdown": exit_breakdown,
        "monthly": monthly,
        "be_triggered_count": be_triggered_count,
        "partial_close_count": partial_close_count,
    }


BATCH_SYMBOLS = ["AAPL","MSFT","NVDA","TSLA","AMZN","META","GOOGL"]


# ================ DATA FEED ================
def _validate_candles(candles):
    if not isinstance(candles, list) or len(candles) < 250:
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


def _cache_file(symbol):
    return f"cache_stock_{symbol}.json"


def _load_cache(symbol):
    cache_file = _cache_file(symbol)
    if not os.path.exists(cache_file):
        return None
    try:
        with open(cache_file) as f:
            payload = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        print(f"[DATA] cache_read_failed symbol={symbol} error={type(e).__name__}:{e}")
        return None

    if not isinstance(payload, dict) or not _validate_candles(payload.get("candles")):
        return None
    return payload


def _save_cache_atomic(symbol, payload):
    cache_file = _cache_file(symbol)
    tmp_file = cache_file + ".tmp"
    try:
        with open(tmp_file, "w") as f:
            json.dump(payload, f)
        os.replace(tmp_file, cache_file)
    except Exception as e:
        print(f"[DATA] cache_write_failed symbol={symbol} file={cache_file} error={type(e).__name__}:{e}")
        try:
            os.remove(tmp_file)
        except OSError:
            pass


def _cache_is_fresh(payload):
    if payload.get("stale"):
        return False
    candles = payload.get("candles")
    if not candles:
        return False

    last_date = candles[-1].get("date")
    if not last_date:
        return False

    today = datetime.date.today()
    last_dt = datetime.date.fromisoformat(last_date)

    # Daily stock data için:
    # Eğer bugün weekend ise son trading day cuma olabilir.
    # Basit yaklaşım: cache son 3 gün içindeyse fresh kabul et.
    return (today - last_dt).days <= 3


def fetch_candles(symbol):
    cache_payload = _load_cache(symbol)
    cache_status = "MISSING" if cache_payload is None else ("FRESH" if _cache_is_fresh(cache_payload) else "STALE")

    if cache_status == "FRESH":
        log_data(symbol, "FRESH", "no", candles=len(cache_payload["candles"]))
        print(f"  Using cached data for {symbol}")
        return cache_payload["candles"]

    try:
        ticker = yf.Ticker(symbol)
        hist = ticker.history(period="10y", interval="1d", auto_adjust=False)

        if hist is None or hist.empty:
            if cache_payload is not None:
                cache_payload["stale"] = True
                _save_cache_atomic(symbol, cache_payload)
                log_data(symbol, cache_status, "yes", api_result="empty_history", stale="true",
                         candles=len(cache_payload["candles"]))
                print(f"  [{symbol}] Empty history from yfinance. Using stale cache.")
                return cache_payload["candles"]
            log_data(symbol, "MISSING", "yes", api_result="empty_history")
            print(f"  [{symbol}] No data returned from yfinance.")
            return None

        candles = []
        for idx, row in hist.iterrows():
            close_val = row["Close"]
            adj_close_val = row["Adj Close"] if "Adj Close" in hist.columns else row["Close"]

            if any(v is None for v in [row["Open"], row["High"], row["Low"], close_val]):
                continue

            candles.append({
                "date": idx.strftime("%Y-%m-%d"),
                "open": float(row["Open"]),
                "high": float(row["High"]),
                "low": float(row["Low"]),
                "close": float(close_val),
                "adjusted_close": float(adj_close_val),
                "volume": float(row["Volume"]) if "Volume" in hist.columns else 0.0,
            })

        if not _validate_candles(candles):
            if cache_payload is not None:
                cache_payload["stale"] = True
                _save_cache_atomic(symbol, cache_payload)
                log_data(symbol, cache_status, "yes", api_result="invalid_data", stale="true",
                         candles=len(cache_payload["candles"]))
                print(f"  [{symbol}] yfinance data failed validation. Using stale cache.")
                return cache_payload["candles"]
            log_data(symbol, "MISSING", "yes", api_result="invalid_data")
            print(f"  [{symbol}] yfinance data failed validation.")
            return None

        new_payload = {
            "symbol": symbol,
            "source": "yfinance",
            "timeframe": "daily",
            "last_api_success_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "stale": False,
            "candles": candles,
        }
        _save_cache_atomic(symbol, new_payload)
        log_data(symbol, cache_status, "yes", api_result="ok", candles=len(candles))
        print(f"  Cached {len(candles)} candles to {os.path.abspath(_cache_file(symbol))}")
        return candles

    except Exception as e:
        err = f"{type(e).__name__}:{e}"
        if cache_payload is not None:
            cache_payload["stale"] = True
            _save_cache_atomic(symbol, cache_payload)
            log_data(symbol, cache_status, "yes", api_result="network_error",
                     error=err, stale="true", candles=len(cache_payload["candles"]))
            print(f"  [{symbol}] yfinance error: {e}. Using stale cache.")
            return cache_payload["candles"]

        log_data(symbol, "MISSING", "yes", api_result="network_error", error=err)
        print(f"  [{symbol}] yfinance error: {e}")
        return None


# ================ LIVE SIGNAL ================
def check_live_setup(candles, ema50s, ema200s, rsis, atrs, balance=ACCOUNT_BALANCE):
    i = len(candles) - 1
    buy_signal, sell_signal, atr = _evaluate_signals(candles, ema50s, ema200s, rsis, atrs, i)
    if not (buy_signal or sell_signal) or atr is None or atr <= 0:
        return None

    last_daily_close = candles[i].get("adjusted_close", candles[i]["close"])
    direction = "BUY" if buy_signal else "SELL"
    buf = get_execution_buffer(last_daily_close)
    if direction == "BUY":
        entry = last_daily_close + buf
    else:
        entry = last_daily_close - buf
    sl, tp = _compute_sl_tp(direction, entry, atr)

    risk_per_unit = abs(entry - sl)
    risk_dollars = balance * RISK_PER_TRADE
    position_size = risk_dollars / risk_per_unit if risk_per_unit > 0 else 0.0

    rank = rank_setup(direction, last_daily_close, ema50s[i], ema200s[i], atr)
    if rank == "C":
        return None

    if rank == "B":
        risk_dollars *= 0.5
        position_size *= 0.5

    if direction == "BUY":
        rr = (tp - entry) / (entry - sl) if entry > sl else 0.0
    else:
        rr = (entry - tp) / (sl - entry) if sl > entry else 0.0

    return {
        "direction": direction,
        "entry": entry,
        "sl": sl,
        "tp": tp,
        "atr": atr,
        "rr": rr,
        "position_size": position_size,
        "risk_dollars": risk_dollars,
        "balance": balance,
        "status": "PENDING_NEXT_OPEN",
        "setup_rank": rank,
    }


def save_latest_signal_json(symbol, setup):
    filename = f"latest_signal_{symbol}_{STRATEGY_VERSION.lower()}.json"
    timestamp = datetime.datetime.now().isoformat(timespec="seconds")
    if setup is None:
        payload = {
            "strategy_version": STRATEGY_VERSION,
            "symbol": symbol,
            "timestamp": timestamp,
            "status": "NO_SETUP",
        }
    else:
        payload = {
            "strategy_version": STRATEGY_VERSION,
            "symbol": symbol,
            "timestamp": timestamp,
            "status": setup["status"],
            "direction": setup["direction"],
            "indicative_entry": round(setup["entry"], 4),
            "stop_loss": round(setup["sl"], 4),
            "take_profit": round(setup["tp"], 4),
            "atr": round(setup["atr"], 4),
            "rr_ratio": round(setup["rr"], 4),
            "position_size": round(setup["position_size"], 2),
            "risk_dollars": round(setup["risk_dollars"], 2),
            "account_balance": round(setup["balance"], 2),
            "execution_note": "Fill at NEXT candle open +/- execution buffer",
            "setup_rank": setup.get("setup_rank", ""),
        }
    with open(filename, "w") as f:
        json.dump(payload, f, indent=2)
    return filename


def append_signal_journal(symbol, candles, ema50s, ema200s, rsis, atrs, setup):
    filename = f"signals_{symbol}_{STRATEGY_VERSION.lower()}.csv"
    file_exists = os.path.exists(filename)

    i = len(candles) - 1
    current_price = candles[i].get("adjusted_close", candles[i]["close"])
    ema50  = ema50s[i]
    ema200 = ema200s[i]
    rsi    = rsis[i]
    atr    = atrs[i]

    if setup is None:
        status = "NO_SETUP"
        direction = entry = sl = tp = size = setup_rank = ""
    else:
        status = setup["status"]
        direction = setup["direction"]
        entry  = f"{setup['entry']:.4f}"
        sl     = f"{setup['sl']:.4f}"
        tp     = f"{setup['tp']:.4f}"
        size   = f"{setup['position_size']:.2f}"
        setup_rank = setup.get("setup_rank", "")

    def fmt(v, prec=4):
        return f"{v:.{prec}f}" if v is not None else ""

    timestamp = datetime.datetime.now().isoformat(timespec="seconds")

    with open(filename, "a", newline="") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow([
                "timestamp", "symbol", "strategy_version", "status", "direction",
                "current_price", "ema50", "ema200", "rsi", "atr",
                "indicative_entry", "stop_loss", "take_profit", "position_size", "setup_rank",
            ])
        writer.writerow([
            timestamp, symbol, STRATEGY_VERSION, status, direction,
            fmt(current_price), fmt(ema50), fmt(ema200),
            fmt(rsi, 2), fmt(atr),
            entry, sl, tp, size, setup_rank,
        ])
    return filename


def save_live_state_json(symbol, candles, ema50s, ema200s, rsis, atrs, signal_status, debug):
    i = len(candles) - 1
    ema50 = ema50s[i]
    ema200 = ema200s[i]
    trend_bias = None
    if ema50 is not None and ema200 is not None:
        if ema50 > ema200:
            trend_bias = "BUY"
        elif ema50 < ema200:
            trend_bias = "SELL"
        else:
            trend_bias = "FLAT"

    payload = {
        "symbol": symbol,
        "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
        "current_price": candles[i].get("adjusted_close", candles[i]["close"]),
        "ema50": ema50,
        "ema200": ema200,
        "rsi": rsis[i],
        "atr": atrs[i],
        "trend_bias": trend_bias,
        "signal_status": signal_status,
        "debug": debug,
    }
    filename = f"live_state_{symbol}_{STRATEGY_VERSION.lower()}.json"
    with open(filename, "w") as f:
        json.dump(payload, f, indent=2)
    return filename


def save_trades_csv(symbol, trades):
    filename = f"trades_{symbol}_{STRATEGY_VERSION.lower()}.csv"
    with open(filename, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "symbol", "direction", "signal_date", "entry_date", "exit_date",
            "entry_price", "exit_price", "sl_price", "tp_price",
            "atr_at_entry", "position_size", "risk_dollars",
            "pnl_dollars", "pnl_pct", "r_multiple",
            "duration_candles", "balance_before", "balance_after", "result",
            "setup_rank",
        ])
        for t in trades:
            writer.writerow([
                symbol, t["direction"], t["signal_date"], t["entry_date"], t["exit_date"],
                f"{t['entry_price']:.4f}", f"{t['exit_price']:.4f}",
                f"{t['sl_price']:.4f}", f"{t['tp_price']:.4f}",
                f"{t['atr_at_entry']:.4f}", f"{t['position_size']:.2f}",
                f"{t['risk_dollars']:.2f}",
                f"{t['pnl_dollars']:.2f}", f"{t['pnl_pct']:.4f}",
                f"{t['r_multiple']:.4f}",
                t["duration_candles"],
                f"{t['balance_before']:.2f}", f"{t['balance_after']:.2f}",
                t["result"],
                t.get("setup_rank", ""),
            ])
    return filename


# ================ PAPER TRADE STATE ================
def _ensure_paper_state_defaults(state):
    state.pop("balance", None)
    state.setdefault("pending_orders", {})
    state.setdefault("last_processed_candle_date", {})
    state.setdefault("cooldown_remaining", {})
    state.setdefault("buy_reset", {})
    state.setdefault("sell_reset", {})
    state.setdefault("last_submitted_bar_time", {})
    state.setdefault("last_client_order_id", {})
    return state


def load_paper_trade_state():
    if not os.path.exists(PAPER_TRADE_STATE_FILE):
        return _ensure_paper_state_defaults({})
    try:
        with open(PAPER_TRADE_STATE_FILE, "r") as f:
            return _ensure_paper_state_defaults(json.load(f))
    except (OSError, json.JSONDecodeError):
        return _ensure_paper_state_defaults({})


def save_paper_trade_state(state):
    tmp = PAPER_TRADE_STATE_FILE + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, PAPER_TRADE_STATE_FILE)
    except Exception as e:
        print(f"[DATA] paper_state_write_failed error={type(e).__name__}:{e}")
        try:
            os.remove(tmp)
        except OSError:
            pass


def queue_pending_paper_order(state, symbol, setup, signal_date):
    if PHASE1_ENTRY_FREEZE:
        _refuse_frozen(f"queue pending entry {symbol} {setup.get('direction', '')}")
    state["pending_orders"][symbol] = {
        "direction": setup["direction"],
        "signal_date": signal_date,
        "atr_at_signal": setup["atr"],
        "modeled_entry": setup["entry"],
        "setup_rank": setup.get("setup_rank", ""),
    }


def fill_pending_paper_order(state, symbol, candle):
    pending = state["pending_orders"].get(symbol)
    if pending is None:
        return None
    if PHASE1_ENTRY_FREEZE:
        _refuse_frozen(f"execute pending entry {symbol} {pending.get('direction', '')}")

    candle_date = candle["date"]
    signal_date = pending["signal_date"]

    if candle_date == signal_date:
        return None

    if state["last_submitted_bar_time"].get(symbol) == candle_date:
        return None

    direction = pending["direction"]
    atr_sig = pending.get("atr_at_signal")
    cd = state["cooldown_remaining"].get(symbol, 0)
    setup_rank = pending.get("setup_rank", "A")
    reset_ok = (
        (direction == "BUY" and state["buy_reset"].get(symbol, True))
        or (direction == "SELL" and state["sell_reset"].get(symbol, True))
    )
    if cd > 0 or atr_sig is None or atr_sig <= 0 or not reset_ok:
        del state["pending_orders"][symbol]
        return None

    if has_open_position(symbol):
        print(f"[ALPACA SKIP] {symbol} already has open position")
        del state["pending_orders"][symbol]
        return None
    if has_open_order(symbol):
        print(f"[ALPACA SKIP] {symbol} already has open order")
        del state["pending_orders"][symbol]
        return None

    open_p = candle["open"]
    modeled_entry = pending.get("modeled_entry")

    size_mult = 1.0
    if setup_rank == "B":
        size_mult *= 0.5

    if modeled_entry is not None and atr_sig > 0:
        gap_size = abs(open_p - modeled_entry)
        if gap_size > 0.35 * atr_sig:
            del state["pending_orders"][symbol]
            print(f"[ALPACA CANCEL] {symbol} gap too large")
            return None
        elif gap_size > 0.20 * atr_sig:
            size_mult *= 0.5

    buf = get_execution_buffer(open_p)
    entry_price = open_p + buf if direction == "BUY" else open_p - buf
    sl_price, tp_price = _compute_sl_tp(direction, entry_price, atr_sig)
    risk_per_unit = abs(entry_price - sl_price)

    try:
        account_equity = get_alpaca_equity()
    except Exception as e:
        print(f"[ALPACA ERROR] {symbol} get_account failed: {type(e).__name__}:{e}")
        return None

    risk_dollars = account_equity * RISK_PER_TRADE * size_mult
    position_size = (risk_dollars / risk_per_unit) if risk_per_unit > 0 else 0.0
    qty = max(1, int(position_size))

    client_order_id = (
        f"{STRATEGY_VERSION}_{symbol}_{direction}_"
        f"sig{signal_date}_bar{candle_date}"
    )

    try:
        order = submit_alpaca_bracket_order(
            symbol, direction, qty, tp_price, sl_price, client_order_id
        )
    except Exception as e:
        print(f"[ALPACA ERROR] {symbol} submit failed: {type(e).__name__}:{e}")
        return None

    state["last_submitted_bar_time"][symbol] = candle_date
    state["last_client_order_id"][symbol] = client_order_id
    del state["pending_orders"][symbol]

    print(
        f"[ALPACA SUBMITTED] {symbol} {direction} qty={qty} "
        f"tp={tp_price:.2f} sl={sl_price:.2f} client_id={client_order_id}"
    )
    return {
        "symbol": symbol,
        "direction": direction,
        "qty": qty,
        "tp": tp_price,
        "sl": sl_price,
        "client_order_id": client_order_id,
        "alpaca_order_id": getattr(order, "id", None),
    }

# ================ MAIN ENTRYPOINTS ================
def main():
    live_symbols = BATCH_SYMBOLS

    state = load_paper_trade_state()

    def fetch_equity_or_fallback(label):
        try:
            eq = get_alpaca_equity()
            print(f"[ALPACA EQUITY {label}] ${eq:.2f}")
            return eq, True
        except Exception as e:
            print(f"[ALPACA EQUITY {label}] fetch failed: {type(e).__name__}:{e}")
            print(f"[ALPACA EQUITY {label}] falling back to ACCOUNT_BALANCE=${ACCOUNT_BALANCE:.2f}")
            return ACCOUNT_BALANCE, False

    equity_start, equity_live = fetch_equity_or_fallback("START")

    symbol_summaries = []

    for symbol in live_symbols:
        print(f"\nRunning LIVE signal for: {symbol}")

        candles = fetch_candles(symbol)
        if not candles:
            print("No data")
            continue

        prices = [c.get("adjusted_close", c["close"]) for c in candles]
        ema50s = calculate_ema_series(prices, 50)
        ema200s = calculate_ema_series(prices, 200)
        rsis = calculate_rsi_series(prices, 14)
        atrs = calculate_atr_series(candles, 14)

        i = len(candles) - 1
        last_candle = candles[i]
        candle_date = last_candle["date"]
        last_daily_close = last_candle.get("adjusted_close", last_candle["close"])
        ema50 = ema50s[i]
        ema200 = ema200s[i]
        rsi = rsis[i]
        atr = atrs[i]

        print(f"Last daily close: {last_daily_close:.4f}")
        print(f"EMA50: {ema50:.4f}" if ema50 is not None else "EMA50: N/A")
        print(f"EMA200: {ema200:.4f}" if ema200 is not None else "EMA200: N/A")
        print(f"RSI: {rsi:.2f}" if rsi is not None else "RSI: N/A")
        print(f"ATR: {atr:.4f}" if atr is not None else "ATR: N/A")

        trend_bias = None
        if ema50 is not None and ema200 is not None:
            trend_bias = "BUY" if ema50 > ema200 else ("SELL" if ema50 < ema200 else "FLAT")
            print(f"Trend bias: {trend_bias}")

        setup = check_live_setup(
            candles, ema50s, ema200s, rsis, atrs, balance=equity_start
        )

        signal_status = "NO_TRADE"
        if setup is not None:
            signal_status = setup["direction"]
            print(f"{symbol} -> {signal_status} ({setup.get('setup_rank', '')})")
        else:
            print(f"{symbol} -> NO TRADE")

        dbg = debug_live_conditions(candles, ema50s, ema200s, rsis, atrs, i)

        if ema50 is not None and ema200 is not None and atr is not None:
            if signal_status == "NO_TRADE":
                if ema50 > ema200 and last_daily_close >= ema50 and (last_daily_close - ema50) <= LATE_ZONE_ATR_MULT * atr:
                    signal_status = "LATE_BUY"
                    print(f"{symbol} -> LATE BUY ZONE")
                elif ema50 < ema200 and last_daily_close <= ema50 and (ema50 - last_daily_close) <= LATE_ZONE_ATR_MULT * atr:
                    signal_status = "LATE_SELL"
                    print(f"{symbol} -> LATE SELL ZONE")

            print(f"Distance from EMA50: {last_daily_close - ema50:.4f}")
            for k, v in dbg.items():
                print(f"{k}: {v}")

        already_processed = state["last_processed_candle_date"].get(symbol) == candle_date
        alpaca_has_pos = has_open_position(symbol)
        alpaca_has_order = has_open_order(symbol)
        order_submitted_this_run = False
        queue_skip_reason = None

        # Only the cooldown decrement must run at most once per candle. The rest
        # of the block is idempotent (fill_pending_paper_order has its own
        # last_submitted_bar_time guard; queueing checks symbol-not-in-pending;
        # reset toggles are condition-gated) and must run even on re-invocations
        # the same day, so a fresh valid setup is not silently dropped.
        if not already_processed:
            cd = state["cooldown_remaining"].get(symbol, 0)
            if cd > 0:
                state["cooldown_remaining"][symbol] = cd - 1
            state["last_processed_candle_date"][symbol] = candle_date
        else:
            print(f"[PAPER] {symbol} candle {candle_date} already processed earlier; cooldown tick skipped, queue/fill still evaluated")

        if ema50 is not None:
            if not state["buy_reset"].get(symbol, True) and last_daily_close > ema50 * 1.002:
                state["buy_reset"][symbol] = True
            if not state["sell_reset"].get(symbol, True) and last_daily_close < ema50 * 0.998:
                state["sell_reset"][symbol] = True

        if symbol in state["pending_orders"]:
            submitted = fill_pending_paper_order(state, symbol, last_candle)
            if submitted is not None:
                order_submitted_this_run = True
                alpaca_has_order = True

        if setup is not None:
            if symbol in state["pending_orders"]:
                queue_skip_reason = "already pending"
            elif alpaca_has_pos:
                queue_skip_reason = "alpaca position open"
            elif alpaca_has_order:
                queue_skip_reason = "alpaca order working"
            else:
                cd_now = state["cooldown_remaining"].get(symbol, 0)
                reset_ok = (
                    (setup["direction"] == "BUY" and state["buy_reset"].get(symbol, True))
                    or (setup["direction"] == "SELL" and state["sell_reset"].get(symbol, True))
                )
                if cd_now > 0:
                    queue_skip_reason = f"cooldown={cd_now}"
                elif not reset_ok:
                    queue_skip_reason = "reset_ok=False"
                else:
                    queue_pending_paper_order(state, symbol, setup, candle_date)
                    print(
                        f"[PAPER PENDING] {symbol} {setup['direction']} "
                        f"signal_date={candle_date} atr={setup['atr']:.4f} "
                        f"(submits on next candle)"
                    )

        if setup is not None and queue_skip_reason is not None and not order_submitted_this_run:
            print(f"[PAPER SKIP] {symbol} {setup['direction']} signal not queued ({queue_skip_reason})")

        if order_submitted_this_run:
            print(f"[RESULT {symbol}] TRADE SUBMITTED to Alpaca this run")
        elif alpaca_has_pos:
            print(f"[RESULT {symbol}] NO NEW TRADE — existing Alpaca position open")
        elif alpaca_has_order:
            print(f"[RESULT {symbol}] NO NEW TRADE — existing Alpaca order working")
        elif symbol in state["pending_orders"]:
            po = state["pending_orders"][symbol]
            print(
                f"[RESULT {symbol}] NO NEW TRADE — paper order queued "
                f"({po['direction']}, signal_date={po['signal_date']}, submits next candle)"
            )
        elif setup is not None:
            reason = queue_skip_reason or "unknown"
            print(
                f"[RESULT {symbol}] NO NEW TRADE — {setup['direction']} signal "
                f"(rank {setup.get('setup_rank', '?')}) present but not queued ({reason})"
            )
        else:
            print(f"[RESULT {symbol}] NO NEW TRADE — no signal, no pending order")

        save_latest_signal_json(symbol, setup)
        append_signal_journal(symbol, candles, ema50s, ema200s, rsis, atrs, setup)
        save_live_state_json(symbol, candles, ema50s, ema200s, rsis, atrs, signal_status, dbg)

        symbol_summaries.append({
            "symbol": symbol,
            "signal_status": signal_status,
            "has_position": alpaca_has_pos,
            "trend_bias": trend_bias,
            "dbg": dbg,
            "order_submitted": order_submitted_this_run,
        })

    save_paper_trade_state(state)
    print(
        f"[PAPER STATE SAVED] "
        f"pending_orders={list(state['pending_orders'].keys())} "
        f"last_submitted={state['last_submitted_bar_time']}"
    )

    print("\n=== RUN SUMMARY ===")
    submitted_syms = [s["symbol"] for s in symbol_summaries if s["order_submitted"]]
    if submitted_syms:
        print(f"Alpaca orders submitted this run: {', '.join(submitted_syms)}")
    else:
        print("Alpaca orders submitted this run: NONE")

    closest = None

    for s in symbol_summaries:
        pos = "YES" if s["has_position"] else "NO"
        mark = " [SUBMITTED]" if s["order_submitted"] else ""
        print(f"{s['symbol']}: signal={s['signal_status']} position={pos}{mark}")

        if s["signal_status"] in ("NO_TRADE", "LATE_BUY", "LATE_SELL"):
            dbg = s["dbg"]

            if not isinstance(dbg, dict) or "error" in dbg:
                continue

            if s["trend_bias"] == "BUY":
                keys = ["uptrend", "trend_strong", "trend_clean", "slope_ok_buy", "pullback_buy",
                        "retest_ok_buy", "atr_regime_ok", "rsi_ok_buy",
                        "candle_ok_buy", "body_ok_buy"]
            elif s["trend_bias"] == "SELL":
                keys = ["downtrend", "trend_strong", "trend_clean", "slope_ok_sell", "pullback_sell",
                        "retest_ok_sell", "atr_regime_ok", "rsi_ok_sell",
                        "candle_ok_sell", "body_ok_sell"]
            else:
                continue

            failed = [k for k in keys if k in dbg and dbg[k] is False]

            if failed:
                print(f"  failed: {', '.join(failed)}")

            if closest is None or len(failed) < len(closest["failed"]):
                closest = {"symbol": s["symbol"], "failed": failed}

    if closest is not None:
        missing = ", ".join(closest["failed"]) if closest["failed"] else "none"
        print(f"Closest to trigger: {closest['symbol']} (missing: {missing})")

    print()
    equity_end, _ = fetch_equity_or_fallback("END")
    if equity_live:
        delta = equity_end - equity_start
        sign = "+" if delta >= 0 else ""
        print(f"[EQUITY DELTA] {sign}${delta:.2f} (start=${equity_start:.2f} -> end=${equity_end:.2f})")

def main_backtest():
    summary_rows = []

    for symbol in BATCH_SYMBOLS:
        print(f"\nRunning BACKTEST for: {symbol}")

        candles = fetch_candles(symbol)
        if not candles:
            print("No data")
            continue

        prices = [c.get("adjusted_close", c["close"]) for c in candles]
        ema50s = calculate_ema_series(prices, 50)
        ema200s = calculate_ema_series(prices, 200)
        rsis = calculate_rsi_series(prices, 14)
        atrs = calculate_atr_series(candles, 14)

        trades, trade_events, _buy_signals, _sell_signals, _valid_points, _filter_rejects = backtest(
            candles, ema50s, ema200s, rsis, atrs
        )

        metrics = compute_metrics(trades, trade_events)
        if metrics is None:
            print("No trades generated.")
            continue

        pf = metrics["profit_factor"]
        pf_str = "inf" if pf == float("inf") else f"{pf:.2f}"

        print(f"\n--- Backtest Summary ({symbol}) ---")
        print(f"Total trades : {len(trades)}")
        print(f"Trade events : {len(trade_events)}")
        print(f"Win rate     : {metrics['win_rate']:.2f}%")
        print(f"Profit factor: {pf_str}")
        print(f"Total return : {metrics['total_return_pct']:+.2f}%")
        print(f"Max drawdown : {metrics['max_drawdown_pct']:.2f}% ({metrics['max_drawdown_dollars']:.2f})")

        save_trades_csv(symbol, trades)

        summary_rows.append({
            "symbol": symbol,
            "trades": len(trades),
            "win_rate": metrics["win_rate"],
            "profit_factor": metrics["profit_factor"],
            "total_return_pct": metrics["total_return_pct"],
            "max_drawdown_pct": metrics["max_drawdown_pct"],
        })

    print("\n=== MULTI-SYMBOL SUMMARY ===")
    print(f"{'Symbol':<8} {'Trades':>6} {'WR%':>8} {'PF':>8} {'Return%':>10} {'DD%':>8}")
    for row in summary_rows:
        pf_str = "inf" if row["profit_factor"] == float("inf") else f"{row['profit_factor']:.2f}"
        print(
            f"{row['symbol']:<8} "
            f"{row['trades']:>6} "
            f"{row['win_rate']:>7.2f} "
            f"{pf_str:>8} "
            f"{row['total_return_pct']:>+9.2f} "
            f"{row['max_drawdown_pct']:>7.2f}"
        )


if __name__ == "__main__":
    main()