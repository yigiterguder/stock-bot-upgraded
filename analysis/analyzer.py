"""Performance analyzer.

Pure aggregation over a list of Trade objects. No randomness, no I/O beyond
optional JSON dump. Output is a plain dict so it's easy to diff between runs.

The analyzer is deliberately conservative:
  - skips bucket reports with fewer than MIN_BUCKET_TRADES samples
  - reports counts alongside every metric so noisy buckets are visible
  - never returns a "verdict" — only numbers. Verdicts live in suggestion_engine.
"""
from __future__ import annotations

import json
import math
import statistics
from collections import defaultdict
from typing import Dict, Iterable, List, Optional

from .trade_loader import Rejection, Trade


MIN_BUCKET_TRADES = 10  # bucket-level breakdown is suppressed below this


def analyze(
    trades: List[Trade],
    rejections: Optional[List[Rejection]] = None,
    execution_events: Optional[List[dict]] = None,
    rank: Optional[str] = None,
) -> dict:
    """Aggregate trades, rejections and execution-safety events.

    `execution_events` is the raw list returned by
    `trade_loader.load_execution_events`. Passing None or [] yields a
    zeroed `execution_safety` block but otherwise keeps the report
    backward compatible.

    `rank` scopes OVERALL and the breakdowns to one setup tier (e.g.
    "A") and adds a per-tier lifecycle summary under the `tier` key.
    The tier summaries (`b_tier`, `tier`) are always computed from the
    full trade set so B-tier signal/execution tracking stays correct
    even when OVERALL is scoped to A.
    """
    rejections = rejections or []
    execution_events = execution_events or []

    rank = rank.upper() if rank else None
    scoped = (
        [t for t in trades if (t.setup_rank or "").upper() == rank]
        if rank else trades
    )

    overall = _metrics(scoped)

    by_symbol = _bucket(scoped, key=lambda t: t.symbol)
    by_rank = _bucket(scoped, key=lambda t: t.setup_rank or "?")
    by_direction = _bucket(scoped, key=lambda t: t.direction)
    by_hour = _bucket(scoped, key=lambda t: t.hour_bucket)
    by_atr = _bucket(scoped, key=lambda t: _atr_regime(t, scoped))
    by_exit_reason = _bucket(scoped, key=lambda t: t.exit_reason or "unknown")

    rejection_counts = _count_rejections(rejections)
    execution_safety = _summarize_execution_safety(execution_events)
    # A-tier and B-tier blocks are always computed from the full trade set
    # (never the --rank-scoped subset) so each tier's signal/execution
    # tracking stays correct regardless of how OVERALL is scoped. A is the
    # actively-traded tier under validation; B is watched-but-disabled.
    a_tier = _summarize_tier(trades, execution_events, "A")
    b_tier = _summarize_tier(trades, execution_events, "B")

    result = {
        "overall": overall,
        "breakdowns": {
            "by_symbol": by_symbol,
            "by_setup_rank": by_rank,
            "by_direction": by_direction,
            "by_hour": by_hour,
            "by_atr_regime": by_atr,
            "by_exit_reason": by_exit_reason,
        },
        "rejections": rejection_counts,
        "execution_safety": execution_safety,
        "a_tier": a_tier,
        "b_tier": b_tier,
        "config": {
            "min_bucket_trades": MIN_BUCKET_TRADES,
        },
    }

    # Any other explicitly-scoped tier (not A or B, which already have
    # dedicated blocks) gets a generic lifecycle block under `tier`.
    if rank and rank not in ("A", "B"):
        result["tier"] = _summarize_tier(trades, execution_events, rank)

    return result


