"""Write reports/live_readiness.json — the contract consumed by the live
entry gate (`evaluate_live_readiness` in stock_bot_1h.py).

File schema:
    {
      "trades":           <closed trade count>,
      "expectancy_r":     <mean R per closed trade>,
      "max_drawdown_pct": <percent peak-to-trough of the realized-PnL equity
                           curve from a notional start equity>,
      "generated_at_utc": "<ISO-8601 UTC>",
      "source_report":    "<path to the JSON report this was derived from>"
    }

Only CLOSED trades feed it (closed_trades.csv). `expectancy_r` is R-multiple
based (NOT raw dollars). `max_drawdown_pct` is PERCENT based (NOT the
analyzer's dollar `max_drawdown`): it is the worst peak-to-trough decline of
an equity curve built from a notional starting balance plus cumulative
realized PnL, expressed as a percent of the running peak — the same
definition the backtest's max_drawdown_pct uses, so it is directly comparable
to the live threshold (MAX_BACKTEST_DD_BEFORE_LIVE).

The live gate fails CLOSED on a missing/invalid/stale/too-few-trades file, so
this writer never fabricates optimistic values: it writes the honest metrics,
and writes NO file when there are no closed trades (gate then sees "missing").
"""
from __future__ import annotations

import datetime
import json
import math
import os
import tempfile
from typing import List, Optional

# Notional starting equity for the percent-drawdown curve. Matches
# stock_bot_1h.ACCOUNT_BALANCE so the percent is comparable to the backtest
# figure the live threshold was set against. Overridable by the caller.
DEFAULT_START_EQUITY = 10000.0


def _sorted_pnls_by_close(trades) -> List[float]:
    """realized_pnl values ordered by close time (drawdown is path-dependent)."""
    floor = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    return [t.realized_pnl for t in sorted(trades, key=lambda t: (t.closed_dt or floor))]


def max_drawdown_pct(realized_pnls: List[float],
                     start_equity: float = DEFAULT_START_EQUITY) -> float:
    """Worst peak-to-trough decline of the realized-PnL equity curve, as a
    percent of the running peak. Percent-based, NOT dollars."""
    if start_equity <= 0 or not realized_pnls:
        return 0.0
    peak = equity = float(start_equity)
    worst = 0.0
    for p in realized_pnls:
        equity += p
        if equity > peak:
            peak = equity
        if peak > 0:
            dd = (peak - equity) / peak * 100.0
            if dd > worst:
                worst = dd
    return worst


def profit_factor(values: List[float]) -> Optional[float]:
    """Gross gains / gross losses over a list of per-trade outcomes.

    Callers pass R-multiples (NOT dollars) so the result is risk-normalized
    and therefore consistent with expectancy_r: a strategy with negative
    expectancy_r can never show profit_factor > 1 the way a dollar-based PF
    can when position sizes vary. Returns None when there are no losing
    trades (PF is mathematically undefined / infinite); the live gate treats
    None as NOT-qualifying so a tiny all-wins sample can never authorize live
    trading on an infinite PF.
    """
    gross_profit = sum(v for v in values if v > 0)
    gross_loss = -sum(v for v in values if v < 0)
    if gross_loss <= 0:
        return None
    return gross_profit / gross_loss


def win_rate(trades) -> float:
    """Fraction of DECIDED trades that won (realized_pnl != 0), in [0, 1].

    Scratch trades (pnl == 0) are excluded from the denominator. Returns 0.0
    when there are no decided trades.
    """
    decided = [t for t in trades if t.realized_pnl != 0]
    if not decided:
        return 0.0
    wins = sum(1 for t in decided if t.realized_pnl > 0)
    return wins / len(decided)


def max_consecutive_losses(trades) -> int:
    """Longest run of losing (realized_pnl < 0) closed trades, ordered by
    close time. Scratch/winning trades reset the run."""
    floor = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    ordered = sorted(trades, key=lambda t: (t.closed_dt or floor))
    worst = run = 0
    for t in ordered:
        if t.realized_pnl < 0:
            run += 1
            worst = max(worst, run)
        else:
            run = 0
    return worst


