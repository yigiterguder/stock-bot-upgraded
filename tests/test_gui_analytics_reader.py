"""GUI v2 Phase 2A: read-only analytics / live-readiness reader tests.

Every test builds its own report fixtures under tmp_path. Nothing here reads or
writes the production reports, closed_trades.csv, or any runtime artifact -
except one explicitly read-only integration test that snapshots the real files
and asserts byte identity afterwards.
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gui_backend.analytics_reader import (            # noqa: E402
    AnalyticsReader, STALE_AFTER_HOURS,
    STATUS_OK, STATUS_STALE, STATUS_MISSING, STATUS_MALFORMED, STATUS_UNKNOWN,
    VERDICT_BLOCKED, VERDICT_READY_FOR_REVIEW, VERDICT_UNKNOWN,
)

try:
    import pytest
except ImportError:                                   # pragma: no cover
    pytest = None


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


NOW = datetime(2026, 8, 4, 12, 0, 0, tzinfo=timezone.utc)


def _iso(dt):
    return dt.isoformat()


# The current-strategy epoch block. Mirrors the real payload at 0/100: every
# statistic that is mathematically undefined at zero sample is null, and only
# max_consecutive_losses is a defined 0 (longest run in an empty sequence).
EPOCH_EMPTY = {
    "scope": "current_strategy_epoch",
    "strategy_epoch_id": "A_PLUS_B_PAPER_V1",
    "strategy_epoch_since_utc": "2026-08-06T22:18:52+00:00",
    "target_r_eligible_trades": 100,
    "trades": 0,
    "r_eligible_trades": 0,
    "remaining_r_eligible_trades": 100,
    "a_trades": 0, "a_r_eligible_trades": 0,
    "b_trades": 0, "b_r_eligible_trades": 0,
    "unknown_rank_trades": 0,
    "expectancy_r": None,
    "profit_factor": None,
    "win_rate": None,
    "max_drawdown_pct": None,
    "max_consecutive_losses": 0,
    "meets_trade_target": False,
    "data_quality_failures": [],
}

# Canonical-scope DIAGNOSTIC metrics. Retained under the original top-level
# keys; these describe history, not current-strategy progress.
CANONICAL_DIAGNOSTICS = {
    "trades": 14,
    "r_eligible_trades": 14,
    "expectancy_r": -0.931668,
    "max_drawdown_pct": 24.629988,
    "profit_factor": 0.147462,
    "win_rate": 0.071429,
    "max_consecutive_losses": 13,
    "scope": "canonical",
    "excluded_pre_since_trades": 5,
    "generated_at_utc": _iso(NOW - timedelta(hours=2)),
    "source_report": "reports\\report_TEST.json",
}

# The CURRENT payload: canonical diagnostics plus the authoritative epoch.
READINESS = dict(CANONICAL_DIAGNOSTICS,
                 authoritative_scope="current_strategy_epoch",
                 current_strategy_epoch=EPOCH_EMPTY)

# A pre-epoch payload, as written before Stage 2A. Used to prove the reader
# fails closed rather than presenting canonical 14 as current progress.
READINESS_LEGACY = dict(CANONICAL_DIAGNOSTICS)

ANALYTICS = {
    "generated_at_utc": _iso(NOW - timedelta(hours=2)),
    "canonical_window": {"overall": {
        "trades": 14, "r_eligible_trades": 14, "expectancy_r": -0.9317,
        "profit_factor": 0.1475, "win_rate": 0.0714, "max_drawdown_pct": 24.63,
    }},
    "full_history": {"overall": {
        "trades": 19, "r_eligible_trades": 18, "expectancy_r": -0.6672,
        "profit_factor": 0.2612, "win_rate": 0.2222, "max_drawdown_pct": 24.0911,
    }},
}

SOURCE_REPORT = {"overall": {
    "net_pnl": -1321.43, "max_drawdown": 2754.31,
    "win_count": 4, "loss_count": 15, "trade_count": 19,
}}

MD_BLOCKED = """# Live-readiness report

**Overall verdict: LIVE BLOCKED**

- scope: `canonical`   trades: 14   r_eligible: 14

## Failed gates

- trades=14 < required 100
- expectancy_r=-0.931668 < required 0.1
- max_drawdown_pct=24.629988 > allowed 8.0

## Per-symbol readiness

| symbol | gate |
|---|---|
"""

MD_READY = """# Live-readiness report

**Overall verdict: LIVE READY**