def _summarize_tier(
    trades: List[Trade],
    execution_events: List[dict],
    rank: str,
) -> dict:
    """Report one setup tier's signal volume separately from its executed
    trades.

    Signal count is sourced from the execution journal so it stays
    correct even after a tier's execution is disabled — blocked signals
    are written as ORDER_BLOCKED rows carrying `setup_rank`. Executed
    trades are sourced from closed_trades.csv (the only place a fill is
    recorded), so `signal_count` (full journal) and `executed_count`
    (possibly date/rank-filtered trade list) intentionally need not match.
    """
    rank = rank.upper()
    legacy_reason = f"setup_rank={rank.lower()}"

    tier_trades = [t for t in trades if (t.setup_rank or "").upper() == rank]
    trade_metrics = _metrics(tier_trades)
    closed_coids = {t.client_order_id for t in tier_trades if t.client_order_id}

    signal_count = 0
    blocked_count = 0
    blocked_disabled_count = 0
    queued_event_count = 0
    submitted_coids: set = set()
    terminal_no_fill_coids: set = set()
    for e in execution_events:
        erank = (e.get("setup_rank") or "").upper()
        if not erank:
            # Backward-compat: pre-schema PENDING_QUEUED rows recorded the
            # tier as "reason=setup_rank=<rank>" before a dedicated column
            # existed. Read those rows so historical signal counts stay
            # accurate without backfilling the CSV.
            if (e.get("reason") or "").strip().lower() == legacy_reason:
                erank = rank
        if erank != rank:
            continue
        etype = (e.get("event_type") or "").upper()
        status = (e.get("status") or "").lower()
        coid = (e.get("client_order_id") or "").strip()
        if etype == "PENDING_QUEUED":
            signal_count += 1
            queued_event_count += 1
        elif etype == "ORDER_BLOCKED":
            signal_count += 1
            blocked_count += 1
            if status == "rejected_b_tier_disabled":
                blocked_disabled_count += 1
        elif etype == "ORDER_SUBMITTED" and coid:
            submitted_coids.add(coid)
        elif etype == "ORDER_TERMINAL_NO_FILL" and coid:
            terminal_no_fill_coids.add(coid)

    # Lifecycle is reconciled by client_order_id: a submitted order that is
    # neither in closed_trades.csv nor a terminal no-fill is still in flight
    # (filled-and-holding or awaiting fill). PENDING_QUEUED rows carry no
    # order id, so `queued_event_count` counts signal-intent events (incl.
    # retries), NOT a clean queued-but-unsubmitted trade count.
    open_coids = submitted_coids - closed_coids - terminal_no_fill_coids

    return {
        "rank": rank,
        "signal_count": signal_count,
        "blocked_count": blocked_count,
        "blocked_disabled_count": blocked_disabled_count,
        "queued_event_count": queued_event_count,
        "submitted_count": len(submitted_coids),
        "closed_count": trade_metrics["trade_count"],
        "open_count": len(open_coids),
        "terminal_no_fill_count": len(terminal_no_fill_coids),
        "executed_count": trade_metrics["trade_count"],
        "win_count": trade_metrics["win_count"],
        "loss_count": trade_metrics["loss_count"],
        "win_rate": trade_metrics["win_rate"],
        "expectancy_r": trade_metrics["expectancy_r"],
        "net_pnl": trade_metrics["net_pnl"],
        "max_drawdown": trade_metrics["max_drawdown"],
    }


def write_report(report: dict, out_path: str) -> None:
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, sort_keys=True, default=str)


# ---- core metrics -----------------------------------------------------

def _metrics(trades: List[Trade]) -> dict:
    n = len(trades)
    if n == 0:
        return _empty_metrics()

    rs = [t.r_multiple for t in trades if t.r_multiple is not None]
    pnls = [t.realized_pnl for t in trades]

    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    win_count = len(wins)
    loss_count = len(losses)
    decided = win_count + loss_count

    win_rate = (win_count / decided) if decided > 0 else 0.0
    expectancy_r = statistics.fmean(rs) if rs else 0.0
    median_r = statistics.median(rs) if rs else 0.0
    stdev_r = statistics.pstdev(rs) if len(rs) > 1 else 0.0

    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    if gross_loss > 0:
        profit_factor = gross_win / gross_loss
    else:
        profit_factor = math.inf if gross_win > 0 else 0.0

    max_dd = _max_drawdown([t.realized_pnl for t in _sorted_by_close(trades)])

    return {
        "trade_count": n,
        "win_count": win_count,
        "loss_count": loss_count,
        "win_rate": round(win_rate, 4),
        "expectancy_r": round(expectancy_r, 4),
        "median_r": round(median_r, 4),
        "stdev_r": round(stdev_r, 4),
        "profit_factor": _round_or_inf(profit_factor, 4),
        "gross_win": round(gross_win, 2),
        "gross_loss": round(gross_loss, 2),
        "net_pnl": round(gross_win - gross_loss, 2),
        "max_drawdown": round(max_dd, 2),
    }


def _bucket(trades: List[Trade], key) -> Dict[str, dict]:
    buckets: Dict[str, List[Trade]] = defaultdict(list)
    for t in trades:
        buckets[str(key(t))].append(t)

    out: Dict[str, dict] = {}
    for k, ts in sorted(buckets.items()):
        m = _metrics(ts)
        # Suppress noisy buckets but always report count.
        if m["trade_count"] < MIN_BUCKET_TRADES:
            out[k] = {
                "trade_count": m["trade_count"],
                "note": f"insufficient_samples (<{MIN_BUCKET_TRADES})",
            }
        else:
            out[k] = m
    return out


_TRACKED_EVENT_TYPES = (
    "ORDER_SUBMITTED",
    "ORDER_BLOCKED",
    "PENDING_QUEUED",
    "STOP_ATTACHED",
    "STOP_ATTACH_FAILED",
    "STOP_ATTACH_DEFERRED",
    "STOP_ATTACHED_PARTIAL_OR_TIMEOUT",
    "SAFETY_RECOVERY",
    "EMERGENCY_FLATTEN_AFTER_STOP_FAIL",
    "ORDER_TERMINAL_NO_FILL",
)


