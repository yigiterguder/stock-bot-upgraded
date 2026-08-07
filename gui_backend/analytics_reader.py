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

AUTHORITATIVE SCOPE (Stage 2B-1)
    ``live_readiness.json`` now declares which scope the live gate actually
    judged. When ``authoritative_scope == "current_strategy_epoch"`` the
    authoritative performance numbers live in the ``current_strategy_epoch``
    block, and the top-level fields are DIAGNOSTIC canonical history retained
    for backward compatibility.

    This reader therefore exposes two clearly separated groups:

      payload["epoch"]        the CURRENT STRATEGY readiness - the only
                              numbers the primary panel may present
      payload["trades"], …    canonical-scope diagnostics (unchanged keys, so
                              nothing downstream breaks), plus the explicit
                              payload["canonical"] / payload["full_history"]
                              diagnostic blocks

    FAIL CLOSED. If the payload claims epoch authority but the block is
    missing, malformed, unidentified or internally inconsistent, ``epoch`` is
    None and ``epoch_status`` says why. The reader NEVER substitutes canonical
    numbers for the current-strategy panel - an old pre-epoch report must read
    as "not yet generated", never as 14/100.

SCOPE WARNING
    The canonical readiness metrics are computed over the CANONICAL window
    (trades since ``canonical_since``). The dollar totals exist only for the
    FULL history. They are therefore reported in separate fields carrying an
    explicit scope label, and a warning is emitted whenever the two scopes
    disagree. They are never silently blended into one headline number.

    The canonical cross-check compares CANONICAL against CANONICAL only. Epoch
    numbers are never compared against the canonical window: an epoch of 0
    trades beside a canonical history of 14 is expected, not a conflict.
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

# The only scope value that may drive the primary readiness panel.
AUTHORITATIVE_EPOCH_SCOPE = "current_strategy_epoch"

# Epoch availability, distinct from the file-level status. NOT_GENERATED means
# the report predates the epoch (structurally valid, simply older) - the panel
# must say "not yet generated", never fall back to canonical numbers.
EPOCH_OK = "OK"
EPOCH_NOT_GENERATED = "NOT_GENERATED"
EPOCH_MALFORMED = "MALFORMED"