def aggregate_metrics(trades, *, start_equity: float = DEFAULT_START_EQUITY) -> dict:
    """Full metric bundle for a set of CLOSED trades. Reused for the overall
    window, per-symbol, and per-setup-rank readiness so every scope is scored
    identically. R coverage is reported so callers can fail closed when any
    trade lacks a trustworthy R."""
    rs = [r for r in (_finite_r(t) for t in trades) if r is not None]
    pnls = _sorted_pnls_by_close(trades)
    pf = profit_factor(rs)  # R-based, consistent with expectancy_r
    return {
        "trades": len(trades),
        "r_eligible_trades": len(rs),
        "expectancy_r": round(sum(rs) / len(rs), 6) if rs else 0.0,
        "profit_factor": round(pf, 6) if pf is not None else None,
        "win_rate": round(win_rate(trades), 6),
        "max_drawdown_pct": round(max_drawdown_pct(pnls, start_equity), 6),
        "max_consecutive_losses": max_consecutive_losses(trades),
    }


def compute_per_symbol(trades, *, start_equity: float = DEFAULT_START_EQUITY) -> dict:
    """Per-symbol metric bundles, keyed by symbol."""
    out: dict = {}
    syms = sorted({getattr(t, "symbol", "") for t in trades if getattr(t, "symbol", "")})
    for s in syms:
        out[s] = aggregate_metrics(
            [t for t in trades if getattr(t, "symbol", "") == s], start_equity=start_equity
        )
    return out


def compute_per_rank(trades, *, start_equity: float = DEFAULT_START_EQUITY) -> dict:
    """Per-setup-rank metric bundles, keyed by rank ('A'/'B'/'' -> 'UNSPEC')."""
    out: dict = {}
    ranks = sorted({(getattr(t, "setup_rank", "") or "UNSPEC") for t in trades})
    for rk in ranks:
        members = [t for t in trades if (getattr(t, "setup_rank", "") or "UNSPEC") == rk]
        out[rk] = aggregate_metrics(members, start_equity=start_equity)
    return out


def _finite_r(t) -> Optional[float]:
    """A trade's R multiple iff it is computable AND finite, else None.

    None means the trade has no trustworthy R — missing/zero SL, qty<=0,
    invalid direction/prices, or a non-finite (inf/nan) result. Such trades
    must NOT be silently averaged into expectancy for a live-readiness
    decision; they are counted separately so the gate can require complete R
    coverage.
    """
    try:
        r = t.r_multiple
    except Exception:
        return None
    if r is None:
        return None
    try:
        if not math.isfinite(r):
            return None
    except (TypeError, ValueError):
        return None
    return float(r)


def r_ineligibility_reason(t) -> Optional[str]:
    """Return None if the trade has a valid finite R, else a short reason.

    Mirrors Trade.r_multiple's preconditions so the diagnostic explains
    exactly why a trade is excluded from R coverage — without inventing data.
    """
    if t.direction not in ("BUY", "SELL"):
        return f"bad_direction:{t.direction!r}"
    if t.sl_price is None:
        return "sl_price_missing"
    if t.qty is None or t.qty <= 0:
        return f"qty_not_positive:{t.qty}"
    rpu = (t.entry_price - t.sl_price) if t.direction == "BUY" else (t.sl_price - t.entry_price)
    if not (rpu > 0):
        return f"risk_per_unit_not_positive:entry={t.entry_price},sl={t.sl_price}"
    if _finite_r(t) is None:
        return "non_finite_r"
    return None


