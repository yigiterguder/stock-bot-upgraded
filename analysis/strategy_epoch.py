"""Current-strategy-epoch readiness scope (additive, fail-closed).

The project keeps three DISTINCT reporting scopes, widest first:

    1. full_history          every closed trade ever recorded
    2. canonical_history     trades with an honest R (canonical_since)
    3. current_strategy_epoch  trades opened under the CURRENT strategy

Scopes 1 and 2 remain diagnostic history views and are untouched by this
module. Scope 3 is what the authoritative live gate must judge, because a
readiness statistic only describes the strategy that produced it.

WHY A SEPARATE CONCEPT FROM canonical_since
    canonical_since answers "does this old trade have a trustworthy R?" - a
    DATA-QUALITY question. The strategy epoch answers "was this trade produced
    by the strategy we are running now?" - an IDENTITY question. Enabling
    B-tier execution changed the traded strategy, so the combined A+B sample
    restarts at zero even though those older trades remain perfectly valid
    history. Conflating the two would silently credit the new strategy with a
    previous configuration's results.

EPOCH MEMBERSHIP - FAIL CLOSED
    A trade belongs to the current epoch only when BOTH hold:

        trade.strategy_epoch_id == the configured epoch id   (exact match)
        trade opened_at >= strategy_epoch_since_utc

    Membership is fixed by the OPEN. A trade opened before activation can never
    join the epoch by closing after it. A trade opened after activation but
    carrying a missing, blank or different epoch id is EXCLUDED - never
    assumed to belong. An unparseable opened_at is excluded rather than
    guessed.

THE 100-TRADE GATE
    The target counts R-ELIGIBLE closed trades. A current-epoch trade with a
    missing or non-finite R still appears in ``trades`` (it is real) but does
    not advance ``r_eligible_trades``, so a broken R can never buy progress
    toward going live.

UNKNOWN SETUP RANK
    A current-epoch trade whose rank is neither A nor B is counted separately,
    never folded into A or B, and raises a data-quality failure. The combined
    gate is defined over A+B; an unclassifiable trade means the sample is not
    the sample we think it is.

ZERO-SAMPLE SEMANTICS
    With no trades, statistics that are mathematically undefined are ``None``
    (rendered UNKNOWN), never fabricated as 0.0: expectancy_r, profit_factor,
    win_rate and max_drawdown_pct. Only ``max_consecutive_losses`` is 0, which
    is the well-defined length of the longest losing run in an empty sequence.

This module computes and reports. It never writes a file, never decides to go
live, and never relaxes a gate.
"""

from __future__ import annotations

import datetime
from typing import List, Optional

A_RANK = "A"
B_RANK = "B"
UNKNOWN_RANK = "UNKNOWN"

# The combined strategy is defined over these ranks.
DEFAULT_ALLOWED_RANKS = (A_RANK, B_RANK)

# Sub-groups below this are descriptive only - never an edge claim.
INSUFFICIENT_SAMPLE_BELOW = 10


def _parse_dt(value) -> Optional[datetime.datetime]:
    if isinstance(value, datetime.datetime):
        return value if value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        out = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return out if out.tzinfo else out.replace(tzinfo=datetime.timezone.utc)


def _field(trade, name):
    """Read a field from a Trade dataclass or a raw CSV row dict."""
    if isinstance(trade, dict):
        return trade.get(name)
    value = getattr(trade, name, None)
    if value is None and hasattr(trade, "raw"):
        raw = getattr(trade, "raw") or {}
        if isinstance(raw, dict):
            return raw.get(name)
    return value


def _finite(value) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if out != out or out in (float("inf"), float("-inf")):
        return None
    return out


def trade_epoch_id(trade) -> str:
    return str(_field(trade, "strategy_epoch_id") or "").strip()


def trade_rank(trade) -> str:
    rank = str(_field(trade, "setup_rank") or "").strip().upper()
    return rank if rank in (A_RANK, B_RANK) else UNKNOWN_RANK


def trade_opened_at(trade) -> Optional[datetime.datetime]:
    for name in ("opened_dt", "opened_at"):
        value = _field(trade, name)
        parsed = _parse_dt(value)
        if parsed is not None:
            return parsed
    return None


def trade_r(trade) -> Optional[float]:
    for name in ("r_multiple", "realized_r"):
        value = _field(trade, name)
        if callable(value):
            try:
                value = value()
            except Exception:
                value = None
        out = _finite(value)
        if out is not None:
            return out
    return None


def trade_pnl(trade) -> Optional[float]:
    return _finite(_field(trade, "realized_pnl"))


