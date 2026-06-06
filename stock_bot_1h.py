"""1-hour stock trading bot — derived from the daily bot architecture.

V1 scope: 1h timeframe, Alpaca paper trading, long + short via the same signal
logic. Execution model mirrors the daily bot: signals queue pending orders,
fills happen at the NEXT candle open with a slippage buffer, and same-candle
reprocessing is blocked by state. The only intentional difference vs the daily
version is the bar duration; the strategy filters/risk model are unchanged.
"""
from alpaca.trading.client import TradingClient
from alpaca.trading.requests import (
    MarketOrderRequest, LimitOrderRequest, StopOrderRequest,
    GetOrdersRequest, TakeProfitRequest, StopLossRequest,
)
from alpaca.trading.enums import OrderSide, TimeInForce, QueryOrderStatus, OrderClass
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.data.enums import Adjustment, DataFeed
import csv
import json
import math
import os
import time
import yfinance as yf
import datetime
import live_gates  # pure, broker-free gate + trading-mode engine (config-driven)
import signal_status as signal_status_mod  # pure final-decision classifier for latest_signal

# ---- strategy_config.json loader -----------------------------------------
# All NEW behavior (post-v1) reads through _cfg(). When strategy_config.json
# is absent or missing a key, _cfg() returns the supplied default - which is
# always the pre-config-loader value, so the bot's behavior is identical to
# before the file existed. Existing constants (RISK_PER_TRADE, etc.) are
# left untouched intentionally; migrate them over time per README_self_improve.md.
def _load_strategy_config(path="strategy_config.json"):
    """Load strategy_config.json. Live trading must never crash on a bad
    config: every failure mode degrades to built-in defaults with a clear
    log line that distinguishes:
      - file not present
      - JSON malformed
      - file unreadable (permissions, IO)
      - root not an object
      - any other unexpected failure
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        print(f"[CFG] {path} not found - using built-in defaults")
        return {}
    except json.JSONDecodeError as e:
        print(
            f"[CFG WARN] {path} malformed JSON at line {e.lineno} "
            f"col {e.colno}: {e.msg} - using built-in defaults"
        )
        return {}
    except (OSError, UnicodeDecodeError) as e:
        print(
            f"[CFG WARN] {path} unreadable ({type(e).__name__}:{e}) "
            f"- using built-in defaults"
        )
        return {}
    except Exception as e:
        print(
            f"[CFG WARN] {path} load failed ({type(e).__name__}:{e}) "
            f"- using built-in defaults"
        )
        return {}

    if not isinstance(data, dict):
        print(
            f"[CFG WARN] {path} root is {type(data).__name__}, expected object "
            f"- using built-in defaults"
        )
        return {}
    return data


_CFG = _load_strategy_config()


def _cfg(section, key, default):
    sec = _CFG.get(section)
    if not isinstance(sec, dict):
        return default
    val = sec.get(key, default)
    return val if val is not None else default


MAX_TOTAL_RISK = _cfg("risk", "max_total_risk", 0.03)
BLOCK_NEW_ENTRIES_WHEN_DIRTY = False
FORCE_CLEANUP_FLATTEN = False
USE_MARKET_HOURS_FILTER = True
EMERGENCY_STOP = False
DEBUG_CANDLES = False

# ATR period (config-SSOT). Defined early because the first ATR call site
# (recover_unprotected_position) precedes the STRATEGY PARAMETERS block.
ATR_PERIOD = int(_cfg("atr", "atr_period", 14))

# ---- live safety gates ----
# All read from strategy_config.json -> live_gates{} so the config file is the
# single source of truth. Defaults preserve the historical built-in values so
# behavior is unchanged when a key is absent. go_live stays False unless the
# config explicitly sets it True (and even then the readiness gate must pass).
GO_LIVE = bool(_cfg("live_gates", "go_live", False))

# Trading mode (paper | shadow_live | micro_live | live). Read from the top
# level "mode" key in strategy_config.json. An unknown/missing value degrades
# to "paper" (no real orders) via live_gates.parse_mode — fail closed.
TRADING_MODE, _MODE_WARNINGS = live_gates.parse_mode(_CFG.get("mode", "paper"))
for _w in _MODE_WARNINGS:
    print(f"[MODE WARN] {_w}")

MIN_TRADES_BEFORE_LIVE = _cfg("live_gates", "min_trades_before_live", 50)
MIN_EXPECTANCY_R_BEFORE_LIVE = _cfg("live_gates", "min_expectancy_r_before_live", 0.05)
MAX_BACKTEST_DD_BEFORE_LIVE = _cfg("live_gates", "max_backtest_dd_before_live", 8.0)

MAX_DAILY_DRAWDOWN_PCT = _cfg("risk", "max_daily_drawdown_pct", 0.03)   # gün içinde bu kadar düşerse trade yok
LIVE_RISK_MULTIPLIER = _cfg("risk", "live_risk_multiplier", 0.25)       # live ilk aşama risk çarpanı

# Stats file the analyzer writes so the runtime can gate live ENTRIES on
# the same numbers the operator validated. Schema: a JSON object with at
# least {"trades": int, "expectancy_r": float, "max_drawdown_pct": float}.
# Missing/unreadable -> treated as "not ready" (fail-closed) when GO_LIVE.
LIVE_READINESS_FILE = "reports/live_readiness.json"
# A readiness file older than this (or with a missing/unparseable
# generated_at_utc) is treated as STALE and fails entries closed. The analyzer
# refreshes it each run; if it hasn't been regenerated within this window the
# metrics no longer reflect recent trading and must not authorize live entries.
LIVE_READINESS_MAX_AGE_HOURS = 48


def _live_trading_blocked():
    """Single source of truth for the per-order live gate.

    Real-money submission (``ALPACA_PAPER=False``) is permitted only when BOTH:
      1. the trading mode permits real orders (micro_live | live), and
      2. the master ``GO_LIVE`` switch is explicitly True.
    Paper accounts (``ALPACA_PAPER=True``) are always allowed (paper endpoint).
    Every order-submitting helper calls this so the check can never drift
    between order types. Fail closed: any non-real-order mode (paper /
    shadow_live), or GO_LIVE False, blocks real-money orders.
    """
    if ALPACA_PAPER:
        return False
    if not live_gates.mode_allows_real_orders(TRADING_MODE):
        return True
    return not GO_LIVE


def assert_order_allowed(action):
    """Raise if a real-money order is attempted with GO_LIVE still False.

    Applies to entries, protective stops, and flatten alike: with
    ALPACA_PAPER=False and GO_LIVE=False the bot is fully "off" for live
    trading, so no order of any kind should reach the broker.
    """
    if _live_trading_blocked():
        raise RuntimeError(
            f"[LIVE BLOCK] {action} blocked: real-money order not permitted "
            f"(mode={TRADING_MODE}, GO_LIVE={GO_LIVE}, ALPACA_PAPER={ALPACA_PAPER})"
        )


def load_live_readiness_stats(path=LIVE_READINESS_FILE):
    """Load the analyzer-produced readiness stats, or None if unavailable."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        print(f"[LIVE READINESS WARN] {path} unreadable ({type(e).__name__}:{e})")
        return None
    return data if isinstance(data, dict) else None


def evaluate_live_readiness(stats, now=None):
    """Decide whether live ENTRIES meet the pre-live bar. Pure / testable.

    Wires the previously-unused MIN_TRADES_BEFORE_LIVE /
    MIN_EXPECTANCY_R_BEFORE_LIVE / MAX_BACKTEST_DD_BEFORE_LIVE gates, plus a
    staleness guard on generated_at_utc. Returns ``(ok, reasons)``.
    Fail-closed: missing, incomplete, or STALE stats => not ready.
    Protective/exit orders are NOT gated by this; only new entries are.
    """
    if not isinstance(stats, dict):
        return False, ["no readiness stats available (run analyzer to produce "
                       f"{LIVE_READINESS_FILE})"]

    reasons = []
    n = stats.get("trades")
    exp = stats.get("expectancy_r")
    dd = stats.get("max_drawdown_pct")

    if not isinstance(n, (int, float)) or n < MIN_TRADES_BEFORE_LIVE:
        reasons.append(f"trades={n} < required {MIN_TRADES_BEFORE_LIVE}")
    if not isinstance(exp, (int, float)) or exp < MIN_EXPECTANCY_R_BEFORE_LIVE:
        reasons.append(
            f"expectancy_r={exp} < required {MIN_EXPECTANCY_R_BEFORE_LIVE}"
        )
    if not isinstance(dd, (int, float)) or dd > MAX_BACKTEST_DD_BEFORE_LIVE:
        reasons.append(
            f"max_drawdown_pct={dd} > allowed {MAX_BACKTEST_DD_BEFORE_LIVE}"
        )

    # Complete R coverage: every closed trade must contribute a valid R, else
    # expectancy_r was computed over a subset and is not trustworthy.
    r_elig = stats.get("r_eligible_trades")
    if (not isinstance(r_elig, (int, float))
            or not isinstance(n, (int, float))
            or r_elig != n):
        reasons.append(f"incomplete_r_coverage: eligible={r_elig} total={n}")

    # Scope: only a canonical readiness may authorize entries. "full_history"
    # = all closed trades; "canonical" = a documented legacy/manual cutoff
    # applied. Ad-hoc filtered subsets (scope="scoped") or a missing scope
    # fail closed.
    scope = stats.get("scope")
    if scope not in ("full_history", "canonical"):
        reasons.append(f"scope={scope!r} not a canonical scope (full_history|canonical)")

    # Documented-exclusion policy: a canonical_since cutoff, or any excluded
    # pre-cutoff trades, MUST carry a reason so exclusions are never silent.
    canonical_since = stats.get("canonical_since")
    reason_txt = stats.get("canonical_since_reason")
    has_reason = isinstance(reason_txt, str) and reason_txt.strip() != ""
    excluded = stats.get("excluded_pre_since_trades", 0)
    if canonical_since not in (None, "") and not has_reason:
        reasons.append("canonical_since set but canonical_since_reason missing")
    if isinstance(excluded, (int, float)) and excluded > 0 and not has_reason:
        reasons.append(
            f"excluded_pre_since_trades={excluded} but canonical_since_reason missing"
        )

    # Staleness: a readiness file that hasn't been regenerated recently no
    # longer reflects current trading and must fail closed.
    now = now or datetime.datetime.now(datetime.timezone.utc)
    gen = stats.get("generated_at_utc")
    gen_dt = None
    if isinstance(gen, str) and gen:
        try:
            gen_dt = datetime.datetime.fromisoformat(gen.replace("Z", "+00:00"))
            if gen_dt.tzinfo is None:
                gen_dt = gen_dt.replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            gen_dt = None
    if gen_dt is None:
        reasons.append("generated_at_utc missing/invalid")
    else:
        age_h = (now - gen_dt).total_seconds() / 3600.0
        if age_h > LIVE_READINESS_MAX_AGE_HOURS:
            reasons.append(
                f"readiness stale: age {age_h:.1f}h > {LIVE_READINESS_MAX_AGE_HOURS}h"
            )

    # ---- strict extended gates (config-driven, fail-closed) ----
    # Profit factor, max consecutive losses, per-symbol positive expectancy,
    # and per-setup-rank readiness (incl. B-tier-must-stay-disabled). These
    # only ADD reasons; they never relax the checks above.
    try:
        ext = live_gates.evaluate_extended_gate(stats, _CFG)
        reasons.extend(live_gates.render_failures(ext))
    except Exception as e:
        reasons.append(f"extended_gate_error:{type(e).__name__}:{e}")

    return (len(reasons) == 0), reasons


def live_entries_allowed(now=None, account_state=None):
    """(ok, reasons) for whether a NEW live entry may be submitted now.

    Paper accounts (ALPACA_PAPER=True) are always allowed (paper endpoint).
    For a real-money account, ALL of the following must hold (fail closed):
      - the trading mode permits real orders (micro_live | live),
      - the master GO_LIVE switch is True,
      - the strict readiness gate passes (metrics + per-symbol + per-rank),
      - the account-state gate passes (fresh readiness, no unprotected
        positions, not dirty, paper validation signed off).

    `account_state` is the runtime dict consumed by
    live_gates.evaluate_account_state_gate; when not supplied the required
    state flags are unknown and the account-state gate fails closed.
    """
    if ALPACA_PAPER:
        return True, []

    reasons = []
    if not live_gates.mode_allows_real_orders(TRADING_MODE):
        reasons.append(f"mode={TRADING_MODE} does not permit real orders")
    if not GO_LIVE:
        reasons.append("GO_LIVE is False")

    ok, gate_reasons = evaluate_live_readiness(load_live_readiness_stats(), now=now)
    reasons.extend(gate_reasons)

    # Account-state gate: prefer an explicitly-passed state, else the runtime
    # snapshot the main loop publishes this run. None -> the gate fails closed.
    if account_state is None:
        account_state = _RUNTIME_ACCOUNT_STATE
    acct = live_gates.evaluate_account_state_gate(account_state, _CFG)
    reasons.extend(live_gates.render_failures(acct))

    return (len(reasons) == 0), reasons


# Transient (per-run, not persisted) snapshot of broker/account state, published
# by the main loop after its prescan and consumed by the account-state gate via
# live_entries_allowed(). Module-level so the existing order-submit path
# (fill_pending_paper_order) needs no new plumbing. Defaults to None so the gate
# fails closed until the loop has actually populated it.
_RUNTIME_ACCOUNT_STATE = None


def readiness_is_fresh(now=None, path=LIVE_READINESS_FILE):
    """True iff the readiness file exists and its generated_at_utc is within
    LIVE_READINESS_MAX_AGE_HOURS. Fail-closed (False) on missing/unparseable."""
    stats = load_live_readiness_stats(path)
    if not isinstance(stats, dict):
        return False
    gen = stats.get("generated_at_utc")
    if not isinstance(gen, str) or not gen:
        return False
    try:
        gen_dt = datetime.datetime.fromisoformat(gen.replace("Z", "+00:00"))
    except ValueError:
        return False
    if gen_dt.tzinfo is None:
        gen_dt = gen_dt.replace(tzinfo=datetime.timezone.utc)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return (now - gen_dt).total_seconds() / 3600.0 <= LIVE_READINESS_MAX_AGE_HOURS


def build_runtime_account_state(*, unprotected_positions, account_dirty,
                                open_positions, open_orders, pending_local_orders,
                                now=None):
    """Assemble the dict consumed by live_gates.evaluate_account_state_gate
    from real runtime values. paper_mode_passed is read from config
    (live_gates.paper_mode_passed); absent -> None -> fails closed when the
    require_paper_mode_passed_before_live flag is set."""
    return {
        "readiness_fresh": readiness_is_fresh(now=now),
        "unprotected_positions": int(unprotected_positions),
        "account_dirty": bool(account_dirty),
        "open_positions": list(open_positions),
        "open_orders": list(open_orders),
        "pending_local_orders": list(pending_local_orders),
        "paper_mode_passed": _cfg("live_gates", "paper_mode_passed", None),
    }


def set_runtime_account_state(snapshot):
    """Publish (or clear with None) the per-run account-state snapshot."""
    global _RUNTIME_ACCOUNT_STATE
    _RUNTIME_ACCOUNT_STATE = snapshot


def plot_last_candles(symbol, candles, n=100):
    import pandas as pd
    import mplfinance as mpf

    df = pd.DataFrame(candles)

    df["date"] = pd.to_datetime(df["date"])
    df = df.set_index("date")

    df = df.rename(columns={
        "open": "Open",
        "high": "High",
        "low": "Low",
        "close": "Close",
        "volume": "Volume"
    })

    df = df.tail(n)

    print(df.tail(10)[["Open", "High", "Low", "Close"]])

    mpf.plot(
        df,
        type="candle",
        volume=True,
        style="charles",
        title=f"{symbol} - Last {n} candles (BOT DATA)"
    )


def plot_backtest_trades(symbol, candles, ema50s, ema200s, trades,
                         last_n=300, out_path=None):
    """Matplotlib-only candlestick chart with EMA50/EMA200 overlays and
    BUY/SELL/exit markers + dotted SL/TP segments for each trade.

    - `last_n`: how many of the most recent bars to render (default 300).
    - `out_path`: if given, saves to file (non-interactive Agg backend) and
      closes the figure; otherwise shows an interactive window. This lets
      the same helper serve both CI/backtest runs and local inspection.
    """
    import matplotlib
    if out_path is not None:
        matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle
    from matplotlib.lines import Line2D

    if not candles:
        print(f"[PLOT] {symbol}: no candles, skip")
        return

    n = len(candles)
    start = max(0, n - last_n)
    segment = candles[start:]
    idx_offset = start
    date_to_idx = {c["date"]: i for i, c in enumerate(candles)}

    fig, ax = plt.subplots(figsize=(14, 7))
    width = 0.6
    for j, c in enumerate(segment):
        o, h, l, cl = c["open"], c["high"], c["low"], c["close"]
        color = "#2ca02c" if cl >= o else "#d62728"
        ax.add_line(Line2D([j, j], [l, h], color="black", linewidth=0.7))
        body_low = min(o, cl)
        body_h = abs(cl - o) if cl != o else 1e-4
        ax.add_patch(Rectangle((j - width / 2, body_low), width, body_h,
                               facecolor=color, edgecolor=color, linewidth=0.5))

    xs = list(range(len(segment)))

    def _overlay(series, color, label):
        xs_, ys_ = [], []
        for i_, v in zip(xs, series):
            if v is not None:
                xs_.append(i_)
                ys_.append(v)
        if xs_:
            ax.plot(xs_, ys_, color=color, linewidth=1.2, label=label)

    _overlay([ema50s[idx_offset + j] for j in xs], "#1f77b4", "EMA50")
    _overlay([ema200s[idx_offset + j] for j in xs], "#ff7f0e", "EMA200")

    for t in trades:
        ei = date_to_idx.get(t["entry_date"])
        xi = date_to_idx.get(t["exit_date"])
        if ei is None or ei < idx_offset:
            continue
        if xi is None or xi < idx_offset:
            xi = n - 1
        ex = ei - idx_offset
        xx = xi - idx_offset

        if t["direction"] == "BUY":
            ax.plot(ex, t["entry_price"], marker="^", color="lime",
                    markersize=10, markeredgecolor="black", zorder=5)
        else:
            ax.plot(ex, t["entry_price"], marker="v", color="red",
                    markersize=10, markeredgecolor="black", zorder=5)

        ax.plot(xx, t["exit_price"], marker="x", color="black",
                markersize=10, mew=2, zorder=5)

        if t.get("sl_price") is not None:
            ax.hlines(t["sl_price"], ex, xx, colors="red",
                      linestyles="dotted", linewidth=0.8)
        if t.get("tp_price") is not None:
            ax.hlines(t["tp_price"], ex, xx, colors="green",
                      linestyles="dotted", linewidth=0.8)

    step = max(1, len(segment) // 10)
    ticks = list(range(0, len(segment), step))
    labels = [str(segment[i]["date"])[:16] for i in ticks]
    ax.set_xticks(ticks)
    ax.set_xticklabels(labels, rotation=30, ha="right", fontsize=8)
    ax.set_title(f"{symbol} - 1h backtest (last {len(segment)} bars, {len(trades)} trades)")
    ax.set_ylabel("Price")
    ax.legend(loc="best")
    ax.grid(True, alpha=0.3)
    fig.tight_layout()

    if out_path:
        fig.savefig(out_path, dpi=110)
        plt.close(fig)
        print(f"[PLOT] {symbol}: saved -> {out_path}")
    else:
        def on_scroll(event):
            if event.inaxes != ax or event.xdata is None:
                return

            x_min, x_max = ax.get_xlim()
            x_range = x_max - x_min
            x_mouse = event.xdata

            zoom_factor = 0.85 if event.button == "up" else 1.15
            new_range = x_range * zoom_factor
            rel = (x_mouse - x_min) / x_range

            ax.set_xlim(
                x_mouse - new_range * rel,
                x_mouse + new_range * (1 - rel)
            )
            fig.canvas.draw_idle()

        pan_state = {"press_x": None, "xlim": None}

        def on_press(event):
            if event.inaxes != ax or event.button != 1 or event.xdata is None:
                return
            pan_state["press_x"] = event.xdata
            pan_state["xlim"] = ax.get_xlim()

        def on_motion(event):
            if pan_state["press_x"] is None or event.inaxes != ax or event.xdata is None:
                return
            dx = event.xdata - pan_state["press_x"]
            x0, x1 = pan_state["xlim"]
            
            # mouse'u sola sürükleyince grafik sola aksın
            ax.set_xlim(x0 + dx, x1 + dx)
            fig.canvas.draw_idle()

        def on_release(event):
            pan_state["press_x"] = None
            pan_state["xlim"] = None

        fig.canvas.mpl_connect("scroll_event", on_scroll)
        fig.canvas.mpl_connect("button_press_event", on_press)
        fig.canvas.mpl_connect("motion_notify_event", on_motion)
        fig.canvas.mpl_connect("button_release_event", on_release)

        plt.show()

STRATEGY_VERSION = "STOCK_1H_V1"
PAPER_TRADE_STATE_FILE = "paper_trade_state_stock_1h.json"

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
        orders = list(get_trading_client().get_orders(filter=req))
    except Exception as e:
        print(f"[ALPACA] get_orders failed: {type(e).__name__}:{e}")
        return True

    if orders:
        statuses = [str(getattr(o, "status", "?")) for o in orders]
        print(f"[ALPACA OPEN ORDER CHECK] {symbol} open_orders={len(orders)} statuses={statuses}")
        return True

    return False


def get_open_position(symbol):
    """Return Alpaca position object for symbol, or None if no position / lookup failed."""
    try:
        return get_trading_client().get_open_position(symbol)
    except Exception as e:
        status = getattr(e, "status_code", None)
        msg = str(e).lower()
        if status == 404 or "position does not exist" in msg or "not found" in msg:
            return None
        print(f"[ALPACA] get_open_position failed: {type(e).__name__}:{e}")
        return None


def get_open_orders(symbol):
    """Return list of Alpaca open orders for symbol (empty list on lookup failure)."""
    try:
        req = GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol])
        return list(get_trading_client().get_orders(filter=req))
    except Exception as e:
        print(f"[ALPACA] get_orders failed: {type(e).__name__}:{e}")
        return []


