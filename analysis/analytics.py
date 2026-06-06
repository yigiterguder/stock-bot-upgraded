"""Stage 3B analytics: explain WHERE the bot makes/loses R.

Pure diagnostics — no strategy, execution, risk, or live-gate logic. Reads the
already-loaded closed Trade objects and emits deterministic JSON + Markdown.

Two views are always produced side by side:
  - full_history    : every closed trade (legacy/manual trades included, never
                      dropped or edited)
  - canonical_window: closed trades on/after readiness.canonical_since (the
                      documented legacy/manual cutoff from Stage 3A). When no
                      cutoff is given this equals full_history.

R metrics are computed over R-ELIGIBLE trades only (valid finite R), using the
same _finite_r / r_ineligibility_reason primitives as the live-readiness gate,
so analytics and the gate never disagree about what counts.
"""
from __future__ import annotations

import datetime
import json
import math
import os
import tempfile
from typing import Callable, List, Optional

from analysis.live_readiness import (
    DEFAULT_START_EQUITY,
    _finite_r,
    max_drawdown_pct,
    r_ineligibility_reason,
)

_MINDT = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)

# Stage 4A setup-metadata fields now logged at signal time. The categorical
# ones are grouped on; the two timestamp fields are coverage-tracked only.
STAGE4A_GROUPABLE_METADATA = [
    "setup_type", "signal_reason", "trend_regime", "price_vs_ema50",
    "rsi_state", "atr_regime", "session_bucket", "data_source",
]
STAGE4A_METADATA_FIELDS = STAGE4A_GROUPABLE_METADATA + [
    "signal_bar_time", "signal_bar_close_time",
]

# Setup-metadata fields we'd LIKE to analyze by. setup_rank and the Stage 4A
# fields are logged; signal_type / volatility_regime are NOT logged yet and are
# listed as proposals (never invented).
CANDIDATE_METADATA = (
    ["setup_rank"] + STAGE4A_METADATA_FIELDS + ["signal_type", "volatility_regime"]
)

_METADATA_PROPOSAL = (
    "Fields listed under 'missing' are not logged yet (or carry no value in "
    "this window). signal_type / volatility_regime have no signal-time source "
    "in the current strategy; to add them, classify at signal time in "
    "compute_setup_metadata (stock_bot_1h.py) and carry them through the "
    "ORDER_SUBMITTED journal row + export_closed_trades.py, same as the Stage "
    "4A fields. Do NOT backfill historical rows (preserve history); analytics "
    "will show them once new trades carry the fields."
)


def _field_value(t, field) -> str:
    return str(getattr(t, field, "") or "").strip()


def _field_present(trades: List, field: str) -> bool:
    return any(_field_value(t, field) for t in trades)


def _round(v, nd=4):
    if v is None:
        return None
    return round(v, nd)


def _metrics(trades: List, start_equity: float) -> dict:
    """Core R metrics for a group of trades. Deterministic, JSON-safe."""
    n = len(trades)
    rs = [r for r in (_finite_r(t) for t in trades) if r is not None]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r < 0]
    decided = len(wins) + len(losses)

    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    if gross_loss > 0:
        pf = gross_win / gross_loss
    else:
        pf = math.inf if gross_win > 0 else 0.0

    pnls = [t.realized_pnl for t in sorted(trades, key=lambda x: (x.closed_dt or _MINDT))]
    mdd = max_drawdown_pct(pnls, start_equity) if trades else None

    return {
        "trades": n,
        "r_eligible_trades": len(rs),
        "expectancy_r": _round(sum(rs) / len(rs)) if rs else 0.0,
        "total_r": _round(sum(rs)) if rs else 0.0,
        "win_rate": _round(len(wins) / decided) if decided else 0.0,
        "profit_factor": "inf" if pf == math.inf else _round(pf),
        "max_drawdown_pct": _round(mdd) if mdd is not None else None,
        "avg_win_r": _round(sum(wins) / len(wins)) if wins else 0.0,
        "avg_loss_r": _round(sum(losses) / len(losses)) if losses else 0.0,
        "largest_win_r": _round(max(rs)) if rs else 0.0,
        "largest_loss_r": _round(min(rs)) if rs else 0.0,
    }


def _bucket(trades: List, key: Callable, start_equity: float) -> dict:
    groups: dict = {}
    for t in trades:
        groups.setdefault(str(key(t)), []).append(t)
    # sorted keys -> deterministic output
    return {k: _metrics(groups[k], start_equity) for k in sorted(groups)}


