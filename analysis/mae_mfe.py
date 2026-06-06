"""MAE / MFE (Maximum Adverse / Favorable Excursion) analysis for closed trades.

Pure functions over (Trade, candles). No file or network I/O here — the caller
supplies the OHLC bars that overlap the trade's holding window, so the math is
fully unit-testable. Excursions are expressed in **R** (initial-risk units),
the same denominator the rest of the system uses, so they are comparable to
expectancy_r.

Definitions (long; mirror-image for short):
    risk_per_unit = entry - sl                       (price distance of 1R)
    favorable(bar) = bar.high - entry                (best unrealized move)
    adverse(bar)   = entry - bar.low                 (worst unrealized move)
    MFE_R = max(favorable) / risk_per_unit
    MAE_R = max(adverse)   / risk_per_unit

These diagnose *why* an edge is or isn't there:
    - never_positive          : price basically never moved our way (bad entries)
    - gave_back_winner        : reached >=1R favorable then exited a loss
                                 (stop too far / no break-even / TP unreachable)
    - tp_unreachable          : reached >=1.5R but never hit TP (TP too far)
    - stopped_with_no_room    : adverse >=1R quickly then stopped (stop too tight
                                 OR entry too late into the move)
"""
from __future__ import annotations

import datetime
from typing import List, Optional


def _bar_dt(bar) -> Optional[datetime.datetime]:
    for key in ("date", "timestamp", "t", "time"):
        v = bar.get(key) if isinstance(bar, dict) else None
        if v is None:
            continue
        if isinstance(v, datetime.datetime):
            return v if v.tzinfo else v.replace(tzinfo=datetime.timezone.utc)
        try:
            dt = datetime.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)
        except (ValueError, TypeError):
            continue
    return None


def _bar_val(bar, *keys) -> Optional[float]:
    for k in keys:
        if isinstance(bar, dict) and bar.get(k) not in (None, ""):
            try:
                return float(bar[k])
            except (TypeError, ValueError):
                return None
    return None


def bars_in_window(candles, opened_dt, closed_dt) -> List[dict]:
    """Bars whose timestamp is within [opened_dt, closed_dt]. When timestamps
    are missing the bar is skipped (we never guess the holding window)."""
    if opened_dt is None or closed_dt is None:
        return []
    out = []
    for b in candles or []:
        dt = _bar_dt(b)
        if dt is None:
            continue
        if opened_dt <= dt <= closed_dt:
            out.append(b)
    return out


def compute_trade_mae_mfe(trade, candles) -> Optional[dict]:
    """Return the MAE/MFE bundle for one trade, or None when it cannot be
    computed honestly (missing SL, non-positive risk, or no overlapping bars).
    Never fabricates an excursion from absent data."""
    if trade.sl_price is None or trade.direction not in ("BUY", "SELL"):
        return None
    entry = trade.entry_price
    if trade.direction == "BUY":
        risk_per_unit = entry - trade.sl_price
    else:
        risk_per_unit = trade.sl_price - entry
    if not (risk_per_unit > 0):
        return None

    window = bars_in_window(candles, trade.opened_dt, trade.closed_dt)
    if not window:
        return None

    best_fav = 0.0   # price distance, >= 0
    worst_adv = 0.0
    fav_price = entry
    adv_price = entry
    t_mfe = None
    t_mae = None
    for b in window:
        hi = _bar_val(b, "high", "h")
        lo = _bar_val(b, "low", "l")
        if hi is None or lo is None:
            continue
        if trade.direction == "BUY":
            fav = hi - entry
            adv = entry - lo
            fav_p, adv_p = hi, lo
        else:
            fav = entry - lo
            adv = hi - entry
            fav_p, adv_p = lo, hi
        if fav > best_fav:
            best_fav, fav_price, t_mfe = fav, fav_p, _bar_dt(b)
        if adv > worst_adv:
            worst_adv, adv_price, t_mae = adv, adv_p, _bar_dt(b)

    mfe_r = best_fav / risk_per_unit
    mae_r = worst_adv / risk_per_unit
    opened = trade.opened_dt
    closed = trade.closed_dt

    def _hours(a, b):
        if a is None or b is None:
            return None
        return round((a - b).total_seconds() / 3600.0, 4)

    return {
        "symbol": trade.symbol,
        "direction": trade.direction,
        "setup_rank": trade.setup_rank,
        "exit_reason": trade.exit_reason,
        "r_multiple": trade.r_multiple,
        "mae_r": round(mae_r, 6),
        "mfe_r": round(mfe_r, 6),
        "max_favorable_price": round(fav_price, 6),
        "max_adverse_price": round(adv_price, 6),
        "reached_0_5r": mfe_r >= 0.5,
        "reached_1r": mfe_r >= 1.0,
        "reached_1_5r": mfe_r >= 1.5,
        "reached_2r": mfe_r >= 2.0,
        "time_to_mfe_h": _hours(t_mfe, opened),
        "time_to_mae_h": _hours(t_mae, opened),
        "time_in_trade_h": _hours(closed, opened),
        "bars_in_window": len(window),
    }


def classify_excursion(res: dict) -> List[str]:
    """Heuristic diagnostic tags for one trade's excursion bundle."""
    tags = []
    r = res.get("r_multiple")
    is_loss = isinstance(r, (int, float)) and r <= 0
    if res["mfe_r"] < 0.1:
        tags.append("never_positive")
    if res["reached_1r"] and is_loss:
        tags.append("gave_back_winner")
    if res["reached_1_5r"] and res["exit_reason"] != "take_profit":
        tags.append("tp_unreachable")
    if res["mae_r"] >= 1.0 and res["exit_reason"] == "stop_loss" and res["mfe_r"] < 0.5:
        tags.append("stopped_with_no_room")
    return tags


def summarize(trades, candles_by_symbol) -> dict:
    """Aggregate MAE/MFE across closed trades for reporting.

    `candles_by_symbol` maps SYMBOL -> list of OHLC bars. Trades whose bundle
    cannot be computed are counted in `uncomputable` (never silently dropped)."""
    rows = []
    uncomputable = 0
    for t in trades:
        res = compute_trade_mae_mfe(t, candles_by_symbol.get(t.symbol, []))
        if res is None:
            uncomputable += 1
            continue
        res["tags"] = classify_excursion(res)
        rows.append(res)

    n = len(rows)

    def _avg(key):
        return round(sum(x[key] for x in rows) / n, 6) if n else None

    def _share(key):
        return round(sum(1 for x in rows if x[key]) / n, 6) if n else None

    tag_counts: dict = {}
    for x in rows:
        for tg in x["tags"]:
            tag_counts[tg] = tag_counts.get(tg, 0) + 1

    return {
        "computed": n,
        "uncomputable": uncomputable,
        "avg_mae_r": _avg("mae_r"),
        "avg_mfe_r": _avg("mfe_r"),
        "share_reached_0_5r": _share("reached_0_5r"),
        "share_reached_1r": _share("reached_1r"),
        "share_reached_1_5r": _share("reached_1_5r"),
        "share_reached_2r": _share("reached_2r"),
        "avg_time_to_mfe_h": _avg("time_to_mfe_h") if n and all(x["time_to_mfe_h"] is not None for x in rows) else None,
        "avg_time_in_trade_h": _avg("time_in_trade_h") if n and all(x["time_in_trade_h"] is not None for x in rows) else None,
        "diagnosis_counts": tag_counts,
        "rows": rows,
    }