def get_orders_for_protection(symbol):
    """Open orders + still-active bracket child legs from filled parents.

    Alpaca's ``status=open`` filter does not surface bracket OCO legs in
    HELD state as top-level orders — once the bracket parent fills, the
    SL/TP legs only appear nested under the (now-FILLED) parent in the
    CLOSED list. The protection-detection path
    (``_classify_protection`` / ``_sum_stop_closing_qty`` /
    ``get_active_protective_stop``) walks legs independent of parent
    status, so feeding it the closed parent surfaces the live SL leg
    and prevents misclassifying the position as UNPROTECTED (which
    triggers a duplicate safety stop the broker rejects with
    "insufficient qty available", because all qty is already
    held_for_orders by the bracket leg).
    """
    base = list(get_open_orders(symbol) or [])
    seen = {
        str(getattr(o, "id", "") or "")
        for o in base
        if getattr(o, "id", None)
    }

    try:
        closed = get_recent_closed_orders(symbol, limit=20)
    except Exception:
        closed = []

    for o in closed or []:
        legs = getattr(o, "legs", None) or []
        if not legs:
            continue
        any_live_leg = any(
            _enum_norm(getattr(leg, "status", None)) not in _DEAD_ORDER_STATUSES
            for leg in legs
        )
        if not any_live_leg:
            continue
        oid = str(getattr(o, "id", "") or "")
        if oid and oid in seen:
            continue
        base.append(o)
        if oid:
            seen.add(oid)

    return base

def cancel_open_orders_for_symbol(symbol):
    """
    Symbol üzerindeki tüm açık order'ları iptal eder.
    """
    orders = get_open_orders(symbol)
    if not orders:
        print(f"[ALPACA CANCEL] {symbol} no open orders")
        return {"canceled": 0, "orders": []}

    canceled = 0
    canceled_ids = []

    for o in orders:
        oid = getattr(o, "id", None)
        status = _enum_norm(getattr(o, "status", None))
        try:
            if oid is not None:
                get_trading_client().cancel_order_by_id(oid)
                canceled += 1
                canceled_ids.append(str(oid))
                print(f"[ALPACA CANCEL] {symbol} canceled order_id={oid} status={status}")
        except Exception as e:
            print(f"[ALPACA CANCEL ERROR] {symbol} order_id={oid} error={type(e).__name__}:{e}")

    return {"canceled": canceled, "orders": canceled_ids}

def flatten_position_for_symbol(symbol):
    """Deterministically close the ENTIRE open position.

    Uses Alpaca ``close_position``, which liquidates 100% of the position
    including any fractional remainder. The previous implementation
    truncated qty with ``int(float(pos.qty))``, so a fractional position
    (e.g. 10.4 shares from a corporate action or partial fill) left a
    sub-share remainder OPEN AND UNPROTECTED after a "flatten". Closing by
    position guarantees no residual exposure survives.

    If the broker rejects the close because the qty is held by a working
    order (e.g. a bracket stop leg), cancel the symbol's open orders and
    retry once. Returns a status dict (contract unchanged).
    """
    if _live_trading_blocked():
        print("[LIVE BLOCK] flatten blocked because ALPACA_PAPER=False but GO_LIVE=False")
        return {"status": "live_blocked_go_live_false"}

    pos = get_open_position(symbol)
    if pos is None:
        print(f"[ALPACA FLATTEN] {symbol} no open position")
        return {"status": "no_position"}

    try:
        raw_qty = abs(float(pos.qty))
    except Exception as e:
        print(f"[ALPACA FLATTEN ERROR] {symbol} invalid qty: {type(e).__name__}:{e}")
        return {"status": "bad_qty"}

    if raw_qty <= 0:
        print(f"[ALPACA FLATTEN] {symbol} qty <= 0")
        return {"status": "bad_qty"}

    side_norm = _enum_norm(getattr(pos, "side", None))
    if side_norm == "long":
        side_text = "SELL"
    elif side_norm == "short":
        side_text = "BUY"
    else:
        print(f"[ALPACA FLATTEN ERROR] {symbol} unknown side={getattr(pos, 'side', None)}")
        return {"status": "bad_side"}

    def _close(via):
        order = get_trading_client().close_position(symbol)
        print(
            f"[ALPACA FLATTEN SUBMITTED] {symbol} side={side_text} qty={raw_qty} "
            f"via={via}"
        )
        return {
            "status": "submitted",
            "symbol": symbol,
            "side": side_text,
            "qty": raw_qty,
            "order_id": getattr(order, "id", None),
            "via": via,
        }

    try:
        return _close("close_position")
    except Exception as e:
        msg = str(e).lower()
        print(f"[ALPACA FLATTEN ERROR] {symbol} close_position failed: {type(e).__name__}:{e}")
        # Only retry the held-qty case: the full qty is held_for_orders by a
        # working order (typically the bracket stop leg). Alpaca's message is
        # "insufficient qty available for order". Match the specific tokens
        # ("insufficient"/"available"/"held") — NOT a bare "qty", which would
        # match unrelated errors and wrongly cancel protective orders.
        held_qty_error = (
            "insufficient" in msg or "available" in msg or "held" in msg
        )
        if held_qty_error:
            print(f"[ALPACA FLATTEN] {symbol} canceling open orders, waiting for release, retrying")
            cancel_open_orders_for_symbol(symbol)
            # Cancellation is async: poll until the symbol's working orders
            # clear (qty released from held_for_orders) before retrying, so
            # the retry doesn't hit the same insufficient-qty rejection.
            for _attempt in range(5):
                if not get_open_orders(symbol):
                    break
                time.sleep(1)
            try:
                return _close("close_position_post_cancel")
            except Exception as e2:
                print(f"[ALPACA FLATTEN ERROR] {symbol} retry failed: {type(e2).__name__}:{e2}")
                return {"status": "submit_failed"}
        return {"status": "submit_failed"}

def _fmt_num(v, prec=2):
    if v is None:
        return "n/a"
    try:
        return f"{float(v):.{prec}f}"
    except (TypeError, ValueError):
        return str(v)


def _enum_norm(v):
    """Return canonical lowercased string for an Alpaca enum or plain string.

    Alpaca-py uses str-based enums; ``str(OrderStatus.FILLED)`` returns
    ``"OrderStatus.FILLED"`` on Python 3.11+, which makes naive
    ``str(...).lower() == "filled"`` checks silently fail. We pull ``.value``
    when present and strip any ``"ClassName."`` prefix as a fallback.
    """
    if v is None:
        return ""
    val = getattr(v, "value", v)
    s = str(val)
    if "." in s:
        s = s.split(".")[-1]
    return s.lower()


def print_alpaca_position(symbol, position):
    if position is None:
        print(f"[ALPACA POSITION] {symbol} none")
        return
    sym = getattr(position, "symbol", symbol)
    side = getattr(position, "side", "?")
    qty = getattr(position, "qty", "?")
    print(
        f"[ALPACA POSITION] {sym} side={side} qty={qty} "
        f"entry={_fmt_num(getattr(position, 'avg_entry_price', None))} "
        f"current={_fmt_num(getattr(position, 'current_price', None))} "
        f"upl={_fmt_num(getattr(position, 'unrealized_pl', None))} "
        f"uplpc={_fmt_num(getattr(position, 'unrealized_plpc', None), 4)}"
    )


def print_alpaca_orders(symbol, orders):
    if not orders:
        print(f"[ALPACA ORDERS] {symbol} none")
        return
    for o in orders:
        sym = getattr(o, "symbol", symbol)
        side = getattr(o, "side", "?")
        qty = getattr(o, "qty", "?")
        otype = getattr(o, "order_type", None) or getattr(o, "type", "?")
        status = getattr(o, "status", "?")
        limit_price = getattr(o, "limit_price", None)
        stop_price = getattr(o, "stop_price", None)
        tp_price = None
        sl_price = None
        legs = getattr(o, "legs", None) or []
        for leg in legs:
            leg_type = getattr(leg, "order_type", None) or getattr(leg, "type", None)
            leg_type_str = str(leg_type).lower() if leg_type is not None else ""
            if "limit" in leg_type_str and tp_price is None:
                tp_price = getattr(leg, "limit_price", None)
            if "stop" in leg_type_str and sl_price is None:
                sl_price = getattr(leg, "stop_price", None) or getattr(leg, "limit_price", None)
        print(
            f"[ALPACA ORDER] {sym} side={side} qty={qty} type={otype} "
            f"status={status} limit={_fmt_num(limit_price)} stop={_fmt_num(stop_price)} "
            f"tp={_fmt_num(tp_price)} sl={_fmt_num(sl_price)}"
        )

        status_norm = _enum_norm(status)
        type_norm = _enum_norm(otype)

        if status_norm in {"accepted", "new", "pending_new", "partially_filled"}:
            print(f"[ALPACA WORKING ORDER WARNING] {sym} has active order status={status_norm}")

        if type_norm == "market" and status_norm in {"accepted", "new", "pending_new"}:
            print(f"[ALPACA MARKET ORDER PENDING] {sym} market order is waiting to execute")


def get_recent_closed_orders(symbol, limit=20):
    """Recent non-OPEN orders for symbol (closed/filled/canceled), with bracket legs."""
    try:
        req = GetOrdersRequest(
            status=QueryOrderStatus.CLOSED,
            symbols=[symbol],
            limit=limit,
            nested=True,
        )
        return list(get_trading_client().get_orders(filter=req))
    except Exception as e:
        print(f"[ALPACA] get_orders(closed) failed: {type(e).__name__}:{e}")
        return []
    
def apply_recent_safety_stop_cooldown(state, symbol, lookback_limit=20):
    """
    If a safety_sl_* order was filled, block immediate re-entry on that symbol.
    This prevents: stop-loss hit -> bot instantly queues same symbol again.
    """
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


def get_recent_fill_activities(symbol, page_size=50):
    """Return recent FILL activities for `symbol` from Alpaca.

    Activities are filtered to FILL type, then narrowed to the given symbol
    client-side (Alpaca's activities endpoint doesn't accept a symbol filter
    directly). Tries multiple SDK import paths/method signatures because
    `GetAccountActivitiesRequest` and `ActivityType` have moved between
    alpaca-py versions. Returns [] on any error.
    """
    try:
        ReqCls = None
        ActType = None
        try:
            from alpaca.trading.requests import GetAccountActivitiesRequest as ReqCls  # type: ignore
        except Exception:
            try:
                from alpaca.broker.requests import GetAccountActivitiesRequest as ReqCls  # type: ignore
            except Exception:
                ReqCls = None
        try:
            from alpaca.trading.enums import ActivityType as ActType  # type: ignore
        except Exception:
            try:
                from alpaca.broker.enums import ActivityType as ActType  # type: ignore
            except Exception:
                ActType = None

        client = get_trading_client()
        activities = None
        fill_value = ActType.FILL if ActType is not None else "FILL"

        if ReqCls is not None:
            req = ReqCls(activity_types=[fill_value], page_size=page_size)
            if hasattr(client, "get_activities"):
                try:
                    activities = client.get_activities(activity_filter=req)
                except TypeError:
                    activities = client.get_activities(filter=req)
            elif hasattr(client, "get_account_activities"):
                activities = client.get_account_activities(activity_filter=req)
        else:
            # No request class available — try kwargs / positional fallbacks.
            if hasattr(client, "get_activities"):
                try:
                    activities = client.get_activities(
                        activity_types=[fill_value], page_size=page_size
                    )
                except TypeError:
                    try:
                        activities = client.get_activities(activity_types="FILL")
                    except TypeError:
                        activities = client.get_activities()

        if not activities:
            return []

        result = []
        for a in activities:
            sym = a.get("symbol") if isinstance(a, dict) else getattr(a, "symbol", None)
            if sym == symbol:
                result.append(a)
        return result
    except Exception as e:
        print(f"[ALPACA] get_recent_fill_activities failed: {type(e).__name__}:{e}")
        return []


def _order_sort_key(o):
    return (
        getattr(o, "filled_at", None)
        or getattr(o, "submitted_at", None)
        or getattr(o, "created_at", None)
        or ""
    )


def _classify_exit(parent_side, closing_leg):
    if closing_leg is None:
        return "unknown"
    leg_type = _enum_norm(
        getattr(closing_leg, "order_type", None)
        or getattr(closing_leg, "type", None)
    )
    # Check stop first so stop_limit doesn't get mislabeled as take_profit.
    if "stop" in leg_type:
        return "stop_loss"
    if "limit" in leg_type:
        return "take_profit"
    return leg_type or "filled_leg"


def _realized_pnl(parent_side, parent_fill, closing_leg):
    if closing_leg is None or parent_fill is None:
        return None
    leg_fill = getattr(closing_leg, "filled_avg_price", None)
    leg_qty = (
        getattr(closing_leg, "filled_qty", None)
        or getattr(closing_leg, "qty", None)
    )
    if leg_fill is None or leg_qty is None:
        return None
    try:
        pf = float(parent_fill)
        lf = float(leg_fill)
        qf = float(leg_qty)
    except (TypeError, ValueError):
        return None
    if qf <= 0:
        return None
    if _enum_norm(parent_side) == "buy":
        return (lf - pf) * qf
    return (pf - lf) * qf


# ================ 1h CANDLE FRESHNESS ================
# US RTH cash session: 13:30-20:00 UTC (no DST adjustment needed - Alpaca clock
# is the source of truth for is_open). yfinance labels 1h bars by their START
# timestamp, so the bar's actual close time = label + 1 hour.
_RTH_OPEN_HM = (13, 30)
_RTH_CLOSE_HM = (20, 0)
_LATE_BAR_GRACE_MINUTES = 15  # post-close yfinance publish lag tolerance


def _rth_session_for(date_utc):
    sess_open = datetime.datetime(
        date_utc.year, date_utc.month, date_utc.day,
        _RTH_OPEN_HM[0], _RTH_OPEN_HM[1],
        tzinfo=datetime.timezone.utc,
    )
    sess_close = datetime.datetime(
        date_utc.year, date_utc.month, date_utc.day,
        _RTH_CLOSE_HM[0], _RTH_CLOSE_HM[1],
        tzinfo=datetime.timezone.utc,
    )
    return sess_open, sess_close


def current_rth_session_open(now_utc):
    """RTH session-open instant for the session currently in progress, or
    most recently started, relative to `now_utc`. Walks back over weekends
    (Mon 13:30 UTC pre-open returns the prior Friday's open). Returns None
    only if the 8-day walk fails (effectively never).

    Used to gate new entries: if `signal_bar_close <= current_session_open`,
    the latest fully-closed bar belongs to a previous session and must not
    drive a new market-open entry, regardless of `market_is_open`.
    """
    for back in range(0, 8):
        d = (now_utc - datetime.timedelta(days=back)).date()
        if datetime.date(d.year, d.month, d.day).weekday() >= 5:
            continue
        sess_open, _sess_close = _rth_session_for(d)
        if now_utc >= sess_open:
            return sess_open
    return None