def _entry_hour(t) -> Optional[int]:
    if t.opened_dt is not None:
        return t.opened_dt.hour
    return t.hour_of_day


def _session(t) -> str:
    """US RTH session bucket from entry time (UTC). RTH = 13:30-20:00 UTC."""
    if t.opened_dt is not None:
        mins = t.opened_dt.hour * 60 + t.opened_dt.minute
        if 810 <= mins < 870:
            return "open"            # 13:30-14:30
        if 870 <= mins < 1140:
            return "mid_session"     # 14:30-19:00
        if 1140 <= mins < 1200:
            return "close"           # 19:00-20:00
        return "after_hours"
    h = t.hour_of_day
    if h is None:
        return "unknown"
    if h == 13:
        return "open"
    if 14 <= h <= 18:
        return "mid_session"
    if h == 19:
        return "close"
    return "after_hours"


def _metadata_coverage(trades: List, available_fields) -> dict:
    """Per-field Stage 4A metadata coverage. Diagnostics only — a blank field
    is reported here and NEVER fails live readiness (that gate ignores this)."""
    available = set(available_fields or [])
    out = {}
    n = len(trades)
    for f in STAGE4A_METADATA_FIELDS:
        with_value = sum(1 for t in trades if _field_value(t, f))
        out[f] = {
            "in_csv_header": f in available,
            "trades_with_value": with_value,
            "trades_missing_value": n - with_value,
        }
    return out


def _data_quality(trades: List, canonical_since: Optional[datetime.datetime],
                  available_fields=None) -> dict:
    def _nonfinite(t):
        try:
            r = t.r_multiple
        except Exception:
            return False
        return r is not None and not math.isfinite(r)

    in_window = [
        t for t in trades
        if not (canonical_since and t.closed_dt and t.closed_dt < canonical_since)
    ]
    inwin_inelig = [
        {
            "symbol": t.symbol, "direction": t.direction, "qty": t.qty,
            "entry_price": t.entry_price, "exit_price": t.exit_price,
            "sl_price": t.sl_price, "exit_reason": t.exit_reason,
            "client_order_id": t.client_order_id, "closed_at": t.closed_at,
            "reason": r_ineligibility_reason(t),
        }
        for t in in_window if r_ineligibility_reason(t) is not None
    ]
    return {
        "trades_missing_sl": sum(1 for t in trades if t.sl_price is None),
        "trades_missing_tp": sum(1 for t in trades if t.tp_price is None),
        "trades_missing_direction": sum(1 for t in trades if t.direction not in ("BUY", "SELL")),
        "trades_missing_entry_or_exit_price": sum(
            1 for t in trades if not (t.entry_price > 0) or not (t.exit_price > 0)),
        "trades_missing_qty": sum(1 for t in trades if not (t.qty > 0)),
        "trades_non_finite_r": sum(1 for t in trades if _nonfinite(t)),
        "trades_outside_canonical_window": sum(
            1 for t in trades
            if canonical_since and t.closed_dt and t.closed_dt < canonical_since),
        "trades_in_window_r_ineligible": len(inwin_inelig),
        "in_window_r_ineligible_details": sorted(
            inwin_inelig, key=lambda d: (d["symbol"], d["closed_at"])),
        "setup_metadata_coverage": _metadata_coverage(trades, available_fields),
    }


def _direction_comparison(trades: List, start_equity: float) -> dict:
    longs = [t for t in trades if t.direction == "BUY"]
    shorts = [t for t in trades if t.direction == "SELL"]
    lm = _metrics(longs, start_equity)
    sm = _metrics(shorts, start_equity)
    return {
        "long_expectancy_r": lm["expectancy_r"],
        "short_expectancy_r": sm["expectancy_r"],
        "long_trades": lm["trades"],
        "short_trades": sm["trades"],
        "shorts_underperform_longs": (
            sm["r_eligible_trades"] > 0 and lm["r_eligible_trades"] > 0
            and sm["expectancy_r"] < lm["expectancy_r"]
        ),
    }


def _metadata_fields(available_fields, trades: List) -> dict:
    """A candidate field is 'present' iff it exists in the CSV header AND at
    least one loaded trade carries a non-empty value for it; otherwise it is
    reported as 'missing' (never invented)."""
    available_fields = set(available_fields or [])
    present, missing = [], []
    for f in CANDIDATE_METADATA:
        ok = (f in available_fields) and _field_present(trades, f)
        (present if ok else missing).append(f)
    return {"present": present, "missing": missing, "proposal": _METADATA_PROPOSAL}