def is_current_epoch(trade, epoch_id: str,
                     epoch_since: Optional[datetime.datetime]) -> bool:
    """Fail-closed epoch membership, decided by the OPEN.

    Requires an exact epoch-id match AND an opened_at at/after activation. A
    blank configured epoch id matches nothing, so an unconfigured epoch yields
    an empty sample instead of absorbing history.
    """
    wanted = str(epoch_id or "").strip()
    if not wanted:
        return False
    if trade_epoch_id(trade) != wanted:
        return False
    opened = trade_opened_at(trade)
    if opened is None:
        return False                      # unparseable open -> excluded
    if epoch_since is not None and opened < epoch_since:
        return False                      # stamped but opened too early
    return True


def select_current_epoch(trades, epoch_id: str, epoch_since=None) -> List:
    since = _parse_dt(epoch_since)
    return [t for t in trades if is_current_epoch(t, epoch_id, since)]


def _profit_factor(rs: List[float]) -> Optional[float]:
    gross_win = sum(r for r in rs if r > 0)
    gross_loss = -sum(r for r in rs if r < 0)
    if gross_loss <= 0:
        return None                       # undefined without a loss
    return round(gross_win / gross_loss, 6)


def _max_drawdown_pct(trades, start_equity: float) -> Optional[float]:
    pnls = [p for p in (trade_pnl(t) for t in trades) if p is not None]
    if not pnls or start_equity <= 0:
        return None                       # undefined on an empty series
    equity = peak = float(start_equity)
    worst = 0.0
    for pnl in pnls:
        equity += pnl
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, (peak - equity) / peak * 100.0)
    return round(worst, 6)


def _max_consecutive_losses(trades) -> int:
    """Longest losing run. 0 on an empty sequence is well defined."""
    worst = run = 0
    for t in trades:
        pnl = trade_pnl(t)
        if pnl is not None and pnl < 0:
            run += 1
            worst = max(worst, run)
        else:
            run = 0
    return worst


def _group_metrics(trades, start_equity: float) -> dict:
    rs = [r for r in (trade_r(t) for t in trades) if r is not None]
    pnls = [p for p in (trade_pnl(t) for t in trades) if p is not None]
    wins = [p for p in pnls if p > 0]
    return {
        "trades": len(trades),
        "r_eligible_trades": len(rs),
        # Undefined without a sample -> None, never a fabricated 0.0.
        "expectancy_r": round(sum(rs) / len(rs), 6) if rs else None,
        "profit_factor": _profit_factor(rs),
        "win_rate": round(len(wins) / len(pnls), 6) if pnls else None,
        "max_drawdown_pct": _max_drawdown_pct(trades, start_equity),
        "max_consecutive_losses": _max_consecutive_losses(trades),
        "insufficient_sample": len(trades) < INSUFFICIENT_SAMPLE_BELOW,
    }


def _gate_metrics(trades, start_equity: float) -> dict:
    """One metric bundle in the EXACT shape live_gates expects.

    live_gates.evaluate_symbol_readiness / evaluate_setup_rank_readiness read
    trades / expectancy_r / profit_factor / win_rate / max_drawdown_pct /
    max_consecutive_losses and fail closed on anything non-numeric. Undefined
    statistics therefore stay None here (never a fabricated 0.0) so an empty or
    tiny epoch sub-sample can never satisfy a gate.
    """
    m = _group_metrics(trades, start_equity)
    return {
        "trades": m["trades"],
        "r_eligible_trades": m["r_eligible_trades"],
        "expectancy_r": m["expectancy_r"],
        "profit_factor": m["profit_factor"],
        "win_rate": m["win_rate"],
        "max_drawdown_pct": m["max_drawdown_pct"],
        "max_consecutive_losses": m["max_consecutive_losses"],
    }


def compute_per_symbol(trades, start_equity: float = 10000.0) -> dict:
    """Per-symbol gate bundles over the CURRENT-EPOCH trades only."""
    out: dict = {}
    for sym in sorted({str(_field(t, "symbol") or "").upper()
                       for t in trades if _field(t, "symbol")}):
        out[sym] = _gate_metrics(
            [t for t in trades
             if str(_field(t, "symbol") or "").upper() == sym], start_equity)
    return out