def latest_expected_1h_close(now_utc):
    """Most recent RTH 1h bar END that should have closed by `now_utc`.

    Walks back across weekends. Holidays are not modeled here - if the
    market was closed for a one-off holiday and our cache has the prior
    session's last bar, freshness will read as stale; that's why
    `assess_signal_freshness` cross-checks Alpaca's clock before blocking.

    Bar ENDS are first_close=14:30, 15:30, ..., 19:30, plus the partial
    final stub at 20:00. We return the END time, not the bar's start label.
    """
    for back in range(0, 8):
        d = (now_utc - datetime.timedelta(days=back)).date()
        if datetime.date(d.year, d.month, d.day).weekday() >= 5:
            continue
        sess_open, sess_close = _rth_session_for(d)
        first_close = sess_open + datetime.timedelta(hours=1)
        if back == 0:
            if now_utc < first_close + datetime.timedelta(minutes=_LATE_BAR_GRACE_MINUTES):
                # Today's first bar hasn't closed (or just barely closed and
                # yfinance hasn't published); fall back to the prior session.
                continue
            target = min(now_utc - datetime.timedelta(minutes=_LATE_BAR_GRACE_MINUTES),
                         sess_close)
            # k = number of completed bar-hours since session open.
            k = int((target - sess_open).total_seconds() // 3600)
            k = max(1, min(k, 7))  # 1 <= k <= 7 bar ends per RTH session
            candidate_end = sess_open + datetime.timedelta(hours=k)
            return min(candidate_end, sess_close)
        return sess_close
    return None


def next_expected_1h_close(now_utc):
    """Next RTH 1h bar END after `now_utc`. Returns None if nothing within 8 days."""
    for fwd in range(0, 8):
        d = (now_utc + datetime.timedelta(days=fwd)).date()
        if datetime.date(d.year, d.month, d.day).weekday() >= 5:
            continue
        sess_open, sess_close = _rth_session_for(d)
        first_close = sess_open + datetime.timedelta(hours=1)
        if fwd == 0:
            if now_utc < first_close:
                return first_close
            if now_utc >= sess_close:
                continue
            hours_passed = int((now_utc - sess_open).total_seconds() // 3600)
            return sess_open + datetime.timedelta(hours=hours_passed + 1)
        return first_close
    return None


def detect_bar_timestamp_semantics(candles):
    """Heuristic: are 1h candle timestamps bar-START or bar-CLOSE labels?

    Returns 'start', 'close', or 'unknown'.

    Logic: in RTH-only 1h data, START semantics produce a 13:30 label
    (first bar of the day) and never 20:00; CLOSE semantics produce
    20:00 (last bar's close) and never 13:30 (the 13:30 close would be a
    premarket bar). yfinance defaults to START; alpaca-py bars default
    to START as well. If the dataset is ambiguous we return 'unknown'
    and the caller treats it as the safer 'start' interpretation.
    """
    if not candles:
        return "unknown"
    has_session_open_label = False
    has_session_close_label = False
    # Check the latest ~200 bars; older history may include DST shifts that
    # don't matter for the question here.
    for c in candles[-300:]:
        ts_str = c.get("date") if isinstance(c, dict) else None
        if not ts_str:
            continue
        try:
            t = datetime.datetime.fromisoformat(ts_str)
        except ValueError:
            continue
        # Already-UTC strings have tzinfo; if not, they came from a UTC
        # producer per fetch_candles, so attach UTC and use H:M directly.
        hm = (t.hour, t.minute)
        if hm == _RTH_OPEN_HM:
            has_session_open_label = True
        if hm == _RTH_CLOSE_HM:
            has_session_close_label = True
        if has_session_open_label and has_session_close_label:
            break
    if has_session_open_label and not has_session_close_label:
        return "start"
    if has_session_close_label and not has_session_open_label:
        return "close"
    return "unknown"


def assess_signal_freshness(run_time_utc, last_candle_time_utc, bar_semantics="start"):
    """Decide whether the chosen bar is a usable, fully-closed 1h bar.

    `bar_semantics` controls how the candle timestamp maps to the bar's
    close time:
      'start'   bar_end = last_candle_time + 1h   (yfinance default)
      'close'   bar_end = last_candle_time         (provider tags by close)
      'unknown' treated as 'start' (the safer choice: less likely to flag
                a fresh bar as stale, more likely to defer to expected-close
                slack if the timestamp is actually a close).

    Why this is not just `delta < 6h`: outside RTH (overnight, weekend,
    holiday) the latest fully closed 1h bar is naturally many hours - or
    days - old, and that gap is normal, not a data problem. Block only
    when the market is currently open AND our latest closed bar is behind
    the bar that *should* have already closed.
    """
    market_open, clock_reason = is_us_market_open_now()
    if bar_semantics == "close":
        bar_end = last_candle_time_utc
    else:
        bar_end = last_candle_time_utc + datetime.timedelta(hours=1)
    expected = latest_expected_1h_close(run_time_utc)
    nxt = next_expected_1h_close(run_time_utc)

    info = {
        # Renamed: this is the bar's CLOSE time, not its label/start time.
        "latest_completed_candle_close_time": bar_end.isoformat(),
        "bar_timestamp_semantics": bar_semantics,
        "market_is_open": market_open,
        "next_expected_1h_close": nxt.isoformat() if nxt else None,
        "data_is_valid_for_signal": True,
        "reason_if_blocked": None,
        "clock_reason": clock_reason,
    }

    # Bar must actually be closed relative to wall clock. Even with the
    # grace, never trust a bar whose end is in the future.
    if bar_end > run_time_utc:
        info["data_is_valid_for_signal"] = False
        info["reason_if_blocked"] = (
            f"latest candle {last_candle_time_utc.isoformat()} "
            f"({bar_semantics}-labeled) not yet closed at run_time"
        )
        return info

    if expected is None:
        return info

    # Slack of one bar (60 min) absorbs yfinance's typical publish lag.
    behind = (expected - bar_end).total_seconds()
    if behind <= 60 * 60 + 1:
        return info

    if not market_open:
        # Out-of-session gap is expected; nothing actionable to flag.
        return info

    info["data_is_valid_for_signal"] = False
    info["reason_if_blocked"] = (
        f"data behind expected close: have_bar_end={bar_end.isoformat()} "
        f"expected={expected.isoformat()} behind_minutes={behind/60:.1f}"
    )
    return info


# ================ ACTIVE PROTECTIVE STOP / ORDER SUMMARY ================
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


def find_last_filled_closed_order(orders):
    """Most recent fully-FILLED order from a closed-orders list.

    Distinct from "the most recent order in any status" (which can be a
    canceled stop) and from print_last_closed_order's heuristics.
    """
    if not orders:
        return None
    filled = [o for o in orders if _enum_norm(getattr(o, "status", None)) == "filled"]
    if not filled:
        return None
    return sorted(filled, key=_order_sort_key, reverse=True)[0]


def _is_standalone_exit_order(o):
    """A standalone close-out order produced by this bot (no bracket
    leg, but unambiguously an exit by client-id convention).

    Currently:
      * `flatten_*` - submitted by `flatten_position_for_symbol`, used
        by the TP manager, daily-DD kill switch, and account cleanup.
      * `safety_sl_*` - submitted by `submit_stop_loss_order`. When this
        fills, it closes the position - it's the SL-side exit for legacy
        stop-only positions.
    """
    cid = (getattr(o, "client_order_id", "") or "").lower()
    return cid.startswith("flatten_") or cid.startswith("safety_sl_")


def _find_paired_entry_fill(orders, exit_order):
    """For a standalone exit, find the matching prior entry fill.

    Picks the most recent FILLED order on the same symbol whose side is
    opposite the exit and whose `client_order_id` is NOT itself a
    flatten/safety_sl marker.
    """
    exit_side = _enum_norm(getattr(exit_order, "side", "")).upper()
    needed = "BUY" if exit_side == "SELL" else "SELL"
    candidates = []
    for o in orders:
        if o is exit_order:
            continue
        if _enum_norm(getattr(o, "status", None)) != "filled":
            continue
        if _enum_norm(getattr(o, "side", "")).upper() != needed:
            continue
        cid = (getattr(o, "client_order_id", "") or "").lower()
        if cid.startswith("flatten_") or cid.startswith("safety_sl_"):
            continue
        candidates.append(o)
    if not candidates:
        return None
    return max(candidates, key=_order_sort_key)


def _find_active_sl_level_from_closed(orders, exit_order):
    """Recover the SL level that was active during the trade by looking
    at the most recent canceled `safety_sl_*` whose submission time
    precedes the exit. Mirrors `export_closed_trades._find_canceled_safety_sl`.
    """
    exit_at = getattr(exit_order, "submitted_at", None) or getattr(exit_order, "filled_at", None)
    best = None
    best_at = None
    for o in orders:
        cid = (getattr(o, "client_order_id", "") or "").lower()
        if not cid.startswith("safety_sl_"):
            continue
        status = _enum_norm(getattr(o, "status", None))
        if status not in {"canceled", "expired", "rejected"}:
            continue
        sub = getattr(o, "submitted_at", None)
        if sub is None:
            continue
        if exit_at is not None and sub > exit_at:
            continue
        sp = getattr(o, "stop_price", None)
        try:
            sp = float(sp) if sp is not None else None
        except (TypeError, ValueError):
            sp = None
        if sp is None:
            continue
        if best_at is None or sub > best_at:
            best = sp
            best_at = sub
    return best


def _build_standalone_exit_summary(sym, exit_order, orders):
    """Build the LAST FILLED EXIT row for a standalone close-out.

    Returns a dict matching the contract of `print_last_closed_order`'s
    success path (or None if pairing/pricing isn't recoverable).
    """
    paired_entry = _find_paired_entry_fill(orders, exit_order)
    if paired_entry is None:
        return None

    try:
        entry_fill = float(getattr(paired_entry, "filled_avg_price", None) or 0) or None
    except (TypeError, ValueError):
        entry_fill = None
    try:
        exit_fill = float(getattr(exit_order, "filled_avg_price", None) or 0) or None
    except (TypeError, ValueError):
        exit_fill = None
    try:
        qty = float(
            getattr(exit_order, "filled_qty", None)
            or getattr(exit_order, "qty", None)
            or 0
        ) or None
    except (TypeError, ValueError):
        qty = None
    if entry_fill is None or exit_fill is None or qty is None:
        return None

    entry_side = _enum_norm(getattr(paired_entry, "side", "")).upper()
    cid = (getattr(exit_order, "client_order_id", "") or "").lower()

    if cid.startswith("safety_sl_"):
        exit_reason = "stop_loss"
    elif cid.startswith("flatten_"):
        # Mirror export_closed_trades: take_profit iff 2R target hit,
        # else manual_flatten. Reuses the SL recovered from the most
        # recent canceled safety_sl_* (the TP manager cancels the stop
        # immediately before submitting the flatten).
        sl_level = _find_active_sl_level_from_closed(orders, exit_order)
        exit_reason = "manual_flatten"
        if sl_level is not None:
            risk = abs(entry_fill - sl_level)
            if risk > 0:
                if entry_side == "BUY":
                    tp_target = entry_fill + 2 * risk
                    hit_tp = exit_fill >= tp_target
                else:
                    tp_target = entry_fill - 2 * risk
                    hit_tp = exit_fill <= tp_target
                if hit_tp:
                    exit_reason = "take_profit"
    else:
        exit_reason = "filled_leg"

    if entry_side == "BUY":
        realized = (exit_fill - entry_fill) * qty
    elif entry_side == "SELL":
        realized = (entry_fill - exit_fill) * qty
    else:
        realized = None

    return {
        "symbol": sym,
        "side": entry_side or "?",
        "qty": qty,
        "entry_fill": entry_fill,
        "exit_fill": exit_fill,
        "exit_reason": exit_reason,
        "realized_pnl": realized,
        "filled_at": getattr(exit_order, "filled_at", None),
    }


def print_last_closed_order(symbol, orders):
    if not orders:
        print(f"[ALPACA LAST HISTORICAL] {symbol} none")
        print(f"[ALPACA LAST FILLED EXIT] {symbol} none")
        return None

    sorted_orders = sorted(orders, key=_order_sort_key, reverse=True)
    o = sorted_orders[0]

    sym = getattr(o, "symbol", symbol)
    side = getattr(o, "side", "?")
    qty = getattr(o, "qty", "?")
    status = getattr(o, "status", "?")
    filled_avg = getattr(o, "filled_avg_price", None)
    submitted_at = getattr(o, "submitted_at", None)
    filled_at = getattr(o, "filled_at", None)
    client_id = getattr(o, "client_order_id", "?")

    # Most recent historical order — any status. Renamed from
    # [ALPACA LAST ORDER] so it can never be confused with the active
    # protective stop printed by summarize_position_protection.
    print(
        f"[ALPACA LAST HISTORICAL] {sym} side={side} qty={qty} status={status} "
        f"filled_avg={_fmt_num(filled_avg)} submitted_at={submitted_at} "
        f"filled_at={filled_at} client_id={client_id}"
    )

    # If the most recent historical was not actually filled (e.g. a
    # canceled stop), search the closed-orders list for the most recent
    # genuinely-filled order so realized PnL is sourced from a real fill.
    most_recent_fill = (
        o if _enum_norm(status) == "filled" else find_last_filled_closed_order(sorted_orders)
    )
    if most_recent_fill is None or _enum_norm(getattr(most_recent_fill, "status", None)) != "filled":
        print(f"[ALPACA LAST FILLED EXIT] {symbol} none")
        return None
    if most_recent_fill is not o:
        # Switch context to the most recent FILLED order for the rest of
        # the leg / realized-PnL reporting below.
        o = most_recent_fill
        sym = getattr(o, "symbol", symbol)
        side = getattr(o, "side", "?")
        qty = getattr(o, "qty", "?")
        status = getattr(o, "status", "?")
        filled_avg = getattr(o, "filled_avg_price", None)
        filled_at = getattr(o, "filled_at", None)

    legs = getattr(o, "legs", None) or []
    tp_leg = None
    sl_leg = None
    closing_leg = None
    for leg in legs:
        leg_type = _enum_norm(
            getattr(leg, "order_type", None) or getattr(leg, "type", None)
        )
        leg_status = _enum_norm(getattr(leg, "status", None))
        is_stop = "stop" in leg_type
        is_limit_only = "limit" in leg_type and not is_stop
        if is_limit_only and tp_leg is None:
            tp_leg = leg
        if is_stop and sl_leg is None:
            sl_leg = leg
        if leg_status == "filled" and closing_leg is None:
            closing_leg = leg
    # Fallback: if leg statuses didn't surface a fill but a designated leg has a
    # fill price, treat it as the closer. Some SDK responses ship the price
    # without a fully canonical status string.
    if closing_leg is None:
        for leg in (sl_leg, tp_leg):
            if leg is not None and getattr(leg, "filled_avg_price", None) is not None:
                closing_leg = leg
                break

    def leg_str(leg, label):
        if leg is None:
            return f"{label}=none"
        return (
            f"{label}=(type={getattr(leg, 'order_type', None) or getattr(leg, 'type', '?')} "
            f"status={getattr(leg, 'status', '?')} "
            f"qty={getattr(leg, 'qty', '?')} "
            f"trigger={_fmt_num(getattr(leg, 'limit_price', None) or getattr(leg, 'stop_price', None))} "
            f"fill={_fmt_num(getattr(leg, 'filled_avg_price', None))} "
            f"filled_at={getattr(leg, 'filled_at', None)})"
        )

    if legs:
        print(
            f"[ALPACA BRACKET LEGS] {sym} parent_status={status} "
            f"{leg_str(tp_leg, 'tp_leg')} {leg_str(sl_leg, 'sl_leg')}"
        )

    exit_reason = _classify_exit(side, closing_leg)
    if exit_reason == "unknown" and _enum_norm(status) == "filled" and not legs:
        exit_reason = "parent_filled_no_legs"

    exit_fill = (
        getattr(closing_leg, "filled_avg_price", None)
        if closing_leg is not None
        else None
    )
    exit_qty = (
        (
            getattr(closing_leg, "filled_qty", None)
            or getattr(closing_leg, "qty", None)
        )
        if closing_leg is not None
        else qty
    )

    realized = _realized_pnl(side, filled_avg, closing_leg)
    side_disp = _enum_norm(side).upper() or "?"

    has_real_exit = closing_leg is not None and exit_fill is not None

    # Standalone-exit case: the most recent fill has no bracket leg, but
    # its client_order_id marks it as a TP-manager flatten or a
    # safety_sl close. Pair it with the prior entry fill in the same
    # closed-orders list so realized PnL is reported correctly instead
    # of "appears_to_be_entry_only".
    if not has_real_exit and _is_standalone_exit_order(o):
        summary = _build_standalone_exit_summary(sym, o, sorted_orders)
        if summary is not None:
            realized_str = (
                f"{summary['realized_pnl']:+.2f}"
                if summary["realized_pnl"] is not None
                else "n/a"
            )
            print(
                f"[ALPACA LAST FILLED EXIT] {sym} side={summary['side']} "
                f"qty={summary['qty']} "
                f"entry_fill={_fmt_num(summary['entry_fill'])} "
                f"exit_fill={_fmt_num(summary['exit_fill'])} "
                f"exit_reason={summary['exit_reason']} "
                f"realized_pnl={realized_str}"
            )
            return summary

    if not has_real_exit:
        # The most recent fill is an entry, not a close-out, and it's
        # not a recognized standalone exit either. Don't print a
        # realized_pnl that we can't substantiate.
        print(
            f"[ALPACA LAST FILLED EXIT] {sym} none "
            f"(most_recent_fill side={side_disp} qty={qty} "
            f"entry_fill={_fmt_num(filled_avg)} filled_at={filled_at} "
            f"appears_to_be_entry_only)"
        )
        return None

    realized_str = f"{realized:+.2f}" if realized is not None else "n/a"
    print(
        f"[ALPACA LAST FILLED EXIT] {sym} side={side_disp} qty={exit_qty} "
        f"entry_fill={_fmt_num(filled_avg)} exit_fill={_fmt_num(exit_fill)} "
        f"exit_reason={exit_reason} realized_pnl={realized_str}"
    )
    return {
        "symbol": sym,
        "side": side_disp,
        "qty": exit_qty,
        "entry_fill": filled_avg,
        "exit_fill": exit_fill,
        "exit_reason": exit_reason,
        "realized_pnl": realized,
        "filled_at": filled_at,
    }


def print_recent_fill_activities(symbol, activities, max_show=5):
    if not activities:
        print(f"[ALPACA ACTIVITIES] {symbol} none")
        return

    def _get(a, key, default=None):
        if isinstance(a, dict):
            return a.get(key, default)
        return getattr(a, key, default)

    for a in activities[:max_show]:
        atype = _get(a, "activity_type", "?")
        side = _get(a, "side", "?")
        qty = _get(a, "qty", "?")
        price = _get(a, "price", None)
        ts = _get(a, "transaction_time", None) or _get(a, "date", None)
        order_id = _get(a, "order_id", "?")
        print(
            f"[ALPACA ACTIVITY] {symbol} type={atype} side={side} qty={qty} "
            f"price={_fmt_num(price)} time={ts} order_id={order_id}"
        )

def submit_alpaca_market_order(symbol, side, qty, client_order_id):
    assert_order_allowed(f"market order {symbol} {side} qty={qty}")

    req = MarketOrderRequest(
        symbol=symbol,
        qty=qty,
        side=OrderSide.BUY if side == "BUY" else OrderSide.SELL,
        time_in_force=TimeInForce.DAY,
        client_order_id=client_order_id,
    )

    return get_trading_client().submit_order(order_data=req)


def submit_alpaca_bracket_order(
    symbol,
    side,
    qty,
    tp_price,
    sl_price,
    client_order_id,
):
    """Submit a real Alpaca bracket order: market parent + OCO TP/SL children.

    The broker is the single source of truth for the take-profit; the
    in-process manage_stop_only_take_profit poll is no longer required for
    new entries. Children are auto-canceled OCO-style when one fills.

    Returns the parent order object (with `.legs` populated when
    `nested=True` is supported by the SDK / response). Raises on submit
    failure - the caller is expected to catch and abort the entry.
    """
    assert_order_allowed(f"bracket order {symbol} {side} qty={qty}")

    if tp_price is None or sl_price is None:
        raise ValueError(
            f"bracket order requires both tp_price and sl_price; "
            f"got tp={tp_price} sl={sl_price}"
        )

    side_enum = OrderSide.BUY if side == "BUY" else OrderSide.SELL
    # Children are GTC so they survive across sessions if the parent fills
    # near the close - matches Alpaca's bracket recommendation.
    req = MarketOrderRequest(
        symbol=symbol,
        qty=qty,
        side=side_enum,
        time_in_force=TimeInForce.GTC,
        order_class=OrderClass.BRACKET,
        take_profit=TakeProfitRequest(
            limit_price=normalize_order_price(float(tp_price)),
        ),
        stop_loss=StopLossRequest(
            stop_price=normalize_order_price(float(sl_price)),
        ),
        client_order_id=client_order_id,
    )
    return get_trading_client().submit_order(order_data=req)


def _extract_bracket_leg_ids(parent_order):
    """Return (tp_order_id, sl_order_id) from a bracket parent order.

    Alpaca-py exposes children via `.legs` when the order was submitted
    with `nested=True` available. For brackets returned from
    `submit_order`, `.legs` is populated. Each leg has `.order_type`
    'limit' (TP) or 'stop' (SL).
    """
    tp_id = None
    sl_id = None
    legs = getattr(parent_order, "legs", None) or []
    for leg in legs:
        leg_type = _enum_norm(
            getattr(leg, "order_type", None) or getattr(leg, "type", None)
        )
        leg_id = getattr(leg, "id", None)
        if "stop" in leg_type and sl_id is None:
            sl_id = leg_id
        elif "limit" in leg_type and "stop" not in leg_type and tp_id is None:
            tp_id = leg_id
    return tp_id, sl_id


def wait_for_order_terminal_or_timeout(order_id, symbol, max_attempts=10, sleep_seconds=1):
    """Poll an order id until it reaches a terminal status or timeout.

    Returns ``(latest_order, status)`` where ``status`` is one of
    ``"filled"``, ``"canceled"``, ``"rejected"``, ``"expired"`` or
    ``"timeout"``. The caller decides what to do with a partial fill
    after timeout - never attach protection on a partial.
    """
    latest_order = None
    terminal_non_fill = {"canceled", "rejected", "expired"}

    for attempt in range(1, max_attempts + 1):
        try:
            latest_order = get_trading_client().get_order_by_id(order_id)
        except Exception as e:
            print(
                f"[ORDER POLL ERROR] {symbol} order_id={order_id} "
                f"attempt={attempt}/{max_attempts}: {type(e).__name__}:{e}"
            )
            if attempt < max_attempts:
                time.sleep(sleep_seconds)
            continue

        status = _enum_norm(getattr(latest_order, "status", None))
        print(
            f"[ORDER POLL] {symbol} order_id={order_id} "
            f"attempt={attempt}/{max_attempts} status={status}"
        )

        if status == "filled":
            return latest_order, "filled"
        if status in terminal_non_fill:
            return latest_order, status

        if attempt < max_attempts:
            time.sleep(sleep_seconds)

    return latest_order, "timeout"

# ================ SAFETY: UNPROTECTED-POSITION RECOVERY ================
# A position with no live SL is the worst operational state we can be in:
# full downside, no automatic exit. The helpers below detect that state and
# re-attach protection, falling back to flatten when re-attaching fails.
#
# Protection classification (drives whether recovery runs at all):
#   FULLY_PROTECTED      has both stop-side and limit-side closing orders
#   STOP_ONLY_PROTECTED  has stop-side only - acceptable, log once, move on
#   UNPROTECTED          has no stop-side - critical, run recovery
#
# Why STOP_ONLY is acceptable: a stop attached to the full position qty
# reserves that qty in Alpaca's accounting (held_for_orders). Submitting an
# independent TP afterwards therefore fails with "insufficient qty
# available". TP without SL is unsafe; SL without TP is just suboptimal. The
# recovery flow never tries to add an independent TP after a stop is in
# place - if OCO fails, we settle for stop-only and log it.

_DEAD_ORDER_STATUSES = {"canceled", "expired", "filled", "rejected"}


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
    atrs = calculate_atr_series(candles, ATR_PERIOD)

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

def submit_stop_loss_order(symbol, position, sl_price):
    # Live gate: no order type may bypass the live switch. Returns None
    # (failure) rather than raising so existing `if submit_stop_loss_order(...)`
    # callers degrade gracefully. With ALPACA_PAPER=False and GO_LIVE=False
    # the bot is fully off, so no live position can exist to need a stop.
    if _live_trading_blocked():
        print(f"[LIVE BLOCK] {symbol} safety stop blocked: ALPACA_PAPER=False and GO_LIVE=False")
        return None

    pos_side = _enum_norm(getattr(position, "side", None))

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
        close_side = OrderSide.SELL
    elif pos_side == "short":
        close_side = OrderSide.BUY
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

    client_order_id = (
        f"safety_sl_{symbol}_"
        f"{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    )

    req = StopOrderRequest(
        symbol=symbol,
        qty=qty,
        side=close_side,
        time_in_force=TimeInForce.GTC,
        stop_price=normalize_order_price(sl_price),
        client_order_id=client_order_id,
    )

    try:
        order = get_trading_client().submit_order(order_data=req)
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


# ================ LOGGING / DEBUG ================
EXECUTION_LOG_FILE = f"execution_journal_{STRATEGY_VERSION.lower()}.csv"

# Authoritative journal schema. Adding a column requires a one-time
# migration of any existing CSV; see _migrate_execution_journal_if_needed.
_EXECUTION_JOURNAL_FIELDS = [
    "timestamp", "strategy_version", "event_type", "symbol",
    "direction", "status", "qty",
    "entry", "sl", "tp",
    "risk_pct", "risk_amount", "notional",
    "reason", "client_order_id", "alpaca_order_id",
    # ---- entry-time signal metadata (lets the exporter / analyzer
    # bucket trades by setup_rank / atr_regime / hour_of_day without
    # adjacency-pairing PENDING_QUEUED rows) ----
    "setup_rank", "atr_at_signal", "signal_bar_time",
    "hour_of_day", "risk_per_share",
    # ---- safety-recovery diagnostic fields (verified outcome events) ----
    "position_qty", "active_stop_qty", "active_stop_price",
    "protection_status_before", "protection_status_after",
    "recovery_action_taken", "recovery_order_id",
    "broker_poll_attempts", "reason_detail",
    # ---- Stage 4A entry-time setup metadata (instrumentation only) ----
    # Appended at the end so older journals migrate by blank-padding (see
    # _migrate_execution_journal_if_needed). signal_bar_time already exists
    # above and is intentionally not duplicated here.
    "setup_type", "signal_reason", "trend_regime", "price_vs_ema50",
    "rsi_state", "atr_regime", "session_bucket", "data_source",
    "signal_bar_close_time",
]


def _migrate_execution_journal_if_needed(path, fields):
    """Pad an existing CSV with blanks for any new trailing columns.

    No-op if file is missing, header already matches, or header is
    unrecognized (in which case we leave the file alone rather than
    risk corrupting it). Live trading never raises from here.
    """
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", newline="", encoding="utf-8") as f:
            reader = csv.reader(f)
            try:
                existing_header = next(reader)
            except StopIteration:
                return
            existing_rows = list(reader)
    except Exception as e:
        print(
            f"[JOURNAL MIGRATE WARN] could not read {path} "
            f"({type(e).__name__}:{e}); leaving as-is"
        )
        return

    if existing_header == fields:
        return
    if existing_header != fields[: len(existing_header)]:
        # Unknown header layout - don't rewrite. New rows will still
        # write with the new schema; analytics may treat the file as
        # mixed-schema, but the bot keeps running.
        print(
            f"[JOURNAL MIGRATE WARN] {path} header does not prefix-match "
            f"current schema; leaving file as-is. Rotate the file if "
            f"you want a clean schema."
        )
        return

    pad = len(fields) - len(existing_header)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(fields)
            for r in existing_rows:
                w.writerow(r + [""] * pad)
        os.replace(tmp, path)
        print(
            f"[JOURNAL MIGRATE] {path}: padded existing rows with "
            f"{pad} new columns ({', '.join(fields[len(existing_header):])})"
        )
    except Exception as e:
        print(
            f"[JOURNAL MIGRATE WARN] failed to rewrite {path} "
            f"({type(e).__name__}:{e}); leaving as-is"
        )


_JOURNAL_MIGRATION_DONE = False


def append_execution_journal(event_type, symbol, **data):
    global _JOURNAL_MIGRATION_DONE
    if not _JOURNAL_MIGRATION_DONE:
        _migrate_execution_journal_if_needed(
            EXECUTION_LOG_FILE, _EXECUTION_JOURNAL_FIELDS
        )
        _JOURNAL_MIGRATION_DONE = True

    file_exists = os.path.exists(EXECUTION_LOG_FILE)

    row = {f: "" for f in _EXECUTION_JOURNAL_FIELDS}
    row["timestamp"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    row["strategy_version"] = STRATEGY_VERSION
    row["event_type"] = event_type
    row["symbol"] = symbol
    for k in _EXECUTION_JOURNAL_FIELDS:
        if k in data and data[k] is not None and data[k] != "":
            row[k] = data[k]

    try:
        with open(EXECUTION_LOG_FILE, "a", newline="") as f:
            writer = csv.DictWriter(
                f, fieldnames=_EXECUTION_JOURNAL_FIELDS, extrasaction="ignore"
            )
            if not file_exists:
                writer.writeheader()
            writer.writerow(row)
    except Exception as e:
        # Logging must never break trading. Surface and continue.
        print(f"[JOURNAL WARN] write failed ({type(e).__name__}:{e})")

def log_data(symbol, cache, api_called, **extra):
    parts = [f"symbol={symbol}", f"cache={cache}", f"api_called={api_called}"]
    for k, v in extra.items():
        parts.append(f"{k}={v}")
    print(f"[DATA] {' '.join(parts)}")

# ================ STRATEGY PARAMETERS ================
# Stock execution buffer (replaces FX HALF_SPREAD).
# config-SSOT: strategy_config.json -> execution{}
SLIPPAGE_PCT = _cfg("execution", "slippage_pct", 0.0005)
MIN_SLIPPAGE = _cfg("execution", "min_slippage", 0.01)

# Entry drift filters (gap protection)
MAX_ENTRY_DRIFT_PCT = _cfg("execution", "max_entry_drift_pct", 0.01)
MAX_ENTRY_DRIFT_ATR = _cfg("execution", "max_entry_drift_atr", 0.75)
# Pending order max age protection
MAX_PENDING_AGE_HOURS = _cfg("execution", "max_pending_age_hours", 6)

def get_execution_buffer(price):
    """Price-dependent slippage buffer for stock fills."""
    return max(MIN_SLIPPAGE, price * SLIPPAGE_PCT)


# ATR-based risk (config-SSOT: strategy_config.json -> atr{}).
# tp_atr_mult is authoritative in config (2.0). The prior code literal here was
# also 2.0; config v1 carried a stale 3.0 that was never actually used. The
# config is now the single source of truth and is pinned to 2.0 so behavior is
# unchanged. To change the TP target, edit strategy_config.json, not this line.
STOP_LOSS_ATR_MULT = _cfg("atr", "sl_atr_mult", 1.5)
TAKE_PROFIT_ATR_MULT = _cfg("atr", "tp_atr_mult", 2.0)

# Size multiplier when a trade is taken only on the loose "B-tier" fallback
# entry (A-tier strict stack failed). Lowered to 0.25 for paper testing of
# the relaxed B-tier (post legacy_extras toggle); flip via
# strategy_config.json -> execution.b_tier_size_mult or
# execution.tier_size_mult_b.
B_TIER_SIZE_MULT = _cfg(
    "execution",
    "b_tier_size_mult",
    _cfg("execution", "tier_size_mult_b", 0.25),
)
# When False, B-tier signals are still evaluated, logged and diagnosed,
# but they will NOT be queued into pending_orders and NOT submitted to
# Alpaca. Lets us keep collecting B-tier observation data without taking
# more B-tier losses while the tier is under-performing.
B_TIER_TRADE_ENABLED = bool(_cfg("execution", "b_tier_trade_enabled", False))
COOLDOWN_CANDLES = 20

# Outcome-aware cooldown (overrides COOLDOWN_CANDLES when enabled).
USE_OUTCOME_COOLDOWN = True
COOLDOWN_BARS_AFTER_WIN = COOLDOWN_CANDLES
COOLDOWN_BARS_AFTER_LOSS = 30

# Risk-based sizing.
# NOTE: ACCOUNT_BALANCE is only used as a fallback when Alpaca equity cannot be
# fetched (network error, missing credentials). For live runs, Alpaca equity is
# the source of truth — see main() / fill_pending_paper_order().
ACCOUNT_BALANCE = 10000.0
RISK_PER_TRADE = _cfg("risk", "risk_per_trade", 0.005)

# Trend-strength filter: |EMA50 - EMA200| must be >= this * ATR.
TREND_MIN_ATR_MULT = 0.15

# Pullback entry zone: close within this * ATR of EMA50 on trend side.
PULLBACK_ATR_MULT = 2.7

# Distance-from-EMA50 filter: reject entries when |close - EMA50| / EMA50
# exceeds this fraction. Prevents chasing extended price.
MAX_DISTANCE_PCT_FROM_EMA50 = 0.015

# Late-entry zone (informational only).
LATE_ZONE_ATR_MULT = 1.5

# EMA50 slope quality filter (config-SSOT: strategy_config.json -> filters{}).
USE_EMA_SLOPE_FILTER = bool(_cfg("filters", "use_ema_slope_filter", True))
EMA_SLOPE_LOOKBACK = int(_cfg("filters", "ema_slope_lookback", 3))

# EMA retest filter.
USE_EMA_RETEST_FILTER = bool(_cfg("filters", "use_ema_retest_filter", False))

# ATR regime filter: current ATR within [min, max] * SMA(ATR, N).
USE_ATR_REGIME_FILTER = False
ATR_REGIME_MA = 20
ATR_REGIME_MIN_RATIO = 0.8
ATR_REGIME_MAX_RATIO = 1.8

# Confirmation candle body filter.
USE_CONFIRM_BODY_FILTER = False
CONFIRM_BODY_ATR_MULT = 0.3

# Price-action confirmation layer (V2 entry quality gate). When enabled, a
# setup must produce one of: bullish/bearish rejection candle, micro reclaim
# vs. prior bar, or sweep-and-reclaim. See _confirmation_ok_buy / _sell.
USE_PA_CONFIRMATION = True

# Portfolio-level cap on concurrent exposure: the total count of
# (open Alpaca positions) + (working Alpaca orders) + (locally queued
# pending orders) across all symbols must stay <= this number. When
# reached, new BUY/SELL signals are not queued. Ordering the per-symbol
# loop by setup rank (A before B) ensures stronger setups claim the
# remaining slots before weaker ones.
MAX_OPEN_PLUS_PENDING = 2

# Entry-candle filter strictness. STRICT is the historical rule that also
# requires a same-direction candle body; AGGRESSIVE only checks EMA50 side.
# Both _evaluate_signals and debug_live_conditions read this via the single
# helper _candle_filter(), so signal logic and diagnostics stay in sync.
ENTRY_MODE = "AGGRESSIVE"  # "STRICT" | "AGGRESSIVE"

# Trade management.
USE_BE_AT_1R = False
USE_PARTIAL_AT_1_5R = False
BE_SPREAD_BUFFER_MULT = 1.0
PARTIAL_CLOSE_FRACTION = 0.5

# RSI continuation bands (config-SSOT: strategy_config.json -> filters{}).
RSI_BUY_LOW  = _cfg("filters", "rsi_buy_low", 30.0)
RSI_BUY_HIGH = _cfg("filters", "rsi_buy_high", 75.0)
RSI_SELL_LOW  = _cfg("filters", "rsi_sell_low", 25.0)
RSI_SELL_HIGH = _cfg("filters", "rsi_sell_high", 70.0)

# Early-exit thresholds.
EARLY_EXIT_RSI_BUY  = _cfg("filters", "early_exit_rsi_buy", -1)
EARLY_EXIT_RSI_SELL = _cfg("filters", "early_exit_rsi_sell", 999)

MODE = "LONG_SHORT"   # LONG_ONLY / SHORT_ONLY / LONG_SHORT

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


def _tier_size_mult(rank):
    """Return the size multiplier for a setup rank, config-driven.

    Defaults:
      A -> 1.0
      B -> B_TIER_SIZE_MULT       (preserves pre-v2 behavior)
      C -> continuation_size_mult (default 0.5)
    """
    if rank == "A":
        return _cfg("execution", "tier_size_mult_a", 1.0)
    if rank == "B":
        return _cfg("execution", "tier_size_mult_b", B_TIER_SIZE_MULT)
    if rank == "C":
        return _cfg("execution", "tier_size_mult_c",
                    _cfg("execution", "continuation_size_mult", 0.5))
    return 1.0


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

# ---- live risk / sizing guards ----
# config-SSOT: strategy_config.json -> risk{}
MAX_POSITION_PCT = _cfg("risk", "max_position_pct", 0.20)          # tek trade en fazla equity'nin %20'si
MAX_TOTAL_EXPOSURE_PCT = _cfg("risk", "max_total_exposure_pct", 0.60)  # toplam açık exposure
MIN_STOP_PCT = _cfg("risk", "min_stop_pct", 0.005)                # minimum stop mesafesi = fiyatın %0.5'i


def calculate_safe_qty(equity, buying_power, entry_price, stop_price,
                       risk_pct=RISK_PER_TRADE,
                       max_position_pct=MAX_POSITION_PCT,
                       min_stop_pct=MIN_STOP_PCT):
    """
    Risk bazlı qty hesaplar ama ayrıca:
    - minimum stop distance uygular
    - buying power cap uygular
    - tek pozisyon notional cap uygular
    """
    if equity <= 0 or entry_price <= 0:
        return 0, 0.0, 0.0, 0.0

    raw_stop_distance = abs(entry_price - stop_price)
    min_stop_distance = entry_price * min_stop_pct
    stop_distance = max(raw_stop_distance, min_stop_distance)

    if stop_distance <= 0:
        return 0, 0.0, 0.0, 0.0

    risk_amount = equity * risk_pct
    raw_qty = risk_amount / stop_distance
    qty = math.floor(raw_qty)

    # tek trade için equity cap
    max_notional_by_equity = equity * max_position_pct
    max_qty_by_equity_cap = math.floor(max_notional_by_equity / entry_price)

    # buying power cap
    max_qty_by_bp = math.floor(buying_power / entry_price) if buying_power > 0 else 0

    qty = min(qty, max_qty_by_equity_cap, max_qty_by_bp)

    if qty < 1:
        return 0, risk_amount, stop_distance, 0.0

    final_notional = qty * entry_price

    if final_notional > equity * max_position_pct:
        print(f"[SIZE BLOCK] notional too big: {final_notional}")
        return 0, risk_amount, stop_distance, 0.0
    
    return qty, risk_amount, stop_distance, final_notional


def get_alpaca_account_snapshot():
    acct = get_trading_client().get_account()
    equity = float(acct.equity)
    buying_power = float(acct.buying_power)
    cash = float(acct.cash)
    return {
        "equity": equity,
        "buying_power": buying_power,
        "cash": cash,
    }

def is_us_market_open_now():
    try:
        clock = get_trading_client().get_clock()
        return bool(clock.is_open), f"alpaca_clock is_open={clock.is_open}"
    except Exception as e:
        return False, f"alpaca_clock_failed {type(e).__name__}:{e}"

def get_daily_equity_guard(state, current_equity):
    """
    Günlük equity başlangıcını state içinde tutar.
    Aynı gün içinde equity -%3 düşerse yeni trade engellenir.
    """
    today = datetime.datetime.now().strftime("%Y-%m-%d")

    if state["daily_guard"].get("date") != today:
        state["daily_guard"] = {
            "date": today,
            "start_equity": current_equity,
        }

    start_equity = float(state["daily_guard"]["start_equity"])

    if start_equity <= 0:
        return True, 0.0

    dd_pct = (start_equity - current_equity) / start_equity

    if dd_pct >= MAX_DAILY_DRAWDOWN_PCT:
        return False, dd_pct

    return True, dd_pct

def estimate_total_open_exposure():
    """
    Açık pozisyonların yaklaşık toplam notional exposure'ını hesaplar.
    """
    try:
        positions = get_trading_client().get_all_positions()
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
        ("confirmation_ok_buy", "confirmation"),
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
        ("confirmation_ok_sell", "confirmation"),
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
    # Same-trend block: after a BUY entry, no new BUY until a SELL entry
    # resets it (and vice versa). None until the first entry.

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
    "confirmation": 0,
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

                    if gap_size > 0.60 * atr_sig:
                        pending = None
                        continue
                    elif gap_size > 0.40 * atr_sig:
                        gap_action = "half"
                        size_mult = 0.5

                if setup_rank == "B":
                    size_mult *= B_TIER_SIZE_MULT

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
        buy_signal, sell_signal, atr_now, buy_tier, sell_tier = _evaluate_signals_tiered(
            candles, ema50s, ema200s, rsis, atrs, i
        )

        if buy_signal:
            buy_signals += 1
        if sell_signal:
            sell_signals += 1

        if buy_signal:
            setup_rank = buy_tier
        elif sell_signal:
            setup_rank = sell_tier
        else:
            setup_rank = None

        if not buy_signal and not sell_signal:
            _tally_filter_rejects(
                filter_rejects, candles, ema50s, ema200s, rsis, atrs, i
            )

        if position is None and pending is None and i + 1 < len(candles):
            if (buy_signal and cooldown_remaining == 0 and buy_reset
                ):
                rank = setup_rank
                if rank is not None:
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

            elif (sell_signal and cooldown_remaining == 0 and sell_reset
                    ):
                rank = setup_rank
                if rank is not None:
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


# Active live/paper trading universe.
# Restricted to symbols that showed positive edge in the latest 1h backtest:
#   AMZN: PF 1.16, +2.40% return    GOOGL: PF 1.16, +2.33% return
# AAPL, MSFT, NVDA, TSLA, META are disabled because the current backtest
# shows PF < 1 and negative net return on this strategy version. Keep the
# full list below so they can be re-enabled after a strategy update.
BATCH_SYMBOLS = ["AMZN", "GOOGL"]
BATCH_SYMBOLS_INACTIVE = ["AAPL", "MSFT", "NVDA", "TSLA", "META"]
BATCH_SYMBOLS_ALL = BATCH_SYMBOLS + BATCH_SYMBOLS_INACTIVE


# ================ DATA FEED ================
# Minimum bars for a usable history. EMA200 + slope/ATR-regime warmup needs at
# least ~250 candles before anything signals; on 1h that is roughly 35 trading
# days, well within yfinance's 1h history window.
MIN_CANDLES = 250


def _validate_candles(candles):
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


# ---- Data source selection ------------------------------------------------
# "alpaca"   = Alpaca Market Data — PREFERRED for paper/live 1H signals.
# "yfinance" = offline/backtest/research only.
# Resolved once at import from strategy_config.json ("data"."source") or the
# DATA_SOURCE env var, defaulting to "alpaca" for live/paper safety. Backtest
# entrypoints pass source="yfinance" explicitly so research stays offline and
# does not depend on broker market-data entitlements.
_DATA_SOURCE_RAW = str(_cfg("data", "source", os.environ.get("DATA_SOURCE", "alpaca"))).lower()
DATA_SOURCE = _DATA_SOURCE_RAW if _DATA_SOURCE_RAW in ("alpaca", "yfinance") else "alpaca"
if _DATA_SOURCE_RAW not in ("alpaca", "yfinance"):
    print(f"[DATA] unknown DATA_SOURCE={_DATA_SOURCE_RAW!r}; defaulting to 'alpaca'")

# Hard guard: yfinance is a research feed and must NOT drive live/paper entries.
# When the bot can submit Alpaca orders (execution mode), entries require
# Alpaca signal data. This debug-only escape hatch (env or config) permits
# yfinance-sourced entries for local experimentation — it must be set
# deliberately and should never be on for real paper/live trading.
def _truthy(v):
    return str(v).strip().lower() in ("1", "true", "yes", "on")

ALLOW_YFINANCE_EXECUTION_DATA = _truthy(
    _cfg("data", "allow_yfinance_execution_data",
         os.environ.get("ALLOW_YFINANCE_EXECUTION_DATA", "false"))
)

# Alpaca 1H history lookback (days). ~80 trading days * ~7 RTH bars/day is well
# above MIN_CANDLES (250). 120 calendar days covers weekends/holidays.
ALPACA_BARS_LOOKBACK_DAYS = 120
# Free paper accounts get the IEX feed; SIP requires a subscription.
ALPACA_DATA_FEED = str(_cfg("data", "alpaca_feed", "iex")).lower()

_data_client = None


def get_data_client():
    global _data_client
    if _data_client is None:
        if not ALPACA_API_KEY or not ALPACA_API_SECRET:
            raise RuntimeError(
                "Alpaca credentials missing: set ALPACA_API_KEY and "
                "ALPACA_API_SECRET for market data."
            )
        _data_client = StockHistoricalDataClient(ALPACA_API_KEY, ALPACA_API_SECRET)
    return _data_client


# Per-run, per-symbol signal-data health. `fresh` means valid data was obtained
# FROM THE SOURCE this run (a successful fetch OR an in-window cache hit) — not
# merely that some cache file exists. A failed fetch that falls back to an older
# cache is fresh=False, which fails NEW ENTRIES closed via data_is_entry_safe().
# This is orthogonal to the time-based bar-staleness gate (signal_bar_too_old).
_DATA_HEALTH = {}


def _record_data_health(symbol, *, fresh, reason, source, last_bar=None):
    _DATA_HEALTH[symbol] = {
        "fresh": bool(fresh),
        "reason": reason,
        "source": source,
        "last_bar": last_bar,
    }


def data_is_entry_safe(symbol):
    """(ok, reason) — whether this run has trustworthy signal data for symbol.

    Fail-closed: no health record (data never fetched) => not safe. Used to
    block NEW ENTRIES when the preferred source (Alpaca in paper/live) is
    unavailable or returned stale/incomplete data. It NEVER substitutes a
    different source for entries — a degraded fetch stays degraded.
    """
    h = _DATA_HEALTH.get(symbol)
    if not h:
        return False, "no_data_health_record"
    if not h.get("fresh"):
        return False, h.get("reason", "data_not_fresh")
    # Live/paper entries MUST be generated from Alpaca Market Data. If the
    # signal data came from any other source (e.g. DATA_SOURCE misconfigured to
    # yfinance in execution mode), fail closed — unless the explicit debug
    # escape hatch is set. yfinance is a research feed only.
    if h.get("source") != "alpaca" and not ALLOW_YFINANCE_EXECUTION_DATA:
        return False, f"entry_source_not_alpaca:{h.get('source')}"
    return True, ""


def _cache_file(symbol, source="yfinance"):
    # yfinance keeps the original filename for backward compatibility with
    # existing research caches; alpaca uses a separate file so the two sources
    # never overwrite each other's bars.
    if source == "alpaca":
        return f"cache_stock_1h_alpaca_{symbol}.json"
    return f"cache_stock_1h_{symbol}.json"


def _load_cache(symbol, source="yfinance"):
    cache_file = _cache_file(symbol, source)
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


def _save_cache_atomic(symbol, payload, source="yfinance"):
    cache_file = _cache_file(symbol, source)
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


def _fetch_bars_yfinance(symbol):
    """Return a list of 1H candle dicts from yfinance, or [] if empty.

    Raises on network/library error (caller handles fallback). yfinance 1H
    bars are START-labeled; the last row may be the in-progress bar.
    """
    ticker = yf.Ticker(symbol)
    # yfinance caps 1h history at 730 days.
    hist = ticker.history(period="730d", interval="1h", auto_adjust=True)
    if hist is None or hist.empty:
        return []
    candles = []
    for idx, row in hist.iterrows():
        close_val = row["Close"]
        if any(v is None for v in [row["Open"], row["High"], row["Low"], close_val]):
            continue
        ts = idx.tz_convert("UTC") if idx.tzinfo is not None else idx.tz_localize("UTC")
        candles.append({
            "date": ts.isoformat(),
            "open": float(row["Open"]),
            "high": float(row["High"]),
            "low": float(row["Low"]),
            "close": float(close_val),
            "volume": float(row["Volume"]) if "Volume" in hist.columns else 0.0,
        })
    return candles


def _fetch_bars_alpaca(symbol):
    """Return a list of 1H candle dicts from Alpaca Market Data, or [] if empty.

    Raises on network/API error (caller handles fallback). Alpaca 1H bars are
    START-labeled (timestamp = bar open), tz-aware UTC — the same convention as
    yfinance — so the downstream bar-close / freshness logic is unchanged. The
    in-progress (not-yet-closed) bar may be present as the last element; that is
    intentional and matches yfinance, and the main loop's walk-back selects the
    last fully-closed bar for signals. Adjustment.ALL gives split/dividend
    adjusted prices to match yfinance auto_adjust.
    """
    end = datetime.datetime.now(datetime.timezone.utc)
    start = end - datetime.timedelta(days=ALPACA_BARS_LOOKBACK_DAYS)
    feed = DataFeed.SIP if ALPACA_DATA_FEED == "sip" else DataFeed.IEX
    req = StockBarsRequest(
        symbol_or_symbols=symbol,
        timeframe=TimeFrame(1, TimeFrameUnit.Hour),
        start=start,
        end=end,
        adjustment=Adjustment.ALL,
        feed=feed,
    )
    barset = get_data_client().get_stock_bars(req)
    bars = barset.data.get(symbol, []) if getattr(barset, "data", None) else []
    candles = []
    for bar in bars:
        ts = bar.timestamp
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=datetime.timezone.utc)
        else:
            ts = ts.astimezone(datetime.timezone.utc)
        o, h, l, c = bar.open, bar.high, bar.low, bar.close
        if any(v is None for v in (o, h, l, c)):
            continue
        candles.append({
            "date": ts.isoformat(),
            "open": float(o),
            "high": float(h),
            "low": float(l),
            "close": float(c),
            "volume": float(getattr(bar, "volume", 0) or 0),
        })
    return candles


# Cache freshness window for 1h candles. yfinance publishes the in-progress
# bar quickly, so we keep this short — anything older than 5 minutes triggers a
# refetch. Outside market hours yfinance simply returns the same last bar, so
# the extra round-trips are cheap and idempotent.
CACHE_FRESH_SECONDS = 5 * 60


def _cache_last_age_seconds(payload):
    """Seconds between now (UTC) and the last cached candle's timestamp.

    Returns None if the payload has no usable last_date.
    """
    candles = payload.get("candles") if isinstance(payload, dict) else None
    if not candles:
        return None
    last_date = candles[-1].get("date")
    if not last_date:
        return None
    try:
        last_dt = datetime.datetime.fromisoformat(last_date)
    except ValueError:
        return None
    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=datetime.timezone.utc)
    now = datetime.datetime.now(datetime.timezone.utc)
    return (now - last_dt).total_seconds()


def _cache_is_fresh(payload):
    # `stale` is the on-disk JSON flag set when a previous refresh failed
    # and the bot returned the previously-cached candles. It's an
    # api_fetch_failed marker, NOT a signal-validity statement. Keeping
    # the dict key name preserves on-disk cache compatibility.
    if payload.get("stale"):
        return False
    age = _cache_last_age_seconds(payload)
    if age is None:
        return False
    return age <= CACHE_FRESH_SECONDS


def fetch_candles(symbol, force_refresh=False, source=None):
    # `source` defaults to the global DATA_SOURCE (alpaca for paper/live).
    # Backtest entrypoints pass source="yfinance" to stay offline.
    #
    # Cache status names are about cache age vs CACHE_FRESH_SECONDS only; they
    # are NOT a statement about signal-candle validity (assess_signal_freshness)
    # nor about whether a fresh fetch succeeded (data_is_entry_safe).
    #   FRESH                      -> last cached bar within threshold
    #   CACHE_OLDER_THAN_THRESHOLD -> last cached bar older than threshold
    #   MISSING                    -> no cache file on disk
    source = (source or DATA_SOURCE)
    cache_payload = _load_cache(symbol, source)
    if cache_payload is None:
        cache_status = "MISSING"
    elif _cache_is_fresh(cache_payload):
        cache_status = "FRESH"
    else:
        cache_status = "CACHE_OLDER_THAN_THRESHOLD"

    now_utc = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    age_secs = _cache_last_age_seconds(cache_payload) if cache_payload is not None else None
    age_str = f"{age_secs:.0f}s" if age_secs is not None else "n/a"
    last_date = (
        cache_payload["candles"][-1].get("date")
        if cache_payload is not None and cache_payload.get("candles")
        else "n/a"
    )
    print(
        f"  [CACHE] {symbol} source={source} now_utc={now_utc} last_candle={last_date} "
        f"age={age_str} status={cache_status} force_refresh={force_refresh} "
        f"threshold={CACHE_FRESH_SECONDS}s"
    )

    if cache_status == "FRESH" and not force_refresh:
        log_data(symbol, "FRESH", "no", source=source, candles=len(cache_payload["candles"]))
        _record_data_health(symbol, fresh=True, reason="fresh_cache", source=source, last_bar=last_date)
        print(f"  Using cached data for {symbol}")
        return cache_payload["candles"]

    if force_refresh and cache_status == "FRESH":
        print(f"  [{symbol}] Force-refresh: pending order present, bypassing fresh cache.")

    try:
        if source == "alpaca":
            candles = _fetch_bars_alpaca(symbol)
        else:
            candles = _fetch_bars_yfinance(symbol)

        if not candles:
            # Empty response: fall back to last-known cache for indicators /
            # protection, but mark data UNFRESH so new entries fail closed.
            if cache_payload is not None:
                cache_payload["stale"] = True  # on-disk api_fetch_failed flag; keep key name for cache compat
                _save_cache_atomic(symbol, cache_payload, source)
                log_data(symbol, cache_status, "yes", source=source, api_result="empty_history",
                         api_fetch_failed="true", candles=len(cache_payload["candles"]))
                _record_data_health(symbol, fresh=False, reason="empty_history_used_cache", source=source,
                                    last_bar=last_date)
                print(f"  [{symbol}] Empty history from {source}. Using last-known cached data (refresh failed).")
                return cache_payload["candles"]
            log_data(symbol, "MISSING", "yes", source=source, api_result="empty_history")
            _record_data_health(symbol, fresh=False, reason="empty_history_no_cache", source=source)
            print(f"  [{symbol}] No data returned from {source}.")
            return None

        if not _validate_candles(candles):
            if cache_payload is not None:
                cache_payload["stale"] = True
                _save_cache_atomic(symbol, cache_payload, source)
                log_data(symbol, cache_status, "yes", source=source, api_result="invalid_data",
                         api_fetch_failed="true", candles=len(cache_payload["candles"]))
                _record_data_health(symbol, fresh=False, reason="invalid_data_used_cache", source=source,
                                    last_bar=last_date)
                print(f"  [{symbol}] {source} data failed validation. Using last-known cached data (refresh failed).")
                return cache_payload["candles"]
            log_data(symbol, "MISSING", "yes", source=source, api_result="invalid_data")
            _record_data_health(symbol, fresh=False, reason="invalid_data_no_cache", source=source)
            print(f"  [{symbol}] {source} data failed validation.")
            return None

        new_payload = {
            "symbol": symbol,
            "source": source,
            "timeframe": "1h",
            "last_api_success_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "stale": False,
            "candles": candles,
        }
        _save_cache_atomic(symbol, new_payload, source)
        log_data(symbol, cache_status, "yes", source=source, api_result="ok", candles=len(candles))
        _record_data_health(symbol, fresh=True, reason="fetched", source=source,
                            last_bar=candles[-1].get("date"))
        print(f"  Cached {len(candles)} candles to {os.path.abspath(_cache_file(symbol, source))}")
        return candles

    except Exception as e:
        err = f"{type(e).__name__}:{e}"
        if cache_payload is not None:
            cache_payload["stale"] = True
            _save_cache_atomic(symbol, cache_payload, source)
            log_data(symbol, cache_status, "yes", source=source, api_result="network_error",
                     error=err, api_fetch_failed="true", candles=len(cache_payload["candles"]))
            _record_data_health(symbol, fresh=False, reason=f"fetch_error_used_cache:{type(e).__name__}",
                                source=source, last_bar=last_date)
            print(f"  [{symbol}] {source} error: {e}. Using last-known cached data (refresh failed).")
            return cache_payload["candles"]

        log_data(symbol, "MISSING", "yes", source=source, api_result="network_error", error=err)
        _record_data_health(symbol, fresh=False, reason=f"fetch_error_no_cache:{type(e).__name__}", source=source)
        print(f"  [{symbol}] {source} error: {e}")
        return None


# ================ STAGE 4A: SETUP METADATA (instrumentation only) ========
# Classifies the signal bar's indicator context so trades can later be
# bucketed by *why* they were taken. Every value below is a read-only label
# of data the strategy already computed at signal time. NOTHING here feeds an
# entry/exit/risk/sizing decision or the live-readiness gate — it is pure
# diagnostics. Missing/uncomputable inputs degrade to "unknown"/"" rather
# than raising, so signal logging never breaks trading.

# setup_rank -> setup_type. A-tier is the strict EMA50 pullback-and-reclaim
# stack (_evaluate_signals); B-tier is the looser momentum-continuation
# fallback (_evaluate_b_tier). Anything else is unknown.
_SETUP_TYPE_BY_RANK = {"A": "trend_pullback", "B": "momentum_continuation"}

# Journal/closed-trades metadata columns carried from signal time. Kept as a
# named list so the journal writer, exporter join, and analytics stay in sync.
_SETUP_METADATA_JOURNAL_FIELDS = [
    "setup_type", "signal_reason", "trend_regime", "price_vs_ema50",
    "rsi_state", "atr_regime", "session_bucket", "data_source",
    "signal_bar_time", "signal_bar_close_time",
]

_BAR_INTERVAL = datetime.timedelta(hours=1)


def _classify_trend_regime(ema50, ema200):
    if ema50 is None or ema200 is None:
        return "flat_or_unknown"
    if ema50 > ema200:
        return "ema50_above_ema200"
    if ema50 < ema200:
        return "ema50_below_ema200"
    return "flat_or_unknown"


def _classify_price_vs_ema50(close, ema50, atr):
    if close is None or ema50 is None:
        return "unknown"
    # "near" is ATR-scaled (within 0.25*ATR) so it adapts per symbol/vol.
    if atr is not None and atr > 0 and abs(close - ema50) <= 0.25 * atr:
        return "near_ema50"
    if close > ema50:
        return "above_ema50"
    if close < ema50:
        return "below_ema50"
    return "near_ema50"


def _classify_rsi_state(rsi):
    # Standard 30/70 thresholds on the raw RSI value. (momentum_long/
    # momentum_short are reserved for a future RSI-override setup that does
    # not exist in the current strategy, so they are never emitted here.)
    if rsi is None:
        return "unknown"
    if rsi < 30.0:
        return "oversold"
    if rsi > 70.0:
        return "overbought"
    return "neutral"


def _classify_atr_regime(atrs, i):
    # ATR vs its own trailing mean, using the strategy's existing
    # ATR_REGIME_MA / MIN_RATIO / MAX_RATIO constants. This is a LABEL only
    # and is computed regardless of USE_ATR_REGIME_FILTER (which is the gate).
    if atrs is None or i is None or i < ATR_REGIME_MA - 1:
        return "unknown"
    window = atrs[i - (ATR_REGIME_MA - 1):i + 1]
    if any(v is None or v <= 0 for v in window):
        return "unknown"
    atr_ma = sum(window) / ATR_REGIME_MA
    if atr_ma <= 0:
        return "unknown"
    ratio = atrs[i] / atr_ma
    if ratio < ATR_REGIME_MIN_RATIO:
        return "low"
    if ratio > ATR_REGIME_MAX_RATIO:
        return "high"
    return "normal"


def _classify_session_bucket(bar_time_iso):
    # US RTH (UTC): open 13:30-14:30, mid 14:30-19:00, close 19:00-20:00.
    try:
        dt = datetime.datetime.fromisoformat(str(bar_time_iso)) if bar_time_iso else None
    except (ValueError, TypeError):
        dt = None
    if dt is None:
        return "unknown"
    if dt.tzinfo is not None:
        dt = dt.astimezone(datetime.timezone.utc)
    mins = dt.hour * 60 + dt.minute
    if 810 <= mins < 870:
        return "open"
    if 870 <= mins < 1140:
        return "mid_session"
    if 1140 <= mins < 1200:
        return "close"
    return "after_hours"


def _signal_bar_close_time(bar_time_iso, bar_semantics="start"):
    # start-labeled 1h bars (yfinance & alpaca default): close = label + 1h.
    # close-labeled bars: the label already IS the close.
    try:
        dt = datetime.datetime.fromisoformat(str(bar_time_iso)) if bar_time_iso else None
    except (ValueError, TypeError):
        dt = None
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    if bar_semantics == "close":
        return dt.isoformat()
    return (dt + _BAR_INTERVAL).isoformat()


def compute_setup_metadata(candles, ema50s, ema200s, rsis, atrs, i,
                           direction, setup_rank):
    """Entry-time setup metadata for the signal bar `i` (instrumentation only).

    Returns a dict of string labels classifying the indicator context the
    strategy already saw. Never influences a trade/risk/execution decision.
    """
    close = ema50 = ema200 = rsi = atr = None
    bar_time = ""
    if candles and 0 <= i < len(candles):
        c = candles[i]
        close = c.get("adjusted_close", c.get("close"))
        bar_time = c.get("date", "") or ""
    if ema50s and 0 <= i < len(ema50s):
        ema50 = ema50s[i]
    if ema200s and 0 <= i < len(ema200s):
        ema200 = ema200s[i]
    if rsis and 0 <= i < len(rsis):
        rsi = rsis[i]
    if atrs and 0 <= i < len(atrs):
        atr = atrs[i]

    setup_type = _SETUP_TYPE_BY_RANK.get((setup_rank or "").upper(), "unknown")
    try:
        bar_semantics = detect_bar_timestamp_semantics(candles)
    except Exception:
        bar_semantics = "start"

    return {
        "setup_type": setup_type,
        "signal_reason": f"{(setup_rank or '?').upper()}_{setup_type}_{(direction or '').lower()}",
        "trend_regime": _classify_trend_regime(ema50, ema200),
        "price_vs_ema50": _classify_price_vs_ema50(close, ema50, atr),
        "rsi_state": _classify_rsi_state(rsi),
        "atr_regime": _classify_atr_regime(atrs, i),
        "session_bucket": _classify_session_bucket(bar_time),
        "data_source": DATA_SOURCE,
        "signal_bar_time": bar_time,
        "signal_bar_close_time": _signal_bar_close_time(bar_time, bar_semantics),
    }


def _metadata_journal_kwargs(metadata):
    """Project a setup-metadata dict onto the journal column kwargs."""
    metadata = metadata or {}
    return {k: metadata.get(k, "") for k in _SETUP_METADATA_JOURNAL_FIELDS}


# ================ LIVE SIGNAL ================
def check_live_setup(candles, ema50s, ema200s, rsis, atrs, balance=ACCOUNT_BALANCE):
    i = len(candles) - 2
    buy_signal, sell_signal, atr, buy_tier, sell_tier = _evaluate_signals_tiered(
        candles, ema50s, ema200s, rsis, atrs, i
    )
    if not (buy_signal or sell_signal) or atr is None or atr <= 0:
        return None

    last_close = candles[i].get("adjusted_close", candles[i]["close"])
    direction = "BUY" if buy_signal else "SELL"
    setup_rank = buy_tier if buy_signal else sell_tier

    buf = get_execution_buffer(last_close)
    if direction == "BUY":
        entry = last_close + buf
    else:
        entry = last_close - buf

    sl, tp = _compute_sl_tp(direction, entry, atr)

    risk_per_unit = abs(entry - sl)

    preview_risk_pct = RISK_PER_TRADE
    if setup_rank == "B":
        preview_risk_pct *= B_TIER_SIZE_MULT

    # Preview aşamasında buying power elimizde olmadığından sadece equity bazlı,
    # tek-pozisyon cap'li yaklaşık qty gösteriyoruz.
    preview_stop_distance = max(risk_per_unit, entry * MIN_STOP_PCT)
    preview_risk_dollars = balance * preview_risk_pct
    preview_qty = math.floor(preview_risk_dollars / preview_stop_distance)

    max_qty_by_equity_cap = math.floor((balance * MAX_POSITION_PCT) / entry)
    preview_qty = min(preview_qty, max_qty_by_equity_cap)

    position_size = max(0, preview_qty)
    risk_dollars = preview_risk_dollars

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
        "setup_rank": setup_rank,
        # Stage 4A: read-only entry-time diagnostics (does not affect sizing,
        # gating, or execution; computed on the same signal bar `i`).
        "metadata": compute_setup_metadata(
            candles, ema50s, ema200s, rsis, atrs, i, direction, setup_rank
        ),
    }


def save_latest_signal_json(symbol, setup, *, signal_status=None,
                            execution_status=None, block_reason="",
                            pending_exists=False):
    """Write latest_signal_<symbol>.json reflecting the REAL final decision.

    `execution_status` is the honest outcome (see signal_status.py). The
    top-level `status` field mirrors it so existing consumers see the truth,
    and `signal_status` / `execution_status` / `block_reason` are recorded
    explicitly (spec item 3).

    Hard guarantee (spec item 2): a QUEUED/SUBMITTED status is NEVER written
    unless a real pending order backs it (`pending_exists`) or an order was
    submitted (execution_status==SUBMITTED). If a queued status arrives
    without that backing it is downgraded to BLOCKED_OTHER so the file can
    never falsely claim a pending order exists.
    """
    filename = f"latest_signal_{symbol}_{STRATEGY_VERSION.lower()}.json"
    timestamp = datetime.datetime.now().isoformat(timespec="seconds")

    # Shared finalizer (same one signals CSV uses) -> the two artifacts agree
    # and neither can claim QUEUED without a real backing pending order.
    eff_status, block_reason = signal_status_mod.finalize_status(
        execution_status, pending_exists=pending_exists,
        setup_present=setup is not None, block_reason=block_reason,
    )

    payload = {
        "strategy_version": STRATEGY_VERSION,
        "symbol": symbol,
        "timestamp": timestamp,
        "status": eff_status,
        "signal_status": signal_status if signal_status is not None else ("NO_SETUP" if setup is None else ""),
        "execution_status": eff_status,
        "block_reason": block_reason or "",
    }
    if setup is not None:
        payload.update({
            "direction": setup["direction"],
            "indicative_entry": round(setup["entry"], 4),
            "stop_loss": round(setup["sl"], 4),
            "take_profit": round(setup["tp"], 4),
            "atr": round(setup["atr"], 4),
            "rr_ratio": round(setup["rr"], 4),
            "position_size": round(setup["position_size"], 2),
            "risk_dollars": round(setup["risk_dollars"], 2),
            "account_balance": round(setup["balance"], 2),
            "execution_note": "Fill at NEXT 1h candle open +/- execution buffer",
            "setup_rank": setup.get("setup_rank", ""),
        })
    with open(filename, "w") as f:
        json.dump(payload, f, indent=2)
    return filename


# Full signals CSV schema (schema owner = this module). New files get every
# column; pre-existing files keep their own header (history preserved, never
# rewritten) and only their existing columns are written - the corrected final
# `status` lands in the column they already have. Mirrors the execution-journal
# "downstream writers read the file's actual header" convention.
SIGNAL_JOURNAL_FIELDS = [
    "timestamp", "symbol", "strategy_version", "status", "direction",
    "current_price", "ema50", "ema200", "rsi", "atr",
    "indicative_entry", "stop_loss", "take_profit", "position_size", "setup_rank",
    # ---- status-consistency columns (this stage) ----
    "preview_signal_status", "final_execution_status", "block_reason",
    "pending_exists", "pending_key",
]


def _read_csv_header(path):
    """Return the column list from an existing CSV's first line, or None."""
    try:
        with open(path, "r", newline="", encoding="utf-8") as f:
            first = f.readline()
        if not first.strip():
            return None
        return next(csv.reader([first]))
    except (OSError, StopIteration):
        return None


def append_signal_journal(symbol, candles, ema50s, ema200s, rsis, atrs, setup,
                          *, signal_status=None, execution_status=None,
                          block_reason="", pending_exists=False, pending_key=""):
    """Append one row to signals_<symbol>.csv reflecting the REAL final
    decision. The `status` column now carries the final execution status (not
    the misleading preview), and the explicit status-consistency columns are
    written. Uses the SAME finalizer as latest_signal so both artifacts agree;
    a QUEUED status can never be written without a real backing pending order.
    """
    filename = f"signals_{symbol}_{STRATEGY_VERSION.lower()}.csv"
    header = _read_csv_header(filename) or SIGNAL_JOURNAL_FIELDS
    file_exists = os.path.exists(filename)

    i = len(candles) - 1
    current_price = candles[i].get("adjusted_close", candles[i]["close"])
    ema50, ema200, rsi, atr = ema50s[i], ema200s[i], rsis[i], atrs[i]

    final_status, block_reason = signal_status_mod.finalize_status(
        execution_status, pending_exists=pending_exists,
        setup_present=setup is not None, block_reason=block_reason,
    )
    preview_signal_status = signal_status if signal_status is not None else (
        "NO_SETUP" if setup is None else "")

    def fmt(v, prec=4):
        return f"{v:.{prec}f}" if v is not None else ""

    if setup is None:
        direction = entry = sl = tp = size = setup_rank = ""
    else:
        direction = setup["direction"]
        entry = f"{setup['entry']:.4f}"
        sl = f"{setup['sl']:.4f}"
        tp = f"{setup['tp']:.4f}"
        size = f"{setup['position_size']:.2f}"
        setup_rank = setup.get("setup_rank", "")

    row = {
        "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
        "symbol": symbol,
        "strategy_version": STRATEGY_VERSION,
        "status": final_status,            # FINAL decision, not the preview
        "direction": direction,
        "current_price": fmt(current_price),
        "ema50": fmt(ema50), "ema200": fmt(ema200),
        "rsi": fmt(rsi, 2), "atr": fmt(atr),
        "indicative_entry": entry, "stop_loss": sl, "take_profit": tp,
        "position_size": size, "setup_rank": setup_rank,
        "preview_signal_status": preview_signal_status,
        "final_execution_status": final_status,
        "block_reason": block_reason or "",
        "pending_exists": str(bool(pending_exists)).lower(),
        "pending_key": pending_key or "",
    }

    with open(filename, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=header, extrasaction="ignore")
        if not file_exists:
            writer.writeheader()
        writer.writerow({k: row.get(k, "") for k in header})
    return filename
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
# Schema for the paper-trade state file. Every top-level key maps to the
# Python type it must hold; all current keys are per-symbol dicts:
#   pending_orders               queued entries awaiting next-candle fill
#   last_processed_candle_time   last 1h bar processed per symbol (cooldown tick guard)
#   cooldown_remaining           post-exit cooldown bars remaining per symbol
#   buy_reset / sell_reset       direction re-arm flags per symbol
#   last_submitted_bar_time      dedup guard: last bar an order was submitted on
#   last_client_order_id         last client_order_id submitted per symbol
#   daily_guard                  {date, start_equity} for the daily drawdown kill switch
#   last_safety_stop_order_id    id of the most recent safety stop per symbol
#   active_tp_price              at-signal TP for legacy stop-only positions
# Extend this dict in lockstep with any new state key so load-time
# validation keeps protecting it.
_PAPER_STATE_SCHEMA = {
    "pending_orders": dict,
    "last_processed_candle_time": dict,
    "cooldown_remaining": dict,
    "buy_reset": dict,
    "sell_reset": dict,
    "last_submitted_bar_time": dict,
    "last_client_order_id": dict,
    "daily_guard": dict,
    "last_safety_stop_order_id": dict,
    "active_tp_price": dict,
}


def _default_paper_state():
    """A fresh, schema-valid state with every key at its empty default."""
    return {key: typ() for key, typ in _PAPER_STATE_SCHEMA.items()}


def _backup_corrupt_state(path):
    """Copy a corrupt/invalid state file to a timestamped .corrupt backup.

    Returns the backup path, or None if the backup itself failed. Never
    raises — a failed backup must not block the trading run. The original
    file is COPIED (not moved) so it survives until the next successful
    atomic save overwrites it.
    """
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = f"{path}.corrupt.{ts}"
    try:
        with open(path, "rb") as src, open(backup, "wb") as dst:
            dst.write(src.read())
        return backup
    except OSError as e:
        print(f"[STATE] corrupt-state backup failed: {type(e).__name__}:{e}")
        return None


def _ensure_paper_state_defaults(state):
    """Validate + repair a loaded state IN PLACE and return it.

    - drops the legacy ``balance`` key (unchanged behavior)
    - adds any missing key at its default (unchanged behavior)
    - NEW: coerces a present-but-wrong-typed key back to its default and
      logs the repair, so a parseable-but-corrupt file can't feed e.g. a
      list where downstream code expects a dict.
    """
    if not isinstance(state, dict):
        # Defense-in-depth: load() backs up + diverts non-dict roots before
        # we get here, but guard anyway so a non-dict can never reach the
        # .pop/.setdefault below and raise AttributeError.
        print(f"[STATE] root_not_object type={type(state).__name__}; using default state")
        return _default_paper_state()

    state.pop("balance", None)

    repaired = []
    for key, typ in _PAPER_STATE_SCHEMA.items():
        if key not in state:
            state[key] = typ()
        elif not isinstance(state[key], typ):
            repaired.append(f"{key}({type(state[key]).__name__}->{typ.__name__})")
            state[key] = typ()

    if repaired:
        print(f"[STATE] schema_repaired keys={repaired}")

    return state


# Sentinel marking an in-memory state that could NOT be trusted because the
# on-disk file was unreadable (locked / IO / bad encoding) rather than
# missing or corrupt. A degraded state is FAIL-CLOSED for new entries: had
# we trusted the empty defaults, every symbol's buy_reset/sell_reset would
# read armed (.get default True) and cooldown_remaining would read 0, so the
# bot could open entries it had previously suppressed. It is also NOT saved,
# so a possibly-intact file is never overwritten with empty defaults.
# Protective stops, flatten, and exits are unaffected — those read broker
# state, not this file. The sentinel is transient: it is never written to
# disk because untrusted states are never saved, and trusted states never
# carry it.
_STATE_TRUSTED_KEY = "_state_trusted"


def state_is_trusted(state):
    """True unless the state was explicitly marked untrusted at load time."""
    return bool(isinstance(state, dict) and state.get(_STATE_TRUSTED_KEY, True))


def load_paper_trade_state():
    if not os.path.exists(PAPER_TRADE_STATE_FILE):
        print(f"[STATE] no state file at {PAPER_TRADE_STATE_FILE}; creating default state")
        return _default_paper_state()

    try:
        with open(PAPER_TRADE_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, UnicodeDecodeError) as e:
        # Unreadable (permissions / IO / bad encoding). Do NOT back up or
        # clobber — the file may be intact and merely locked. Degrade to
        # in-memory defaults but mark them UNTRUSTED: new entries are blocked
        # and the state is not saved this run, so the on-disk file is left
        # untouched for a later run to read.
        print(
            f"[STATE] state_untrusted: unreadable ({type(e).__name__}:{e}); "
            f"new entries blocked, on-disk file NOT overwritten this run"
        )
        st = _default_paper_state()
        st[_STATE_TRUSTED_KEY] = False
        return st
    except json.JSONDecodeError as e:
        # Corrupt JSON: preserve the bad file under a timestamped backup
        # BEFORE the next save overwrites it, then start from defaults so
        # the run can proceed.
        backup = _backup_corrupt_state(PAPER_TRADE_STATE_FILE)
        print(
            f"[STATE] corrupt JSON at line {e.lineno} col {e.colno}: {e.msg}; "
            f"backed up -> {backup}; using default state"
        )
        return _default_paper_state()

    if not isinstance(data, dict):
        # Valid JSON but wrong root type (list / string / number / null).
        backup = _backup_corrupt_state(PAPER_TRADE_STATE_FILE)
        print(
            f"[STATE] root_not_object type={type(data).__name__}; "
            f"backed up -> {backup}; using default state"
        )
        return _default_paper_state()

    return _ensure_paper_state_defaults(data)


def save_paper_trade_state(state):
    # Never persist a state that was loaded from an unreadable file: doing so
    # would overwrite the (possibly intact) on-disk file with empty defaults.
    if not state_is_trusted(state):
        print("[STATE] state_untrusted; skipping save to preserve the on-disk state file")
        return

    tmp = PAPER_TRADE_STATE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
            # Durability: flush Python + OS buffers to disk before the
            # rename, so a crash between write and replace can't leave a
            # truncated tmp that a future change might pick up.
            f.flush()
            os.fsync(f.fileno())
        # Atomic publish: os.replace is atomic on the same filesystem, so a
        # reader never observes a half-written state file.
        os.replace(tmp, PAPER_TRADE_STATE_FILE)
    except Exception as e:
        print(f"[DATA] paper_state_write_failed error={type(e).__name__}:{e}")
        try:
            os.remove(tmp)
        except OSError:
            pass

def queue_pending_paper_order(state, symbol, setup, signal_time):
    metadata = setup.get("metadata", {}) or {}
    state["pending_orders"][symbol] = {
        "direction": setup["direction"],
        "signal_date": signal_time,
        "atr_at_signal": setup["atr"],
        "modeled_entry": setup["entry"],
        "setup_rank": setup.get("setup_rank", ""),
        # Stage 4A: persist entry-time metadata so it survives the state
        # round-trip and can be carried onto ORDER_SUBMITTED at fill time.
        "metadata": metadata,
    }

    append_execution_journal(
        "PENDING_QUEUED",
        symbol,
        direction=setup["direction"],
        status="queued",
        entry=setup["entry"],
        sl=setup["sl"],
        tp=setup["tp"],
        qty=setup["position_size"],
        risk_amount=setup["risk_dollars"],
        reason=f"setup_rank={setup.get('setup_rank', '')}",
        **_metadata_journal_kwargs(metadata),
    )

def fill_pending_paper_order(state, symbol, candle):
    if EMERGENCY_STOP:
        print("[EMERGENCY STOP ACTIVE]")
        return {"status": "stopped"}
    
    pending = state["pending_orders"].get(symbol)
    if pending is None:
        return None

    # Fail-closed on a degraded state load: if the on-disk state was
    # unreadable this run, we don't know the real cooldowns / reset flags /
    # last-submitted bars, so we must not open a new entry. Protective stops
    # and flatten do NOT route through here, so position protection and exits
    # still work while degraded.
    if not state_is_trusted(state):
        print(f"[STATE] state_untrusted; {symbol} new entry blocked (degraded state load)")
        return {"status": "state_untrusted_block"}

    # Safety net for state files that pre-date the B-tier trade-enabled
    # gate: if B-tier trading is currently disabled, drop a queued B-tier
    # pending instead of submitting it to Alpaca.
    if pending.get("setup_rank") == "B" and not B_TIER_TRADE_ENABLED:
        print(
            f"[ENTRY BLOCK] {symbol} B-tier trading disabled; "
            f"signal logged only"
        )
        del state["pending_orders"][symbol]
        return {"status": "rejected_b_tier_disabled"}

    candle_time = candle["date"]
    signal_time = pending["signal_date"]

    signal_dt = datetime.datetime.fromisoformat(signal_time)
    candle_dt = datetime.datetime.fromisoformat(candle_time)

    if signal_dt.tzinfo is None:
        signal_dt = signal_dt.replace(tzinfo=datetime.timezone.utc)
    if candle_dt.tzinfo is None:
        candle_dt = candle_dt.replace(tzinfo=datetime.timezone.utc)

    now_dt = datetime.datetime.now(datetime.timezone.utc)
    pending_age_hours = (now_dt - signal_dt).total_seconds() / 3600

    print(
        f"[PENDING AGE] {symbol} age={pending_age_hours:.1f}h "
        f"signal={signal_time} candle={candle_time}"
    )
    if pending_age_hours > MAX_PENDING_AGE_HOURS:
       print(
        f"[PENDING CANCEL] {symbol} too old: "
        f"age={pending_age_hours:.1f}h limit={MAX_PENDING_AGE_HOURS}h"
    )
       del state["pending_orders"][symbol]
       return {"status": "rejected_pending_too_old"}

    # ---- Live-readiness gate (NEW ENTRIES only) ------------------------
    # Enforce the pre-live thresholds (MIN_TRADES / MIN_EXPECTANCY_R /
    # MAX_BACKTEST_DD) before any real-money entry reaches the broker. Paper
    # mode is unaffected. Placed AFTER the MAX_PENDING_AGE_HOURS age-out so a
    # live-but-not-ready pending still expires normally instead of being
    # pinned forever (and then firing on a stale signal once readiness
    # clears). The pending is otherwise kept so it resumes within its age
    # window. Protective stops / flatten are never gated by this — only
    # fresh entries.
    _entries_ok, _entry_reasons = live_entries_allowed()
    if not _entries_ok:
        print(
            f"[LIVE READINESS BLOCK] {symbol} entry suppressed: "
            f"{'; '.join(_entry_reasons)}"
        )
        return {"status": "live_readiness_block", "reasons": _entry_reasons}

    # Hard safety rule: NEVER submit a new entry order outside RTH,
    # regardless of `USE_MARKET_HOURS_FILTER`. The flag remains for the
    # softer pre-checks elsewhere; this gate is the immovable one.
    # Protective stop and flatten submissions deliberately do NOT route
    # through here, so they continue to work after-hours.
    market_open, reason = is_us_market_open_now()
    if not market_open:
        print(
            f"[ENTRY BLOCK] {symbol} market closed; "
            f"no new entry orders allowed ({reason})"
        )
        return None

    if candle_time == signal_time:
        return None

    if state["last_submitted_bar_time"].get(symbol) == candle_time:
        print(f"[DUPLICATE BLOCK] {symbol}")
        return {"status": "duplicate_block"}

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

    # Single snapshot — both checks hit Alpaca, so do them once and reuse.
    already_has_position = has_open_position(symbol)
    already_has_order = has_open_order(symbol)

    if already_has_position or already_has_order:
        print(f"[HARD BLOCK] {symbol} already active → SKIP")
        del state["pending_orders"][symbol]
        return {"status": "blocked_existing_position_or_order"}

    open_p = candle["open"]
    modeled_entry = pending.get("modeled_entry")

    size_mult = 1.0
    if setup_rank == "B":
        size_mult *= B_TIER_SIZE_MULT

    if modeled_entry is not None and atr_sig > 0:
        gap_size = abs(open_p - modeled_entry)
        drift_pct = gap_size / modeled_entry if modeled_entry > 0 else 0.0

        if drift_pct > MAX_ENTRY_DRIFT_PCT:
            print(f"[ALPACA CANCEL] {symbol} drift_pct too high: {drift_pct:.4f}")
            del state["pending_orders"][symbol]
            return {"status": "rejected_drift_pct"}

        if gap_size > MAX_ENTRY_DRIFT_ATR * atr_sig:
            print(f"[ALPACA CANCEL] {symbol} drift_atr too high: {gap_size:.4f}")
            del state["pending_orders"][symbol]
            return {"status": "rejected_drift_atr"}

        if gap_size > 0.60 * atr_sig:
            del state["pending_orders"][symbol]
            print(f"[ALPACA CANCEL] {symbol} gap too large")
            return None
        elif gap_size > 0.40 * atr_sig:
            size_mult *= 0.5

    buf = get_execution_buffer(open_p)
    entry_price = open_p + buf if direction == "BUY" else open_p - buf
    sl_price, tp_price = _compute_sl_tp(direction, entry_price, atr_sig)
    risk_per_unit = abs(entry_price - sl_price)

    try:
        acct = get_alpaca_account_snapshot()
        account_equity = acct["equity"]
        buying_power = acct["buying_power"]
        account_cash = acct["cash"]
    except Exception as e:
        print(f"[ALPACA ERROR] {symbol} get_account failed: {type(e).__name__}:{e}")
        return None

    # Fresh validation before submitting old/weekend pending order.
    try:
        fresh_candles = fetch_candles(symbol, force_refresh=True)

        # FAIL-CLOSED data gate: if the preferred source (Alpaca in paper/live)
        # did not return fresh, valid data this run, do NOT open a new entry and
        # do NOT silently substitute another source. Protective stops / flatten
        # do not route through here, so position protection still works. The
        # pending is kept (not deleted) so it can retry once data recovers, and
        # it ages out via the MAX_PENDING_AGE_HOURS check above.
        _data_ok, _data_reason = data_is_entry_safe(symbol)
        if not _data_ok:
            print(
                f"[DATA] {symbol} entry blocked: signal data not entry-safe "
                f"({_data_reason}); not falling back to another source"
            )
            return {"status": "stale_data_block", "reason": _data_reason}

        fresh_prices = [c.get("adjusted_close", c["close"]) for c in fresh_candles]
        fresh_ema50s = calculate_ema_series(fresh_prices, 50)
        fresh_ema200s = calculate_ema_series(fresh_prices, 200)
        fresh_rsis = calculate_rsi_series(fresh_prices, 14)
        fresh_atrs = calculate_atr_series(fresh_candles, ATR_PERIOD)

        fresh_setup = check_live_setup(
            fresh_candles,
            fresh_ema50s,
            fresh_ema200s,
            fresh_rsis,
            fresh_atrs,
            balance=account_equity,
        )

        if fresh_setup is None or fresh_setup["direction"] != direction:
            print(f"[PENDING CANCEL] {symbol} old pending invalid after fresh validation")
            del state["pending_orders"][symbol]
            return {"status": "rejected_stale_pending"}

    except Exception as e:
        print(f"[PENDING VALIDATION ERROR] {symbol}: {type(e).__name__}:{e}")
        if symbol in state["pending_orders"]:
            del state["pending_orders"][symbol]
        return {"status": "validation_failed"}

    daily_ok, daily_dd_pct = get_daily_equity_guard(state, account_equity)

    if not daily_ok:
        print(f"[KILL SWITCH TRIGGERED] {symbol} daily_dd={daily_dd_pct:.2%}")

        cancel_open_orders_for_symbol(symbol)
        flatten_position_for_symbol(symbol)

        return {"status": "killed_daily_dd"}

    effective_risk_pct = RISK_PER_TRADE * size_mult

    if GO_LIVE:
        effective_risk_pct *= LIVE_RISK_MULTIPLIER

    # micro_live cap: in micro_live mode the per-trade risk is hard-clamped to
    # the tiny ceiling from config (micro_live.max_risk_per_trade). Applied only
    # in real-order modes; dormant in paper/shadow_live. Belt-and-braces clamp
    # so a real micro_live order can never exceed the configured micro risk even
    # if RISK_PER_TRADE/size_mult/LIVE_RISK_MULTIPLIER would compute higher.
    _mode_pol = live_gates.mode_policy(TRADING_MODE, _CFG)
    if _mode_pol["real_orders"] and _mode_pol["risk_per_trade_cap"] is not None:
        _cap = float(_mode_pol["risk_per_trade_cap"])
        if effective_risk_pct > _cap:
            print(f"[{TRADING_MODE.upper()} RISK CAP] {symbol} effective_risk_pct "
                  f"{effective_risk_pct:.5f} -> capped at {_cap:.5f}")
            effective_risk_pct = _cap

    qty, risk_amount, stop_distance_used, final_notional = calculate_safe_qty(
        equity=account_equity,
        buying_power=buying_power,
        entry_price=entry_price,
        stop_price=sl_price,
        risk_pct=effective_risk_pct,
        max_position_pct=MAX_POSITION_PCT,
        min_stop_pct=MIN_STOP_PCT,
    )

    print(f"""
    [FINAL CHECK]
    symbol={symbol}
    direction={direction}
    entry={entry_price}
    sl={sl_price}
    tp={tp_price}
    qty={qty}
    notional={final_notional}
    risk={risk_amount}
    """)

    print(
        f"[RISK CHECK] {symbol} equity={account_equity:.2f} cash={account_cash:.2f} "
        f"buying_power={buying_power:.2f} entry={entry_price:.2f} sl={sl_price:.2f} "
        f"raw_risk_per_unit={risk_per_unit:.4f} used_stop_distance={stop_distance_used:.4f} "
        f"risk_pct={effective_risk_pct:.4f} risk_amount={risk_amount:.2f} "
        f"qty={qty} notional={final_notional:.2f}"
    )

    if qty < 1:
        print(f"[BLOCK] qty < 1 → no trade")

        append_execution_journal(
            "ORDER_BLOCKED",
            symbol,
            direction=direction,
            status="qty_blocked",
            entry=entry_price,
            sl=sl_price,
            tp=tp_price,
            risk_pct=effective_risk_pct,
            risk_amount=risk_amount,
            reason="qty < 1"
        )

        del state["pending_orders"][symbol]
        return {"status": "qty_blocked"}

    total_open_exposure = estimate_total_open_exposure()
    if total_open_exposure is not None:
        projected_exposure = total_open_exposure + final_notional
        max_allowed_exposure = account_equity * MAX_TOTAL_EXPOSURE_PCT

        print(
            f"[EXPOSURE CHECK] {symbol} open_exposure={total_open_exposure:.2f} "
            f"projected={projected_exposure:.2f} cap={max_allowed_exposure:.2f}"
        )

        if projected_exposure > max_allowed_exposure:
            print(f"[HARD BLOCK] exposure exceeded")
            del state["pending_orders"][symbol]
            return {"status": "exposure_block"}

    sig_token = "".join(ch for ch in signal_time if ch.isalnum())
    bar_token = "".join(ch for ch in candle_time if ch.isalnum())
    client_order_id = (
        f"{STRATEGY_VERSION}_{symbol}_{direction}_"
        f"sig{sig_token}_bar{bar_token}"
    )

    if qty * entry_price > buying_power:
        print(f"[BLOCK] Not enough buying power")
        del state["pending_orders"][symbol]
        return {"status": "bp_block"}

    if direction == "SELL":
        try:
            asset = get_trading_client().get_asset(symbol)
            if not getattr(asset, "shortable", False):
                print(f"[SHORT BLOCK] {symbol} is not shortable")
                del state["pending_orders"][symbol]
                return {"status": "not_shortable"}
        except Exception as e:
            print(f"[SHORT CHECK ERROR] {symbol}: {type(e).__name__}:{e}")
            if symbol in state["pending_orders"]:
                del state["pending_orders"][symbol]
            return {"status": "short_check_failed"}

    # ---- Bracket entry --------------------------------------------------
    # New behavior: submit a real Alpaca bracket so TP/SL are broker-side
    # OCO children, not in-process polled targets. If the bracket cannot
    # be submitted (TP/SL missing, broker rejects, network error), abort
    # the entry rather than open a position with no TP attached.
    if tp_price is None or sl_price is None:
        print(
            f"[BRACKET FALLBACK BLOCKED] {symbol} "
            f"reason=tp_or_sl_missing tp={tp_price} sl={sl_price}; "
            f"refusing to open position without broker-side bracket"
        )
        append_execution_journal(
            "BRACKET_FALLBACK_BLOCKED",
            symbol,
            direction=direction,
            status="aborted",
            qty=qty,
            entry=entry_price,
            sl=sl_price,
            tp=tp_price,
            reason="tp_or_sl_missing",
            client_order_id=client_order_id,
        )
        if symbol in state["pending_orders"]:
            del state["pending_orders"][symbol]
        return {"status": "bracket_blocked_missing_tp_sl"}

    print(
        f"[BRACKET SUBMIT] {symbol} qty={qty} entry={entry_price:.2f} "
        f"side={direction} tp={tp_price:.2f} sl={sl_price:.2f} "
        f"client_id={client_order_id}"
    )

    try:
        order = submit_alpaca_bracket_order(
            symbol=symbol,
            side=direction,
            qty=qty,
            tp_price=tp_price,
            sl_price=sl_price,
            client_order_id=client_order_id,
        )
        if order is None or getattr(order, "id", None) is None:
            print(f"[BRACKET FALLBACK BLOCKED] {symbol} reason=parent_id_missing")
            append_execution_journal(
                "BRACKET_FALLBACK_BLOCKED",
                symbol,
                direction=direction,
                status="aborted",
                qty=qty,
                entry=entry_price,
                sl=sl_price,
                tp=tp_price,
                reason="parent_id_missing",
                client_order_id=client_order_id,
            )
            if symbol in state["pending_orders"]:
                del state["pending_orders"][symbol]
            return {"status": "bracket_submit_failed"}

    except Exception as e:
        msg = str(e).lower()
        print(f"[ALPACA ERROR] {symbol} bracket submit failed: {type(e).__name__}:{e}")

        if "insufficient buying power" in msg:
            if symbol in state["pending_orders"]:
                del state["pending_orders"][symbol]
            print(f"[ALPACA DROP] {symbol} pending removed due to insufficient buying power")
            append_execution_journal(
                "BRACKET_FALLBACK_BLOCKED",
                symbol,
                direction=direction,
                status="rejected_buying_power",
                qty=qty,
                entry=entry_price,
                sl=sl_price,
                tp=tp_price,
                reason="insufficient_buying_power",
                client_order_id=client_order_id,
            )
            return {"status": "rejected_buying_power"}

        if symbol in state["pending_orders"]:
            del state["pending_orders"][symbol]
        append_execution_journal(
            "BRACKET_FALLBACK_BLOCKED",
            symbol,
            direction=direction,
            status="submit_exception",
            qty=qty,
            entry=entry_price,
            sl=sl_price,
            tp=tp_price,
            reason=f"{type(e).__name__}:{e}",
            client_order_id=client_order_id,
        )
        return {"status": "bracket_submit_failed"}

    state["last_submitted_bar_time"][symbol] = candle_time
    state["last_client_order_id"][symbol] = client_order_id
    # Bracket trades have a broker-side TP child; do NOT populate
    # active_tp_price for them. That map is reserved for legacy
    # stop-only positions opened before this refactor, so the in-process
    # manager only fires on those legacy holdovers.
    state.get("active_tp_price", {}).pop(symbol, None)
    del state["pending_orders"][symbol]

    parent_order_id = getattr(order, "id", None)
    tp_order_id, sl_order_id = _extract_bracket_leg_ids(order)

    print(
        f"[BRACKET ACTIVE] {symbol} parent_id={parent_order_id} "
        f"tp_order_id={tp_order_id or 'pending'} "
        f"sl_order_id={sl_order_id or 'pending'} "
        f"qty={qty} tp={tp_price:.2f} sl={sl_price:.2f}"
    )

    # Carry the entry-time signal metadata onto ORDER_SUBMITTED. Previously
    # setup_rank lived only in PENDING_QUEUED's `reason` string and the
    # exporter had to re-pair by adjacency, which silently failed when an
    # ORDER_BLOCKED row sat between PENDING_QUEUED and ORDER_SUBMITTED.
    # Writing setup_rank / atr_at_signal / signal_bar_time here makes the
    # join O(1) keyed on client_order_id and removes the data loss source.
    risk_per_share = (
        abs(entry_price - sl_price)
        if entry_price is not None and sl_price is not None
        else ""
    )
    signal_bar_time = pending.get("signal_date", "") if pending else ""
    hour_of_day = ""
    try:
        if signal_bar_time:
            sdt = datetime.datetime.fromisoformat(signal_bar_time)
            if sdt.tzinfo is None:
                sdt = sdt.replace(tzinfo=datetime.timezone.utc)
            hour_of_day = sdt.hour
    except (ValueError, TypeError):
        hour_of_day = ""

    # Stage 4A: carry the entry-time setup metadata onto ORDER_SUBMITTED so
    # the exporter can join it by client_order_id. signal_bar_time stays
    # authoritative from the pending signal_date (used elsewhere); the close
    # time is derived from it so both columns describe the same bar.
    meta_kwargs = _metadata_journal_kwargs(pending.get("metadata", {}) if pending else {})
    meta_kwargs["signal_bar_time"] = signal_bar_time
    if not meta_kwargs.get("signal_bar_close_time"):
        meta_kwargs["signal_bar_close_time"] = _signal_bar_close_time(signal_bar_time)

    append_execution_journal(
        "ORDER_SUBMITTED",
        symbol,
        direction=direction,
        status="submitted",
        qty=qty,
        entry=entry_price,
        sl=sl_price,
        tp=tp_price,
        risk_pct=effective_risk_pct,
        risk_amount=risk_amount,
        notional=final_notional,
        client_order_id=client_order_id,
        alpaca_order_id=getattr(order, "id", None),
        setup_rank=(pending.get("setup_rank", "") if pending else ""),
        atr_at_signal=(pending.get("atr_at_signal", "") if pending else ""),
        hour_of_day=hour_of_day,
        risk_per_share=risk_per_share,
        **meta_kwargs,
    )

    # ---- Post-submission: poll parent terminal state -------------------
    # Brackets attach children on parent fill. We still poll the parent so
    # the journal records canceled/rejected/expired outcomes correctly,
    # and so partial-fill diagnostics surface clearly. We do NOT need to
    # attach a stop here - the SL/TP children are submitted with the
    # parent and adjust to the filled qty automatically (Alpaca re-sizes
    # bracket legs to match the parent's filled portion; check_and_protect
    # will still run next cycle as a belt-and-braces re-classify).
    parent_status = "unknown"
    if parent_order_id is not None:
        _, parent_status = wait_for_order_terminal_or_timeout(
            parent_order_id, symbol, max_attempts=10, sleep_seconds=1,
        )
    else:
        print(f"[ALPACA POST-SUBMIT] {symbol} no parent order id; cannot poll status")

    if parent_status in {"canceled", "rejected", "expired"}:
        print(
            f"[ALPACA POST-SUBMIT] {symbol} bracket parent ended "
            f"status={parent_status}; OCO children auto-canceled by broker"
        )
        append_execution_journal(
            "ORDER_TERMINAL_NO_FILL",
            symbol,
            direction=direction,
            status=parent_status,
            qty=qty,
            client_order_id=client_order_id,
            alpaca_order_id=parent_order_id,
            reason="bracket_parent_terminal_no_fill",
        )
        return {
            "status": parent_status,
            "symbol": symbol,
            "direction": direction,
            "qty": qty,
            "tp": tp_price,
            "sl": sl_price,
            "client_order_id": client_order_id,
            "alpaca_order_id": parent_order_id,
        }

    # Filled / partially_filled / timeout-while-pending: log the post-fill
    # broker view for the run log. The bracket children are already
    # submitted; nothing to attach here.
    try:
        print(
            f"[ALPACA POST-SUBMIT CHECK] {symbol} re-querying after parent "
            f"status={parent_status}"
        )
        post_position = get_open_position(symbol)
        print_alpaca_position(symbol, post_position)
        post_orders = get_open_orders(symbol)
        print_alpaca_orders(symbol, post_orders)
        post_activities = get_recent_fill_activities(symbol, page_size=50)
        print_recent_fill_activities(symbol, post_activities)
    except Exception as e:
        print(f"[ALPACA POST-SUBMIT CHECK ERROR] {symbol}: {type(e).__name__}:{e}")

    # ---- Explicit same-run protection verification ---------------------
    # Do NOT trust that the broker attached the OCO stop. If the parent
    # filled, a position now exists; verify a live protective stop covers
    # it before returning success. This closes the window where a filled
    # bracket could sit unprotected until the next scheduled run (up to an
    # hour on a 1h cadence). Uses the protection-aware order fetch so HELD
    # bracket legs of the (now-filled) parent are visible, and retries a
    # few times to absorb broker eventual-consistency before declaring the
    # position unprotected. recover/flatten is delegated to the existing,
    # already-tested check_and_protect.
    try:
        verify_pos = None
        verify_orders = []
        prot = "UNKNOWN"
        for _vattempt in range(1, 4):
            verify_pos = get_open_position(symbol)
            if verify_pos is None:
                # No position (parent didn't fill / already closed) -> nothing
                # to protect.
                break
            verify_orders = get_orders_for_protection(symbol)
            try:
                verify_qty = abs(float(getattr(verify_pos, "qty", 0) or 0))
            except (TypeError, ValueError):
                verify_qty = 0.0
            prot = _classify_protection(verify_orders, position_qty=verify_qty)
            if prot in {"FULLY_PROTECTED", "STOP_ONLY_PROTECTED"}:
                break
            if _vattempt < 3:
                time.sleep(1)
        if verify_pos is not None:
            print(f"[BRACKET PROTECTION VERIFY] {symbol} classification={prot}")
            if prot in {"UNPROTECTED", "UNDERPROTECTED"}:
                print(
                    f"[BRACKET PROTECTION VERIFY] {symbol} {prot} after fill; "
                    f"running recovery (attach stop or flatten)"
                )
                check_and_protect(symbol, verify_pos, verify_orders, set())
    except Exception as e:
        print(f"[BRACKET PROTECTION VERIFY ERROR] {symbol}: {type(e).__name__}:{e}")

    return {
        "status": "submitted",
        "symbol": symbol,
        "direction": direction,
        "qty": qty,
        "tp": tp_price,
        "sl": sl_price,
        "client_order_id": client_order_id,
        "alpaca_order_id": parent_order_id,
        "tp_order_id": tp_order_id,
        "sl_order_id": sl_order_id,
        "order_class": "bracket",
    }

# ================ MAIN ENTRYPOINTS ================
def main():
    run_time = datetime.datetime.now(datetime.timezone.utc)
    print(f"\n[RUN TIME UTC] {run_time.isoformat()}")

    local_time = datetime.datetime.now()
    print(f"[RUN TIME LOCAL] {local_time.strftime('%Y-%m-%d %H:%M:%S')}")

    # Surface the live values of B-tier toggles so the run log makes the
    # active strategy unambiguous. `b_tier_apply_legacy_extras` controls
    # whether B-tier re-imposes the distance / 2*ATR gates that contradict
    # its docstring; default False = loose B-tier (per spec).
    _b_extras_active = _cfg("filters", "b_tier_apply_legacy_extras", False)
    print(f"[CFG] b_tier_apply_legacy_extras={_b_extras_active}")
    print(f"[CFG] b_tier_size_mult={B_TIER_SIZE_MULT}")
    print(f"[CFG] b_tier_trade_enabled={B_TIER_TRADE_ENABLED}")
    print(f"[CFG] max_distance_pct_from_ema50={MAX_DISTANCE_PCT_FROM_EMA50}")
    print(f"[CFG] data_source={DATA_SOURCE} (alpaca=paper/live preferred; yfinance=backtest/research)")
    # Execution mode (main) can submit Alpaca orders. yfinance must not drive
    # entries here unless the explicit debug flag is set.
    if DATA_SOURCE != "alpaca":
        if ALLOW_YFINANCE_EXECUTION_DATA:
            print(
                "[DATA WARN] *** ALLOW_YFINANCE_EXECUTION_DATA=True: entries may "
                f"use non-Alpaca data (source={DATA_SOURCE}). DEBUG ONLY — do NOT "
                "use for real paper/live trading. ***"
            )
        else:
            print(
                f"[DATA BLOCK] DATA_SOURCE={DATA_SOURCE!r} in execution mode but "
                "Alpaca is required for live/paper signals. NEW ENTRIES WILL BE "
                "BLOCKED (fail-closed). Set DATA_SOURCE=alpaca for trading; "
                "yfinance is backtest/research only "
                "(override only with ALLOW_YFINANCE_EXECUTION_DATA=True for debug)."
            )

    # Active vs managed universes.
    #   entry_symbols: BATCH_SYMBOLS — gates NEW signal queueing / pending fills.
    #   managed_symbols: BATCH_SYMBOLS UNION any symbol that still holds an
    #     open Alpaca position or working order. Inactive symbols (e.g. a
    #     deprecated AAPL still holding a real position) MUST stay in the
    #     protection / TP-manager / reconciliation / run-summary path until
    #     they go flat. They MUST NOT receive new entries.
    entry_symbols = set(BATCH_SYMBOLS)

    state = load_paper_trade_state()

    symbols_with_open_alpaca_positions = set()
    try:
        for p in get_trading_client().get_all_positions():
            sym = getattr(p, "symbol", None)
            if sym:
                symbols_with_open_alpaca_positions.add(sym)
    except Exception as e:
        print(f"[ALPACA] get_all_positions failed: {type(e).__name__}:{e}")

    symbols_with_open_alpaca_orders = set()
    try:
        all_open_orders = list(get_trading_client().get_orders(
            filter=GetOrdersRequest(status=QueryOrderStatus.OPEN)
        ))
        for o in all_open_orders:
            sym = getattr(o, "symbol", None)
            if sym:
                symbols_with_open_alpaca_orders.add(sym)
    except Exception as e:
        print(f"[ALPACA] get_all_orders failed: {type(e).__name__}:{e}")

    symbols_with_pending_paper_orders = set(state.get("pending_orders", {}).keys())

    managed_symbols = sorted(
        set(BATCH_SYMBOLS)
        | symbols_with_open_alpaca_positions
        | symbols_with_open_alpaca_orders
        | symbols_with_pending_paper_orders
    )

    manage_only = [s for s in managed_symbols if s not in entry_symbols]
    if manage_only:
        print(
            f"[MANAGED EXTRA] including inactive symbols with open broker/paper state: "
            f"{', '.join(manage_only)} (manage-only: protection + TP, no new entries)"
        )

    # Drop any paper-pending entry queued for a symbol that is no longer in
    # BATCH_SYMBOLS. The pending represents a NEW trade entry; inactive
    # symbols must not receive new submissions, so the queued entry is
    # discarded here. Existing Alpaca positions/orders on the same symbol
    # are unaffected and continue to be safety-managed below.
    orphaned_pending = [
        s for s in list(state.get("pending_orders", {}).keys())
        if s not in entry_symbols
    ]
    for s in orphaned_pending:
        po = state["pending_orders"].pop(s, None)
        if po is not None:
            print(
                f"[INACTIVE PENDING DROP] {s} not in BATCH_SYMBOLS; "
                f"discarding queued paper {po.get('direction')} signal_time={po.get('signal_date')}"
            )

    live_symbols = managed_symbols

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

    # Rank each symbol's live setup and snapshot Alpaca state once, so the
    # main loop can process symbols A-first then B, and enforce
    # MAX_OPEN_PLUS_PENDING. Results are reused in the main loop to avoid
    # duplicating Alpaca API calls.

    # ---- Portfolio cap pre-pass -------------------------------------------
    prescan = {}
    recovered_this_run = set()
    for symbol in live_symbols:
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
        pos, ords = check_and_protect(symbol, pos, ords, recovered_this_run)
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

        prescan[symbol] = {
            "pos": pos,
            "orders": ords,
            "rank": rank,
            "rank_legacy_extras": rank_legacy_extras,
        }

    alpaca_slots = sum(
        1 for s in live_symbols
        if prescan[s]["pos"] is not None or len(prescan[s]["orders"]) > 0
    )

    # Two distinct, non-overlapping budgets:
    #   open_exposure       = sum(qty * current_price)              capped by equity * MAX_TOTAL_EXPOSURE_PCT
    #   open_risk_to_stop   = sum(|entry - stop| * qty_protected)   capped by equity * MAX_TOTAL_RISK
    # The previous build used a single `current_total_risk` that aliased
    # exposure - that was logged as `legacy_risk_field` and is now removed.
    current_total_exposure = 0.0
    current_total_risk_to_stop = 0.0
    risk_unprotected_symbols = []

    for s in live_symbols:
        pos = prescan[s]["pos"]
        ords = prescan[s]["orders"]
        if pos is None:
            continue

        try:
            qty = abs(float(pos.qty))
            current_price = float(pos.current_price)
            entry_price = float(getattr(pos, "avg_entry_price", 0) or 0)
        except Exception:
            continue

        current_total_exposure += qty * current_price

        active_stop = get_active_protective_stop(ords, position_qty=qty)
        if active_stop is None or active_stop["stop_price"] is None or entry_price <= 0:
            risk_unprotected_symbols.append(s)
            continue
        protected_qty = min(qty, active_stop["qty"] or qty)
        current_total_risk_to_stop += abs(entry_price - active_stop["stop_price"]) * protected_qty

    max_exposure_allowed = equity_start * MAX_TOTAL_EXPOSURE_PCT
    max_risk_allowed = equity_start * MAX_TOTAL_RISK

    rank_order = {"A": 0, "B": 1}

    slots_used = alpaca_slots + len(state["pending_orders"])

    # micro_live cap: clamp the concurrent open+pending budget to the mode's
    # max_open_positions when set (micro_live -> 1). Paper/live leave the
    # strategy default MAX_OPEN_PLUS_PENDING untouched. Used by the entry slot
    # gate below so a real micro_live run can hold at most one position.
    _mode_max_pos = live_gates.mode_policy(TRADING_MODE, _CFG)["max_open_positions"]
    eff_max_open_plus_pending = (
        MAX_OPEN_PLUS_PENDING if _mode_max_pos is None
        else min(MAX_OPEN_PLUS_PENDING, int(_mode_max_pos))
    )

    risk_unprot_str = (
        f" unprotected={risk_unprotected_symbols}"
        if risk_unprotected_symbols else ""
    )
    print(
        f"[PORTFOLIO] slots_used={slots_used}/{MAX_OPEN_PLUS_PENDING} "
        f"alpaca_slots={alpaca_slots} "
        f"pending={list(state['pending_orders'].keys())} "
        f"ranks={ {s: prescan[s]['rank'] for s in live_symbols} } "
        f"open_exposure={current_total_exposure:.2f}/{max_exposure_allowed:.2f} "
        f"open_risk_to_stop={current_total_risk_to_stop:.2f}/{max_risk_allowed:.2f}"
        f"{risk_unprot_str}"
    )

    live_symbols = sorted(
        live_symbols, key=lambda s: rank_order.get(prescan[s]["rank"], 9)
    )
    # -----------------------------------------------------------------------

    account_state = is_account_dirty(prescan)
    account_dirty = BLOCK_NEW_ENTRIES_WHEN_DIRTY and account_state["dirty"]

    # Publish the runtime account-state snapshot consumed by the account-state
    # gate (live_gates.evaluate_account_state_gate via live_entries_allowed).
    # Uses the TRUE dirty flag (account_state["dirty"]), not the toggled
    # account_dirty, so the live gate reflects reality regardless of the
    # BLOCK_NEW_ENTRIES_WHEN_DIRTY operator switch. Paper mode never consults
    # it (live_entries_allowed short-circuits on ALPACA_PAPER).
    set_runtime_account_state(build_runtime_account_state(
        unprotected_positions=len(risk_unprotected_symbols),
        account_dirty=account_state["dirty"],
        open_positions=account_state["open_positions"],
        open_orders=account_state["working_orders"],
        pending_local_orders=list(state["pending_orders"].keys()),
        now=run_time,
    ))

    if account_dirty:
        print(
            f"[ACCOUNT CLEANUP MODE] open_positions={account_state['open_positions']} "
            f"working_orders={account_state['working_orders']} -> new entries blocked"
        )

        if FORCE_CLEANUP_FLATTEN:
            print("[ACCOUNT CLEANUP ACTION] canceling open orders, then flattening positions")

            dirty_symbols = sorted(set(
                account_state["open_positions"] + account_state["working_orders"]
            ))

            for sym in dirty_symbols:
                cancel_open_orders_for_symbol(sym)

            # Cancel sonrası broker state'in güncellenmesi için yeniden oku
            for sym in dirty_symbols:
                still_open_orders = get_open_orders(sym)
                if still_open_orders:
                    print(f"[ACCOUNT CLEANUP ACTION] {sym} still has open orders, flatten skipped this run")
                    continue

                flatten_position_for_symbol(sym)

                            # Cleanup action sonrası broker state'i tekrar oku ki aynı run'da
            # eski prescan snapshot'ı kullanılmasın.
            for sym in live_symbols:
                prescan[sym]["pos"] = get_open_position(sym)
                prescan[sym]["orders"] = get_orders_for_protection(sym)

            account_state = is_account_dirty(prescan)
            account_dirty = BLOCK_NEW_ENTRIES_WHEN_DIRTY and account_state["dirty"]

            print(
                f"[ACCOUNT CLEANUP REFRESH] open_positions={account_state['open_positions']} "
                f"working_orders={account_state['working_orders']}"
            )

    symbol_summaries = []

    for symbol in live_symbols:
        print(f"\nRunning LIVE 1h signal for: {symbol}")

        alpaca_position = get_open_position(symbol)
        alpaca_orders = get_orders_for_protection(symbol)
        print_alpaca_position(symbol, alpaca_position)
        print_alpaca_orders(symbol, alpaca_orders)
        summarize_position_protection(symbol, alpaca_position, alpaca_orders)

        # If we already have a pending order for this symbol, we MUST see the
        # next completed 1h bar to fill it. Bypass the freshness window so a
        # stale-but-recently-fetched cache doesn't trap the order.
        force_refresh = symbol in state["pending_orders"]
        candles = fetch_candles(symbol, force_refresh=force_refresh)
        if not candles:
            print("No data")
            continue

        prices = [c.get("adjusted_close", c["close"]) for c in candles]
        ema50s = calculate_ema_series(prices, 50)
        ema200s = calculate_ema_series(prices, 200)
        rsis = calculate_rsi_series(prices, 14)
        atrs = calculate_atr_series(candles, ATR_PERIOD)

        i = len(candles) - 2
        last_candle = candles[i]
        next_candle = candles[i + 1]
        candle_time = candles[i]["date"]

        last_candle_time = datetime.datetime.fromisoformat(candle_time)
        if last_candle_time.tzinfo is None:
            last_candle_time = last_candle_time.replace(tzinfo=datetime.timezone.utc)

        # Detect once per symbol: is the candle "date" the bar START or
        # bar CLOSE? yfinance labels by START; some other providers label
        # by CLOSE. The detector returns 'unknown' only when the data
        # doesn't disambiguate, in which case we default to 'start'
        # (yfinance behavior) without inflating bar_end.
        bar_semantics = detect_bar_timestamp_semantics(candles)
        bar_end_offset = (
            datetime.timedelta(0)
            if bar_semantics == "close"
            else datetime.timedelta(hours=1)
        )

        # Don't trust a bar whose 1h interval has not yet finished. With
        # 'start' labels, the bar isn't closed until label+1h <= run_time.
        # With 'close' labels, the bar is closed when label <= run_time.
        bar_end_time = last_candle_time + bar_end_offset
        while bar_end_time > run_time and i > 0:
            i -= 1
            last_candle = candles[i]
            next_candle = candles[i + 1] if i + 1 < len(candles) else last_candle
            candle_time = last_candle["date"]
            last_candle_time = datetime.datetime.fromisoformat(candle_time)
            if last_candle_time.tzinfo is None:
                last_candle_time = last_candle_time.replace(tzinfo=datetime.timezone.utc)
            bar_end_time = last_candle_time + bar_end_offset

        delta = run_time - last_candle_time
        freshness = assess_signal_freshness(
            run_time, last_candle_time, bar_semantics=bar_semantics
        )

        # The signal bar is candles[i] - already chosen above and confirmed
        # closed by the walk-back guard. Its label and close are derived
        # from `bar_semantics` so the log is unambiguous.
        signal_bar_label = last_candle_time
        signal_bar_close = last_candle_time + bar_end_offset

        # The latest *raw* (possibly in-progress) bar is always candles[-1].
        # Reporting both lets the reader verify that the signal bar is one
        # step behind the in-progress bar - the intended invariant.
        try:
            latest_raw_label = datetime.datetime.fromisoformat(candles[-1]["date"])
            if latest_raw_label.tzinfo is None:
                latest_raw_label = latest_raw_label.replace(
                    tzinfo=datetime.timezone.utc
                )
            latest_raw_close = latest_raw_label + bar_end_offset
        except (KeyError, ValueError, IndexError):
            latest_raw_label = None
            latest_raw_close = None

        latest_raw_label_str = (
            latest_raw_label.isoformat() if latest_raw_label is not None else "n/a"
        )
        latest_raw_close_str = (
            latest_raw_close.isoformat() if latest_raw_close is not None else "n/a"
        )

        print(
            f"[CANDLE FRESHNESS] {symbol} "
            f"bar_timestamp_semantics={freshness['bar_timestamp_semantics']} "
            f"signal_bar_label_time={signal_bar_label.isoformat()} "
            f"signal_bar_close_time={signal_bar_close.isoformat()} "
            f"latest_raw_data_label_time={latest_raw_label_str} "
            f"latest_raw_data_close_time={latest_raw_close_str} "
            f"latest_completed_candle_close_time={freshness['latest_completed_candle_close_time']} "
            f"market_is_open={freshness['market_is_open']} "
            f"next_expected_1h_close={freshness['next_expected_1h_close']} "
            f"data_is_valid_for_signal={freshness['data_is_valid_for_signal']} "
            f"reason_if_blocked={freshness['reason_if_blocked']} "
            f"run_minus_signal_label={delta}"
        )
        signal_bar_too_old = not freshness["data_is_valid_for_signal"]
        if signal_bar_too_old:
            # Tagged as SIGNAL_DATA_INVALID, not "stale", because cache
            # freshness (CACHE_OLDER_THAN_THRESHOLD vs FRESH) is a separate
            # concept tracked in fetch_candles. Mixing the two terms made
            # logs ambiguous.
            print(
                f"[SIGNAL DATA INVALID] {symbol} {freshness['reason_if_blocked']}"
            )

        last_close = last_candle.get("adjusted_close", last_candle["close"])
        ema50 = ema50s[i]
        ema200 = ema200s[i]
        rsi = rsis[i]
        atr = atrs[i]

        # `candle_time` is the bar START label (yfinance default); the
        # bar's actual close time is signal_bar_close. Print both so the
        # log no longer says "close (14:30)" when 14:30 is the start.
        print(
            f"Signal bar label_time={candle_time} "
            f"close_time={signal_bar_close.isoformat()} "
            f"close_price={last_close:.4f}"
        )
        print(f"OPEN: {last_candle['open']:.4f}")
        print(f"CLOSE: {last_close:.4f}")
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
                if ema50 > ema200 and last_close >= ema50 and (last_close - ema50) <= LATE_ZONE_ATR_MULT * atr:
                    signal_status = "LATE_BUY"
                    print(f"{symbol} -> LATE BUY ZONE")
                elif ema50 < ema200 and last_close <= ema50 and (ema50 - last_close) <= LATE_ZONE_ATR_MULT * atr:
                    signal_status = "LATE_SELL"
                    print(f"{symbol} -> LATE SELL ZONE")


            print(f"Distance from EMA50: {last_close - ema50:.4f}")

            if trend_bias == "BUY":
                debug_keys = [
                    "uptrend", "downtrend", "trend_strong", "trend_clean",
                    "slope_ok_buy", "pullback_buy",
                    "distance_pct", "distance_ok_buy",
                    "retest_ok_buy", "atr_regime_ok", "rsi_ok_buy",
                    "candle_ok_buy", "body_ok_buy", "confirmation_ok_buy",
                    "reject_candle_buy", "micro_reclaim_buy", "sweep_reclaim_buy",
                ]
            elif trend_bias == "SELL":
                debug_keys = [
                    "uptrend", "downtrend", "trend_strong", "trend_clean",
                    "slope_ok_sell", "pullback_sell",
                    "distance_pct", "distance_ok_sell",
                    "retest_ok_sell", "atr_regime_ok", "rsi_ok_sell",
                    "candle_ok_sell", "body_ok_sell", "confirmation_ok_sell",
                    "reject_candle_sell", "micro_reclaim_sell", "sweep_reclaim_sell",
                ]
            else:
                debug_keys = list(dbg.keys())

            for k in debug_keys:
                if k in dbg:
                    print(f"{k}: {dbg[k]}")

        already_processed = state["last_processed_candle_time"].get(symbol) == candle_time
        alpaca_has_pos = alpaca_position is not None
        alpaca_has_order = len(alpaca_orders) > 0
        order_submitted_this_run = False
        queue_skip_reason = None

        # Only the cooldown decrement must run at most once per 1h bar. The
        # rest of the block is idempotent (fill_pending_paper_order has its
        # own last_submitted_bar_time guard; queueing checks
        # symbol-not-in-pending; reset toggles are condition-gated) and must
        # run even on re-invocations within the same bar, so a fresh valid
        # setup is not silently dropped.
        if not already_processed:
            cd = state["cooldown_remaining"].get(symbol, 0)
            if cd > 0:
                state["cooldown_remaining"][symbol] = cd - 1
            state["last_processed_candle_time"][symbol] = candle_time
        else:
            print(f"[PAPER] {symbol} bar {candle_time} already processed earlier; cooldown tick skipped, queue/fill still evaluated")

        if ema50 is not None:
            if not state["buy_reset"].get(symbol, True) and last_close > ema50 * 1.002:
                state["buy_reset"][symbol] = True
            if not state["sell_reset"].get(symbol, True) and last_close < ema50 * 0.998:
                state["sell_reset"][symbol] = True

        blocked_requeue_this_run = False

        is_entry_symbol = symbol in entry_symbols
        if not is_entry_symbol:
            print(
                f"[MANAGE-ONLY] {symbol} not in BATCH_SYMBOLS; "
                f"protection/TP only, no new entries / no pending fills"
            )

        if is_entry_symbol and symbol in state["pending_orders"]:
            submitted = fill_pending_paper_order(state, symbol, candles[i + 1])

            if submitted is not None and submitted.get("status") == "rejected_pending_too_old":
                slots_used = max(0, slots_used - 1)

            if submitted is not None and submitted.get("status") == "submitted":
                order_submitted_this_run = True
                print(f"[ALPACA POST-SUBMIT] re-reading state for {symbol}")
                alpaca_position = get_open_position(symbol)
                alpaca_orders = get_open_orders(symbol)
                print_alpaca_position(symbol, alpaca_position)
                print_alpaca_orders(symbol, alpaca_orders)
                alpaca_has_pos = alpaca_position is not None
                alpaca_has_order = len(alpaca_orders) > 0

            elif submitted is not None and submitted.get("status") == "rejected_buying_power":
                blocked_requeue_this_run = True
                queue_skip_reason = "buying power rejected this run"

        if isinstance(dbg, dict) and "error" not in dbg:
            if trend_bias == "BUY":
                _diag_keys = [
                    "trend_strong", "trend_clean", "slope_ok_buy",
                    "pullback_buy", "distance_ok_buy", "retest_ok_buy",
                    "atr_regime_ok", "rsi_ok_buy", "candle_ok_buy",
                    "body_ok_buy", "confirmation_ok_buy",
                ]
            elif trend_bias == "SELL":
                _diag_keys = [
                    "trend_strong", "trend_clean", "slope_ok_sell",
                    "pullback_sell", "distance_ok_sell", "retest_ok_sell",
                    "atr_regime_ok", "rsi_ok_sell", "candle_ok_sell",
                    "body_ok_sell", "confirmation_ok_sell",
                ]
            else:
                _diag_keys = []
            _diag_failed = [k for k in _diag_keys if dbg.get(k) is False]
        else:
            _diag_failed = []

        _rank_now = prescan.get(symbol, {}).get("rank", "Z")
        _rank_legacy = prescan.get(symbol, {}).get("rank_legacy_extras", "Z")
        _market_ok = bool(freshness.get("market_is_open"))
        _slots_ok = slots_used < eff_max_open_plus_pending
        _cooldown_ok = state["cooldown_remaining"].get(symbol, 0) == 0
        _pending_ok = symbol not in state["pending_orders"]
        _signal_ok = setup is not None
        _current_session_open = current_rth_session_open(run_time)
        _session_bar_ok = (
            _current_session_open is not None
            and signal_bar_close > _current_session_open
        )
        _would_submit_if_signal = (
            is_entry_symbol
            and _market_ok
            and _session_bar_ok
            and not signal_bar_too_old
            and _slots_ok
            and _cooldown_ok
            and _pending_ok
            and not alpaca_has_pos
            and not alpaca_has_order
            and not account_dirty
        )
        _distance_pct_str = (
            f"{dbg['distance_pct']:.4f}"
            if isinstance(dbg, dict) and isinstance(dbg.get("distance_pct"), (int, float))
            else "n/a"
        )
        print(
            f"[ENTRY DIAGNOSTIC] symbol={symbol} "
            f"market_open={_market_ok} "
            f"session_bar_ok={_session_bar_ok} "
            f"rank={_rank_now} rank_legacy_extras={_rank_legacy} "
            f"slots_ok={_slots_ok} ({slots_used}/{MAX_OPEN_PLUS_PENDING}) "
            f"cooldown_ok={_cooldown_ok} "
            f"pending_ok={_pending_ok} "
            f"signal_ok={_signal_ok} "
            f"distance_pct={_distance_pct_str} "
            f"max_distance_pct={MAX_DISTANCE_PCT_FROM_EMA50} "
            f"distance_pct_source={'config' if isinstance(_CFG.get('filters'), dict) and 'max_distance_pct_from_ema50' in _CFG['filters'] else 'default'} "
            f"failed={_diag_failed} "
            f"would_submit_if_signal={_would_submit_if_signal}"
        )
        if _rank_now != _rank_legacy:
            _compare_reason_parts = []
            if isinstance(dbg, dict) and "error" not in dbg:
                _dist = dbg.get("distance_pct")
                if isinstance(_dist, (int, float)):
                    if _dist >= MAX_DISTANCE_PCT_FROM_EMA50:
                        _compare_reason_parts.append(
                            f"distance_pct={_dist:.4f}>={MAX_DISTANCE_PCT_FROM_EMA50} "
                            f"fails legacy distance gate"
                        )
                _atr_now = dbg.get("atr") if isinstance(dbg.get("atr"), (int, float)) else atr
                _close_now = last_close
                _ema50_now = ema50
                if (
                    _atr_now is not None
                    and _ema50_now is not None
                    and _close_now is not None
                    and _atr_now > 0
                ):
                    _abs_dist = abs(_close_now - _ema50_now)
                    if _abs_dist >= 2 * _atr_now:
                        _compare_reason_parts.append(
                            f"|close-EMA50|={_abs_dist:.4f}>=2*ATR={2*_atr_now:.4f} "
                            f"fails legacy 2*ATR gate"
                        )
            _compare_reason = (
                "; ".join(_compare_reason_parts)
                if _compare_reason_parts
                else "legacy extras gate(s) reject this bar"
            )
            print(
                f"[ENTRY DIAGNOSTIC COMPARE] symbol={symbol} "
                f"current_rank={_rank_now} legacy_rank={_rank_legacy} "
                f"reason={_compare_reason}"
            )

        if is_entry_symbol and setup is not None and not blocked_requeue_this_run:
            # RTH gate for NEW entries. fill_pending_paper_order already
            # refuses to submit when the market is closed; this branch
            # additionally prevents queueing a fresh pending entry out of
            # hours so the bot doesn't accumulate stale entry intents
            # across overnight / weekend / holiday windows. Position
            # reading, protective-stop maintenance, safety-stop creation,
            # and signal diagnostics all run regardless - they live
            # earlier in the loop and outside this branch.
            if (
                setup.get("setup_rank") == "B"
                and not B_TIER_TRADE_ENABLED
            ):
                queue_skip_reason = "B-tier trading disabled"
                print(
                    f"[ENTRY BLOCK] {symbol} B-tier trading disabled; "
                    f"signal logged only"
                )
                # Journal the blocked B-tier signal so the analyzer can
                # tally "B signals detected" separately from "B trades
                # executed". Without this row B-tier becomes invisible
                # to downstream tooling the moment we disable execution.
                _blocked_meta = _metadata_journal_kwargs(setup.get("metadata", {}))
                _blocked_meta["signal_bar_time"] = candle_time
                if not _blocked_meta.get("signal_bar_close_time"):
                    _blocked_meta["signal_bar_close_time"] = _signal_bar_close_time(candle_time)
                append_execution_journal(
                    "ORDER_BLOCKED",
                    symbol,
                    direction=setup["direction"],
                    status="rejected_b_tier_disabled",
                    entry=setup["entry"],
                    sl=setup["sl"],
                    tp=setup["tp"],
                    qty=setup["position_size"],
                    risk_amount=setup["risk_dollars"],
                    setup_rank="B",
                    atr_at_signal=setup.get("atr", ""),
                    reason="b_tier_trade_disabled",
                    **_blocked_meta,
                )

            elif not freshness["market_is_open"]:
                queue_skip_reason = "market closed (outside RTH)"
                print(
                    f"[ENTRY BLOCK] {symbol} market closed; "
                    f"no new entry orders allowed"
                )

            elif (
                _current_session_open is not None
                and signal_bar_close <= _current_session_open
            ):
                queue_skip_reason = (
                    f"no current-session completed candle "
                    f"(signal_bar_close={signal_bar_close.isoformat()} "
                    f"<= session_open={_current_session_open.isoformat()})"
                )
                print(
                    f"[ENTRY BLOCK] {symbol} no current-session completed candle; "
                    f"no new entry orders allowed"
                )

            elif signal_bar_too_old:
                queue_skip_reason = (
                    f"signal data not valid: {freshness['reason_if_blocked']}"
                )

            elif not data_is_entry_safe(symbol)[0]:
                # Fail-closed: don't even queue a new entry intent when the
                # preferred source didn't return fresh valid data this run.
                queue_skip_reason = (
                    f"signal data not entry-safe: {data_is_entry_safe(symbol)[1]}"
                )

            elif symbol in state["pending_orders"]:
                queue_skip_reason = "already pending"

            elif alpaca_has_pos:
                queue_skip_reason = "alpaca position open"

            elif alpaca_has_order:
                queue_skip_reason = "alpaca order working"

            elif account_dirty:
                queue_skip_reason = (
                    f"account cleanup mode active "
                    f"(open_positions={account_state['open_positions']}, "
                    f"working_orders={account_state['working_orders']})"
                )

            elif slots_used >= eff_max_open_plus_pending:
                queue_skip_reason = f"portfolio cap {slots_used}/{eff_max_open_plus_pending}"

            elif current_total_exposure >= equity_start * MAX_TOTAL_EXPOSURE_PCT:
                queue_skip_reason = f"exposure cap reached ({current_total_exposure:.2f})"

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
                elif state["last_submitted_bar_time"].get(symbol) == candle_time:
                    queue_skip_reason = f"already submitted on this bar ({candle_time})"
                else:
                    queue_pending_paper_order(state, symbol, setup, candle_time)
                    slots_used += 1
                    projected_notional = setup["entry"] * setup["position_size"]
                    current_total_exposure += projected_notional

                    print(
                        f"[PAPER PENDING] {symbol} {setup['direction']} "
                        f"signal_time={candle_time} atr={setup['atr']:.4f} "
                        f"projected_notional={projected_notional:.2f} "
                        f"(submits on next valid market-open 1h candle)"
                        f"[slots {slots_used}/{MAX_OPEN_PLUS_PENDING}]"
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
                f"({po['direction']}, signal_time={po['signal_date']}, submits next valid market-open 1h candle)"
            )
        elif setup is not None:
            reason = queue_skip_reason or "unknown"
            print(
                f"[RESULT {symbol}] NO NEW TRADE — {setup['direction']} signal "
                f"(rank {setup.get('setup_rank', '?')}) present but not queued ({reason})"
            )
        else:
            print(f"[RESULT {symbol}] NO NEW TRADE — no signal, no pending order")

        # Final, honest decision for latest_signal (spec items 2 & 3). Derived
        # from the REAL post-decision facts, not the optimistic preview: a
        # QUEUED/SUBMITTED status can only arise from a real pending order or
        # an actual submission this run.
        _pending_exists = symbol in state["pending_orders"]
        _exec_status, _block_reason = signal_status_mod.classify_execution_status(
            setup_present=setup is not None,
            order_submitted=order_submitted_this_run,
            pending_exists=_pending_exists,
            queue_skip_reason=queue_skip_reason,
        )
        _pending_key = symbol if _pending_exists else ""
        save_latest_signal_json(
            symbol, setup,
            signal_status=signal_status,
            execution_status=_exec_status,
            block_reason=_block_reason,
            pending_exists=_pending_exists,
        )
        append_signal_journal(
            symbol, candles, ema50s, ema200s, rsis, atrs, setup,
            signal_status=signal_status,
            execution_status=_exec_status,
            block_reason=_block_reason,
            pending_exists=_pending_exists,
            pending_key=_pending_key,
        )
        save_live_state_json(symbol, candles, ema50s, ema200s, rsis, atrs, signal_status, dbg)

        recent_closed = get_recent_closed_orders(symbol, limit=10)
        last_closed_summary = print_last_closed_order(symbol, recent_closed)
        recent_activities = get_recent_fill_activities(symbol, page_size=50)
        print_recent_fill_activities(symbol, recent_activities)

        position_summary = summarize_position_protection(
            symbol, alpaca_position, alpaca_orders
        )

        symbol_summaries.append({
            "symbol": symbol,
            "signal_status": signal_status,
            "has_position": alpaca_has_pos,
            "has_order": alpaca_has_order,
            "trend_bias": trend_bias,
            "dbg": dbg,
            "order_submitted": order_submitted_this_run,
            "last_closed": last_closed_summary,
            "position_summary": position_summary,
            "freshness": freshness,
        })

    save_paper_trade_state(state)
    print(
        f"[PAPER STATE SAVED] "
        f"pending_orders={list(state['pending_orders'].keys())} "
        f"last_submitted={state['last_submitted_bar_time']}"
    )

    print("\n=== RUN SUMMARY (1h) ===")
    submitted_syms = [s["symbol"] for s in symbol_summaries if s["order_submitted"]]
    if submitted_syms:
        print(f"Alpaca orders submitted this run: {', '.join(submitted_syms)}")
    else:
        print("Alpaca orders submitted this run: NONE")

    pos_syms = [s["symbol"] for s in symbol_summaries if s["has_position"]]
    if pos_syms:
        print(f"Symbols with open Alpaca positions: {', '.join(pos_syms)}")
    else:
        print("Symbols with open Alpaca positions: NONE")

    order_syms = [s["symbol"] for s in symbol_summaries if s["has_order"]]
    if order_syms:
        print(f"Symbols with open Alpaca orders: {', '.join(order_syms)}")
    else:
        print("Symbols with open Alpaca orders: NONE")

    closed_lines = []
    for s in symbol_summaries:
        lc = s.get("last_closed")
        if not lc:
            continue
        realized = lc.get("realized_pnl")
        realized_str = "?" if realized is None else f"{realized:+.2f}"
        closed_lines.append(
            f"  {s['symbol']}: side={lc.get('side')} qty={lc.get('qty')} "
            f"entry_fill={_fmt_num(lc.get('entry_fill'))} "
            f"exit_fill={_fmt_num(lc.get('exit_fill'))} "
            f"exit_reason={lc.get('exit_reason')} realized_pnl={realized_str} "
            f"filled_at={lc.get('filled_at')}"
        )
    if closed_lines:
        print("Most recent closed Alpaca orders:")
        for line in closed_lines:
            print(line)
    else:
        print("Most recent closed Alpaca orders: NONE")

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
                        "candle_ok_buy", "body_ok_buy", "confirmation_ok_buy"]
            elif s["trend_bias"] == "SELL":
                keys = ["downtrend", "trend_strong", "trend_clean", "slope_ok_sell", "pullback_sell",
                        "retest_ok_sell", "atr_regime_ok", "rsi_ok_sell",
                        "candle_ok_sell", "body_ok_sell", "confirmation_ok_sell"]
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
        print(f"\nRunning 1h BACKTEST for: {symbol}")

        candles = fetch_candles(symbol, source="yfinance")
        if not candles:
            print("No data")
            continue

        prices = [c.get("adjusted_close", c["close"]) for c in candles]
        ema50s = calculate_ema_series(prices, 50)
        ema200s = calculate_ema_series(prices, 200)
        rsis = calculate_rsi_series(prices, 14)
        atrs = calculate_atr_series(candles, ATR_PERIOD)

        trades, trade_events, _buy_signals, _sell_signals, _valid_points, _filter_rejects = backtest(
            candles, ema50s, ema200s, rsis, atrs
        )

        try:
                plot_backtest_trades(symbol, candles, ema50s, ema200s, trades)
        except Exception as e:
                print(f"[PLOT] {symbol}: failed — {type(e).__name__}:{e}")

        metrics = compute_metrics(trades, trade_events)
        if metrics is None:
            print("No trades generated.")
            continue

        pf = metrics["profit_factor"]
        pf_str = "inf" if pf == float("inf") else f"{pf:.2f}"

        print(f"\n--- 1h Backtest Summary ({symbol}) ---")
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

    print("\n=== MULTI-SYMBOL SUMMARY (1h) ===")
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