# Epoch fields with no meaningful value at zero sample. They arrive as JSON
# null and must render as a neutral placeholder, never as 0.00.
_EPOCH_NULLABLE_METRICS = (
    "expectancy_r", "profit_factor", "win_rate", "max_drawdown_pct",
)
# Epoch fields that must be present and integral for the block to be usable.
_EPOCH_REQUIRED_COUNTS = (
    "trades", "r_eligible_trades", "target_r_eligible_trades",
    "remaining_r_eligible_trades", "a_trades", "b_trades",
    "unknown_rank_trades", "max_consecutive_losses",
)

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
    def read_targets(self, problems, config=None, config_state=None):
        """Authoritative readiness thresholds from strategy_config.json.

        Read as plain JSON. The engine is never imported, and the file is never
        written. Missing values stay None so the panel shows UNKNOWN rather
        than a hardcoded number.

        ``config``/``config_state`` let the caller share an already-parsed
        config so a malformed file is reported only once.
        """
        path = self._path(STRATEGY_CONFIG)
        if config_state is None:
            data, state = self._read_json(path, problems, STRATEGY_CONFIG)
        else:
            data, state = config, config_state
        if (state != STATUS_OK or not isinstance(data, dict)
                or not isinstance(data.get("live_gates"), dict)):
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

    # ---- current strategy epoch (the authoritative scope) ------------------
    @staticmethod
    def epoch_display_name(epoch_id):
        """'A_PLUS_B_PAPER_V1' -> 'A+B PAPER V1'. Cosmetic only.

        Returns None for a missing/blank id so the caller fails closed rather
        than inventing a strategy name.
        """
        if not isinstance(epoch_id, str) or not epoch_id.strip():
            return None
        return epoch_id.strip().replace("_PLUS_", "+").replace("_", " ")

    def read_epoch(self, readiness, problems):
        """Extract the authoritative current-strategy block. FAIL CLOSED.

        Returns ``(epoch_or_None, epoch_status, declared_scope)``. Canonical
        values are NEVER used as a substitute: an unusable block yields None,
        so the primary panel renders "not yet generated" instead of presenting
        historical numbers as current-strategy progress.
        """
        if not isinstance(readiness, dict):
            return None, EPOCH_NOT_GENERATED, None

        declared = readiness.get("authoritative_scope")
        block = readiness.get(AUTHORITATIVE_EPOCH_SCOPE)

        if declared is None and block is None:
            # A pre-epoch report. Structurally valid, simply older.
            problems.append(
                "%s predates the strategy epoch: CURRENT STRATEGY readiness "
                "data has not been generated yet (canonical history is shown "
                "as a diagnostic only and is NOT current-strategy progress)"
                % READINESS_JSON)
            return None, EPOCH_NOT_GENERATED, None

        if declared != AUTHORITATIVE_EPOCH_SCOPE:
            problems.append(
                "%s declares authoritative_scope=%r, which this panel does not "
                "recognise; CURRENT STRATEGY readiness is UNKNOWN and no "
                "canonical fallback is applied" % (READINESS_JSON, declared))
            return None, EPOCH_MALFORMED, declared

        if not isinstance(block, dict):
            problems.append(
                "%s claims epoch authority but its %s block is %s, not an "
                "object; CURRENT STRATEGY readiness is UNKNOWN"
                % (READINESS_JSON, AUTHORITATIVE_EPOCH_SCOPE,
                   type(block).__name__))
            return None, EPOCH_MALFORMED, declared

        epoch_id = block.get("strategy_epoch_id")
        if not isinstance(epoch_id, str) or not epoch_id.strip():
            problems.append(
                "%s epoch block carries no strategy_epoch_id; CURRENT STRATEGY "
                "readiness is UNKNOWN" % READINESS_JSON)
            return None, EPOCH_MALFORMED, declared

        missing = [k for k in _EPOCH_REQUIRED_COUNTS if _int(block.get(k)) is None]
        if missing:
            problems.append(
                "%s epoch block is missing required field(s): %s; CURRENT "
                "STRATEGY readiness is UNKNOWN"
                % (READINESS_JSON, ", ".join(sorted(missing))))
            return None, EPOCH_MALFORMED, declared

        epoch = {
            "strategy_epoch_id": epoch_id.strip(),
            "strategy_epoch_display": self.epoch_display_name(epoch_id),
            "strategy_epoch_since_utc": (
                block.get("strategy_epoch_since_utc")
                if isinstance(block.get("strategy_epoch_since_utc"), str)
                else None),
            "meets_trade_target": (
                block["meets_trade_target"]
                if isinstance(block.get("meets_trade_target"), bool) else None),
            "data_quality_failures": [
                str(f) for f in (block.get("data_quality_failures") or [])
                if isinstance(block.get("data_quality_failures"), list)],
        }
        for key in _EPOCH_REQUIRED_COUNTS:
            epoch[key] = _int(block.get(key))
        for key in ("a_r_eligible_trades", "b_r_eligible_trades"):
            epoch[key] = _int(block.get(key))
        # None here means UNDEFINED at this sample size - the frontend renders a
        # neutral placeholder. It must never become 0.
        for key in _EPOCH_NULLABLE_METRICS:
            epoch[key] = _num(block.get(key))
        return epoch, EPOCH_OK, declared

    @staticmethod
    def epoch_self_check(epoch, configured_epoch_id=None):
        """Internal consistency of the epoch block ONLY.

        Deliberately never compares epoch numbers against the canonical window:
        an epoch of 0 beside a canonical history of 14 is the expected state,
        not a conflict. Reports problems; never repairs or invents a value.
        """
        problems = []
        if not isinstance(epoch, dict):
            return problems

        trades = epoch.get("trades")
        eligible = epoch.get("r_eligible_trades")
        target = epoch.get("target_r_eligible_trades")
        remaining = epoch.get("remaining_r_eligible_trades")
        a_n = epoch.get("a_trades")
        b_n = epoch.get("b_trades")
        unknown_n = epoch.get("unknown_rank_trades")

        if isinstance(trades, int) and isinstance(eligible, int) and eligible > trades:
            problems.append(
                "EPOCH: r_eligible_trades (%s) exceeds trades (%s)"
                % (eligible, trades))
        if all(isinstance(v, int) for v in (target, eligible, remaining)):
            expected = max(0, target - eligible)
            if remaining != expected:
                problems.append(
                    "EPOCH: remaining_r_eligible_trades is %s but "
                    "max(target - r_eligible, 0) is %s" % (remaining, expected))
        if all(isinstance(v, int) for v in (a_n, b_n, unknown_n, trades)):
            if a_n + b_n + unknown_n != trades:
                problems.append(
                    "EPOCH: A (%s) + B (%s) + UNKNOWN (%s) does not equal "
                    "epoch trades (%s)" % (a_n, b_n, unknown_n, trades))
        for rank in ("a", "b"):
            sub = epoch.get("%s_r_eligible_trades" % rank)
            total = epoch.get("%s_trades" % rank)
            if isinstance(sub, int) and isinstance(total, int) and sub > total:
                problems.append(
                    "EPOCH: %s-tier r_eligible (%s) exceeds %s-tier trades (%s)"
                    % (rank.upper(), sub, rank.upper(), total))
        if (isinstance(configured_epoch_id, str) and configured_epoch_id.strip()
                and epoch.get("strategy_epoch_id") != configured_epoch_id.strip()):
            problems.append(
                "EPOCH: the report was generated for epoch %r but the config "
                "declares %r; the readiness shown is not for the configured "
                "strategy" % (epoch.get("strategy_epoch_id"), configured_epoch_id))
        for failure in epoch.get("data_quality_failures") or []:
            problems.append("EPOCH DATA QUALITY: %s" % failure)
        return problems

    # ---- paper / strategy safety summary ----------------------------------
    def read_strategy_summary(self, problems, config=None, config_state=None):
        """Mode, GO_LIVE, B-tier posture, effective risks and ATR geometry.

        Derived from strategy_config.json read as PLAIN JSON - the trading
        engine is never imported. Effective per-tier risk is computed from the
        configured values rather than hardcoded in the UI. Anything unreadable
        stays None and renders UNKNOWN.

        ``config``/``config_state`` let the caller pass an already-parsed
        config so a malformed file is reported ONCE rather than once per
        reader that happens to need it.
        """
        summary = {
            "mode": None, "go_live": None,
            "b_tier_trade_enabled": None, "b_tier_size_mult": None,
            "risk_per_trade": None,
            "a_effective_risk_pct": None, "b_effective_risk_pct": None,
            "sl_atr_mult": None, "tp_atr_mult": None,
            "strategy_epoch_id": None, "strategy_epoch_since_utc": None,
        }
        if config_state is None:
            data, state = self._read_json(
                self._path(STRATEGY_CONFIG), problems, STRATEGY_CONFIG)
        else:
            data, state = config, config_state
        if state != STATUS_OK or not isinstance(data, dict):
            return summary

        def _section(name):
            section = data.get(name)
            return section if isinstance(section, dict) else {}

        execution = _section("execution")
        atr = _section("atr")
        risk = _section("risk")
        readiness = _section("readiness")
        gates = _section("live_gates")

        summary["mode"] = data.get("mode") if isinstance(data.get("mode"), str) else None
        summary["go_live"] = (gates.get("go_live")
                              if isinstance(gates.get("go_live"), bool) else None)
        summary["b_tier_trade_enabled"] = (
            execution.get("b_tier_trade_enabled")
            if isinstance(execution.get("b_tier_trade_enabled"), bool) else None)
        summary["b_tier_size_mult"] = _num(execution.get("b_tier_size_mult"))
        summary["risk_per_trade"] = _num(risk.get("risk_per_trade"))
        summary["sl_atr_mult"] = _num(atr.get("sl_atr_mult"))
        summary["tp_atr_mult"] = _num(atr.get("tp_atr_mult"))
        summary["strategy_epoch_id"] = (
            readiness.get("strategy_epoch_id")
            if isinstance(readiness.get("strategy_epoch_id"), str) else None)
        summary["strategy_epoch_since_utc"] = (
            readiness.get("strategy_epoch_since_utc")
            if isinstance(readiness.get("strategy_epoch_since_utc"), str) else None)

        # Effective risk as a PERCENT of equity. A-tier trades at full size;
        # B-tier is scaled by the configured multiplier. Computed only when the
        # inputs are known, so a missing config can never display a safe-looking
        # number it did not read.
        base = summary["risk_per_trade"]
        if base is not None:
            summary["a_effective_risk_pct"] = base * 100.0
            mult = summary["b_tier_size_mult"]
            if mult is not None:
                summary["b_effective_risk_pct"] = base * mult * 100.0
        return summary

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
            # ---- authoritative CURRENT STRATEGY scope (primary panel) ----
            # `epoch` is None whenever it could not be positively read. The
            # frontend must render "not yet generated" in that case and must
            # NEVER substitute the canonical diagnostics below.
            "authoritative_scope": None,
            "epoch_available": False,
            "epoch_status": EPOCH_NOT_GENERATED,
            "epoch": None,
            "strategy_summary": None,
            # ---- canonical / full-history DIAGNOSTICS ----
            # Retained under their original keys for backward compatibility.
            # These are historical diagnostics, never current-strategy progress.
            "scope": None,
            "trades": None,
            "r_eligible_trades": None,
            "full_history_trades": None,
            "full_history_r_eligible_trades": None,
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
        # ---- CURRENT STRATEGY epoch (authoritative) -----------------------
        # Resolved BEFORE the canonical diagnostics below so the primary panel
        # never depends on canonical parsing succeeding.
        epoch, epoch_status, declared_scope = self.read_epoch(readiness, problems)
        payload["authoritative_scope"] = declared_scope
        payload["epoch_status"] = epoch_status
        payload["epoch"] = epoch
        payload["epoch_available"] = epoch is not None

        # Parsed ONCE here and shared with read_targets below, so a malformed
        # config is reported a single time rather than per consumer.
        config_data, config_state = self._read_json(
            self._path(STRATEGY_CONFIG), problems, STRATEGY_CONFIG)
        strategy_summary = self.read_strategy_summary(
            problems, config=config_data, config_state=config_state)
        payload["strategy_summary"] = strategy_summary
        if epoch is not None:
            problems.extend(self.epoch_self_check(
                epoch, strategy_summary.get("strategy_epoch_id")))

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
        targets, target_source = self.read_targets(
            problems, config=config_data, config_state=config_state)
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
        # A report that claims epoch authority but cannot supply a usable epoch
        # block is MALFORMED for this panel's purposes, even when every file
        # parsed. The authoritative scope is the one that matters, so a clean
        # canonical parse must not present itself as OK.
        if payload.get("epoch_status") == EPOCH_MALFORMED:
            return STATUS_MALFORMED
        # A pre-epoch report is readable but cannot answer the primary
        # question, so it is UNKNOWN rather than OK.
        if (payload.get("epoch_status") == EPOCH_NOT_GENERATED
                and readiness_state == STATUS_OK):
            return STATUS_UNKNOWN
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
        """Compare the readiness file against the analytics canonical window.

        CANONICAL vs CANONICAL only. The epoch block is deliberately excluded:
        comparing a 0-trade current epoch against a 14-trade canonical history
        would manufacture a CONFLICT out of the expected state.
        """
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
        # Surfaced so the diagnostics section can state the full-history trade
        # count explicitly instead of leaving the dollar totals unscoped.
        payload["full_history_trades"] = full_trades
        payload["full_history_r_eligible_trades"] = _int(
            overall.get("r_eligible_trades"))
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