def compute_per_rank(trades, start_equity: float = 10000.0) -> dict:
    """Per-setup-rank gate bundles over the CURRENT-EPOCH trades only.

    Keys mirror live_readiness.compute_per_rank ('A' / 'B' / 'UNSPEC') so the
    extended gate reads the same structure in either scope. An epoch trade with
    an unrecognized rank lands in UNSPEC and is ALSO reported as a data-quality
    failure - it is never folded into A or B.
    """
    out: dict = {}
    for t in trades:
        rank = trade_rank(t)
        out.setdefault("UNSPEC" if rank == UNKNOWN_RANK else rank, []).append(t)
    return {rk: _gate_metrics(members, start_equity)
            for rk, members in sorted(out.items())}


def compute_epoch_readiness(trades, *, epoch_id: str, epoch_since=None,
                            target_r_eligible_trades: int = 100,
                            allowed_ranks=DEFAULT_ALLOWED_RANKS,
                            start_equity: float = 10000.0,
                            now: Optional[datetime.datetime] = None) -> dict:
    """Readiness payload for the CURRENT strategy epoch only.

    ``trades`` may be Trade dataclasses or raw closed_trades.csv row dicts.
    Nothing here writes a file or decides to go live.
    """
    since = _parse_dt(epoch_since)
    selected = select_current_epoch(trades, epoch_id, since)

    by_rank = {A_RANK: [], B_RANK: [], UNKNOWN_RANK: []}
    for t in selected:
        by_rank[trade_rank(t)].append(t)

    overall = _group_metrics(selected, start_equity)
    a_metrics = _group_metrics(by_rank[A_RANK], start_equity)
    b_metrics = _group_metrics(by_rank[B_RANK], start_equity)

    r_eligible = overall["r_eligible_trades"]
    remaining = max(0, int(target_r_eligible_trades) - r_eligible)

    unknown_rank = by_rank[UNKNOWN_RANK]
    data_quality_failures = []
    if unknown_rank:
        # Fail closed: an unclassifiable trade means the A+B sample is not the
        # sample the gate believes it is.
        data_quality_failures.append(
            "current_epoch.unknown_setup_rank: %d trade(s) carry a rank that "
            "is neither A nor B; they are excluded from the A+B readiness "
            "sample and must be classified" % len(unknown_rank))
    missing_r = overall["trades"] - r_eligible
    if missing_r > 0:
        data_quality_failures.append(
            "current_epoch.r_ineligible: %d current-epoch trade(s) have no "
            "finite R and do not count toward the %d-trade gate"
            % (missing_r, target_r_eligible_trades))

    return {
        "scope": "current_strategy_epoch",
        "strategy_epoch_id": str(epoch_id or ""),
        "strategy_epoch_since_utc": since.isoformat() if since else None,
        "target_r_eligible_trades": int(target_r_eligible_trades),
        "allowed_setup_ranks": list(allowed_ranks),

        "trades": overall["trades"],
        "r_eligible_trades": r_eligible,
        "remaining_r_eligible_trades": remaining,

        "a_trades": a_metrics["trades"],
        "a_r_eligible_trades": a_metrics["r_eligible_trades"],
        "b_trades": b_metrics["trades"],
        "b_r_eligible_trades": b_metrics["r_eligible_trades"],
        "unknown_rank_trades": len(unknown_rank),

        "expectancy_r": overall["expectancy_r"],
        "a_expectancy_r": a_metrics["expectancy_r"],
        "b_expectancy_r": b_metrics["expectancy_r"],

        "profit_factor": overall["profit_factor"],
        "a_profit_factor": a_metrics["profit_factor"],
        "b_profit_factor": b_metrics["profit_factor"],

        "win_rate": overall["win_rate"],
        "a_win_rate": a_metrics["win_rate"],
        "b_win_rate": b_metrics["win_rate"],

        "max_drawdown_pct": overall["max_drawdown_pct"],
        "max_consecutive_losses": overall["max_consecutive_losses"],

        # Gate-shaped sub-scopes over the EPOCH sample only. Present so the
        # authoritative gate never has to reach back into a canonical-scope
        # structure for per-symbol / per-rank evidence (no mixed scopes).
        "per_symbol": compute_per_symbol(selected, start_equity),
        "per_rank": compute_per_rank(selected, start_equity),

        "a_insufficient_sample": a_metrics["insufficient_sample"],
        "b_insufficient_sample": b_metrics["insufficient_sample"],
        "insufficient_sample": overall["insufficient_sample"],

        "data_quality_failures": data_quality_failures,
        "meets_trade_target": r_eligible >= int(target_r_eligible_trades),
        "generated_at_utc": (now or datetime.datetime.now(
            datetime.timezone.utc)).isoformat(timespec="seconds"),
    }
