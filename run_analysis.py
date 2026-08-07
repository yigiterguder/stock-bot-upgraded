"""Run the offline analysis pipeline: analyze + suggest, pretty-printed.

Auto-discovers `execution_journal_*.csv` (newest by mtime) and
`closed_trades.csv` in the working directory. Writes a timestamped report
into `reports/`.

Usage:
    python run_analysis.py
    python run_analysis.py --journal execution_journal_stock_1h_v1.csv \
                           --closed  closed_trades.csv \
                           --reports-dir reports

Exit codes:
    0  ran successfully (regardless of whether suggestions were emitted)
    2  no journal AND no closed_trades.csv found — nothing to analyze
"""
from __future__ import annotations

import argparse
import csv
import datetime
import glob
import json
import os
import sys
from typing import List, Optional

from analysis import suggestion_engine
from analysis import mae_mfe
from analysis import readiness_report
from analysis.analyzer import analyze, write_report
from analysis.live_readiness import write_live_readiness, r_ineligible_details
from analysis.analytics import write_analytics
from analysis.trade_loader import (
    load_execution_events,
    load_rejections,
    load_trades,
)


SEVERITY_MARK = {"alert": "!!", "warn": "* ", "info": "  "}


def _newest(paths: List[str]) -> Optional[str]:
    paths = [p for p in paths if os.path.isfile(p)]
    if not paths:
        return None
    return max(paths, key=os.path.getmtime)


def _hr(char: str = "-", width: int = 72) -> str:
    return char * width


def _load_candles_by_symbol(symbols, *, cache_prefix="cache_stock_1h_"):
    """Best-effort load of 1h OHLC candles per symbol from the bot's cache.
    Missing/unreadable cache -> that symbol is simply absent (MAE/MFE then
    reports it as unavailable, never zero). Pure I/O; never raises."""
    out = {}
    for sym in sorted({s for s in symbols if s}):
        path = f"{cache_prefix}{sym}.json"
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            candles = data.get("candles") if isinstance(data, dict) else data
            if isinstance(candles, list) and candles:
                out[sym] = candles
        except (OSError, json.JSONDecodeError, ValueError):
            continue
    return out


def _scan_latest_signal_statuses(strategy_version):
    """Count execution_status values across latest_signal_*.json (status
    consistency view). Best-effort; never raises."""
    counts = {}
    for path in glob.glob(f"latest_signal_*_{strategy_version.lower()}.json"):
        try:
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f)
            st = d.get("execution_status") or d.get("status") or "UNKNOWN"
            counts[st] = counts.get(st, 0) + 1
        except (OSError, json.JSONDecodeError, ValueError):
            continue
    return counts