def _summarize_execution_safety(events: List[dict]) -> dict:
    """Roll a flat list of execution-journal events into a small report.

    Counts are kept simple and explicit rather than computed via dynamic
    keys, because suggestion_engine.py reads named fields. New event
    types should be added to `_TRACKED_EVENT_TYPES` AND surfaced here as
    a named count if they need a dedicated rule.
    """
    by_event_type: Dict[str, int] = defaultdict(int)
    by_symbol_event: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    by_reason: Dict[str, int] = defaultdict(int)

    total = 0
    for e in events:
        etype = (e.get("event_type") or "").upper()
        if not etype:
            continue
        total += 1
        by_event_type[etype] += 1

        sym = (e.get("symbol") or "").upper()
        if sym:
            by_symbol_event[sym][etype] += 1

        reason = (e.get("reason") or "").strip()
        if reason:
            by_reason[reason] += 1

    by_symbol_out: Dict[str, Dict[str, int]] = {
        sym: dict(sorted(per.items(), key=lambda kv: -kv[1]))
        for sym, per in sorted(by_symbol_event.items())
    }

    return {
        "total_events": total,
        "by_event_type": dict(sorted(by_event_type.items(), key=lambda kv: -kv[1])),
        "by_symbol": by_symbol_out,
        "by_reason": dict(sorted(by_reason.items(), key=lambda kv: -kv[1])),
        "stop_attached_count": by_event_type.get("STOP_ATTACHED", 0),
        "stop_attach_failed_count": by_event_type.get("STOP_ATTACH_FAILED", 0),
        "stop_attach_deferred_count": by_event_type.get("STOP_ATTACH_DEFERRED", 0),
        "stop_attached_partial_or_timeout_count": by_event_type.get(
            "STOP_ATTACHED_PARTIAL_OR_TIMEOUT", 0
        ),
        "safety_recovery_count": by_event_type.get("SAFETY_RECOVERY", 0),
        "emergency_flatten_count": by_event_type.get(
            "EMERGENCY_FLATTEN_AFTER_STOP_FAIL", 0
        ),
        "order_submitted_count": by_event_type.get("ORDER_SUBMITTED", 0),
        "order_blocked_count": by_event_type.get("ORDER_BLOCKED", 0),
        "pending_queued_count": by_event_type.get("PENDING_QUEUED", 0),
        "terminal_no_fill_count": by_event_type.get("ORDER_TERMINAL_NO_FILL", 0),
    }


def _count_rejections(rejs: List[Rejection]) -> dict:
    by_reason: Dict[str, int] = defaultdict(int)
    by_status: Dict[str, int] = defaultdict(int)
    by_symbol: Dict[str, int] = defaultdict(int)
    for r in rejs:
        if r.reason:
            by_reason[r.reason] += 1
        if r.status:
            by_status[r.status] += 1
        if r.symbol:
            by_symbol[r.symbol] += 1
    return {
        "total": len(rejs),
        "by_reason": dict(sorted(by_reason.items(), key=lambda kv: -kv[1])),
        "by_status": dict(sorted(by_status.items(), key=lambda kv: -kv[1])),
        "by_symbol": dict(sorted(by_symbol.items(), key=lambda kv: -kv[1])),
    }


# ---- helpers ----------------------------------------------------------

def _empty_metrics() -> dict:
    return {
        "trade_count": 0,
        "win_count": 0,
        "loss_count": 0,
        "win_rate": 0.0,
        "expectancy_r": 0.0,
        "median_r": 0.0,
        "stdev_r": 0.0,
        "profit_factor": 0.0,
        "gross_win": 0.0,
        "gross_loss": 0.0,
        "net_pnl": 0.0,
        "max_drawdown": 0.0,
    }


def _sorted_by_close(trades: List[Trade]) -> List[Trade]:
    return sorted(
        trades,
        key=lambda t: t.closed_dt or t.opened_dt or _MIN_DT,
    )


def _atr_regime(t: Trade, all_trades: List[Trade]) -> str:
    """Bucket each trade by ATR tercile relative to the dataset.

    Distinguishes legacy rows that never had `atr_at_signal` recorded
    (`no_atr`) from trades that have ATR but are still waiting on enough
    post-instrumentation samples for tercile math (`atr_pending`).
    """
    if t.atr_at_signal is None:
        return "no_atr"
    atrs = [x.atr_at_signal for x in all_trades if x.atr_at_signal is not None]
    if len(atrs) < 3:
        return "atr_pending"
    atrs_sorted = sorted(atrs)
    lo = atrs_sorted[len(atrs_sorted) // 3]
    hi = atrs_sorted[(2 * len(atrs_sorted)) // 3]
    if t.atr_at_signal <= lo:
        return "low_vol"
    if t.atr_at_signal >= hi:
        return "high_vol"
    return "mid_vol"


def _max_drawdown(pnl_sequence: List[float]) -> float:
    """Peak-to-trough drawdown of cumulative PnL."""
    if not pnl_sequence:
        return 0.0
    peak = 0.0
    cum = 0.0
    max_dd = 0.0
    for p in pnl_sequence:
        cum += p
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > max_dd:
            max_dd = dd
    return max_dd


def _round_or_inf(v, ndigits):
    if v == math.inf:
        return "inf"
    return round(v, ndigits)


import datetime as _dt
_MIN_DT = _dt.datetime.min.replace(tzinfo=_dt.timezone.utc)