## Failed gates

- none - all gates pass.

## Per-symbol readiness
"""

CONFIG = {
    "mode": "paper",
    "live_gates": {
        "go_live": False,
        "min_trades_before_live": 100,
        "min_expectancy_r_before_live": 0.1,
        "min_profit_factor_before_live": 1.25,
        "max_backtest_dd_before_live": 8.0,
        "max_consecutive_losses": 5,
    },
    "risk": {"risk_per_trade": 0.005},
    "atr": {"sl_atr_mult": 1.5, "tp_atr_mult": 2.0},
    "execution": {"b_tier_trade_enabled": True, "b_tier_size_mult": 0.25},
    "readiness": {
        "strategy_epoch_id": "A_PLUS_B_PAPER_V1",
        "strategy_epoch_since_utc": "2026-08-06T22:18:52Z",
    },
}


def build(tmp_path, readiness=READINESS, analytics=ANALYTICS, md=MD_BLOCKED,
          config=CONFIG, source_report=SOURCE_REPORT):
    """Write report fixtures into tmp_path. Returns a reader with a fixed clock."""
    root = Path(tmp_path)
    reports = root / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    if readiness is not None:
        (reports / "live_readiness.json").write_text(
            readiness if isinstance(readiness, str) else json.dumps(readiness),
            encoding="utf-8")
    if analytics is not None:
        (reports / "analytics_summary.json").write_text(
            analytics if isinstance(analytics, str) else json.dumps(analytics),
            encoding="utf-8")
    if md is not None:
        (reports / "live_readiness_report.md").write_text(md, encoding="utf-8")
    if config is not None:
        (root / "strategy_config.json").write_text(
            config if isinstance(config, str) else json.dumps(config),
            encoding="utf-8")
    if source_report is not None:
        (reports / "report_TEST.json").write_text(
            json.dumps(source_report), encoding="utf-8")
    return AnalyticsReader(root, now=NOW)


SCHEMA_KEYS = set(AnalyticsReader(".").empty_payload())


# =========================================================================
# 1. valid reports parse correctly
# =========================================================================
def test_valid_reports_parse(tmp_path):
    p = build(tmp_path).get_analytics_status()

    assert_true(p["status"] == STATUS_OK, "status: %r" % p["status"])
    assert_true(p["verdict"] == VERDICT_BLOCKED, "verdict: %r" % p["verdict"])
    assert_true(p["scope"] == "canonical", repr(p["scope"]))
    assert_true(p["trades"] == 14 and p["r_eligible_trades"] == 14, repr(p))
    assert_true(p["expectancy_r"] == -0.931668, repr(p["expectancy_r"]))
    assert_true(p["profit_factor"] == 0.147462, repr(p["profit_factor"]))
    assert_true(p["win_rate"] == 0.071429, repr(p["win_rate"]))
    assert_true(p["max_drawdown_pct"] == 24.629988, repr(p["max_drawdown_pct"]))
    assert_true(p["excluded_trades"] == 5, repr(p["excluded_trades"]))
    assert_true(p["max_consecutive_losses"] == 13, repr(p))


def test_targets_come_from_the_authoritative_config(tmp_path):
    p = build(tmp_path).get_analytics_status()
    assert_true(p["target_trades"] == 100, repr(p["target_trades"]))
    assert_true(p["target_expectancy_r"] == 0.1, repr(p["target_expectancy_r"]))
    assert_true(p["target_profit_factor"] == 1.25, repr(p["target_profit_factor"]))
    assert_true(p["target_max_drawdown_pct"] == 8.0,
                repr(p["target_max_drawdown_pct"]))
    # remaining = target - achieved, floored at zero. Documented subtraction.
    assert_true(p["remaining_trades"] == 86, repr(p["remaining_trades"]))


def test_dollar_totals_are_labelled_full_history(tmp_path):
    p = build(tmp_path).get_analytics_status()
    assert_true(p["net_pnl"] == -1321.43, repr(p["net_pnl"]))
    assert_true(p["max_drawdown"] == 2754.31, repr(p["max_drawdown"]))
    assert_true(p["net_pnl_scope"] == "full_history", repr(p["net_pnl_scope"]))
    assert_true(p["max_drawdown_scope"] == "full_history",
                repr(p["max_drawdown_scope"]))
    assert_true(p["wins"] == 4 and p["losses"] == 15, repr(p))
    assert_true(any("SCOPE" in w for w in p["warnings"]),
                "a scope difference must be warned about: %r" % p["warnings"])


def test_payload_schema_is_stable_on_every_path(tmp_path):
    payloads = [
        build(tmp_path / "ok").get_analytics_status(),
        build(tmp_path / "missing", readiness=None, analytics=None, md=None,
              config=None, source_report=None).get_analytics_status(),
        build(tmp_path / "bad", readiness="{not json",
              analytics="{").get_analytics_status(),
    ]
    for p in payloads:
        assert_true(set(p) == SCHEMA_KEYS,
                    "schema drifted: missing=%s extra=%s"
                    % (sorted(SCHEMA_KEYS - set(p)), sorted(set(p) - SCHEMA_KEYS)))


# =========================================================================
# 2-3. missing / malformed
# =========================================================================
def test_missing_files_return_missing_and_unknown(tmp_path):
    p = build(tmp_path, readiness=None, analytics=None, md=None, config=None,
              source_report=None).get_analytics_status()
    assert_true(p["status"] == STATUS_MISSING, repr(p["status"]))
    assert_true(p["verdict"] == VERDICT_UNKNOWN, repr(p["verdict"]))
    for field in ("trades", "expectancy_r", "profit_factor", "net_pnl",
                  "win_rate", "max_drawdown_pct", "target_trades"):
        assert_true(p[field] is None,
                    "%s must be None when unavailable, got %r" % (field, p[field]))
    assert_true(p["failed_gates_available"] is False, repr(p))


def test_malformed_json_does_not_crash(tmp_path):
    p = build(tmp_path, readiness="{ this is not json ]]",
              analytics="also not json").get_analytics_status()
    assert_true(p["status"] == STATUS_MALFORMED, repr(p["status"]))
    assert_true(p["trades"] is None, repr(p["trades"]))
    assert_true(any("not valid JSON" in w for w in p["warnings"]),
                "the parse failure must be reported: %r" % p["warnings"])
    blob = json.dumps(p)
    assert_true("Traceback" not in blob, "no stack trace may reach the frontend")


def test_malformed_report_never_leaks_file_contents(tmp_path):
    secret = "SUPER_SECRET_TOKEN_VALUE"
    p = build(tmp_path, readiness="{ %s " % secret).get_analytics_status()
    assert_true(secret not in json.dumps(p),
                "file contents must never be echoed to the frontend")


# =========================================================================
# 4-5. missing numbers stay null; explicit zero stays zero
# =========================================================================
def test_missing_numeric_fields_remain_null(tmp_path):
    sparse = {"scope": "canonical", "trades": 14,
              "generated_at_utc": _iso(NOW - timedelta(hours=1))}
    p = build(tmp_path, readiness=sparse, analytics=None,
              source_report=None).get_analytics_status()
    assert_true(p["trades"] == 14, repr(p["trades"]))
    for field in ("expectancy_r", "profit_factor", "win_rate",
                  "max_drawdown_pct", "net_pnl", "max_drawdown"):
        assert_true(p[field] is None,
                    "%s must stay None, got %r" % (field, p[field]))


def test_explicit_zero_is_preserved_as_zero(tmp_path):
    zeroed = dict(READINESS, expectancy_r=0.0, profit_factor=0.0, win_rate=0.0,
                  max_drawdown_pct=0.0, trades=0, r_eligible_trades=0)
    zeros = {"overall": {"net_pnl": 0.0, "max_drawdown": 0.0,
                         "win_count": 0, "loss_count": 0}}
    p = build(tmp_path, readiness=zeroed, analytics=None,
              source_report=zeros).get_analytics_status()
    for field in ("expectancy_r", "profit_factor", "win_rate",
                  "max_drawdown_pct", "net_pnl", "max_drawdown"):
        assert_true(p[field] == 0.0 and p[field] is not None,
                    "%s: an explicit zero must survive, got %r"
                    % (field, p[field]))
    assert_true(p["trades"] == 0 and p["wins"] == 0 and p["losses"] == 0,
                "explicit integer zeros must survive: %r" % p)
    # A zero is NOT the same as unknown.
    assert_true(p["expectancy_r"] is not None, "zero is not UNKNOWN")


def test_non_numeric_values_degrade_to_null(tmp_path):
    junk = dict(READINESS, expectancy_r="n/a", profit_factor=None,
                win_rate=True, max_drawdown_pct=[1, 2])
    p = build(tmp_path, readiness=junk, analytics=None).get_analytics_status()
    for field in ("expectancy_r", "profit_factor", "win_rate",
                  "max_drawdown_pct"):
        assert_true(p[field] is None,
                    "%s must degrade to None, got %r" % (field, p[field]))


# =========================================================================
# 6-7. staleness
# =========================================================================
def test_stale_report_keeps_values_but_is_marked_stale(tmp_path):
    old = dict(READINESS,
               generated_at_utc=_iso(NOW - timedelta(hours=STALE_AFTER_HOURS + 5)))
    old_analytics = dict(ANALYTICS, generated_at_utc=old["generated_at_utc"])
    p = build(tmp_path, readiness=old, analytics=old_analytics).get_analytics_status()

    assert_true(p["is_stale"] is True, "the report must be marked stale: %r" % p)
    assert_true(p["status"] == STATUS_STALE, repr(p["status"]))
    # Historical values remain visible.
    assert_true(p["trades"] == 14 and p["expectancy_r"] == -0.931668,
                "stale values must still be shown: %r" % p)
    assert_true(p["status"] != STATUS_OK, "STALE is not OK")


def test_fresh_report_is_not_stale(tmp_path):
    p = build(tmp_path).get_analytics_status()
    assert_true(p["is_stale"] is False, repr(p["is_stale"]))
    assert_true(p["status"] == STATUS_OK, repr(p["status"]))
    assert_true(p["stale_after_hours"] == STALE_AFTER_HOURS, repr(p))


def test_report_without_timestamp_is_never_marked_fresh(tmp_path):
    undated = {k: v for k, v in READINESS.items() if k != "generated_at_utc"}
    undated_analytics = {k: v for k, v in ANALYTICS.items()
                         if k != "generated_at_utc"}
    p = build(tmp_path, readiness=undated,
              analytics=undated_analytics).get_analytics_status()

    assert_true(p["generated_at"] is None, repr(p["generated_at"]))
    assert_true(p["is_stale"] is None,
                "freshness must be UNKNOWN, not False: %r" % p["is_stale"])
    assert_true(p["age_seconds"] is None, repr(p["age_seconds"]))
    assert_true(p["status"] != STATUS_OK,
                "a report with no timestamp must not read as OK: %r" % p["status"])
    assert_true(any("timestamp" in w for w in p["warnings"]), repr(p["warnings"]))


def test_unparseable_timestamp_is_not_fresh(tmp_path):
    bad = dict(READINESS, generated_at_utc="not-a-date")
    bad_analytics = dict(ANALYTICS, generated_at_utc="not-a-date")
    p = build(tmp_path, readiness=bad,
              analytics=bad_analytics).get_analytics_status()
    assert_true(p["is_stale"] is None, repr(p["is_stale"]))
    assert_true(p["status"] != STATUS_OK, repr(p["status"]))


def test_stale_threshold_matches_the_engine_contract():
    """48h mirrors stock_bot_1h.LIVE_READINESS_MAX_AGE_HOURS.

    Read from source text - the reader must never import the engine.
    """
    import re
    source = (ROOT / "stock_bot_1h.py").read_text(encoding="utf-8")
    match = re.search(r"LIVE_READINESS_MAX_AGE_HOURS\s*=\s*([0-9.]+)", source)
    assert_true(match is not None,
                "the engine must still define LIVE_READINESS_MAX_AGE_HOURS")
    assert_true(float(match.group(1)) == STALE_AFTER_HOURS,
                "staleness drifted from the engine contract: engine=%s reader=%s"
                % (match.group(1), STALE_AFTER_HOURS))


# =========================================================================
# 8. conflicting values warn
# =========================================================================
def test_conflicting_values_produce_a_warning(tmp_path):
    conflicting = dict(ANALYTICS)
    conflicting["canonical_window"] = {"overall": dict(
        ANALYTICS["canonical_window"]["overall"], trades=99, expectancy_r=1.5)}
    p = build(tmp_path, analytics=conflicting).get_analytics_status()

    conflicts = [w for w in p["warnings"] if w.startswith("CONFLICT")]
    assert_true(conflicts, "a conflict must be reported: %r" % p["warnings"])
    assert_true(any("trades" in c for c in conflicts), repr(conflicts))
    assert_true(any("expectancy_r" in c for c in conflicts), repr(conflicts))
    # Neither source silently wins: the readiness file remains the stated scope.
    assert_true(p["trades"] == 14,
                "the readiness file stays authoritative: %r" % p["trades"])


def test_rounding_differences_are_not_reported_as_conflicts(tmp_path):
    """4dp vs 6dp rounding must not raise a false conflict."""
    p = build(tmp_path).get_analytics_status()
    conflicts = [w for w in p["warnings"] if w.startswith("CONFLICT")]
    assert_true(not conflicts,
                "rounding must not be a conflict: %r" % conflicts)


# =========================================================================
# 9-10. gates
# =========================================================================
def test_failed_gates_are_parsed(tmp_path):
    p = build(tmp_path).get_analytics_status()
    assert_true(p["failed_gates_available"] is True, repr(p))
    assert_true(len(p["failed_gates"]) == 3, repr(p["failed_gates"]))
    assert_true("trades=14 < required 100" in p["failed_gates"],
                repr(p["failed_gates"]))


def test_missing_gate_section_never_implies_all_passed(tmp_path):
    md = "# Live-readiness report\n\n**Overall verdict: LIVE BLOCKED**\n"
    p = build(tmp_path, md=md).get_analytics_status()
    assert_true(p["failed_gates_available"] is False,
                "an absent section must be reported as unavailable: %r" % p)
    assert_true(p["failed_gates"] == [], repr(p["failed_gates"]))


def test_missing_markdown_leaves_verdict_unknown_and_gates_unavailable(tmp_path):
    p = build(tmp_path, md=None).get_analytics_status()
    assert_true(p["verdict"] == VERDICT_UNKNOWN, repr(p["verdict"]))
    assert_true(p["failed_gates_available"] is False, repr(p))
    assert_true(p["status"] != STATUS_OK,
                "a missing verdict must not read as OK: %r" % p["status"])


def test_explicit_all_clear_yields_no_failed_gates(tmp_path):
    p = build(tmp_path, md=MD_READY).get_analytics_status()
    assert_true(p["verdict"] == VERDICT_READY_FOR_REVIEW, repr(p["verdict"]))
    assert_true(p["failed_gates_available"] is True, repr(p))
    assert_true(p["failed_gates"] == [],
                "the explicit none-bullet must not become a gate: %r"
                % p["failed_gates"])


def test_passed_gates_are_never_fabricated(tmp_path):
    """The report lists failures only; passed gates must stay unavailable."""
    p = build(tmp_path).get_analytics_status()
    assert_true(p["passed_gates"] == [], repr(p["passed_gates"]))
    assert_true(p["passed_gates_available"] is False,
                "the panel must not claim to know which gates passed")


def test_ready_verdict_is_review_only_never_go_live(tmp_path):
    p = build(tmp_path, md=MD_READY).get_analytics_status()
    assert_true(p["verdict"] == VERDICT_READY_FOR_REVIEW, repr(p["verdict"]))
    assert_true("GO_LIVE" not in p["verdict"] and "GO LIVE" not in p["verdict"],
                "clearing the gates never means go-live: %r" % p["verdict"])


# =========================================================================
# safety: the reader touches nothing
# =========================================================================
def test_reader_never_imports_the_trading_engine():
    source = (ROOT / "gui_backend" / "analytics_reader.py").read_text(
        encoding="utf-8")
    for line in source.splitlines():
        stripped = line.strip()
        if not (stripped.startswith("import ") or stripped.startswith("from ")):
            continue
        for banned in ("bot_config", "live_gates", "stock_bot_1h",
                       "stock_bot_daily", "analysis", "alpaca", "execution",
                       "state", "orchestration", "strategy", "risk"):
            assert_true(banned not in stripped,
                        "the reader must not import %r: %s" % (banned, stripped))


def test_reader_never_writes_or_executes():
    """No mutating or process-spawning call on os / shutil / subprocess.

    Receiver-aware: ``"a/b".replace("/", "\\")`` is a string method and is fine;
    ``os.replace(...)`` is an atomic file overwrite and is not.
    """
    import ast

    source = (ROOT / "gui_backend" / "analytics_reader.py").read_text(
        encoding="utf-8")
    dangerous_modules = {"os", "shutil", "subprocess", "sys", "pathlib"}
    dangerous_names = {"run", "Popen", "system", "remove", "unlink", "rename",
                       "replace", "rmtree", "chdir", "mkdir", "makedirs",
                       "write_text", "write_bytes", "truncate", "popen",
                       "check_output", "call", "exec", "eval"}

    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute):
            receiver = getattr(func.value, "id", None)
            if receiver in dangerous_modules:
                assert_true(func.attr not in dangerous_names,
                            "the reader must not call %s.%s (line %s)"
                            % (receiver, func.attr, node.lineno))
        elif isinstance(func, ast.Name):
            assert_true(func.id not in ("exec", "eval", "compile", "__import__"),
                        "the reader must not call %r (line %s)"
                        % (func.id, node.lineno))
            if func.id == "open":
                # Every open() must be read-mode.
                for mode in node.args[1:2]:
                    value = str(getattr(mode, "value", ""))
                    assert_true(isinstance(mode, ast.Constant) and "r" in value
                                and "w" not in value and "a" not in value
                                and "+" not in value,
                                "open() must be read-only, got %r (line %s)"
                                % (value, node.lineno))
                for kw in node.keywords:
                    if kw.arg == "mode":
                        value = str(getattr(kw.value, "value", ""))
                        assert_true("w" not in value and "a" not in value,
                                    "open() must be read-only, got %r" % value)


def test_reader_does_not_escape_the_reports_directory(tmp_path):
    """A manipulated source_report name must not read an arbitrary file."""
    outside = Path(tmp_path) / "secret.json"
    outside.write_text(json.dumps({"overall": {"net_pnl": 999.0}}),
                       encoding="utf-8")
    evil = dict(READINESS, source_report="../secret.json")
    p = build(tmp_path, readiness=evil).get_analytics_status()
    assert_true(p["net_pnl"] != 999.0,
                "the reader must not follow a path outside reports/: %r"
                % p["net_pnl"])


def test_reader_exposes_only_relative_source_paths(tmp_path):
    p = build(tmp_path).get_analytics_status()
    for name in p["source_files"]:
        assert_true(not Path(name).is_absolute(),
                    "source paths must be relative, got %r" % name)
        assert_true(str(tmp_path) not in name,
                    "an absolute path leaked: %r" % name)


# =========================================================================
# controller surface
# =========================================================================
def test_controller_exposes_the_read_only_method(tmp_path):
    from gui_backend.controller import DesktopApi
    assert_true(hasattr(DesktopApi, "get_analytics_status"),
                "DesktopApi must expose get_analytics_status")
    name = "get_analytics_status"
    low = name.lower()
    assert_true("order" not in low and "buy" not in low and "sell" not in low,
                "the new API must not look like a trading control")


def test_controller_method_returns_the_stable_schema(tmp_path):
    from gui_backend.controller import DesktopApi
    (tmp_path / "stock_bot_1h.py").write_text("# fake\n", encoding="utf-8")
    build(tmp_path)                       # writes the fixtures
    api = DesktopApi(tmp_path, analytics_reader=AnalyticsReader(tmp_path, now=NOW))
    payload = api.get_analytics_status()
    assert_true(set(payload) == SCHEMA_KEYS, "schema drifted: %s" % sorted(payload))
    assert_true(payload["verdict"] == VERDICT_BLOCKED, repr(payload["verdict"]))


# =========================================================================
# read-only integration against the REAL reports
# =========================================================================
PROTECTED = ("paper_trade_state_stock_1h.json", "closed_trades.csv",
             "strategy_config.json", "bot_config.py",
             "execution_journal_stock_1h_v1.csv")


def _digest(names):
    out = {}
    for name in names:
        path = ROOT / name
        out[name] = (hashlib.sha256(path.read_bytes()).hexdigest()
                     if path.is_file() else None)
    return out


def test_reading_the_real_reports_changes_nothing_on_disk():
    """The one test that touches production files - read-only, byte-verified."""
    reports = ROOT / "reports"
    if not (reports / "live_readiness.json").is_file():
        if pytest is not None:
            pytest.skip("no production readiness report present")
        return

    watched = list(PROTECTED) + [
        "reports/live_readiness.json", "reports/live_readiness_report.md",
        "reports/analytics_summary.json",
    ]
    before = _digest(watched)
    payload = AnalyticsReader(ROOT).get_analytics_status()
    after = _digest(watched)

    assert_true(before == after,
                "reading the reports modified a file: %s"
                % [k for k in before if before[k] != after[k]])
    assert_true(set(payload) == SCHEMA_KEYS, "schema drifted on real data")
    assert_true(payload["verdict"] in (VERDICT_BLOCKED, VERDICT_READY_FOR_REVIEW,
                                       VERDICT_UNKNOWN), repr(payload["verdict"]))