def r_ineligible_details(trades) -> List[dict]:
    """Diagnostic for closed trades that lack a valid R, for operator review.

    These trades are NOT dropped or modified — they stay in closed_trades.csv
    and keep live readiness fail-closed (r_eligible_trades < trades). This
    just explains which ones and why, so no SL is ever fabricated to paper
    over the gap.
    """
    out: List[dict] = []
    for t in trades:
        reason = r_ineligibility_reason(t)
        if reason is not None:
            out.append({
                "symbol": t.symbol,
                "direction": t.direction,
                "qty": t.qty,
                "entry_price": t.entry_price,
                "exit_price": t.exit_price,
                "sl_price": t.sl_price,
                "exit_reason": t.exit_reason,
                "client_order_id": t.client_order_id,
                "opened_at": t.opened_at,
                "closed_at": t.closed_at,
                "reason": reason,
            })
    return out


def _is_pre_since(t, canonical_since: datetime.datetime) -> bool:
    """True iff the trade closed strictly before the canonical cutoff.

    A trade whose closed_dt is unparseable is NOT treated as pre-cutoff — it
    stays in the window (so it must carry a valid R or the gate fails closed),
    rather than being silently excluded beyond the documented cutoff.
    """
    return t.closed_dt is not None and t.closed_dt < canonical_since