def _run_single_backtest(symbol, show_chart=False):
    """One symbol, one pass. Returns per-symbol metrics dict or None."""
    candles = fetch_candles(symbol, source="yfinance")
    if not candles:
        print(f"[{symbol}] no data")
        return None

    prices = [c.get("adjusted_close", c["close"]) for c in candles]
    ema50s = calculate_ema_series(prices, 50)
    ema200s = calculate_ema_series(prices, 200)
    rsis = calculate_rsi_series(prices, 14)
    atrs = calculate_atr_series(candles, ATR_PERIOD)

    trades, trade_events, *_ = backtest(candles, ema50s, ema200s, rsis, atrs)
    metrics = compute_metrics(trades, trade_events)

    if show_chart:
        try:
            plot_backtest_trades(symbol, candles, ema50s, ema200s, trades)
        except Exception as e:
            print(f"[PLOT] {symbol}: failed — {type(e).__name__}:{e}")

    if metrics is None:
        return {
            "trades": 0, "wins": 0, "win_rate": 0.0, "profit_factor": 0.0,
            "total_return_pct": 0.0, "max_drawdown_pct": 0.0,
            "avg_r_multiple": 0.0, "gross_profit": 0.0, "gross_loss": 0.0,
        }

    gross_profit = sum(t["pnl_dollars"] for t in trades if t["pnl_dollars"] > 0)
    gross_loss = abs(sum(t["pnl_dollars"] for t in trades if t["pnl_dollars"] <= 0))
    return {
        "trades": len(trades),
        "wins": metrics["wins"],
        "win_rate": metrics["win_rate"],
        "profit_factor": metrics["profit_factor"],
        "total_return_pct": metrics["total_return_pct"],
        "max_drawdown_pct": metrics["max_drawdown_pct"],
        "avg_r_multiple": metrics["avg_r_multiple"],
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
    }


