"""READ-ONLY reader for the analytics and live-readiness reports.

This module opens report files and nothing else. It:

  * never imports or executes the trading engine (no bot_config, no live_gates,
    no stock_bot_1h, no analysis package),
  * never contacts a broker,
  * never runs run_analysis.py or any other process,
  * never writes, normalises, repairs or replaces a file,
  * never touches closed_trades.csv or any runtime artifact.

It returns ONE stable payload schema on every path. Anything that could not be
positively read stays ``None`` and is rendered UNKNOWN by the frontend - never
0, never NONE, never an assumed default.

SOURCES (all read-only)

  reports/live_readiness.json        canonical-scope readiness metrics and the
                                     report's own generated_at_utc
  reports/live_readiness_report.md   the AUTHORITATIVE verdict line and the
                                     failed-gate list; no other file states a
                                     verdict
  reports/analytics_summary.json     canonical_window / full_history overall
                                     metric blocks, used to cross-check
  reports/report_<stamp>.json        dollar-denominated totals (net_pnl,
                                     max_drawdown, win/loss counts) for the
                                     FULL history only
  strategy_config.json               live_gates{} - the authoritative readiness
                                     thresholds. Read as plain JSON; the engine
                                     is never imported to obtain them.

SCOPE WARNING
    The readiness verdict is computed over the CANONICAL window (trades since
    ``canonical_since``). The dollar totals exist only for the FULL history.
    They are therefore reported in separate fields carrying an explicit scope
    label, and a warning is emitted whenever the two scopes disagree. They are
    never silently blended into one headline number.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone


UNKNOWN = "UNKNOWN"

STATUS_OK = "OK"
STATUS_STALE = "STALE"
STATUS_MISSING = "MISSING"
STATUS_MALFORMED = "MALFORMED"
STATUS_UNKNOWN = "UNKNOWN"

VERDICT_BLOCKED = "LIVE_BLOCKED"
VERDICT_READY_FOR_REVIEW = "READY_FOR_REVIEW"
VERDICT_UNKNOWN = "UNKNOWN"

# Staleness threshold. The engine already defines this contract as
# stock_bot_1h.LIVE_READINESS_MAX_AGE_HOURS = 48 and gates live trading on it
# (readiness_is_fresh()). The value is mirrored here rather than imported so
# this module stays free of the trading engine; a test asserts the two never
# drift apart.
STALE_AFTER_HOURS = 48.0

REPORTS_DIRNAME = "reports"
READINESS_JSON = "live_readiness.json"
READINESS_MD = "live_readiness_report.md"
ANALYTICS_JSON = "analytics_summary.json"
STRATEGY_CONFIG = "strategy_config.json"

# Verdict line emitted by analysis/readiness_report.py:
#     **Overall verdict: LIVE BLOCKED**  /  **Overall verdict: LIVE READY**
_VERDICT_RE = re.compile(r"\*\*Overall verdict:\s*(.+?)\s*\*\*", re.I)
_FAILED_HEADING_RE = re.compile(r"^##\s+Failed gates\s*$", re.I)
_HEADING_RE = re.compile(r"^##\s+")
_BULLET_RE = re.compile(r"^\s*-\s+(.*\S)\s*$")
# "- none — all gates pass." is the generator's explicit all-clear line.
_NONE_BULLET_RE = re.compile(r"^none\b", re.I)

# Floats parsed from two different files are rounded differently (6dp vs 4dp),
# so a cross-check must tolerate rounding rather than report a false conflict.
_FLOAT_TOLERANCE = 1e-3


def _num(value):
    """Return a finite number, or None. An explicit 0 stays 0."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return value
    return None