def compute_readiness(trades, *, source_report: str = "",
                      start_equity: float = DEFAULT_START_EQUITY,
                      scope: str = "full_history",
                      canonical_since: Optional[datetime.datetime] = None,
                      canonical_since_reason: str = "",
                      epoch_id: str = "",
                      epoch_since: str = "",
                      epoch_target_r_eligible_trades: int = 100,
                      epoch_allowed_setup_ranks=("A", "B"),
                      now: Optional[datetime.datetime] = None) -> dict:
    """Build the readiness payload from CLOSED trades only.

    When `canonical_since` is set, closed trades that closed BEFORE it are
    excluded from the readiness window (documented legacy/manual exclusion) and
    counted in `excluded_pre_since_trades` — they are never silently dropped.
    `trades` and `r_eligible_trades` are computed WITHIN the window only, so R
    coverage is not weakened: every in-window trade must still have a valid R.
    expectancy_r is averaged over the in-window eligible set only.

    STRATEGY EPOCH (Stage 2A blocker 1). When `epoch_id` is configured, an
    additive ``current_strategy_epoch`` block is attached and
    ``authoritative_scope`` is set to ``"current_strategy_epoch"``. The gate
    then judges THAT BLOCK for every strategy-performance decision.

    The top-level canonical metrics above are retained UNCHANGED as diagnostic
    compatibility fields (the GUI analytics reader cross-checks them against
    analytics_summary.json). They are no longer the performance authority.

    The epoch block is computed over the FULL closed-trade set, not the
    canonical window: epoch membership is decided by the epoch's own
    activation timestamp, and applying canonical_since first could only ever
    remove trades that the epoch filter would keep. The two scopes answer
    different questions and are never composed.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)

    if canonical_since is not None:
        in_window = [t for t in trades if not _is_pre_since(t, canonical_since)]
    else:
        in_window = list(trades)
    excluded = len(trades) - len(in_window)

    rs = [r for r in (_finite_r(t) for t in in_window) if r is not None]
    expectancy_r = (sum(rs) / len(rs)) if rs else 0.0
    pnls = _sorted_pnls_by_close(in_window)
    pf = profit_factor(rs)  # R-based, consistent with expectancy_r

    # ---- additive current-strategy-epoch block --------------------------
    # Built over ALL trades (see docstring). Absent when no epoch is
    # configured, in which case authoritative_scope stays canonical and the
    # gate keeps its pre-epoch behavior.
    epoch_block = None
    authoritative_scope = scope
    if str(epoch_id or "").strip():
        from analysis import strategy_epoch as _epoch
        epoch_block = _epoch.compute_epoch_readiness(
            trades,
            epoch_id=epoch_id,
            epoch_since=epoch_since,
            target_r_eligible_trades=epoch_target_r_eligible_trades,
            allowed_ranks=tuple(epoch_allowed_setup_ranks or ()),
            start_equity=start_equity,
            now=now,
        )
        authoritative_scope = "current_strategy_epoch"

    return {
        "trades": len(in_window),
        "r_eligible_trades": len(rs),
        "expectancy_r": round(expectancy_r, 6),
        "max_drawdown_pct": round(max_drawdown_pct(pnls, start_equity), 6),
        # ---- strict-gate metrics (additive; consumed by live_gates) ----
        "profit_factor": round(pf, 6) if pf is not None else None,
        "win_rate": round(win_rate(in_window), 6),
        "max_consecutive_losses": max_consecutive_losses(in_window),
        "per_symbol": compute_per_symbol(in_window, start_equity=start_equity),
        "per_rank": compute_per_rank(in_window, start_equity=start_equity),
        "scope": scope,
        # WHICH scope the live gate must judge. When this says
        # current_strategy_epoch, every strategy-performance gate input comes
        # from current_strategy_epoch below and the top-level metrics are
        # diagnostic compatibility fields only.
        "authoritative_scope": authoritative_scope,
        "current_strategy_epoch": epoch_block,
        "canonical_since": canonical_since.isoformat() if canonical_since else None,
        "canonical_since_reason": canonical_since_reason,
        "excluded_pre_since_trades": excluded,
        "generated_at_utc": now.isoformat(timespec="seconds"),
        "source_report": source_report,
    }


def write_live_readiness(trades, out_path: str, *, source_report: str = "",
                         start_equity: float = DEFAULT_START_EQUITY,
                         scope: str = "full_history",
                         canonical_since: Optional[datetime.datetime] = None,
                         canonical_since_reason: str = "",
                         epoch_id: str = "",
                         epoch_since: str = "",
                         epoch_target_r_eligible_trades: int = 100,
                         epoch_allowed_setup_ranks=("A", "B"),
                         now: Optional[datetime.datetime] = None) -> Optional[dict]:
    """Atomically write the readiness JSON (tmp + fsync + os.replace).

    Returns the payload, or None when nothing was written. When there are no
    closed trades NO file is written, so the live gate sees a missing file
    and fails closed (rather than reading a fabricated zero-trade file).
    """
    if not trades:
        print("[READINESS] no closed trades; not writing live_readiness.json "
              "(live gate fails closed on missing file)")
        return None

    payload = compute_readiness(
        trades, source_report=source_report, start_equity=start_equity,
        scope=scope, canonical_since=canonical_since,
        canonical_since_reason=canonical_since_reason,
        epoch_id=epoch_id, epoch_since=epoch_since,
        epoch_target_r_eligible_trades=epoch_target_r_eligible_trades,
        epoch_allowed_setup_ranks=epoch_allowed_setup_ranks, now=now,
    )

    out_dir = os.path.dirname(out_path) or "."
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as e:
        print(f"[READINESS] cannot create {out_dir}: {type(e).__name__}:{e}")
        return None

    fd, tmp = tempfile.mkstemp(dir=out_dir, prefix=".live_readiness_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, out_path)
    except Exception as e:
        print(f"[READINESS] write failed: {type(e).__name__}:{e}")
        try:
            os.remove(tmp)
        except OSError:
            pass
        return None

    _ep = payload.get("current_strategy_epoch") or {}
    if _ep:
        print(f"[READINESS] authoritative_scope={payload['authoritative_scope']} "
              f"epoch={_ep.get('strategy_epoch_id')} "
              f"epoch_trades={_ep.get('trades')} "
              f"epoch_r_eligible={_ep.get('r_eligible_trades')}"
              f"/{_ep.get('target_r_eligible_trades')} "
              f"remaining={_ep.get('remaining_r_eligible_trades')}")
    print(f"[READINESS] wrote {out_path} scope={payload['scope']} "
          f"trades={payload['trades']} r_eligible={payload['r_eligible_trades']} "
          f"excluded_pre_since={payload['excluded_pre_since_trades']} "
          f"canonical_since={payload['canonical_since']} "
          f"expectancy_r={payload['expectancy_r']} "
          f"max_drawdown_pct={payload['max_drawdown_pct']}")
    return payload