def run_comparison_backtest(symbols=None, show_charts=False):
    """Run the existing backtest twice over `symbols`, once per ENTRY_MODE.

    Saves and restores the module-level ENTRY_MODE so the live path is
    unaffected. Returns a dict {mode: {symbol: metrics}}.
    """
    global ENTRY_MODE
    syms = list(symbols) if symbols is not None else list(BATCH_SYMBOLS)
    saved_mode = ENTRY_MODE
    results = {}
    try:
        for mode in ("STRICT", "AGGRESSIVE"):
            ENTRY_MODE = mode
            print(f"\n================ BACKTEST MODE: {mode} ================")
            per_symbol = {}
            for symbol in syms:
                print(f"[{mode}] {symbol} ...")
                m = _run_single_backtest(symbol, show_chart=show_charts)
                if m is not None:
                    per_symbol[symbol] = m
            results[mode] = per_symbol
    finally:
        ENTRY_MODE = saved_mode

    print_comparison_table(results, syms)
    return results


def print_comparison_table(results, symbols):
    """Per-symbol rows (STRICT vs AGGRESSIVE) + overall combined row."""
    modes = [m for m in ("STRICT", "AGGRESSIVE") if m in results]
    print("\n================ COMPARISON: STRICT vs AGGRESSIVE ================")
    header = (f"{'Symbol':<8} {'Mode':<11} {'Trades':>6} {'WR%':>7} "
              f"{'PF':>7} {'Return%':>9} {'DD%':>7} {'AvgR':>6}")
    print(header)
    print("-" * len(header))

    def _pf(v):
        pf = v["profit_factor"]
        return "inf" if pf == float("inf") else f"{pf:.2f}"

    for symbol in symbols:
        for mode in modes:
            m = results.get(mode, {}).get(symbol)
            if m is None:
                continue
            print(
                f"{symbol:<8} {mode:<11} "
                f"{m['trades']:>6} "
                f"{m['win_rate']:>6.2f} "
                f"{_pf(m):>7} "
                f"{m['total_return_pct']:>+8.2f} "
                f"{m['max_drawdown_pct']:>6.2f} "
                f"{m['avg_r_multiple']:>5.2f}"
            )
        print()

    print(f"{'OVERALL':<8}")
    for mode in modes:
        per = results.get(mode, {})
        vals = [v for v in per.values() if v["trades"] > 0]
        total_trades = sum(v["trades"] for v in per.values())
        total_wins = sum(v["wins"] for v in per.values())
        overall_wr = (total_wins / total_trades * 100) if total_trades else 0.0
        gp = sum(v["gross_profit"] for v in per.values())
        gl = sum(v["gross_loss"] for v in per.values())
        overall_pf = (gp / gl) if gl > 0 else (float("inf") if gp > 0 else 0.0)
        pf_str = "inf" if overall_pf == float("inf") else f"{overall_pf:.2f}"
        avg_return = (sum(v["total_return_pct"] for v in vals) / len(vals)) if vals else 0.0
        worst_dd = max((v["max_drawdown_pct"] for v in vals), default=0.0)
        avg_r = (sum(v["avg_r_multiple"] for v in vals) / len(vals)) if vals else 0.0
        print(
            f"{'':<8} {mode:<11} "
            f"{total_trades:>6} "
            f"{overall_wr:>6.2f} "
            f"{pf_str:>7} "
            f"{avg_return:>+8.2f} "
            f"{worst_dd:>6.2f} "
            f"{avg_r:>5.2f}"
        )

