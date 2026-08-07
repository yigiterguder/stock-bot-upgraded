"""Human-readable live-readiness + MAE/MFE report rendering.

Pure formatting/aggregation only — no file or network I/O, no clock unless
passed in — so it is fully unit-testable. The analyzer (run_analysis.py)
supplies the readiness payload, the config, the authoritative gate verdict
(ok, reasons) from the bot, and the MAE/MFE summary; this module turns them
into Markdown and into the exact report-field shape the spec asks for.

Nothing here changes strategy, gating, or execution. It only describes state.
"""
from __future__ import annotations

from typing import Optional

import live_gates  # pure gate helpers (repo root; import-safe)

# Exact MAE/MFE report field names requested by the spec, mapped from the
# internal mae_mfe row keys (which keep an _h hours suffix). Renaming happens
# only at the report boundary so analysis/mae_mfe.py and its tests are untouched.
_MAE_FIELD_MAP = {
    "mae_r": "mae_r",
    "mfe_r": "mfe_r",
    "reached_0_5r": "reached_0_5r",
    "reached_1r": "reached_1r",
    "reached_1_5r": "reached_1_5r",
    "reached_2r": "reached_2r",
    "time_to_mfe": "time_to_mfe_h",
    "time_to_mae": "time_to_mae_h",
    "time_in_trade": "time_in_trade_h",
}


def mae_report_row(row: dict) -> dict:
    """Map one internal mae_mfe row to the spec's report-field names."""
    out = {
        "symbol": row.get("symbol"),
        "direction": row.get("direction"),
        "setup_rank": row.get("setup_rank"),
        "exit_reason": row.get("exit_reason"),
        "r_multiple": row.get("r_multiple"),
    }
    for out_key, src_key in _MAE_FIELD_MAP.items():
        out[out_key] = row.get(src_key)
    out["diagnosis_tags"] = list(row.get("tags", []))
    return out


def build_mae_report(summary: Optional[dict]) -> dict:
    """Report-shaped MAE/MFE payload. `unavailable` (uncomputable) trades are
    reported as a count and NEVER as zero-valued rows."""
    if not isinstance(summary, dict):
        return {"available": False, "computed": 0, "unavailable": 0, "rows": []}
    return {
        "available": summary.get("computed", 0) > 0,
        "computed": summary.get("computed", 0),
        "unavailable": summary.get("uncomputable", 0),
        "avg_mae_r": summary.get("avg_mae_r"),
        "avg_mfe_r": summary.get("avg_mfe_r"),
        "share_reached_0_5r": summary.get("share_reached_0_5r"),
        "share_reached_1r": summary.get("share_reached_1r"),
        "share_reached_1_5r": summary.get("share_reached_1_5r"),
        "share_reached_2r": summary.get("share_reached_2r"),
        "avg_time_to_mfe": summary.get("avg_time_to_mfe_h"),
        "avg_time_in_trade": summary.get("avg_time_in_trade_h"),
        "diagnosis_counts": summary.get("diagnosis_counts", {}),
        "rows": [mae_report_row(r) for r in summary.get("rows", [])],
    }


def _pct(x):
    return "n/a" if x is None else f"{x * 100:.1f}%"


def _num(x, prec=4):
    if x is None:
        return "n/a"
    if isinstance(x, bool):
        return "yes" if x else "no"
    try:
        return f"{float(x):.{prec}f}"
    except (TypeError, ValueError):
        return str(x)


def render_mae_mfe_markdown(summary: Optional[dict]) -> str:
    rep = build_mae_report(summary)
    lines = ["## MAE / MFE excursion analysis", ""]
    if not rep["available"] and rep["unavailable"] == 0:
        lines.append("_No closed trades to analyze._")
        return "\n".join(lines) + "\n"
    lines += [
        f"- computed: **{rep['computed']}**   unavailable (no candle data): **{rep['unavailable']}**",
        f"- avg MAE: **{_num(rep['avg_mae_r'])}R**   avg MFE: **{_num(rep['avg_mfe_r'])}R**",
        f"- reached +0.5R: {_pct(rep['share_reached_0_5r'])}   "
        f"+1R: {_pct(rep['share_reached_1r'])}   "
        f"+1.5R: {_pct(rep['share_reached_1_5r'])}   "
        f"+2R: {_pct(rep['share_reached_2r'])}",
        f"- avg time to MFE: {_num(rep['avg_time_to_mfe'], 2)}h   "
        f"avg time in trade: {_num(rep['avg_time_in_trade'], 2)}h",
        "",
        "Diagnosis tag counts:",
    ]
    if rep["diagnosis_counts"]:
        for tag, n in sorted(rep["diagnosis_counts"].items(), key=lambda kv: -kv[1]):
            lines.append(f"  - `{tag}`: {n}")
    else:
        lines.append("  - (none)")
    return "\n".join(lines) + "\n"