def _section(trades: List, canonical_since, start_equity: float,
             available_fields=None) -> dict:
    sec = {
        "overall": _metrics(trades, start_equity),
        "direction_comparison": _direction_comparison(trades, start_equity),
        "by_symbol": _bucket(trades, lambda t: t.symbol or "UNKNOWN", start_equity),
        "by_direction": _bucket(
            trades, lambda t: t.direction if t.direction in ("BUY", "SELL") else "MISSING",
            start_equity),
        "by_exit_reason": _bucket(trades, lambda t: t.exit_reason or "unknown", start_equity),
        "by_hour_utc": _bucket(
            trades,
            lambda t: f"{_entry_hour(t):02d}" if _entry_hour(t) is not None else "unknown",
            start_equity),
        "by_session": _bucket(trades, _session, start_equity),
        "by_setup_rank": _bucket(trades, lambda t: (t.setup_rank or "untagged"), start_equity),
        "data_quality": _data_quality(trades, canonical_since, available_fields),
    }
    # Stage 4A: only emit a by_<field> bucket when the field actually carries
    # data in this window, so legacy-only windows don't sprout empty groups.
    for f in STAGE4A_GROUPABLE_METADATA:
        if _field_present(trades, f):
            sec[f"by_{f}"] = _bucket(
                trades, lambda t, _f=f: (_field_value(t, _f) or "untagged"), start_equity)
    return sec


def compute_analytics(trades, *, canonical_since=None, canonical_since_reason="",
                      source_csv="", available_fields=None,
                      start_equity: float = DEFAULT_START_EQUITY,
                      now: Optional[datetime.datetime] = None) -> dict:
    now = now or datetime.datetime.now(datetime.timezone.utc)
    in_window = [
        t for t in trades
        if not (canonical_since and t.closed_dt and t.closed_dt < canonical_since)
    ]
    return {
        "generated_at_utc": now.isoformat(timespec="seconds"),
        "source_closed_csv": source_csv,
        "canonical_since": canonical_since.isoformat() if canonical_since else None,
        "canonical_since_reason": canonical_since_reason,
        "start_equity": start_equity,
        "metadata_fields": _metadata_fields(available_fields, trades),
        "full_history": _section(trades, canonical_since, start_equity, available_fields),
        "canonical_window": _section(in_window, canonical_since, start_equity, available_fields),
    }


# ---- rendering -------------------------------------------------------------

_BUCKET_TITLES = [
    ("by_symbol", "By symbol"),
    ("by_direction", "By direction"),
    ("by_exit_reason", "By exit reason"),
    ("by_hour_utc", "By hour (UTC entry)"),
    ("by_session", "By session"),
    ("by_setup_rank", "By setup rank"),
    # Stage 4A metadata buckets (rendered only when present in the section).
    ("by_setup_type", "By setup type"),
    ("by_signal_reason", "By signal reason"),
    ("by_trend_regime", "By trend regime"),
    ("by_price_vs_ema50", "By price vs EMA50"),
    ("by_rsi_state", "By RSI state"),
    ("by_atr_regime", "By ATR regime"),
    ("by_session_bucket", "By session bucket (logged)"),
    ("by_data_source", "By data source"),
]
_COLS = ["trades", "r_eligible_trades", "expectancy_r", "total_r", "win_rate",
         "profit_factor", "max_drawdown_pct", "avg_win_r", "avg_loss_r",
         "largest_win_r", "largest_loss_r"]


def _fmt(v) -> str:
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return f"{v:.4f}"
    return str(v)


def _metrics_row(label, m) -> str:
    return "| " + " | ".join([label] + [_fmt(m.get(c)) for c in _COLS]) + " |"


