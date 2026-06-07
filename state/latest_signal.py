"""latest_signal / signal-journal artifact writers.

Extracted verbatim from stock_bot_1h.py (decomposition Stage 2). Owns the
on-disk signal artifacts:
  - latest_signal_<symbol>_<ver>.json   (save_latest_signal_json)
  - signals_<symbol>_<ver>.csv          (append_signal_journal)
  - live_state_<symbol>_<ver>.json      (save_live_state_json)

Imports configuration from bot_config (STRATEGY_VERSION) and the shared final
decision logic from signal_status — NOT from stock_bot_1h, so there is no
circular import. stock_bot_1h re-exports every name here, so existing call
sites and external importers keep working unchanged.

Behavior-preserving move: the only change vs the in-bot originals is dropping a
dead, unreachable duplicate ``return filename`` at the end of
append_signal_journal (no behavior impact).
"""
import csv
import datetime
import json
import os

import bot_config
from bot_config import STRATEGY_VERSION
import signal_status as signal_status_mod


_BAR_INTERVAL = datetime.timedelta(hours=1)

# Journal/closed-trades metadata columns carried from signal time. Kept as a
# named list so the journal writer, exporter join, and analytics stay in sync.
_SETUP_METADATA_JOURNAL_FIELDS = [
    "setup_type", "signal_reason", "trend_regime", "price_vs_ema50",
    "rsi_state", "atr_regime", "session_bucket", "data_source",
    "signal_bar_time", "signal_bar_close_time",
]

# Full signals CSV schema (schema owner = this module). New files get every
# column; pre-existing files keep their own header (history preserved, never
# rewritten) and only their existing columns are written - the corrected final
# `status` lands in the column they already have. Mirrors the execution-journal
# "downstream writers read the file's actual header" convention.
SIGNAL_JOURNAL_FIELDS = [
    "timestamp", "symbol", "strategy_version", "status", "direction",
    "current_price", "ema50", "ema200", "rsi", "atr",
    "indicative_entry", "stop_loss", "take_profit", "position_size", "setup_rank",
    # ---- status-consistency columns ----
    "preview_signal_status", "final_execution_status", "block_reason",
    "pending_exists", "pending_key",
]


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


def _metadata_journal_kwargs(metadata):
    """Project a setup-metadata dict onto the journal column kwargs."""
    metadata = metadata or {}
    return {k: metadata.get(k, "") for k in _SETUP_METADATA_JOURNAL_FIELDS}


def save_latest_signal_json(symbol, setup, *, signal_status=None,
                            execution_status=None, block_reason="",
                            pending_exists=False, watch_only=False):
    """Write latest_signal_<symbol>.json reflecting the REAL final decision.

    `execution_status` is the honest outcome (see signal_status.py). The
    top-level `status` field mirrors it so existing consumers see the truth,
    and `signal_status` / `execution_status` / `block_reason` are recorded
    explicitly.

    Hard guarantee: a QUEUED/SUBMITTED status is NEVER written unless a real
    pending order backs it (`pending_exists`) or an order was submitted
    (execution_status==SUBMITTED). If a queued status arrives without that
    backing it is downgraded to BLOCKED_OTHER so the file can never falsely
    claim a pending order exists.

    Every file carries the mandatory consistency fields (timestamp, symbol,
    signal_status, setup_rank, execution_status, block_reason, config_mode,
    go_live, b_tier_trade_enabled, is_stale) so a reader never has to guess and
    a stale/partial file fails closed. `watch_only` (a config watch-list
    symbol) forces execution_status to WATCH_ONLY_BLOCKED while still showing
    the BUY/SELL signal_status — a signal alone never implies an executable
    trade.
    """
    filename = f"latest_signal_{symbol}_{STRATEGY_VERSION.lower()}.json"
    timestamp = datetime.datetime.now().isoformat(timespec="seconds")

    # Shared finalizer (same one signals CSV uses) -> the two artifacts agree
    # and neither can claim QUEUED without a real backing pending order.
    eff_status, block_reason = signal_status_mod.finalize_status(
        execution_status, pending_exists=pending_exists,
        setup_present=setup is not None, block_reason=block_reason,
    )

    # Watch-only symbols are evaluated/logged but NEVER entered: make the
    # execution_status say so (never an executable status for a watch symbol).
    if watch_only and eff_status not in signal_status_mod.EXECUTABLE_STATUSES:
        eff_status = signal_status_mod.WATCH_ONLY_BLOCKED
        block_reason = block_reason or "watch-only symbol (config); evaluated/logged, never entered"

    # Fail closed if the just-written timestamp is somehow bad. The live writer
    # always stamps "now" (fresh), so this is defensive; READERS re-check
    # staleness against current time via resolve_latest_signal_status.
    is_stale = signal_status_mod.signal_timestamp_is_stale(timestamp)
    if is_stale:
        eff_status = signal_status_mod.STALE_UNKNOWN_BLOCKED
        block_reason = block_reason or "stale/unknown signal timestamp"

    payload = {
        "strategy_version": STRATEGY_VERSION,
        "symbol": symbol,
        "timestamp": timestamp,
        "status": eff_status,
        "signal_status": signal_status if signal_status is not None else ("NO_SETUP" if setup is None else ""),
        "execution_status": eff_status,
        "block_reason": block_reason or "",
        "setup_rank": (setup.get("setup_rank", "") if setup is not None else ""),
        # ---- mandatory report/signal-consistency fields (read live so the
        # file states the policy that applied at write time) ----
        "config_mode": bot_config.TRADING_MODE,
        "go_live": bool(bot_config.GO_LIVE),
        "b_tier_trade_enabled": bool(bot_config.B_TIER_TRADE_ENABLED),
        "is_stale": bool(is_stale),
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
        })
    with open(filename, "w") as f:
        json.dump(payload, f, indent=2)
    return filename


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