def _int(value):
    n = _num(value)
    if n is None:
        return None
    try:
        return int(n)
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_iso(text):
    if not isinstance(text, str) or not text.strip():
        return None
    raw = text.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class AnalyticsReader:
    """Read-only view of the analytics + live-readiness reports."""

    def __init__(self, project_root, now=None):
        self.project_root = os.path.abspath(str(project_root))
        self._now = now                      # injectable clock for tests

    # ---- helpers ----------------------------------------------------------
    def _path(self, *parts):
        return os.path.join(self.project_root, *parts)

    def _relative(self, path):
        """Report-relative name only - never an absolute path to the UI."""
        try:
            return os.path.relpath(path, self.project_root).replace("\\", "/")
        except Exception:
            return os.path.basename(path)

    def _now_utc(self):
        if self._now is not None:
            return self._now() if callable(self._now) else self._now
        return datetime.now(timezone.utc)

    def _read_json(self, path, problems, label):
        """(data, state) where state is OK / MISSING / MALFORMED."""
        if not os.path.isfile(path):
            return None, STATUS_MISSING
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except json.JSONDecodeError as e:
            # Position only - never the file's contents.
            problems.append("%s is not valid JSON (line %s, column %s)"
                            % (label, e.lineno, e.colno))
            return None, STATUS_MALFORMED
        except (OSError, UnicodeDecodeError) as e:
            problems.append("%s could not be read (%s)" % (label, type(e).__name__))
            return None, STATUS_MALFORMED
        if not isinstance(data, dict):
            problems.append("%s root is %s, expected an object"
                            % (label, type(data).__name__))
            return None, STATUS_MALFORMED
        return data, STATUS_OK

    def _read_text(self, path, problems, label):
        if not os.path.isfile(path):
            return None, STATUS_MISSING
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return handle.read(), STATUS_OK
        except (OSError, UnicodeDecodeError) as e:
            problems.append("%s could not be read (%s)" % (label, type(e).__name__))
            return None, STATUS_MALFORMED

    # ---- markdown verdict + failed gates ----------------------------------
    @staticmethod
    def parse_readiness_markdown(text):
        """Extract the verdict and the failed-gate list.

        Returns ``(verdict, failed_gates, gates_available)``. ``gates_available``
        is False when the document carries no "## Failed gates" section at all,
        so the caller can distinguish "no failures" from "not reported" - an
        absent list must never render as "all gates passed".
        """
        if not isinstance(text, str):
            return VERDICT_UNKNOWN, [], False

        verdict = VERDICT_UNKNOWN
        match = _VERDICT_RE.search(text)
        if match:
            raw = match.group(1).strip().upper()
            if raw == "LIVE READY":
                # Never "GO LIVE": the report clearing its gates authorises a
                # human review, nothing more.
                verdict = VERDICT_READY_FOR_REVIEW
            elif raw == "LIVE BLOCKED":
                verdict = VERDICT_BLOCKED

        gates, gates_available, in_section = [], False, False
        for line in text.splitlines():
            if _FAILED_HEADING_RE.match(line.strip()):
                in_section, gates_available = True, True
                continue
            if in_section and _HEADING_RE.match(line.strip()):
                break
            if not in_section:
                continue
            bullet = _BULLET_RE.match(line)
            if not bullet:
                continue
            item = bullet.group(1)
            if _NONE_BULLET_RE.match(item):
                continue                      # explicit "none - all gates pass"
            gates.append(item)
        return verdict, gates, gates_available

    # ---- thresholds -------------------------------------------------------
    def read_targets(self, problems):
        """Authoritative readiness thresholds from strategy_config.json.

        Read as plain JSON. The engine is never imported, and the file is never
        written. Missing values stay None so the panel shows UNKNOWN rather
        than a hardcoded number.
        """
        path = self._path(STRATEGY_CONFIG)
        data, state = self._read_json(path, problems, STRATEGY_CONFIG)
        if state != STATUS_OK or not isinstance(data.get("live_gates"), dict):
            if state == STATUS_MISSING:
                problems.append("%s not found; readiness targets are UNKNOWN"
                                % STRATEGY_CONFIG)
            elif state == STATUS_OK:
                problems.append("%s has no live_gates section; targets are UNKNOWN"
                                % STRATEGY_CONFIG)
            return {}, None
        gates = data["live_gates"]
        return {
            "target_trades": _int(gates.get("min_trades_before_live")),
            "target_expectancy_r": _num(gates.get("min_expectancy_r_before_live")),
            "target_profit_factor": _num(gates.get("min_profit_factor_before_live")),
            "target_max_drawdown_pct": _num(gates.get("max_backtest_dd_before_live")),
            "target_max_consecutive_losses": _int(gates.get("max_consecutive_losses")),
        }, self._relative(path)

    # ---- the payload ------------------------------------------------------
    def empty_payload(self, status=STATUS_UNKNOWN):
        """The one stable schema. Every path returns exactly these keys."""
        return {
            "status": status,
            "verdict": VERDICT_UNKNOWN,
            "generated_at": None,
            "age_seconds": None,
            "is_stale": None,
            "stale_after_hours": STALE_AFTER_HOURS,
            "scope": None,
            "trades": None,
            "r_eligible_trades": None,
            "excluded_trades": None,
            "target_trades": None,
            "remaining_trades": None,
            "wins": None,
            "losses": None,
            "win_rate": None,
            "expectancy_r": None,
            "profit_factor": None,
            "max_drawdown_pct": None,
            "max_consecutive_losses": None,
            "net_pnl": None,
            "net_pnl_scope": None,
            "max_drawdown": None,
            "max_drawdown_scope": None,
            "target_expectancy_r": None,
            "target_profit_factor": None,
            "target_max_drawdown_pct": None,
            "target_max_consecutive_losses": None,
            "failed_gates": [],
            "failed_gates_available": False,
            "passed_gates": [],
            "passed_gates_available": False,
            "warnings": [],
            "source_files": [],
        }

    def get_analytics_status(self):
        """Read every report and return the stable payload. Never raises."""
        try:
            return self._collect()
        except Exception as e:      # pragma: no cover - defensive only
            payload = self.empty_payload(STATUS_UNKNOWN)
            payload["warnings"].append(
                "analytics reader failed (%s)" % type(e).__name__)
            return payload

    def _collect(self):
        problems = []
        payload = self.empty_payload()
        sources = []

        # ---- readiness metrics (canonical scope) --------------------------
        readiness_path = self._path(REPORTS_DIRNAME, READINESS_JSON)
        readiness, readiness_state = self._read_json(
            readiness_path, problems, READINESS_JSON)
        if readiness_state == STATUS_OK:
            sources.append(self._relative(readiness_path))
            payload.update({
                "scope": readiness.get("scope")
                         if isinstance(readiness.get("scope"), str) else None,
                "trades": _int(readiness.get("trades")),
                "r_eligible_trades": _int(readiness.get("r_eligible_trades")),
                "excluded_trades": _int(readiness.get("excluded_pre_since_trades")),
                "expectancy_r": _num(readiness.get("expectancy_r")),
                "profit_factor": _num(readiness.get("profit_factor")),
                "win_rate": _num(readiness.get("win_rate")),
                "max_drawdown_pct": _num(readiness.get("max_drawdown_pct")),
                "max_consecutive_losses": _int(
                    readiness.get("max_consecutive_losses")),
            })
            generated = readiness.get("generated_at_utc")
            if isinstance(generated, str) and generated.strip():
                payload["generated_at"] = generated.strip()

            # Dollar totals come from the analyzer report this readiness run was
            # produced from. They are FULL-HISTORY scope, so every one of them
            # carries an explicit scope label and is never merged into the
            # canonical R-metrics above.
            dollars = self.read_dollar_totals(
                readiness.get("source_report"), problems)
            if dollars:
                scope_label = "full_history"
                if dollars.get("net_pnl") is not None:
                    payload["net_pnl"] = dollars["net_pnl"]
                    payload["net_pnl_scope"] = scope_label
                if dollars.get("max_drawdown") is not None:
                    payload["max_drawdown"] = dollars["max_drawdown"]
                    payload["max_drawdown_scope"] = scope_label
                payload["wins"] = dollars.get("wins")
                payload["losses"] = dollars.get("losses")
                if dollars.get("source"):
                    sources.append(dollars["source"])

        # ---- verdict + failed gates (authoritative) -----------------------
        md_path = self._path(REPORTS_DIRNAME, READINESS_MD)
        md_text, md_state = self._read_text(md_path, problems, READINESS_MD)
        if md_state == STATUS_OK:
            sources.append(self._relative(md_path))
            verdict, gates, gates_available = self.parse_readiness_markdown(md_text)
            payload["verdict"] = verdict
            payload["failed_gates"] = gates
            payload["failed_gates_available"] = gates_available
            if verdict == VERDICT_UNKNOWN:
                problems.append(
                    "%s states no recognisable overall verdict" % READINESS_MD)
        else:
            problems.append(
                "%s is unavailable; the readiness verdict is UNKNOWN and the "
                "panel must stay blocked" % READINESS_MD)

        # The report enumerates FAILED gates only; it never lists the passing
        # ones. Say so rather than implying an empty list means all-clear.
        payload["passed_gates"] = []
        payload["passed_gates_available"] = False

        # ---- analytics cross-check ---------------------------------------
        analytics_path = self._path(REPORTS_DIRNAME, ANALYTICS_JSON)
        analytics, analytics_state = self._read_json(
            analytics_path, problems, ANALYTICS_JSON)
        if analytics_state == STATUS_OK:
            sources.append(self._relative(analytics_path))
            if payload["generated_at"] is None:
                generated = analytics.get("generated_at_utc")
                if isinstance(generated, str) and generated.strip():
                    payload["generated_at"] = generated.strip()
            problems.extend(self._cross_check(payload, analytics))
            self._attach_full_history(payload, analytics, problems)

        # ---- thresholds ---------------------------------------------------
        targets, target_source = self.read_targets(problems)
        payload.update({k: v for k, v in targets.items()})
        if target_source:
            sources.append(target_source)

        # remaining_trades is an unambiguous subtraction of two integers,
        # floored at zero. It is computed only when BOTH are known.
        target_trades = payload["target_trades"]
        achieved = payload["r_eligible_trades"]
        if isinstance(target_trades, int) and isinstance(achieved, int):
            payload["remaining_trades"] = max(0, target_trades - achieved)

        # ---- freshness ----------------------------------------------------
        generated_dt = _parse_iso(payload["generated_at"])
        if generated_dt is None:
            payload["generated_at"] = payload["generated_at"] or None
            payload["age_seconds"] = None
            payload["is_stale"] = None            # unknown, never "fresh"
            if readiness_state == STATUS_OK or analytics_state == STATUS_OK:
                problems.append(
                    "the report carries no usable generation timestamp; "
                    "freshness is UNKNOWN and it is not treated as fresh")
        else:
            age = (self._now_utc() - generated_dt).total_seconds()
            payload["age_seconds"] = age
            payload["is_stale"] = age > STALE_AFTER_HOURS * 3600.0

        # ---- overall status ----------------------------------------------
        payload["status"] = self._overall_status(
            readiness_state, md_state, analytics_state, payload)
        payload["warnings"] = problems
        payload["source_files"] = sources
        return payload

    @staticmethod
    def _overall_status(readiness_state, md_state, analytics_state, payload):
        states = (readiness_state, md_state, analytics_state)
        if all(s == STATUS_MISSING for s in states):
            return STATUS_MISSING
        if STATUS_MALFORMED in states:
            return STATUS_MALFORMED
        if STATUS_MISSING in states:
            # Something is readable but not everything: the panel must not
            # present that as a clean OK.
            return STATUS_UNKNOWN
        if payload["is_stale"] is True:
            return STATUS_STALE
        if payload["is_stale"] is None:
            return STATUS_UNKNOWN
        return STATUS_OK

    def _cross_check(self, payload, analytics):
        """Compare the readiness file against the analytics canonical window."""
        problems = []
        window = analytics.get("canonical_window")
        overall = window.get("overall") if isinstance(window, dict) else None
        if not isinstance(overall, dict):
            return problems

        checks = (
            ("trades", "trades", None),
            ("r_eligible_trades", "r_eligible_trades", None),
            ("expectancy_r", "expectancy_r", _FLOAT_TOLERANCE),
            ("profit_factor", "profit_factor", _FLOAT_TOLERANCE),
            ("win_rate", "win_rate", _FLOAT_TOLERANCE),
            ("max_drawdown_pct", "max_drawdown_pct", 0.01),
        )
        for field, key, tolerance in checks:
            mine = payload.get(field)
            theirs = _num(overall.get(key))
            if mine is None or theirs is None:
                continue
            if tolerance is None:
                differs = mine != theirs
            else:
                differs = abs(float(mine) - float(theirs)) > tolerance
            if differs:
                problems.append(
                    "CONFLICT: %s differs between %s (%s) and %s canonical "
                    "window (%s)" % (field, READINESS_JSON, mine,
                                     ANALYTICS_JSON, theirs))
        return problems

    def _attach_full_history(self, payload, analytics, problems):
        """Dollar totals exist for the FULL history only - label them as such.

        The readiness verdict is canonical-scope, so these are never merged
        into the canonical headline numbers.
        """
        full = analytics.get("full_history")
        overall = full.get("overall") if isinstance(full, dict) else None
        if not isinstance(overall, dict):
            return
        full_trades = _int(overall.get("trades"))
        canonical_trades = payload.get("trades")
        if (isinstance(full_trades, int) and isinstance(canonical_trades, int)
                and full_trades != canonical_trades):
            problems.append(
                "SCOPE: dollar totals cover the full history (%s trades) while "
                "the readiness verdict covers the canonical window (%s trades); "
                "they are reported separately and must not be compared directly"
                % (full_trades, canonical_trades))

    # ---- optional dollar totals from the analyzer report ------------------
    def read_dollar_totals(self, source_report_name, problems):
        """net_pnl / max_drawdown / win / loss counts, FULL-HISTORY scope.

        ``source_report_name`` comes from live_readiness.json's ``source_report``
        so the figures belong to the same analysis run. The name is treated as a
        basename inside reports/ and never as an arbitrary path, so a manipulated
        report cannot make this read outside the reports directory.
        """
        if not isinstance(source_report_name, str) or not source_report_name.strip():
            return {}
        basename = os.path.basename(source_report_name.replace("\\", "/").strip())
        if not basename.lower().endswith(".json"):
            return {}
        path = self._path(REPORTS_DIRNAME, basename)
        resolved = os.path.abspath(path)
        reports_dir = os.path.abspath(self._path(REPORTS_DIRNAME))
        if os.path.dirname(resolved) != reports_dir:
            return {}
        data, state = self._read_json(resolved, problems, basename)
        if state != STATUS_OK:
            return {}
        overall = data.get("overall")
        if not isinstance(overall, dict):
            return {}
        return {
            "net_pnl": _num(overall.get("net_pnl")),
            "max_drawdown": _num(overall.get("max_drawdown")),
            "wins": _int(overall.get("win_count")),
            "losses": _int(overall.get("loss_count")),
            "source": self._relative(resolved),
        }
