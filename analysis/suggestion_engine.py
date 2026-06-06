"""Rule-based suggestion engine.

Reads the analyzer report and emits human-readable recommendations. Every
rule has:
  - a name
  - a condition (pure function over the report)
  - a message template

No machine learning, no opaque scoring. Each suggestion is reproducible from
the report alone, and you can grep the codebase to see why any line was
emitted.

Adding a new rule is intentionally a code change, not a config change — that
is the whole point of "controlled evolution". A rule appearing here is a
hypothesis about strategy edge, and it should pass code review.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional


# Threshold defaults. These are *suggestion thresholds* — i.e. they decide
# when we surface a recommendation. They never modify the live config.
NEG_EXPECTANCY = -0.05      # bucket-level expectancy below this is bad
STRONG_NEG_EXPECTANCY = -0.20
GOOD_EXPECTANCY = 0.10
LOW_PROFIT_FACTOR = 0.95
HIGH_PROFIT_FACTOR = 1.50
MIN_BUCKET = 10             # mirror analyzer.MIN_BUCKET_TRADES

# Execution-safety thresholds. Tuned for "this happened more than once,
# so it's probably not a one-off network blip" — alert/warn rules below
# escalate immediately on any occurrence of critical events but only
# escalate on repetition for soft failures.
REPEAT_SYMBOL_THRESHOLD = 2

# Defaults the bot ships with. Used to suggest reviewable bumps in the
# config_suggestions JSON. These are NOT applied automatically anywhere —
# strategy_config.json is owned by humans.
DEFAULT_POST_SUBMIT_POLL_ATTEMPTS = 10
DEFAULT_POST_SUBMIT_POLL_SLEEP_SECONDS = 1


@dataclass
class Suggestion:
    rule: str
    severity: str   # "info" | "warn" | "alert"
    message: str
    evidence: dict


def suggest(report: dict) -> List[Suggestion]:
    out: List[Suggestion] = []
    for rule in _RULES:
        out.extend(rule(report))
    out.sort(key=lambda s: _severity_rank(s.severity))
    return out


def render_text(suggestions: List[Suggestion]) -> str:
    if not suggestions:
        return "No suggestions. Either you're early or the buckets are too small."
    lines = []
    for s in suggestions:
        lines.append(f"[{s.severity.upper():5}] ({s.rule}) {s.message}")
    return "\n".join(lines)


# ---- rules ------------------------------------------------------------
# Each rule is a function taking the report dict and returning suggestions.

def _r_b_tier_underperform(report: dict) -> List[Suggestion]:
    out = []
    by_rank = report.get("breakdowns", {}).get("by_setup_rank", {})
    a = by_rank.get("A", {})
    b = by_rank.get("B", {})
    if _has_metrics(b) and _has_metrics(a):
        if b["expectancy_r"] < NEG_EXPECTANCY and a["expectancy_r"] > 0:
            out.append(Suggestion(
                rule="b_tier_underperform",
                severity="warn",
                message=(
                    f"B-tier setups have negative expectancy "
                    f"({b['expectancy_r']:+.2f}R, n={b['trade_count']}) while "
                    f"A-tier is positive ({a['expectancy_r']:+.2f}R). "
                    f"Consider reducing b_tier_size_mult or disabling B-tier "
                    f"entries until expectancy recovers."
                ),
                evidence={"A": a, "B": b},
            ))
    return out


def _r_negative_symbol_buckets(report: dict) -> List[Suggestion]:
    out = []
    by_sym = report.get("breakdowns", {}).get("by_symbol", {})
    for sym, m in by_sym.items():
        if not _has_metrics(m):
            continue
        if m["expectancy_r"] < STRONG_NEG_EXPECTANCY:
            out.append(Suggestion(
                rule="symbol_strong_negative",
                severity="alert",
                message=(
                    f"{sym} expectancy is strongly negative "
                    f"({m['expectancy_r']:+.2f}R over {m['trade_count']} trades). "
                    f"Investigate before adding more risk to this symbol."
                ),
                evidence={sym: m},
            ))
        elif m["expectancy_r"] < NEG_EXPECTANCY:
            out.append(Suggestion(
                rule="symbol_negative",
                severity="warn",
                message=(
                    f"{sym} expectancy {m['expectancy_r']:+.2f}R "
                    f"(n={m['trade_count']}). Watchlist; do not promote sizing."
                ),
                evidence={sym: m},
            ))
    return out


def _r_direction_skew(report: dict) -> List[Suggestion]:
    out = []
    by_dir = report.get("breakdowns", {}).get("by_direction", {})
    long_m = by_dir.get("BUY", {})
    short_m = by_dir.get("SELL", {})
    if _has_metrics(long_m) and _has_metrics(short_m):
        diff = long_m["expectancy_r"] - short_m["expectancy_r"]
        if abs(diff) >= 0.20:
            worse = "SELL" if diff > 0 else "BUY"
            better = "BUY" if diff > 0 else "SELL"
            out.append(Suggestion(
                rule="direction_skew",
                severity="warn",
                message=(
                    f"{better} setups outperform {worse} by "
                    f"{abs(diff):.2f}R per trade. Consider asymmetric sizing or "
                    f"tightening filters on the underperforming direction."
                ),
                evidence={"BUY": long_m, "SELL": short_m},
            ))
    return out


def _r_hour_dead_zones(report: dict) -> List[Suggestion]:
    out = []
    by_hour = report.get("breakdowns", {}).get("by_hour", {})
    for hr, m in by_hour.items():
        if not _has_metrics(m):
            continue
        if m["expectancy_r"] < NEG_EXPECTANCY and m["trade_count"] >= MIN_BUCKET:
            out.append(Suggestion(
                rule="hour_negative",
                severity="info",
                message=(
                    f"Hour {hr}:00 UTC has {m['expectancy_r']:+.2f}R expectancy "
                    f"over {m['trade_count']} trades. Possible dead zone; "
                    f"consider a session filter, but verify this is not noise."
                ),
                evidence={hr: m},
            ))
    return out


def _r_exit_reason_skew(report: dict) -> List[Suggestion]:
    out = []
    by_reason = report.get("breakdowns", {}).get("by_exit_reason", {})
    tp = by_reason.get("take_profit", {})
    sl = by_reason.get("stop_loss", {})
    if _has_metrics(tp) and _has_metrics(sl):
        tp_n = tp["trade_count"]
        sl_n = sl["trade_count"]
        total = tp_n + sl_n
        if total >= MIN_BUCKET and sl_n / total > 0.70:
            out.append(Suggestion(
                rule="sl_dominant",
                severity="warn",
                message=(
                    f"{sl_n}/{total} closes hit the stop loss. Either the "
                    f"SL distance is too tight for the strategy's noise "
                    f"profile, or entries are mistimed. Inspect ATR multiplier "
                    f"and entry rules before adding more filters."
                ),
                evidence={"take_profit": tp, "stop_loss": sl},
            ))
    return out


def _r_atr_regime(report: dict) -> List[Suggestion]:
    out = []
    by_atr = report.get("breakdowns", {}).get("by_atr_regime", {})
    for label in ("low_vol", "high_vol"):
        m = by_atr.get(label, {})
        if not _has_metrics(m):
            continue
        if m["expectancy_r"] < NEG_EXPECTANCY:
            out.append(Suggestion(
                rule="atr_regime_negative",
                severity="info",
                message=(
                    f"ATR regime '{label}' has {m['expectancy_r']:+.2f}R "
                    f"(n={m['trade_count']}). Strategy may be regime-sensitive; "
                    f"consider gating entries by ATR percentile."
                ),
                evidence={label: m},
            ))
    return out


def _r_dominant_rejection_reason(report: dict) -> List[Suggestion]:
    out = []
    rejs = report.get("rejections", {})
    total = rejs.get("total", 0)
    if total < 30:
        return out
    by_reason = rejs.get("by_reason", {})
    for reason, count in list(by_reason.items())[:3]:
        share = count / total
        if share >= 0.40:
            out.append(Suggestion(
                rule="dominant_rejection_reason",
                severity="info",
                message=(
                    f"Rejection reason '{reason}' fires on {share:.0%} of "
                    f"blocked entries ({count}/{total}). Worth inspecting "
                    f"whether this filter is doing useful work or just "
                    f"cutting volume — pair this with closed-trade outcomes "
                    f"on adjacent days."
                ),
                evidence={"reason": reason, "count": count, "total": total},
            ))
    return out


def _r_overall_health(report: dict) -> List[Suggestion]:
    out = []
    o = report.get("overall", {})
    if not _has_metrics(o):
        return out
    if o["expectancy_r"] >= GOOD_EXPECTANCY and o["profit_factor"] != "inf":
        out.append(Suggestion(
            rule="overall_healthy",
            severity="info",
            message=(
                f"Overall expectancy {o['expectancy_r']:+.2f}R, profit factor "
                f"{o['profit_factor']}, n={o['trade_count']}. Bot is in an "
                f"acceptable regime — change nothing without a stronger reason."
            ),
            evidence={"overall": o},
        ))
    if o.get("profit_factor") != "inf" and isinstance(o.get("profit_factor"), (int, float)):
        if o["profit_factor"] < LOW_PROFIT_FACTOR and o["trade_count"] >= 50:
            out.append(Suggestion(
                rule="overall_unhealthy",
                severity="alert",
                message=(
                    f"Profit factor {o['profit_factor']} below {LOW_PROFIT_FACTOR} "
                    f"after {o['trade_count']} trades. Pause live ramp; do not "
                    f"add filters until the analyzer shows where losses concentrate."
                ),
                evidence={"overall": o},
            ))
    return out


def _r_stop_attach_failed(report: dict) -> List[Suggestion]:
    safety = report.get("execution_safety", {}) or {}
    n = int(safety.get("stop_attach_failed_count", 0) or 0)
    if n <= 0:
        return []
    return [Suggestion(
        rule="stop_attach_failed",
        severity="alert",
        message=(
            f"STOP_ATTACH_FAILED fired {n} time(s). The bot was unable to "
            f"attach a stop-loss after a market entry; positions reach this "
            f"path with no downside protection. Review submit_stop_loss_order "
            f"for symbols flagged in execution_safety.by_symbol and confirm "
            f"the emergency flatten ran. This is not a tunable threshold — "
            f"it indicates a real broker/API failure path."
        ),
        evidence={"count": n, "by_symbol": safety.get("by_symbol", {})},
    )]


def _r_emergency_flatten(report: dict) -> List[Suggestion]:
    safety = report.get("execution_safety", {}) or {}
    n = int(safety.get("emergency_flatten_count", 0) or 0)
    if n <= 0:
        return []
    return [Suggestion(
        rule="emergency_flatten_after_stop_fail",
        severity="alert",
        message=(
            f"EMERGENCY_FLATTEN_AFTER_STOP_FAIL fired {n} time(s). A "
            f"position was force-closed because the protective stop could "
            f"not be attached. Inspect the surrounding context (broker "
            f"throttling, halted symbols, fractional rounding) before "
            f"raising risk per trade or expanding the symbol universe."
        ),
        evidence={"count": n},
    )]


def _r_stop_attach_deferred(report: dict) -> List[Suggestion]:
    safety = report.get("execution_safety", {}) or {}
    n = int(safety.get("stop_attach_deferred_count", 0) or 0)
    if n <= 0:
        return []
    return [Suggestion(
        rule="stop_attach_deferred",
        severity="warn",
        message=(
            f"STOP_ATTACH_DEFERRED fired {n} time(s). The market order had "
            f"not produced a visible position by the time the bot polled; "
            f"protection was deferred to the next run. Consider raising "
            f"post_submit_poll_attempts or post_submit_poll_sleep_seconds, "
            f"and confirm check_and_protect picked up the symbol on the "
            f"following loop."
        ),
        evidence={"count": n},
    )]


def _r_partial_or_timeout(report: dict) -> List[Suggestion]:
    safety = report.get("execution_safety", {}) or {}
    n = int(safety.get("stop_attached_partial_or_timeout_count", 0) or 0)
    if n <= 0:
        return []
    return [Suggestion(
        rule="stop_attached_partial_or_timeout",
        severity="warn",
        message=(
            f"STOP_ATTACHED_PARTIAL_OR_TIMEOUT fired {n} time(s). The "
            f"parent market order had not reached a terminal state in time; "
            f"the bot attached a stop sized to the partially-filled qty and "
            f"relies on the next-run UNDERPROTECTED check to repair. Bumping "
            f"post_submit_poll_attempts is the cheapest fix."
        ),
        evidence={"count": n},
    )]


def _r_safety_recovery(report: dict) -> List[Suggestion]:
    safety = report.get("execution_safety", {}) or {}
    n = int(safety.get("safety_recovery_count", 0) or 0)
    if n <= 0:
        return []
    severity = "warn" if n >= 3 else "info"
    return [Suggestion(
        rule="safety_recovery",
        severity=severity,
        message=(
            f"SAFETY_RECOVERY fired {n} time(s). Recovery worked, but it "
            f"means the bot detected an execution mismatch (partial fill "
            f"or stale protection) and had to re-protect the position. "
            f"Repeated occurrences point at a broker latency / partial-fill "
            f"interaction that's worth investigating before scaling risk."
        ),
        evidence={"count": n, "by_reason": safety.get("by_reason", {})},
    )]


def _r_repeat_per_symbol(report: dict) -> List[Suggestion]:
    """A single offender hitting the same recovery branch multiple times is
    a much stronger signal than the same total spread across the book."""
    safety = report.get("execution_safety", {}) or {}
    by_symbol = safety.get("by_symbol", {}) or {}
    out: List[Suggestion] = []
    for sym, per in by_symbol.items():
        rec = int(per.get("SAFETY_RECOVERY", 0) or 0)
        if rec >= REPEAT_SYMBOL_THRESHOLD:
            out.append(Suggestion(
                rule="symbol_repeated_safety_recovery",
                severity="warn",
                message=(
                    f"{sym} required SAFETY_RECOVERY {rec} times. That's "
                    f"a pattern, not a blip. Inspect partial-fill behavior "
                    f"and consider tightening post-submit polling for this "
                    f"symbol before adding more size."
                ),
                evidence={sym: per},
            ))
        partial = int(per.get("STOP_ATTACHED_PARTIAL_OR_TIMEOUT", 0) or 0)
        if partial >= REPEAT_SYMBOL_THRESHOLD:
            out.append(Suggestion(
                rule="symbol_repeated_partial_or_timeout",
                severity="warn",
                message=(
                    f"{sym} hit STOP_ATTACHED_PARTIAL_OR_TIMEOUT {partial} "
                    f"times. Either parent fills are routinely slow on this "
                    f"symbol or the polling window is too short. Raise "
                    f"post_submit_poll_attempts and re-run analysis."
                ),
                evidence={sym: per},
            ))
    return out


def _r_order_blocked_breakdown(report: dict) -> List[Suggestion]:
    """Surface ORDER_BLOCKED so the strategy author can see when filters
    are doing useful work vs just cutting volume."""
    safety = report.get("execution_safety", {}) or {}
    n = int(safety.get("order_blocked_count", 0) or 0)
    if n <= 0:
        return []
    by_reason = safety.get("by_reason", {}) or {}
    top = list(by_reason.items())[:3]
    if top:
        breakdown = ", ".join(f"{r}={c}" for r, c in top)
    else:
        breakdown = "(no reasons logged)"
    return [Suggestion(
        rule="order_blocked_summary",
        severity="info",
        message=(
            f"ORDER_BLOCKED fired {n} time(s). Top reasons: {breakdown}. "
            f"Cross-reference these with realized expectancy on adjacent "
            f"days to confirm each filter is doing useful work, not just "
            f"cutting volume."
        ),
        evidence={"count": n, "by_reason": by_reason},
    )]


_RULES: List[Callable[[dict], List[Suggestion]]] = [
    _r_overall_health,
    _r_b_tier_underperform,
    _r_negative_symbol_buckets,
    _r_direction_skew,
    _r_hour_dead_zones,
    _r_atr_regime,
    _r_exit_reason_skew,
    _r_dominant_rejection_reason,
    _r_stop_attach_failed,
    _r_emergency_flatten,
    _r_stop_attach_deferred,
    _r_partial_or_timeout,
    _r_safety_recovery,
    _r_repeat_per_symbol,
    _r_order_blocked_breakdown,
]


# ---- reviewable config suggestions ------------------------------------
# These are NOT applied to strategy_config.json. They are written to a
# separate file under reports/ for a human to review, edit, and merge by
# hand. The whole point of this pipeline is to keep the trading loop free
# of self-modifying behavior.

def build_config_suggestions(report: dict) -> Dict[str, Dict[str, dict]]:
    """Return a nested dict of suggested-but-not-applied config tweaks.

    Empty dict means there's nothing to suggest. The caller decides
    whether to write the file at all (skip writing on empty).
    """
    safety = report.get("execution_safety", {}) or {}
    out: Dict[str, Dict[str, dict]] = {}

    partial = int(safety.get("stop_attached_partial_or_timeout_count", 0) or 0)
    deferred = int(safety.get("stop_attach_deferred_count", 0) or 0)

    if partial > 0 or deferred > 0:
        # Bump polling so the parent has more time to reach FILLED before
        # we snapshot the position. Suggested step is +50%, rounded.
        suggested_attempts = int(round(DEFAULT_POST_SUBMIT_POLL_ATTEMPTS * 1.5))
        reason_bits = []
        if partial > 0:
            reason_bits.append(
                f"STOP_ATTACHED_PARTIAL_OR_TIMEOUT occurred ({partial})"
            )
        if deferred > 0:
            reason_bits.append(
                f"STOP_ATTACH_DEFERRED occurred ({deferred})"
            )
        out.setdefault("execution", {})["post_submit_poll_attempts"] = {
            "current": DEFAULT_POST_SUBMIT_POLL_ATTEMPTS,
            "suggested": suggested_attempts,
            "reason": "; ".join(reason_bits),
        }

    flatten = int(safety.get("emergency_flatten_count", 0) or 0)
    failed = int(safety.get("stop_attach_failed_count", 0) or 0)
    if flatten > 0 or failed > 0:
        out.setdefault("execution", {})["review_required"] = {
            "current": False,
            "suggested": True,
            "reason": (
                f"emergency_flatten_count={flatten}, "
                f"stop_attach_failed_count={failed} - investigate before "
                f"any further parameter tuning"
            ),
        }

    return out


def write_config_suggestions(report: dict, out_path: str) -> Optional[str]:
    """Write build_config_suggestions(report) to JSON and return the path.

    Returns None and writes nothing when there is nothing to suggest, so
    the caller can skip noise on healthy runs.
    """
    payload = build_config_suggestions(report)
    if not payload:
        return None
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, sort_keys=True)
    return out_path


# ---- helpers ----------------------------------------------------------

def _has_metrics(m: dict) -> bool:
    if not isinstance(m, dict):
        return False
    if "trade_count" not in m:
        return False
    if m.get("trade_count", 0) < MIN_BUCKET:
        return False
    return "expectancy_r" in m


_SEVERITY_ORDER = {"alert": 0, "warn": 1, "info": 2}


def _severity_rank(s: str) -> int:
    return _SEVERITY_ORDER.get(s, 99)