def _load_strategy_config_full(path="strategy_config.json"):
    """Load the full strategy_config.json for report rendering; {} on failure."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def _write_text(path, text):
    """Atomic-ish text write; returns path or None on failure."""
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path
    except OSError as e:
        print(f"[REPORT] write failed {path}: {type(e).__name__}:{e}")
        return None


def _parse_since(s: str) -> datetime.datetime:
    """Parse an ISO-8601 --since value; raise ValueError on bad input."""
    s2 = s.replace("Z", "+00:00")
    dt = datetime.datetime.fromisoformat(s2)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def _csv_header(path: str) -> set:
    """Column names present in a CSV (empty set on any failure)."""
    try:
        with open(path, "r", newline="", encoding="utf-8") as f:
            return set(next(csv.reader(f)))
    except Exception:
        return set()


def _load_readiness_policy(path: str = "strategy_config.json") -> dict:
    """Read the `readiness` section of strategy_config.json (or {} on any
    failure). Used ONLY for the canonical live_readiness.json cutoff — never
    applied to the analysis report/breakdowns."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        section = data.get("readiness") if isinstance(data, dict) else None
        return section if isinstance(section, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _parse_iso_safe(s: str) -> Optional[datetime.datetime]:
    if not s:
        return None
    try:
        s2 = s.replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(s2)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except ValueError:
        return None


SINCE_MODES = ("entry", "exit", "event")


def _filter_trades_by_entry(trades, since: datetime.datetime):
    # Trades whose opened_at is unparseable are excluded when --since is
    # active, since we can't decide whether they belong to the post-fix
    # window.
    return [t for t in trades if t.opened_dt is not None and t.opened_dt >= since]


def _filter_trades_by_exit(trades, since: datetime.datetime):
    return [t for t in trades if t.closed_dt is not None and t.closed_dt >= since]


def _filter_rejections_since(rejections, since: datetime.datetime):
    return [r for r in rejections if r.dt is not None and r.dt >= since]


def _filter_events_since(events: List[dict], since: datetime.datetime) -> List[dict]:
    out: List[dict] = []
    for e in events:
        dt = _parse_iso_safe(e.get("timestamp", ""))
        if dt is not None and dt >= since:
            out.append(e)
    return out


def _apply_since(trades, rejections, events,
                 since: datetime.datetime, mode: str):
    """Apply the --since cutoff according to `mode`.

    - entry: filter trades by opened_at; leave events and rejections alone
    - exit : filter trades by closed_at; leave events and rejections alone
    - event: filter journal events and rejections by their timestamp;
             leave trades alone (so safety analysis can be scoped post-fix
             without losing trade context)
    """
    if mode == "entry":
        return _filter_trades_by_entry(trades, since), rejections, events
    if mode == "exit":
        return _filter_trades_by_exit(trades, since), rejections, events
    if mode == "event":
        return (
            trades,
            _filter_rejections_since(rejections, since),
            _filter_events_since(events, since),
        )
    raise ValueError(f"unknown --since-mode: {mode!r}")


def _fmt_pct(v) -> str:
    try:
        return f"{float(v) * 100:5.1f}%"
    except (TypeError, ValueError):
        return "  n/a"


def _fmt(v, fmt: str = "{:>8}") -> str:
    if v is None or v == "":
        return fmt.format("n/a")
    return fmt.format(v)


def print_header(
    journal: Optional[str],
    closed: Optional[str],
    report_path: str,
    since_iso: Optional[str] = None,
    since_mode: Optional[str] = None,
) -> None:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    print(_hr("="))
    print(f" 1h BOT - OFFLINE ANALYSIS")
    print(f" run_at_utc:   {now}")
    print(f" journal:      {journal or '(none)'}")
    print(f" closed:       {closed or '(none)'}")
    if since_iso:
        print(f" since:        {since_iso}  (mode={since_mode})")
    else:
        print(f" since:        (none - full history)")
    print(f" report_out:   {report_path}")
    print(_hr("="))


def print_overall(report: dict) -> None:
    o = report.get("overall", {})
    n = o.get("trade_count", 0)
    print()
    print(" OVERALL")
    print(_hr("-"))
    if n == 0:
        print("   no closed trades available - overall metrics skipped")
        return
    rows = [
        ("trades",          _fmt(o.get("trade_count"))),
        ("wins / losses",   f"{_fmt(o.get('win_count'), '{:>3}')} / {_fmt(o.get('loss_count'), '{:>3}')}"),
        ("win rate",        _fmt_pct(o.get("win_rate"))),
        ("expectancy R",    f"{float(o.get('expectancy_r', 0)):+.4f}"),
        ("median R",        f"{float(o.get('median_r', 0)):+.4f}"),
        ("stdev R",         f"{float(o.get('stdev_r', 0)):.4f}"),
        ("profit factor",   str(o.get("profit_factor"))),
        ("net pnl",         f"{float(o.get('net_pnl', 0)):+.2f}"),
        ("max drawdown",    f"{float(o.get('max_drawdown', 0)):.2f}"),
    ]
    for label, value in rows:
        print(f"   {label:<16} {value}")


def print_breakdowns(report: dict) -> None:
    b = report.get("breakdowns", {})
    for title, key in [
        ("by symbol",      "by_symbol"),
        ("by setup rank",  "by_setup_rank"),
        ("by direction",   "by_direction"),
        ("by hour (utc)",  "by_hour"),
        ("by atr regime",  "by_atr_regime"),
        ("by exit reason", "by_exit_reason"),
    ]:
        bucket = b.get(key, {})
        if not bucket:
            continue
        print()
        print(f" {title.upper()}")
        print(_hr("-"))
        print(f"   {'bucket':<16} {'n':>4} {'win%':>7} {'expR':>8} {'PF':>7} {'pnl':>10}")
        for name, m in bucket.items():
            n = m.get("trade_count", 0)
            if "note" in m:
                print(f"   {name:<16} {n:>4}   ({m['note']})")
                continue
            wr = _fmt_pct(m.get("win_rate"))
            er = f"{float(m.get('expectancy_r', 0)):+.3f}"
            pf = str(m.get("profit_factor"))
            pnl = f"{float(m.get('net_pnl', 0)):+.2f}"
            print(f"   {name:<16} {n:>4} {wr:>7} {er:>8} {pf:>7} {pnl:>10}")


def print_rejections(report: dict) -> None:
    rj = report.get("rejections", {})
    total = rj.get("total", 0)
    if total == 0:
        return
    print()
    print(" REJECTIONS")
    print(_hr("-"))
    print(f"   total: {total}")
    for label, sub in [("by reason", rj.get("by_reason", {})),
                       ("by symbol", rj.get("by_symbol", {}))]:
        if not sub:
            continue
        print(f"   {label}:")
        for name, count in list(sub.items())[:8]:
            share = count / total if total else 0.0
            print(f"     {name:<28} {count:>4}  ({share*100:4.1f}%)")


def print_tier(report: dict, rank: str = "B", block_key: str = "b_tier",
               lifecycle: bool = False) -> None:
    """Print one tier's block.

    lifecycle=True (the actively-traded tier, e.g. A): full signal->open->
    closed lifecycle plus closed-trade performance and max drawdown.
    lifecycle=False (a watched/disabled tier, e.g. B): signal tracking plus
    whatever it executed historically.
    """
    b = report.get(block_key, {}) or {}
    rank = rank.upper()
    min_n = int(report.get("config", {}).get("min_bucket_trades", 10) or 10)
    n = int(b.get("executed_count", 0) or 0)
    blocked = b.get("blocked_count", b.get("blocked_disabled_count", 0))

    print()
    if lifecycle:
        print(f" {rank}-TIER  (closed-trade performance + live lifecycle)")
    else:
        print(f" {rank}-TIER  (signal tracking; execution disabled)")
    print(_hr("-"))

    rows = [
        (f"{rank} signals (total)",   _fmt(b.get("signal_count", 0))),
        ("  of which blocked",        _fmt(blocked)),
        (f"{rank} signals queued",    _fmt(b.get("queued_event_count", 0))),
        (f"{rank} orders submitted",  _fmt(b.get("submitted_count", 0))),
    ]
    if lifecycle:
        rows += [
            (f"{rank} trades closed",     _fmt(b.get("closed_count", n))),
            (f"{rank} trades open",       _fmt(b.get("open_count", 0))),
            (f"{rank} terminal no-fill",  _fmt(b.get("terminal_no_fill_count", 0))),
        ]
    else:
        executed = _fmt(b.get("executed_count", 0))
        if b.get("blocked_disabled_count", 0):
            executed = f"{executed}   (historical; execution now disabled)"
        rows.append((f"{rank} trades executed", executed))

    rows += [
        (f"{rank} wins / losses",
         f"{_fmt(b.get('win_count', 0), '{:>3}')} / {_fmt(b.get('loss_count', 0), '{:>3}')}"),
        (f"{rank} win rate",         _fmt_pct(b.get("win_rate", 0.0))),
        (f"{rank} expectancy R",     f"{float(b.get('expectancy_r', 0)):+.4f}"),
        (f"{rank} net pnl",          f"{float(b.get('net_pnl', 0)):+.2f}"),
    ]
    if lifecycle:
        dd = f"{float(b.get('max_drawdown', 0)):.2f}"
        if n < min_n:
            dd = f"{dd}   (n={n}; <{min_n} closes - not yet meaningful)"
        rows.append((f"{rank} max drawdown", dd))

    for label, value in rows:
        print(f"   {label:<26} {value}")


def print_execution_safety(report: dict) -> None:
    safety = report.get("execution_safety", {}) or {}
    total = int(safety.get("total_events", 0) or 0)
    if total == 0:
        return

    print()
    print(" EXECUTION SAFETY")
    print(_hr("-"))

    rows = [
        ("total events",                 safety.get("total_events", 0)),
        ("order submitted",              safety.get("order_submitted_count", 0)),
        ("stop attached",                safety.get("stop_attached_count", 0)),
        ("partial/timeout stop attached", safety.get("stop_attached_partial_or_timeout_count", 0)),
        ("stop attach failed",           safety.get("stop_attach_failed_count", 0)),
        ("stop attach deferred",         safety.get("stop_attach_deferred_count", 0)),
        ("safety recovery",              safety.get("safety_recovery_count", 0)),
        ("emergency flatten",            safety.get("emergency_flatten_count", 0)),
        ("order blocked",                safety.get("order_blocked_count", 0)),
        ("pending queued",               safety.get("pending_queued_count", 0)),
        ("terminal no fill",             safety.get("terminal_no_fill_count", 0)),
    ]
    for label, value in rows:
        print(f"   {label:<30} {value}")

    by_symbol = safety.get("by_symbol", {}) or {}
    if by_symbol:
        print()
        print("   by symbol:")
        for sym, per in by_symbol.items():
            parts = " ".join(f"{etype}={count}" for etype, count in per.items())
            print(f"     {sym:<6} {parts}")

    by_reason = safety.get("by_reason", {}) or {}
    if by_reason:
        print()
        print("   by reason:")
        for reason, count in list(by_reason.items())[:8]:
            print(f"     {reason:<32} {count}")


def print_suggestions(suggestions) -> None:
    print()
    print(" SUGGESTIONS")
    print(_hr("-"))
    if not suggestions:
        print("   (none - either too few samples or nothing actionable)")
        return
    for s in suggestions:
        mark = SEVERITY_MARK.get(s.severity, "  ")
        head = f"   {mark} [{s.severity.upper():5}] ({s.rule})"
        print(head)
        # Wrap message at ~70 chars without external deps.
        msg = s.message.strip()
        for line in _wrap(msg, width=70):
            print(f"        {line}")
        print()


def _wrap(text: str, width: int) -> List[str]:
    words = text.split()
    lines: List[str] = []
    cur: List[str] = []
    cur_len = 0
    for w in words:
        add = len(w) + (1 if cur else 0)
        if cur_len + add > width and cur:
            lines.append(" ".join(cur))
            cur, cur_len = [w], len(w)
        else:
            cur.append(w)
            cur_len += add
    if cur:
        lines.append(" ".join(cur))
    return lines or [""]


def write_symbol_charts(closed_csv: str = "closed_trades.csv",
                        out_dir: str = "reports",
                        top_n: int = 10,
                        since: Optional[datetime.datetime] = None,
                        since_tag: str = "",
                        since_mode: str = "entry",
                        rank: Optional[str] = None) -> None:
    """Write top-symbols-by-PnL and trade-count-by-symbol PNGs.

    Headless-safe: uses the matplotlib Agg backend so it works under
    nightly.bat / Task Scheduler / cron with no display attached. All
    failure modes (missing CSV, empty CSV, missing columns, IO error,
    matplotlib unavailable) degrade to a single skip log line so the
    nightly run never fails on chart generation alone.
    """
    if not os.path.exists(closed_csv):
        print("[CHART] skipped: no closed trades")
        return

    try:
        import pandas as pd
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as e:
        print(f"[CHART] skipped: charting deps unavailable ({type(e).__name__}:{e})")
        return

    try:
        df = pd.read_csv(closed_csv)
    except Exception as e:
        print(f"[CHART] skipped: failed to read {closed_csv}: {type(e).__name__}:{e}")
        return

    if df.empty or "symbol" not in df.columns or "realized_pnl" not in df.columns:
        print("[CHART] skipped: no closed trades")
        return

    if since is not None and since_mode in ("entry", "exit"):
        field = "opened_at" if since_mode == "entry" else "closed_at"
        if field in df.columns:
            dt_col = pd.to_datetime(df[field], errors="coerce", utc=True)
            df = df[dt_col >= since]
            if df.empty:
                print(f"[CHART] skipped: no closed trades after --since (mode={since_mode})")
                return

    if rank and "setup_rank" in df.columns:
        df = df[df["setup_rank"].astype(str).str.upper() == rank.upper()]
        if df.empty:
            print(f"[CHART] skipped: no closed trades for rank {rank}")
            return

    df["realized_pnl"] = pd.to_numeric(df["realized_pnl"], errors="coerce").fillna(0.0)

    try:
        os.makedirs(out_dir, exist_ok=True)
    except Exception as e:
        print(f"[CHART] skipped: cannot create {out_dir}: {type(e).__name__}:{e}")
        return

    pnl_by_symbol = (
        df.groupby("symbol")["realized_pnl"]
        .sum()
        .sort_values(ascending=False)
        .head(top_n)
    )

    if not pnl_by_symbol.empty:
        out_path = os.path.join(out_dir, f"top_symbols_pnl{since_tag}.png")
        try:
            plt.figure(figsize=(10, 5))
            pnl_by_symbol.plot(kind="bar")
            plt.title("Top Symbols by Realized PnL")
            plt.xlabel("Symbol")
            plt.ylabel("Realized PnL")
            plt.tight_layout()
            plt.savefig(out_path, dpi=150)
            plt.close()
            print(f"[CHART] wrote {out_path}")
        except Exception as e:
            plt.close("all")
            print(f"[CHART] skipped {out_path}: {type(e).__name__}:{e}")

    count_by_symbol = (
        df.groupby("symbol")
        .size()
        .sort_values(ascending=False)
        .head(top_n)
    )

    if not count_by_symbol.empty:
        out_path = os.path.join(out_dir, f"symbol_trade_count{since_tag}.png")
        try:
            plt.figure(figsize=(10, 5))
            count_by_symbol.plot(kind="bar")
            plt.title("Trade Count by Symbol")
            plt.xlabel("Symbol")
            plt.ylabel("Closed Trades")
            plt.tight_layout()
            plt.savefig(out_path, dpi=150)
            plt.close()
            print(f"[CHART] wrote {out_path}")
        except Exception as e:
            plt.close("all")
            print(f"[CHART] skipped {out_path}: {type(e).__name__}:{e}")


def write_interactive_symbol_charts(closed_csv: str = "closed_trades.csv",
                                    out_dir: str = "reports",
                                    top_n: int = 10,
                                    since: Optional[datetime.datetime] = None,
                                    since_tag: str = "",
                                    since_mode: str = "entry",
                                    rank: Optional[str] = None) -> None:
    """Write Plotly HTML versions of the symbol charts plus a combined
    dashboard. Runs in addition to (not instead of) write_symbol_charts.

    Headless-safe: Plotly's HTML output never opens a window. The HTML
    files reference Plotly's JS via CDN (`include_plotlyjs="cdn"`), so
    the on-disk files stay small (~30-50 KB) and the user's browser
    fetches the bundle on open. If the machine running the report is
    offline when the file is opened, switch the param to True or
    "directory" to inline / sidecar the JS instead.

    Failure modes (missing CSV, empty CSV, missing columns, plotly
    missing, IO error, per-figure render error) all degrade to a single
    skip log line so nightly.bat never fails on chart generation alone.
    """
    if not os.path.exists(closed_csv):
        print("[CHART] skipped: no closed trades")
        return

    try:
        import pandas as pd
    except Exception as e:
        print(f"[CHART] skipped interactive charts: pandas unavailable: {type(e).__name__}:{e}")
        return

    try:
        import plotly.express as px
        import plotly.graph_objects as go
        from plotly.subplots import make_subplots
    except Exception as e:
        print(f"[CHART] skipped interactive charts: plotly unavailable: {type(e).__name__}:{e}")
        return

    try:
        df = pd.read_csv(closed_csv)
    except Exception as e:
        print(f"[CHART] skipped: failed to read {closed_csv}: {type(e).__name__}:{e}")
        return

    if df.empty or "symbol" not in df.columns or "realized_pnl" not in df.columns:
        print("[CHART] skipped: no closed trades")
        return

    if since is not None and since_mode in ("entry", "exit"):
        field = "opened_at" if since_mode == "entry" else "closed_at"
        if field in df.columns:
            dt_col = pd.to_datetime(df[field], errors="coerce", utc=True)
            df = df[dt_col >= since]
            if df.empty:
                print(f"[CHART] skipped: no closed trades after --since (mode={since_mode})")
                return

    if rank and "setup_rank" in df.columns:
        df = df[df["setup_rank"].astype(str).str.upper() == rank.upper()]
        if df.empty:
            print(f"[CHART] skipped: no closed trades for rank {rank}")
            return

    try:
        os.makedirs(out_dir, exist_ok=True)
    except Exception as e:
        print(f"[CHART] skipped: cannot create {out_dir}: {type(e).__name__}:{e}")
        return

    df["realized_pnl"] = pd.to_numeric(df["realized_pnl"], errors="coerce").fillna(0.0)

    pnl = (
        df.groupby("symbol", as_index=False)
        .agg(
            realized_pnl=("realized_pnl", "sum"),
            trades=("symbol", "size"),
        )
        .sort_values("realized_pnl", ascending=False)
        .head(top_n)
    )
    counts = (
        df.groupby("symbol", as_index=False)
        .size()
        .rename(columns={"size": "trades"})
        .sort_values("trades", ascending=False)
        .head(top_n)
    )

    # 1) Top symbols by realized PnL (interactive)
    if not pnl.empty:
        out_path = os.path.join(out_dir, f"top_symbols_pnl{since_tag}.html")
        try:
            fig_pnl = px.bar(
                pnl,
                x="symbol",
                y="realized_pnl",
                hover_data=["trades"],
                title="Top Symbols by Realized PnL",
                labels={
                    "symbol": "Symbol",
                    "realized_pnl": "Realized PnL",
                    "trades": "Closed Trades",
                },
            )
            fig_pnl.update_layout(template="plotly_white")
            fig_pnl.write_html(out_path, include_plotlyjs="cdn")
            print(f"[CHART] wrote {out_path}")
        except Exception as e:
            print(f"[CHART] skipped {out_path}: {type(e).__name__}:{e}")

    # 2) Trade count by symbol (interactive)
    if not counts.empty:
        out_path = os.path.join(out_dir, f"symbol_trade_count{since_tag}.html")
        try:
            fig_count = px.bar(
                counts,
                x="symbol",
                y="trades",
                title="Trade Count by Symbol",
                labels={"symbol": "Symbol", "trades": "Closed Trades"},
            )
            fig_count.update_layout(template="plotly_white")
            fig_count.write_html(out_path, include_plotlyjs="cdn")
            print(f"[CHART] wrote {out_path}")
        except Exception as e:
            print(f"[CHART] skipped {out_path}: {type(e).__name__}:{e}")

    # 3) Combined dashboard (one page, two stacked subplots)
    if not pnl.empty or not counts.empty:
        out_path = os.path.join(out_dir, f"analysis_dashboard{since_tag}.html")
        try:
            fig = make_subplots(
                rows=2,
                cols=1,
                subplot_titles=(
                    "Top Symbols by Realized PnL",
                    "Trade Count by Symbol",
                ),
                vertical_spacing=0.18,
            )
            if not pnl.empty:
                fig.add_trace(
                    go.Bar(
                        x=pnl["symbol"],
                        y=pnl["realized_pnl"],
                        name="Realized PnL",
                        customdata=pnl[["trades"]],
                        hovertemplate=(
                            "Symbol=%{x}<br>"
                            "Realized PnL=%{y:.2f}<br>"
                            "Trades=%{customdata[0]}<extra></extra>"
                        ),
                    ),
                    row=1,
                    col=1,
                )
            if not counts.empty:
                fig.add_trace(
                    go.Bar(
                        x=counts["symbol"],
                        y=counts["trades"],
                        name="Trade Count",
                        hovertemplate=(
                            "Symbol=%{x}<br>"
                            "Trades=%{y}<extra></extra>"
                        ),
                    ),
                    row=2,
                    col=1,
                )
            fig.update_layout(
                title="Stock Bot Offline Analysis Dashboard",
                template="plotly_white",
                height=800,
                showlegend=False,
            )
            fig.write_html(out_path, include_plotlyjs="cdn")
            print(f"[CHART] wrote {out_path}")
        except Exception as e:
            print(f"[CHART] skipped {out_path}: {type(e).__name__}:{e}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--journal", default=None,
                   help="execution_journal_*.csv (default: newest match)")
    p.add_argument("--closed", default="closed_trades.csv",
                   help="closed_trades.csv path (default: ./closed_trades.csv)")
    p.add_argument("--reports-dir", default="reports",
                   help="where to write the JSON report (default: reports/)")
    p.add_argument("--readiness-out", default=None,
                   help="path for live_readiness.json (default: "
                        "<reports-dir>/live_readiness.json) — consumed by the "
                        "live entry gate")
    p.add_argument("--readiness-start-equity", type=float, default=10000.0,
                   help="notional starting equity for the percent-drawdown "
                        "curve in live_readiness.json (default: 10000.0; match "
                        "the bot's ACCOUNT_BALANCE for comparability)")
    p.add_argument("--no-readiness", action="store_true",
                   help="do NOT write live_readiness.json this run (use for "
                        "ad-hoc/scoped analysis you don't want to feed the gate)")
    p.add_argument("--canonical-since", default=None,
                   help="ISO-8601 cutoff for the CANONICAL live_readiness.json: "
                        "closed trades before this are excluded from the readiness "
                        "window (documented legacy/manual exclusion). Default: "
                        "strategy_config.json readiness.canonical_since. Does NOT "
                        "affect the analysis report/breakdowns.")
    p.add_argument("--canonical-since-reason", default=None,
                   help="why pre-cutoff trades are excluded (required by the live "
                        "gate when canonical_since is set). Default: "
                        "strategy_config.json readiness.canonical_since_reason.")
    p.add_argument("--analytics-out", default=None,
                   help="path for the Stage 3B analytics JSON (default: "
                        "<reports-dir>/analytics_summary.json; a sibling .md is "
                        "written too). Diagnostics only; does not affect the gate.")
    p.add_argument("--no-analytics", action="store_true",
                   help="skip writing the analytics summary this run")
    p.add_argument("--since", default=None,
                   help="ISO-8601 cutoff (e.g. 2026-05-07T15:37:46Z). What gets "
                        "filtered depends on --since-mode. Underlying CSVs are "
                        "never modified.")
    p.add_argument("--since-mode", default="entry", choices=list(SINCE_MODES),
                   help="What the --since cutoff applies to. "
                        "entry: trades whose opened_at >= since (events untouched). "
                        "exit: trades whose closed_at >= since (events untouched). "
                        "event: journal events and rejections whose timestamp >= "
                        "since (trades untouched). Default: entry.")
    p.add_argument("--rank", default=None,
                   help="Restrict closed trades to one setup_rank (e.g. A). "
                        "OVERALL and all breakdowns then cover that tier only, "
                        "which also excludes legacy untagged rows. Signal "
                        "volume (blocked vs executed) is reported for the tier. "
                        "Combine with --since for a clean post-fix view. "
                        "Underlying CSVs are never modified.")
    args = p.parse_args(argv)

    rank_filter = args.rank.strip().upper() if args.rank else None

    since_dt: Optional[datetime.datetime] = None
    since_tag = ""
    since_mode = args.since_mode
    if args.since:
        try:
            since_dt = _parse_since(args.since)
        except ValueError:
            print(f"[run_analysis] invalid --since value: {args.since!r} "
                  f"(expected ISO-8601, e.g. 2026-05-07T15:37:46Z)", file=sys.stderr)
            return 2
        since_tag = f"_since-{since_mode}-" + since_dt.strftime("%Y%m%dT%H%M%SZ")
    if rank_filter:
        since_tag += f"_rank-{rank_filter}"

    journal = args.journal or _newest(glob.glob("execution_journal_*.csv"))
    closed = args.closed if os.path.isfile(args.closed) else None

    if not journal and not closed:
        print("[run_analysis] no execution_journal_*.csv and no closed_trades.csv "
              "found - nothing to analyze.", file=sys.stderr)
        return 2

    os.makedirs(args.reports_dir, exist_ok=True)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report_path = os.path.join(args.reports_dir, f"report{since_tag}_{stamp}.json")
    config_suggestions_path = os.path.join(
        args.reports_dir, f"config_suggestions{since_tag}_{stamp}.json"
    )

    trades = load_trades(closed) if closed else []
    rejections = load_rejections(journal) if journal else []
    execution_events = load_execution_events(journal) if journal else []

    if since_dt is not None:
        t_total, r_total, e_total = len(trades), len(rejections), len(execution_events)
        trades, rejections, execution_events = _apply_since(
            trades, rejections, execution_events, since_dt, since_mode,
        )
        print(f"[run_analysis] --since {args.since} (mode={since_mode}): "
              f"trades {t_total}->{len(trades)}, "
              f"rejections {r_total}->{len(rejections)}, "
              f"events {e_total}->{len(execution_events)}")

    if rank_filter:
        scoped_n = sum(1 for t in trades if (t.setup_rank or "").upper() == rank_filter)
        print(f"[run_analysis] --rank {rank_filter}: OVERALL/breakdowns scoped to "
              f"{scoped_n}/{len(trades)} closed trades (rank {rank_filter}; legacy "
              f"untagged rows excluded). Tier blocks still computed full-history.")

    report = analyze(trades, rejections, execution_events=execution_events,
                     rank=rank_filter)
    write_report(report, report_path)

    # Canonical legacy/manual cutoff policy (Stage 3A). Computed once and shared
    # by both the canonical readiness file and the Stage 3B analytics
    # canonical_window. CLI overrides config. NEVER applied to the analysis
    # report/breakdowns above.
    policy = _load_readiness_policy()
    canonical_since_str = args.canonical_since or policy.get("canonical_since")
    canonical_since_reason = (
        args.canonical_since_reason or policy.get("canonical_since_reason", "")
    )
    canonical_since_dt = (
        _parse_iso_safe(canonical_since_str) if canonical_since_str else None
    )
    if canonical_since_str and canonical_since_dt is None:
        print(f"[READINESS] WARN: canonical_since={canonical_since_str!r} unparseable; "
              f"ignoring cutoff (scope=full_history)")

    # Live-gate readiness file. The CANONICAL reports/live_readiness.json must
    # represent ONLY the full-history (unscoped) analysis, because that is what
    # the live gate consumes. A filtered run (--rank / --since) must never
    # overwrite it: instead we skip the canonical write and emit a scoped
    # sidecar the gate never reads (scope="scoped", which the gate rejects).
    # --no-readiness suppresses all readiness output. The gate fails closed on
    # a missing file, so skipping never opens a hole.
    if args.no_readiness:
        print("[READINESS] disabled via --no-readiness; no readiness file written")
    elif rank_filter or since_dt:
        scoped_out = args.readiness_out or os.path.join(
            args.reports_dir, f"live_readiness_scoped{since_tag}.json"
        )
        print(
            f"[READINESS] scoped_analysis_skip: canonical live_readiness.json NOT "
            f"written (filters active: rank={rank_filter or '-'} "
            f"since={args.since or '-'}); scoped sidecar -> {scoped_out}"
        )
        write_live_readiness(
            trades,
            scoped_out,
            source_report=report_path,
            start_equity=args.readiness_start_equity,
            scope="scoped",
        )
    else:
        readiness_out = args.readiness_out or os.path.join(
            args.reports_dir, "live_readiness.json"
        )
        canonical_scope = "canonical" if canonical_since_dt is not None else "full_history"
        # Strategy epoch (Stage 2A blocker 1). Read from the SAME readiness
        # policy section as canonical_since. When an epoch id is configured the
        # writer attaches the additive current_strategy_epoch block and marks it
        # authoritative; the top-level canonical metrics stay as diagnostic
        # compatibility fields. An absent epoch id leaves the payload — and the
        # gate — exactly as before.
        epoch_id = str(policy.get("strategy_epoch_id", "") or "")
        epoch_since = str(policy.get("strategy_epoch_since_utc", "") or "")
        try:
            epoch_target = int(policy.get("strategy_epoch_target_r_eligible_trades", 100))
        except (TypeError, ValueError):
            epoch_target = 100
        epoch_ranks = policy.get("strategy_epoch_allowed_setup_ranks") or ["A", "B"]
        readiness_payload = write_live_readiness(
            trades,
            readiness_out,
            source_report=report_path,
            start_equity=args.readiness_start_equity,
            scope=canonical_scope,
            canonical_since=canonical_since_dt,
            canonical_since_reason=canonical_since_reason,
            epoch_id=epoch_id,
            epoch_since=epoch_since,
            epoch_target_r_eligible_trades=epoch_target,
            epoch_allowed_setup_ranks=epoch_ranks,
        )

        # ---- Stage 4: MAE/MFE + human-readable readiness report -------------
        # Additive sidecars only; the canonical live_readiness.json schema and
        # the analyzer report JSON are unchanged (old reports stay readable).
        # MAE/MFE is over the FULL closed-trade set; candles missing -> that
        # trade is "unavailable", never zeroed.
        candles_by_symbol = _load_candles_by_symbol([t.symbol for t in trades])
        mae_summary = mae_mfe.summarize(trades, candles_by_symbol)
        mae_report = readiness_report.build_mae_report(mae_summary)
        mae_out = os.path.join(args.reports_dir, "mae_mfe.json")
        try:
            os.makedirs(args.reports_dir, exist_ok=True)
            with open(mae_out, "w", encoding="utf-8") as f:
                json.dump(mae_report, f, indent=2)
            print(f"[MAE/MFE] wrote {mae_out} "
                  f"computed={mae_report['computed']} unavailable={mae_report['unavailable']}")
        except OSError as e:
            print(f"[MAE/MFE] write failed: {type(e).__name__}:{e}")

        # Authoritative verdict from the bot's gate (lazy import: alpaca clients
        # are lazy, so importing the bot here is side-effect free).
        try:
            import stock_bot_1h as _bot
            _now = datetime.datetime.now(datetime.timezone.utc)
            _gate_ok, _gate_reasons = _bot.evaluate_live_readiness(readiness_payload, now=_now)
            _cfg_full = _load_strategy_config_full()
            md = readiness_report.render_readiness_markdown(
                readiness_payload, _cfg_full, _gate_ok, _gate_reasons,
                mae_summary=mae_summary,
                latest_signal_statuses=_scan_latest_signal_statuses(_bot.STRATEGY_VERSION),
                generated_at=_now.isoformat(timespec="seconds"),
            )
            md_out = os.path.join(args.reports_dir, "live_readiness_report.md")
            if _write_text(md_out, md):
                print(f"[READINESS REPORT] wrote {md_out} verdict="
                      f"{'LIVE READY' if _gate_ok else 'LIVE BLOCKED'} "
                      f"failed_gates={0 if _gate_ok else len(_gate_reasons)}")
        except Exception as e:
            print(f"[READINESS REPORT] skipped: {type(e).__name__}:{e}")

    # Stage 3B analytics (diagnostics only). Always over the FULL unfiltered
    # closed-trade set (independent of --since/--rank) so full-history and
    # canonical-window views are both honest. Does NOT touch the gate.
    if args.no_analytics:
        print("[ANALYTICS] disabled via --no-analytics")
    elif closed:
        analytics_out = args.analytics_out or os.path.join(
            args.reports_dir, "analytics_summary.json"
        )
        write_analytics(
            load_trades(closed),
            analytics_out,
            canonical_since=canonical_since_dt,
            canonical_since_reason=canonical_since_reason,
            source_csv=closed,
            available_fields=_csv_header(closed),
            start_equity=args.readiness_start_equity,
        )
    else:
        print("[ANALYTICS] no closed_trades.csv; analytics skipped")

    # R-coverage diagnostic. Any closed trade without a valid R keeps live
    # readiness fail-closed (r_eligible_trades < trades). We surface exactly
    # which trades and why — never dropping the row or fabricating an SL.
    _inelig = r_ineligible_details(trades)
    if _inelig:
        print(f"[READINESS] r_ineligible: {len(_inelig)}/{len(trades)} closed "
              f"trade(s) lack a valid R (kept in closed_trades.csv; readiness "
              f"stays fail-closed; no SL fabricated):")
        for d in _inelig:
            print(f"    {d['symbol']} {d['direction']} qty={d['qty']} "
                  f"entry={d['entry_price']} exit={d['exit_price']} "
                  f"sl={d['sl_price']} exit_reason={d['exit_reason']} "
                  f"opened={d['opened_at']} coid={d['client_order_id']} "
                  f"-> {d['reason']}")

    print_header(journal, closed, report_path,
                 since_iso=args.since, since_mode=since_mode if args.since else None)
    print_overall(report)
    print_breakdowns(report)
    # A-tier is the actively-traded tier under validation: always show its
    # full signal->open->closed lifecycle plus closed-trade performance and
    # max drawdown, so the operator can judge A in isolation.
    print_tier(report, "A", "a_tier", lifecycle=True)
    # Any other explicitly-scoped tier (not A or B) gets a lifecycle block too.
    if rank_filter and rank_filter not in ("A", "B"):
        print_tier(report, rank_filter, "tier", lifecycle=True)
    # B-tier signal tracking is always shown so the operator can confirm B is
    # observed-but-not-executing.
    print_tier(report, "B", "b_tier", lifecycle=False)
    print_rejections(report)
    print_execution_safety(report)

    suggestions = suggestion_engine.suggest(report)
    print_suggestions(suggestions)

    # Reviewable config suggestions are written only if there is something
    # to suggest. They are NOT applied automatically anywhere.
    written = suggestion_engine.write_config_suggestions(
        report, config_suggestions_path
    )
    if written:
        print(f" config suggestions: {written} (review before applying)")

    # Headless symbol charts. Runs even when there are no suggestions, so
    # nightly.bat / Task Scheduler always end with a fresh PNG when there
    # are closed trades, and a single skip log otherwise.
    write_symbol_charts(
        closed_csv=closed if closed else args.closed,
        out_dir=args.reports_dir,
        since=since_dt,
        since_tag=since_tag,
        since_mode=since_mode,
        rank=rank_filter,
    )
    # Interactive Plotly HTML version. Independent of write_symbol_charts -
    # if matplotlib succeeds and plotly is missing (or vice versa), the
    # one that works still produces output.
    write_interactive_symbol_charts(
        closed_csv=closed if closed else args.closed,
        out_dir=args.reports_dir,
        since=since_dt,
        since_tag=since_tag,
        since_mode=since_mode,
        rank=rank_filter,
    )

    counts = {"alert": 0, "warn": 0, "info": 0}
    for s in suggestions:
        counts[s.severity] = counts.get(s.severity, 0) + 1
    print(_hr("="))
    print(f" done - {len(suggestions)} suggestions "
          f"(alert={counts['alert']} warn={counts['warn']} info={counts['info']})")
    print(_hr("="))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
