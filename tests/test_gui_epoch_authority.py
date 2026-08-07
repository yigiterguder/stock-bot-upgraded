"""Stage 2B-1: the GUI backend treats the strategy epoch as authoritative.

The reader must present ``current_strategy_epoch`` as the CURRENT STRATEGY
readiness state and must never substitute canonical history for it. Canonical
and full-history metrics survive as clearly-labelled diagnostics, and the
canonical cross-check keeps comparing CANONICAL against CANONICAL only.

Every test builds its own fixtures under tmp_path. Nothing here reads or writes
a production report, closed_trades.csv, the paper state, the journal, the
telemetry file or strategy_config.json in the repo root; nothing imports the
trading engine or contacts a broker.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gui_backend.analytics_reader import (              # noqa: E402
    AnalyticsReader,
    EPOCH_MALFORMED,
    EPOCH_NOT_GENERATED,
    EPOCH_OK,
    STATUS_MALFORMED,
    STATUS_OK,
    STATUS_UNKNOWN,
)

try:
    import pytest
except ImportError:                                     # pragma: no cover
    pytest = None


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


NOW = datetime(2026, 8, 7, 12, 0, 0, tzinfo=timezone.utc)
GENERATED = (NOW - timedelta(hours=2)).isoformat()
EPOCH_ID = "A_PLUS_B_PAPER_V1"


EPOCH_EMPTY = {
    "scope": "current_strategy_epoch",
    "strategy_epoch_id": EPOCH_ID,
    "strategy_epoch_since_utc": "2026-08-06T22:18:52+00:00",
    "target_r_eligible_trades": 100,
    "trades": 0, "r_eligible_trades": 0, "remaining_r_eligible_trades": 100,
    "a_trades": 0, "a_r_eligible_trades": 0,
    "b_trades": 0, "b_r_eligible_trades": 0,
    "unknown_rank_trades": 0,
    "expectancy_r": None, "profit_factor": None, "win_rate": None,
    "max_drawdown_pct": None, "max_consecutive_losses": 0,
    "meets_trade_target": False, "data_quality_failures": [],
}

CANONICAL = {
    "trades": 14, "r_eligible_trades": 14,
    "expectancy_r": -0.931668, "max_drawdown_pct": 24.629988,
    "profit_factor": 0.147462, "win_rate": 0.071429,
    "max_consecutive_losses": 13,
    "scope": "canonical", "excluded_pre_since_trades": 5,
    "generated_at_utc": GENERATED,
    "source_report": "reports/report_TEST.json",
}

ANALYTICS = {
    "generated_at_utc": GENERATED,
    "canonical_window": {"overall": {
        "trades": 14, "r_eligible_trades": 14, "expectancy_r": -0.9317,
        "profit_factor": 0.1475, "win_rate": 0.0714, "max_drawdown_pct": 24.63,
    }},
    "full_history": {"overall": {
        "trades": 19, "r_eligible_trades": 18, "expectancy_r": -0.6672,
        "profit_factor": 0.2612, "win_rate": 0.2222, "max_drawdown_pct": 24.0911,
    }},
}

CONFIG = {
    "mode": "paper",
    "live_gates": {
        "go_live": False, "min_trades_before_live": 100,
        "min_expectancy_r_before_live": 0.1,
        "min_profit_factor_before_live": 1.25,
        "max_backtest_dd_before_live": 8.0, "max_consecutive_losses": 5,
    },
    "risk": {"risk_per_trade": 0.005},
    "atr": {"sl_atr_mult": 1.5, "tp_atr_mult": 2.0},
    "execution": {"b_tier_trade_enabled": True, "b_tier_size_mult": 0.25},
    "readiness": {"strategy_epoch_id": EPOCH_ID,
                  "strategy_epoch_since_utc": "2026-08-06T22:18:52Z"},
}

MD = """# Live-readiness report

**Overall verdict: LIVE BLOCKED**

## Failed gates