def _symbol_table(payload: dict, cfg: dict) -> list:
    lines = ["## Per-symbol readiness", "",
             "| symbol | allowlist | trades | expectancy_r | profit_factor | win_rate | max_dd% | max_consec_loss | gate |",
             "|---|---|---|---|---|---|---|---|---|"]
    per_symbol = (payload or {}).get("per_symbol") or {}
    if not per_symbol:
        lines.append("| _no closed trades_ | | | | | | | | |")
        return lines
    for sym in sorted(per_symbol):
        m = per_symbol[sym]
        status = live_gates.symbol_trade_status(sym, cfg)
        gate_ok = live_gates.all_ok(live_gates.evaluate_symbol_readiness(m, sym, cfg))
        lines.append(
            f"| {sym} | {status} | {m.get('trades')} | {_num(m.get('expectancy_r'))} | "
            f"{_num(m.get('profit_factor'))} | {_pct(m.get('win_rate'))} | "
            f"{_num(m.get('max_drawdown_pct'), 2)} | {m.get('max_consecutive_losses')} | "
            f"{'PASS' if gate_ok else 'FAIL'} |"
        )
    return lines


def _rank_table(payload: dict, cfg: dict) -> list:
    lines = ["## Per-setup-rank readiness", "",
             "| rank | enabled | trades | expectancy_r | profit_factor | win_rate | gate |",
             "|---|---|---|---|---|---|---|"]
    per_rank = (payload or {}).get("per_rank") or {}
    if not per_rank:
        lines.append("| _no closed trades_ | | | | | | |")
        return lines
    for rk in sorted(per_rank):
        m = per_rank[rk]
        enabled = bool(live_gates._get(cfg, "per_rank_gates", rk, "enabled", default=False))
        gate_ok = live_gates.all_ok(live_gates.evaluate_setup_rank_readiness(m, rk, cfg))
        lines.append(
            f"| {rk} | {'yes' if enabled else 'no'} | {m.get('trades')} | "
            f"{_num(m.get('expectancy_r'))} | {_num(m.get('profit_factor'))} | "
            f"{_pct(m.get('win_rate'))} | {'PASS' if gate_ok else 'FAIL'} |"
        )
    return lines


def _epoch_section(payload: Optional[dict]) -> list:
    """The current-strategy-epoch block, labelled as the gate's actual source.

    Rendered whenever the payload carries the block, so an operator can never
    mistake the diagnostic canonical numbers above for the ones the gate used.
    """
    block = (payload or {}).get("current_strategy_epoch")
    authoritative = (payload or {}).get("authoritative_scope") == "current_strategy_epoch"
    lines = ["## Current strategy epoch", ""]
    if not isinstance(block, dict):
        lines.append(
            "- _no strategy epoch configured; the gate is judging the "
            "canonical-scope metrics above._")
        return lines

    lines.append(
        "- **THIS is the authoritative gate source.** The canonical metrics "
        "above are diagnostic history only and did not decide the verdict."
        if authoritative else
        "- **WARNING: an epoch block is present but `authoritative_scope` "
        "does not name it. The gate fails closed in this state.**"
    )
    target = block.get("target_r_eligible_trades")
    lines += [
        f"- epoch: `{block.get('strategy_epoch_id')}`   "
        f"activated: `{block.get('strategy_epoch_since_utc')}`",
        f"- progress: **{block.get('r_eligible_trades')} / {target}** "
        f"R-eligible trades   (remaining: "
        f"{block.get('remaining_r_eligible_trades')})",
        f"- epoch trades: {block.get('trades')}   "
        f"A: {block.get('a_trades')}   B: {block.get('b_trades')}   "
        f"unknown rank: {block.get('unknown_rank_trades')}",
        f"- expectancy_r: **{_num(block.get('expectancy_r'))}**   "
        f"profit_factor(R): **{_num(block.get('profit_factor'))}**   "
        f"win_rate: **{_pct(block.get('win_rate'))}**",
        f"- max_drawdown_pct: **{_num(block.get('max_drawdown_pct'), 2)}**   "
        f"max_consecutive_losses: **{block.get('max_consecutive_losses')}**",
        f"- meets trade target: **{_num(block.get('meets_trade_target'))}**",
    ]
    failures = block.get("data_quality_failures") or []
    if failures:
        lines.append("- epoch data-quality failures (these block live):")
        for f in failures:
            lines.append(f"  - {f}")
    lines.append(
        "- `n/a` above means the statistic is UNDEFINED at this sample size; "
        "it is never reported as 0 and never satisfies a gate."
    )
    return lines