def show_best_symbols_table(symbols=None):
    syms = symbols if symbols is not None else BATCH_SYMBOLS
    rows = []

    for symbol in syms:
        candles = fetch_candles(symbol, source="yfinance")
        if not candles:
            continue

        prices = [c.get("adjusted_close", c["close"]) for c in candles]
        ema50s = calculate_ema_series(prices, 50)
        ema200s = calculate_ema_series(prices, 200)
        rsis = calculate_rsi_series(prices, 14)
        atrs = calculate_atr_series(candles, ATR_PERIOD)

        trades, trade_events, *_ = backtest(candles, ema50s, ema200s, rsis, atrs)
        metrics = compute_metrics(trades, trade_events)

        if metrics is None:
            rows.append({
                "symbol": symbol,
                "trades": 0,
                "return": 0.0,
                "win_rate": 0.0,
                "profit_factor": 0.0,
                "drawdown": 0.0,
                "expectancy": 0.0,
            })
            continue

        rows.append({
            "symbol": symbol,
            "trades": len(trades),
            "return": metrics["total_return_pct"],
            "win_rate": metrics["win_rate"],
            "profit_factor": metrics["profit_factor"],
            "drawdown": metrics["max_drawdown_pct"],
            "expectancy": metrics["expectancy_r"],
        })

    rows = sorted(rows, key=lambda x: x["return"], reverse=True)

    print("\n=== BEST SYMBOLS TABLE ===")
    print(f"{'Rank':<5} {'Symbol':<8} {'Trades':>7} {'Return%':>10} {'WR%':>8} {'PF':>8} {'DD%':>8} {'ExpR':>8}")
    print("-" * 75)

    for idx, r in enumerate(rows, start=1):
        pf = r["profit_factor"]
        pf_str = "inf" if pf == float("inf") else f"{pf:.2f}"

        print(
            f"{idx:<5} "
            f"{r['symbol']:<8} "
            f"{r['trades']:>7} "
            f"{r['return']:>+9.2f} "
            f"{r['win_rate']:>7.2f} "
            f"{pf_str:>8} "
            f"{r['drawdown']:>7.2f} "
            f"{r['expectancy']:>7.2f}"
        )

if __name__ == "__main__":
    import sys

    # Default: run the live/paper trading loop (main()).
    # Backtest stays available behind an explicit flag.
    args = [a.lower() for a in sys.argv[1:]]
    if any(a in ("backtest", "--backtest", "-b") for a in args):
        main_backtest()
    elif any(a in ("compare", "--compare") for a in args):
        run_comparison_backtest()
    elif any(a in ("best", "--best") for a in args):
        show_best_symbols_table()
    else:
        main()