- trades=0 < required 100
"""


def readiness_payload(epoch=EPOCH_EMPTY, scope="current_strategy_epoch", **kw):
    payload = dict(CANONICAL)
    if scope is not None:
        payload["authoritative_scope"] = scope
    if epoch is not None:
        payload["current_strategy_epoch"] = epoch
    payload.update(kw)
    return payload


def build(tmp_path, readiness=None, analytics=ANALYTICS, config=CONFIG, md=MD):
    root = Path(tmp_path)
    reports = root / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    if readiness is None:
        readiness = readiness_payload()
    if readiness is not False:
        (reports / "live_readiness.json").write_text(
            readiness if isinstance(readiness, str) else json.dumps(readiness),
            encoding="utf-8")
    if analytics is not None:
        (reports / "analytics_summary.json").write_text(
            json.dumps(analytics), encoding="utf-8")
    if md is not None:
        (reports / "live_readiness_report.md").write_text(md, encoding="utf-8")
    if config is not None:
        (root / "strategy_config.json").write_text(
            json.dumps(config), encoding="utf-8")
    (reports / "report_TEST.json").write_text(
        json.dumps({"overall": {"net_pnl": -1321.43, "max_drawdown": 2754.31,
                                "win_count": 4, "loss_count": 15,
                                "trade_count": 19}}), encoding="utf-8")
    return AnalyticsReader(root, now=NOW)


# =========================================================================
# 1-3. the epoch is authoritative; canonical is not primary
# =========================================================================
def test_new_payload_selects_the_epoch_as_authoritative(tmp_path):
    p = build(tmp_path).get_analytics_status()
    assert_true(p["authoritative_scope"] == "current_strategy_epoch", repr(p))
    assert_true(p["epoch_available"] is True, repr(p["epoch_status"]))
    assert_true(p["epoch_status"] == EPOCH_OK, repr(p["epoch_status"]))
    assert_true(p["epoch"]["strategy_epoch_id"] == EPOCH_ID, repr(p["epoch"]))


def test_epoch_progress_is_zero_of_one_hundred(tmp_path):
    e = build(tmp_path).get_analytics_status()["epoch"]
    assert_true(e["trades"] == 0, repr(e["trades"]))
    assert_true(e["r_eligible_trades"] == 0, repr(e["r_eligible_trades"]))
    assert_true(e["target_r_eligible_trades"] == 100, repr(e))
    assert_true(e["remaining_r_eligible_trades"] == 100, repr(e))


def test_canonical_is_never_the_epoch(tmp_path):
    p = build(tmp_path).get_analytics_status()
    assert_true(p["trades"] == 14, "canonical diagnostics must survive")
    assert_true(p["epoch"]["trades"] == 0,
                "the epoch must NOT inherit the canonical trade count")
    assert_true(p["epoch"]["expectancy_r"] is None,
                "the epoch must NOT inherit canonical expectancy")
    assert_true(p["epoch"]["profit_factor"] is None,
                "the epoch must NOT inherit canonical profit factor")


# =========================================================================
# 4-9. null semantics and per-rank counts
# =========================================================================
def test_undefined_epoch_metrics_stay_null_not_zero(tmp_path):
    e = build(tmp_path).get_analytics_status()["epoch"]
    for key in ("expectancy_r", "profit_factor", "win_rate", "max_drawdown_pct"):
        assert_true(e[key] is None,
                    "%s must be null at zero sample, got %r" % (key, e[key]))
        assert_true(e[key] != 0, "%s must never become 0" % key)


def test_zero_loss_streak_is_preserved_as_zero(tmp_path):
    e = build(tmp_path).get_analytics_status()["epoch"]
    assert_true(e["max_consecutive_losses"] == 0,
                "an empty-sequence streak is a defined 0: %r"
                % e["max_consecutive_losses"])


def test_rank_counts_are_reported_separately(tmp_path):
    epoch = dict(EPOCH_EMPTY)
    epoch.update({"trades": 6, "r_eligible_trades": 5,
                  "a_trades": 4, "a_r_eligible_trades": 4,
                  "b_trades": 1, "b_r_eligible_trades": 1,
                  "unknown_rank_trades": 1,
                  "remaining_r_eligible_trades": 95})
    e = build(tmp_path, readiness=readiness_payload(epoch)).get_analytics_status()["epoch"]
    assert_true((e["a_trades"], e["a_r_eligible_trades"]) == (4, 4), repr(e))
    assert_true((e["b_trades"], e["b_r_eligible_trades"]) == (1, 1), repr(e))
    assert_true(e["unknown_rank_trades"] == 1, repr(e))


def test_epoch_identity_is_surfaced(tmp_path):
    e = build(tmp_path).get_analytics_status()["epoch"]
    assert_true(e["strategy_epoch_id"] == EPOCH_ID, repr(e))
    assert_true(e["strategy_epoch_display"] == "A+B PAPER V1",
                "the display name must be readable: %r" % e["strategy_epoch_display"])
    assert_true(e["strategy_epoch_since_utc"].startswith("2026-08-06"), repr(e))


# =========================================================================
# 11-15. paper / strategy safety summary, config-derived
# =========================================================================
def test_strategy_summary_surfaces_the_paper_posture(tmp_path):
    s = build(tmp_path).get_analytics_status()["strategy_summary"]
    assert_true(s["mode"] == "paper", repr(s))
    assert_true(s["go_live"] is False, repr(s))
    assert_true(s["b_tier_trade_enabled"] is True, repr(s))
    assert_true(s["b_tier_size_mult"] == 0.25, repr(s))
    assert_true(s["sl_atr_mult"] == 1.5 and s["tp_atr_mult"] == 2.0, repr(s))
    assert_true(s["strategy_epoch_id"] == EPOCH_ID, repr(s))
    assert_true(s["strategy_epoch_since_utc"] == "2026-08-06T22:18:52Z", repr(s))


def test_effective_per_tier_risk_is_derived_not_hardcoded(tmp_path):
    s = build(tmp_path).get_analytics_status()["strategy_summary"]
    assert_true(abs(s["a_effective_risk_pct"] - 0.5) < 1e-9,
                "A risk must be 0.50%%: %r" % s["a_effective_risk_pct"])
    assert_true(abs(s["b_effective_risk_pct"] - 0.125) < 1e-9,
                "B risk must be 0.125%%: %r" % s["b_effective_risk_pct"])

    # Change the inputs; the derived values must follow.
    cfg = json.loads(json.dumps(CONFIG))
    cfg["risk"]["risk_per_trade"] = 0.01
    cfg["execution"]["b_tier_size_mult"] = 0.5
    s2 = build(tmp_path / "alt", config=cfg).get_analytics_status()["strategy_summary"]
    assert_true(abs(s2["a_effective_risk_pct"] - 1.0) < 1e-9, repr(s2))
    assert_true(abs(s2["b_effective_risk_pct"] - 0.5) < 1e-9, repr(s2))


def test_unreadable_config_leaves_the_summary_unknown(tmp_path):
    s = build(tmp_path, config="{not json").get_analytics_status()["strategy_summary"]
    for key in ("mode", "go_live", "b_tier_trade_enabled", "b_tier_size_mult",
                "a_effective_risk_pct", "b_effective_risk_pct",
                "sl_atr_mult", "tp_atr_mult"):
        assert_true(s[key] is None,
                    "%s must be None when the config is unreadable: %r" % (key, s[key]))


# =========================================================================
# 16-18. canonical diagnostics and cross-check
# =========================================================================
def test_canonical_diagnostics_remain_available(tmp_path):
    p = build(tmp_path).get_analytics_status()
    assert_true(p["scope"] == "canonical", repr(p["scope"]))
    assert_true(p["trades"] == 14 and p["r_eligible_trades"] == 14, repr(p))
    assert_true(abs(p["expectancy_r"] + 0.931668) < 1e-9, repr(p["expectancy_r"]))
    assert_true(p["excluded_trades"] == 5, repr(p["excluded_trades"]))
    assert_true(p["full_history_trades"] == 19, repr(p["full_history_trades"]))
    assert_true(p["net_pnl"] is not None and p["net_pnl_scope"] == "full_history",
                repr(p["net_pnl_scope"]))


def test_epoch_zero_against_canonical_fourteen_is_not_a_conflict(tmp_path):
    """The core false-positive this separation must avoid."""
    warnings = build(tmp_path).get_analytics_status()["warnings"]
    conflicts = [w for w in warnings if w.startswith("CONFLICT")]
    assert_true(conflicts == [],
                "epoch 0 beside canonical 14 must raise no CONFLICT: %s" % conflicts)


def test_canonical_cross_check_still_compares_canonical_with_canonical(tmp_path):
    """A genuine canonical disagreement must still be reported."""
    analytics = json.loads(json.dumps(ANALYTICS))
    analytics["canonical_window"]["overall"]["trades"] = 99
    warnings = build(tmp_path, analytics=analytics).get_analytics_status()["warnings"]
    conflicts = [w for w in warnings if w.startswith("CONFLICT")]
    assert_true(any("trades" in w for w in conflicts),
                "a real canonical mismatch must still be flagged: %s" % warnings)


def test_cross_check_never_reads_the_epoch_block(tmp_path):
    """Changing ONLY the epoch must not alter cross-check output."""
    base = build(tmp_path).get_analytics_status()["warnings"]
    epoch = dict(EPOCH_EMPTY)
    epoch.update({"trades": 7, "r_eligible_trades": 7,
                  "remaining_r_eligible_trades": 93, "a_trades": 7,
                  "a_r_eligible_trades": 7, "expectancy_r": 0.4,
                  "profit_factor": 2.0, "win_rate": 0.6,
                  "max_drawdown_pct": 1.0})
    moved = build(tmp_path / "b",
                  readiness=readiness_payload(epoch)).get_analytics_status()["warnings"]
    assert_true([w for w in base if w.startswith("CONFLICT")]
                == [w for w in moved if w.startswith("CONFLICT")],
                "epoch values must not influence the canonical cross-check")


# =========================================================================
# epoch internal consistency
# =========================================================================
def test_epoch_self_check_flags_incoherent_counts(tmp_path):
    epoch = dict(EPOCH_EMPTY)
    epoch.update({"trades": 3, "r_eligible_trades": 5,      # eligible > trades
                  "a_trades": 1, "b_trades": 1, "unknown_rank_trades": 0,
                  "remaining_r_eligible_trades": 42})       # != max(100-5, 0)
    warnings = build(tmp_path,
                     readiness=readiness_payload(epoch)).get_analytics_status()["warnings"]
    joined = " | ".join(warnings)
    assert_true("exceeds trades" in joined, joined)
    assert_true("remaining_r_eligible_trades" in joined, joined)
    assert_true("does not equal" in joined, joined)


def test_epoch_self_check_flags_a_config_epoch_mismatch(tmp_path):
    cfg = json.loads(json.dumps(CONFIG))
    cfg["readiness"]["strategy_epoch_id"] = "SOME_OTHER_EPOCH"
    warnings = build(tmp_path, config=cfg).get_analytics_status()["warnings"]
    assert_true(any("not for the configured strategy" in w for w in warnings),
                "a report for a different epoch must be flagged: %s" % warnings)


def test_epoch_data_quality_failures_are_surfaced(tmp_path):
    epoch = dict(EPOCH_EMPTY)
    epoch["data_quality_failures"] = ["current_epoch.unknown_setup_rank: 2 trade(s)"]
    warnings = build(tmp_path,
                     readiness=readiness_payload(epoch)).get_analytics_status()["warnings"]
    assert_true(any("EPOCH DATA QUALITY" in w for w in warnings), repr(warnings))


def test_a_coherent_epoch_raises_no_self_check_warning(tmp_path):
    warnings = build(tmp_path).get_analytics_status()["warnings"]
    assert_true([w for w in warnings if w.startswith("EPOCH")] == [],
                "a coherent epoch must be silent: %s" % warnings)


# =========================================================================
# 19-23. fail-closed behaviour
# =========================================================================
def test_missing_epoch_block_fails_closed(tmp_path):
    p = build(tmp_path,
              readiness=readiness_payload(epoch=None)).get_analytics_status()
    assert_true(p["epoch"] is None, "a missing block must not be fabricated")
    assert_true(p["epoch_available"] is False, repr(p))
    assert_true(p["epoch_status"] == EPOCH_MALFORMED, repr(p["epoch_status"]))
    assert_true(p["status"] == STATUS_MALFORMED,
                "the panel must not read OK: %r" % p["status"])


def test_malformed_epoch_block_fails_closed(tmp_path):
    for bad in ("nonsense", 42, [], {"scope": "canonical"},
                {"scope": "current_strategy_epoch"}):
        p = build(tmp_path / ("bad%s" % abs(hash(str(bad)))),
                  readiness=readiness_payload(epoch=bad)).get_analytics_status()
        assert_true(p["epoch"] is None, "malformed block must fail closed: %r" % bad)
        assert_true(p["epoch_status"] == EPOCH_MALFORMED, repr(p["epoch_status"]))
        assert_true(p["trades"] == 14,
                    "canonical diagnostics survive an unusable epoch")


def test_epoch_without_an_id_fails_closed(tmp_path):
    epoch = dict(EPOCH_EMPTY)
    epoch["strategy_epoch_id"] = "   "
    p = build(tmp_path,
              readiness=readiness_payload(epoch)).get_analytics_status()
    assert_true(p["epoch"] is None, "a blank epoch id must fail closed")
    assert_true(any("strategy_epoch_id" in w for w in p["warnings"]), repr(p["warnings"]))


def test_epoch_missing_a_critical_count_fails_closed(tmp_path):
    for key in ("trades", "r_eligible_trades", "target_r_eligible_trades",
                "remaining_r_eligible_trades", "a_trades", "b_trades",
                "unknown_rank_trades", "max_consecutive_losses"):
        epoch = dict(EPOCH_EMPTY)
        epoch.pop(key)
        p = build(tmp_path / ("miss_" + key),
                  readiness=readiness_payload(epoch)).get_analytics_status()
        assert_true(p["epoch"] is None, "missing %s must fail closed" % key)
        assert_true(any(key in w for w in p["warnings"]),
                    "missing %s must be named: %s" % (key, p["warnings"]))


def test_unexpected_authoritative_scope_fails_closed(tmp_path):
    p = build(tmp_path, readiness=readiness_payload(
        scope="something_else")).get_analytics_status()
    assert_true(p["epoch"] is None, "an unrecognised authority must fail closed")
    assert_true(p["epoch_status"] == EPOCH_MALFORMED, repr(p["epoch_status"]))
    assert_true(any("does not recognise" in w for w in p["warnings"]), repr(p["warnings"]))


def test_old_payload_reports_not_generated_not_canonical_progress(tmp_path):
    """A pre-epoch report must never present canonical 14 as 14/100."""
    old = dict(CANONICAL)                      # no epoch keys at all
    p = build(tmp_path, readiness=old).get_analytics_status()
    assert_true(p["epoch"] is None, "no epoch may be invented from canonical data")
    assert_true(p["epoch_status"] == EPOCH_NOT_GENERATED, repr(p["epoch_status"]))
    assert_true(p["authoritative_scope"] is None, repr(p["authoritative_scope"]))
    assert_true(p["status"] != STATUS_OK,
                "an un-regenerated report must not read OK: %r" % p["status"])
    assert_true(any("not been generated yet" in w for w in p["warnings"]),
                repr(p["warnings"]))
    # The canonical numbers remain, as diagnostics.
    assert_true(p["trades"] == 14, "canonical history stays available")


def test_epoch_status_is_unknown_when_the_readiness_file_is_absent(tmp_path):
    p = build(tmp_path, readiness=False).get_analytics_status()
    assert_true(p["epoch"] is None and p["epoch_available"] is False, repr(p))
    assert_true(p["status"] in (STATUS_UNKNOWN, "MISSING"), repr(p["status"]))


# =========================================================================
# 24-27. invariants that must not regress
# =========================================================================
def test_payload_schema_is_stable_across_every_path(tmp_path):
    keys = set(AnalyticsReader(tmp_path).empty_payload())
    payloads = [
        build(tmp_path / "ok").get_analytics_status(),
        build(tmp_path / "old", readiness=dict(CANONICAL)).get_analytics_status(),
        build(tmp_path / "bad", readiness="{not json").get_analytics_status(),
        build(tmp_path / "none", readiness=False, analytics=None,
              config=None, md=None).get_analytics_status(),
    ]
    for p in payloads:
        assert_true(set(p) == keys,
                    "schema drift: %s" % sorted(set(p) ^ keys))


def test_reader_writes_nothing(tmp_path):
    """Reading must not create, modify or delete any file."""
    reader = build(tmp_path)
    root = Path(tmp_path)

    def snapshot():
        return {str(p.relative_to(root)): (p.stat().st_size, p.stat().st_mtime_ns)
                for p in sorted(root.rglob("*")) if p.is_file()}

    before = snapshot()
    reader.get_analytics_status()
    reader.get_analytics_status()
    assert_true(snapshot() == before, "the reader mutated files under tmp_path")


def test_reader_imports_no_trading_engine():
    """The panel must never be able to trade, configure or run anything."""
    import ast

    source = (ROOT / "gui_backend" / "analytics_reader.py").read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    for banned in ("bot_config", "stock_bot_1h", "live_gates", "analysis",
                   "alpaca", "subprocess", "state", "execution"):
        assert_true(banned not in imported,
                    "analytics_reader must not import %r: %s" % (banned, sorted(imported)))
    for banned in ("open(", "write("):
        pass                                   # writes are covered behaviourally above
    assert_true('"w"' not in source and "'w'" not in source,
                "analytics_reader must never open a file for writing")


def test_no_live_enabling_surface_is_introduced():
    """Nothing in the reader may flip a gate, a mode or a config value."""
    source = (ROOT / "gui_backend" / "analytics_reader.py").read_text(encoding="utf-8")
    for banned in ("GO_LIVE =", "go_live =", "set_config", "enable_live",
                   "b_tier_trade_enabled =", "json.dump"):
        assert_true(banned not in source,
                    "analytics_reader must not contain %r" % banned)