def _render_section(name, sec) -> List[str]:
    out = [f"### {name}", ""]
    header = "| bucket | " + " | ".join(_COLS) + " |"
    sep = "|" + "---|" * (len(_COLS) + 1)
    out += [_metrics_row("**overall**", sec["overall"]).replace("**overall**", "overall"), ""]
    dc = sec["direction_comparison"]
    out += [
        f"- long expectancy_r: {_fmt(dc['long_expectancy_r'])} ({dc['long_trades']} trades)",
        f"- short expectancy_r: {_fmt(dc['short_expectancy_r'])} ({dc['short_trades']} trades)",
        f"- shorts underperform longs: {dc['shorts_underperform_longs']}",
        "",
    ]
    for key, title in _BUCKET_TITLES:
        bucket = sec.get(key, {})
        if not bucket:
            continue
        out += [f"#### {title}", "", header, sep]
        for k in sorted(bucket):
            out.append(_metrics_row(k, bucket[k]))
        out.append("")
    dq = sec["data_quality"]
    out += ["#### Data quality", ""]
    for k in sorted(dq):
        if k in ("in_window_r_ineligible_details", "setup_metadata_coverage"):
            continue
        out.append(f"- {k}: {dq[k]}")
    cov = dq.get("setup_metadata_coverage") or {}
    if cov:
        out += ["", "Setup-metadata coverage (blank does NOT fail readiness):"]
        for f in sorted(cov):
            c = cov[f]
            out.append(
                f"  - {f}: with_value={c['trades_with_value']} "
                f"missing={c['trades_missing_value']} "
                f"in_csv_header={c['in_csv_header']}"
            )
    if dq.get("in_window_r_ineligible_details"):
        out += ["", "In-window R-ineligible trades (kept; gate stays fail-closed):"]
        for d in dq["in_window_r_ineligible_details"]:
            out.append(f"  - {d['symbol']} {d['direction']} closed={d['closed_at']} "
                       f"coid={d['client_order_id']} -> {d['reason']}")
    out.append("")
    return out


def render_markdown(a: dict) -> str:
    lines = [
        "# Analytics summary (Stage 3B diagnostics)",
        "",
        f"- generated_at_utc: {a['generated_at_utc']}",
        f"- source_closed_csv: {a['source_closed_csv']}",
        f"- canonical_since: {a['canonical_since']}",
        f"- canonical_since_reason: {a['canonical_since_reason']}",
        f"- start_equity (for max_drawdown_pct): {a['start_equity']}",
        "",
        "> Diagnostics only. This does NOT indicate live readiness; the live "
        "gate remains authoritative and currently fail-closed.",
        "",
        "## Setup metadata fields",
        "",
        f"- present: {a['metadata_fields']['present']}",
        f"- missing (not logged yet; do not invent): {a['metadata_fields']['missing']}",
        f"- proposal: {a['metadata_fields']['proposal']}",
        "",
        "## FULL HISTORY (all closed trades, legacy included)",
        "",
    ]
    lines += _render_section("Full history", a["full_history"])
    lines += ["## CANONICAL WINDOW (>= canonical_since)", ""]
    lines += _render_section("Canonical window", a["canonical_window"])
    return "\n".join(lines) + "\n"


# ---- atomic writers --------------------------------------------------------

def _atomic_write(path: str, text: str) -> bool:
    out_dir = os.path.dirname(path) or "."
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as e:
        print(f"[ANALYTICS] cannot create {out_dir}: {type(e).__name__}:{e}")
        return False
    fd, tmp = tempfile.mkstemp(dir=out_dir, prefix=".analytics_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return True
    except Exception as e:
        print(f"[ANALYTICS] write failed for {path}: {type(e).__name__}:{e}")
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def write_analytics(trades, out_json_path: str, *, canonical_since=None,
                    canonical_since_reason="", source_csv="", available_fields=None,
                    start_equity: float = DEFAULT_START_EQUITY,
                    now: Optional[datetime.datetime] = None) -> Optional[dict]:
    """Compute analytics and write deterministic JSON (+ sibling .md). Returns
    the analytics dict, or None if there were no trades / write failed."""
    if not trades:
        print("[ANALYTICS] no closed trades; nothing to write")
        return None
    a = compute_analytics(
        trades, canonical_since=canonical_since,
        canonical_since_reason=canonical_since_reason, source_csv=source_csv,
        available_fields=available_fields, start_equity=start_equity, now=now,
    )
    # sort_keys=True -> stable, diff-friendly JSON.
    if not _atomic_write(out_json_path, json.dumps(a, indent=2, sort_keys=True) + "\n"):
        return None
    md_path = out_json_path[:-5] + ".md" if out_json_path.endswith(".json") else out_json_path + ".md"
    _atomic_write(md_path, render_markdown(a))
    print(f"[ANALYTICS] wrote {out_json_path} and {md_path} "
          f"(full={a['full_history']['overall']['trades']} "
          f"canonical={a['canonical_window']['overall']['trades']} trades)")
    return a