def render_readiness_markdown(payload: Optional[dict], cfg: dict,
                              gate_ok: bool, gate_reasons: list, *,
                              mae_summary: Optional[dict] = None,
                              latest_signal_statuses: Optional[dict] = None,
                              generated_at: str = "") -> str:
    """Full human-readable readiness report (Markdown)."""
    verdict = "LIVE READY" if gate_ok else "LIVE BLOCKED"
    lines = [
        "# Live-readiness report",
        "",
        f"**Overall verdict: {verdict}**",
        "",
    ]
    if payload:
        lines += [
            f"- authoritative scope: `{payload.get('authoritative_scope') or payload.get('scope')}`",
            f"- diagnostic scope: `{payload.get('scope')}`   trades: {payload.get('trades')}   "
            f"r_eligible: {payload.get('r_eligible_trades')}",
            f"- expectancy_r: **{_num(payload.get('expectancy_r'))}**   "
            f"profit_factor(R): **{_num(payload.get('profit_factor'))}**   "
            f"win_rate: **{_pct(payload.get('win_rate'))}**",
            f"- max_drawdown_pct: **{_num(payload.get('max_drawdown_pct'), 2)}**   "
            f"max_consecutive_losses: **{payload.get('max_consecutive_losses')}**",
            f"- readiness generated_at_utc: `{payload.get('generated_at_utc')}`",
        ]
    else:
        lines.append("- _no readiness payload (no closed trades; gate fails closed)_")
    lines.append("")

    lines += _epoch_section(payload)
    lines.append("")

    # Failed gates with current / required / suggested action (reasons already
    # carry that detail from the gate). This is the authoritative blocked list.
    lines += ["## Failed gates", ""]
    if gate_ok:
        lines.append("- none — all gates pass.")
    elif gate_reasons:
        for r in gate_reasons:
            lines.append(f"- {r}")
    else:
        lines.append("- (gate reported not-ready but gave no reasons)")
    lines.append("")

    lines += _symbol_table(payload, cfg)
    lines.append("")
    lines += _rank_table(payload, cfg)
    lines.append("")

    # B-tier execution summary.
    #
    # The qualifier states what B-tier execution actually IS right now. It used
    # to read "(signals are logged, not traded)", which was true only while
    # b_tier_trade_enabled was false; once B-tier began executing in paper that
    # line asserted the opposite of reality.
    #
    # "paper execution" is deliberately narrow: enabling B-tier for PAPER is not
    # approval to trade it live. Live eligibility is a separate decision owned by
    # the per_rank_gates.B.enabled gate, which this line does not describe and
    # must never be read as satisfying.
    b_metrics = ((payload or {}).get("per_rank") or {}).get("B")
    lines += ["## B-tier (observation-only)", ""]
    b_exec_enabled = bool(live_gates._get(cfg, "execution", "b_tier_trade_enabled", default=False))
    lines.append(
        "- execution enabled: **yes** (paper execution; not approved for live)"
        if b_exec_enabled else
        "- execution enabled: **no**"
    )
    if b_metrics:
        lines.append(
            f"- observed: trades={b_metrics.get('trades')} "
            f"expectancy_r={_num(b_metrics.get('expectancy_r'))} "
            f"profit_factor={_num(b_metrics.get('profit_factor'))} "
            f"win_rate={_pct(b_metrics.get('win_rate'))}"
        )
    else:
        lines.append("- observed: (no B-tier closed trades in window)")
    lines.append("")

    # Status-consistency summary
    lines += ["## Status consistency", "",
              "- latest_signal JSON and signals_*.csv share one finalizer; a "
              "QUEUED/SUBMITTED status is never written without a real backing "
              "pending order."]
    if latest_signal_statuses:
        dist = ", ".join(f"{k}={v}" for k, v in sorted(latest_signal_statuses.items()))
        lines.append(f"- current latest_signal execution_status distribution: {dist}")
    lines.append("")

    if mae_summary is not None:
        lines.append(render_mae_mfe_markdown(mae_summary))

    if generated_at:
        lines += ["", f"_report generated at {generated_at}_"]
    return "\n".join(lines) + "\n"
