"""Stage 2A: A+B PAPER strategy epoch - focused regression tests.

Covers the intentional config transition (B-tier execution eligibility
false -> true), the new strategy-epoch scope, prospective epoch propagation,
and the fail-closed rules that keep pre-epoch history out of the new sample.

Every test uses temporary paths. Nothing here runs the bot, the exporter,
run_analysis.py or Alpaca, and nothing creates the production telemetry file.
"""

from __future__ import annotations

import csv
import datetime
import json
import os
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import conftest                                      # noqa: E402
from analysis import strategy_epoch as se            # noqa: E402
from state import execution_telemetry as tel         # noqa: E402

try:
    import pytest
except ImportError:                                  # pragma: no cover
    pytest = None


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


UTC = datetime.timezone.utc
EPOCH_ID = "A_PLUS_B_PAPER_V1"
SINCE = datetime.datetime(2026, 8, 6, 22, 18, 52, tzinfo=UTC)


def trade(opened, *, rank="A", epoch=EPOCH_ID, r=1.0, pnl=100.0, symbol="NVDA"):
    return {
        "symbol": symbol, "setup_rank": rank, "strategy_epoch_id": epoch,
        "opened_at": opened.isoformat() if hasattr(opened, "isoformat") else opened,
        "closed_at": "2026-09-01T00:00:00+00:00",
        "r_multiple": "" if r is None else str(r),
        "realized_pnl": "" if pnl is None else str(pnl),
    }


def readiness(trades, **kw):
    kw.setdefault("epoch_id", EPOCH_ID)
    kw.setdefault("epoch_since", SINCE)
    kw.setdefault("target_r_eligible_trades", 100)
    return se.compute_epoch_readiness(trades, **kw)


# =========================================================================
# 1-5, 12. the SSOT config transition
# =========================================================================
def _config():
    return json.load(open(ROOT / "strategy_config.json", encoding="utf-8"))


def test_config_enables_b_tier_execution():
    assert_true(_config()["execution"]["b_tier_trade_enabled"] is True,
                "B-tier execution must now be enabled")


def test_mode_remains_paper():
    assert_true(_config()["mode"] == "paper", "mode must stay paper")


def test_go_live_remains_false():
    assert_true(_config()["live_gates"]["go_live"] is False,
                "GO_LIVE must stay false")


def test_risk_per_trade_unchanged():
    assert_true(_config()["risk"]["risk_per_trade"] == 0.005,
                "risk_per_trade must stay 0.005")


def test_b_tier_size_multiplier_unchanged():
    assert_true(_config()["execution"]["b_tier_size_mult"] == 0.25,
                "the B-tier size multiplier must stay 0.25")


def test_stop_and_target_geometry_unchanged():
    atr = _config()["atr"]
    assert_true(atr["sl_atr_mult"] == 1.5, repr(atr))
    assert_true(atr["tp_atr_mult"] == 2.0, repr(atr))


def test_canonical_since_is_untouched():
    """The epoch must NOT repurpose the data-quality cutoff."""
    assert_true(_config()["readiness"]["canonical_since"] == "2026-04-28T00:00:00Z",
                "canonical_since must be unchanged")


def test_strategy_epoch_is_loaded_from_the_ssot():
    import bot_config
    rd = _config()["readiness"]
    assert_true(rd["strategy_epoch_id"] == EPOCH_ID, repr(rd))
    assert_true(rd["strategy_epoch_target_r_eligible_trades"] == 100, repr(rd))
    assert_true(rd["strategy_epoch_allowed_setup_ranks"] == ["A", "B"], repr(rd))
    assert_true(bot_config.STRATEGY_EPOCH_ID == EPOCH_ID,
                "bot_config must expose the epoch id")
    assert_true(bot_config.STRATEGY_EPOCH_TARGET_R_ELIGIBLE_TRADES == 100,
                "bot_config must expose the target")
    assert_true(bot_config.STRATEGY_EPOCH_SINCE_UTC.startswith("2026-"),
                repr(bot_config.STRATEGY_EPOCH_SINCE_UTC))


def test_missing_epoch_id_fails_closed():
    """An unconfigured epoch must match nothing, not absorb history."""
    rows = [trade(SINCE + datetime.timedelta(hours=1), epoch="")]
    out = readiness(rows, epoch_id="")
    assert_true(out["trades"] == 0,
                "a blank epoch id must match no trade: %r" % out["trades"])


# =========================================================================
# 6-11. execution behaviour
# =========================================================================
def test_b_tier_no_longer_blocked_at_the_entry_boundary():
    """The only eligibility change: the B-tier drop no longer fires."""
    import bot_config
    assert_true(bot_config.B_TIER_TRADE_ENABLED is True,
                "B-tier trading must be enabled")
    source = (ROOT / "orchestration" / "entry_flow.py").read_text(encoding="utf-8")
    assert_true('pending.get("setup_rank") == "B" and not B_TIER_TRADE_ENABLED'
                in source,
                "the guard must still EXIST - it is now simply not taken")
    assert_true("rejected_b_tier_disabled" in source,
                "the fail-closed path must remain for a future disable")


def test_a_tier_sizing_is_unchanged():
    """A-tier must not acquire any multiplier."""
    source = (ROOT / "orchestration" / "entry_flow.py").read_text(encoding="utf-8")
    assert_true('size_mult = 1.0' in source, "A-tier base multiplier stays 1.0")
    assert_true('if setup_rank == "B":' in source,
                "the multiplier must apply to B only")


def test_b_tier_uses_the_quarter_risk_budget_pre_rounding():
    """0.5% x 0.25 = 0.125% account risk, before integer share rounding."""
    import bot_config
    risk = bot_config.RISK_PER_TRADE
    mult = bot_config.B_TIER_SIZE_MULT
    assert_true(risk == 0.005, repr(risk))
    assert_true(mult == 0.25, repr(mult))
    a_budget = risk * 1.0
    b_budget = risk * mult
    assert_true(abs(a_budget - 0.005) < 1e-12, repr(a_budget))
    assert_true(abs(b_budget - 0.00125) < 1e-12,
                "B-tier effective risk must be 0.125%%: %r" % b_budget)
    assert_true(abs((b_budget / a_budget) - 0.25) < 1e-12,
                "the pre-rounding risk RATIO must be exactly 0.25")


def test_b_tier_does_not_bypass_the_shared_guards():
    """B-tier enters the SAME pipeline: no separate path exists."""
    source = (ROOT / "orchestration" / "entry_flow.py").read_text(encoding="utf-8")
    b_block = source.index('if setup_rank == "B":')
    # The staleness / trust / barrier / exposure guards all precede sizing, so
    # a B-tier entry cannot reach sizing without passing them.
    for guard in ("state_untrusted_block", "blocked_existing_position_or_order",
                  "entry_barrier", "MAX_PENDING_AGE_HOURS"):
        assert_true(guard in source, "guard %r must exist" % guard)
        assert_true(source.index(guard) < b_block or guard == "MAX_PENDING_AGE_HOURS",
                    "guard %r must not be bypassed by B-tier" % guard)
    assert_true("cooldown" in source.lower(), "cooldown handling must remain")


# =========================================================================
# 13-16. prospective epoch propagation
# =========================================================================
def test_entry_flow_stamps_the_epoch_on_order_submitted():
    """ORDER_SUBMITTED carries the epoch FROZEN AT QUEUE TIME.

    Originally this asserted `strategy_epoch_id=STRATEGY_EPOCH_ID`, i.e. the
    epoch read from CURRENT config at submission. That was the blocker-2
    defect: a pending order can wait up to max_pending_age_hours, so a config
    change in that window re-stamped a trade that had been planned under the
    previous epoch. The invariant is now stricter - the value must come from
    the pending record - so the assertion is inverted accordingly.
    """
    source = (ROOT / "orchestration" / "entry_flow.py").read_text(encoding="utf-8")
    assert_true("strategy_epoch_id=PENDING_STRATEGY_EPOCH_ID" in source,
                "ORDER_SUBMITTED must carry the epoch frozen at queue time")
    assert_true("strategy_epoch_id=STRATEGY_EPOCH_ID" not in source,
                "the fill path must NOT read the epoch from current config")


def test_execution_journal_schema_carries_the_epoch():
    from state import journal
    assert_true("strategy_epoch_id" in journal._EXECUTION_JOURNAL_FIELDS,
                "the journal schema must include strategy_epoch_id")


def test_telemetry_entry_records_epoch_and_rank():
    rec = tel.build_entry_record(
        client_order_id="C1", entry_order_id="E1", symbol="NVDA", side="BUY",
        qty=10, entry_fill=100.0, sl=98.0, tp=104.0, risk_per_share=2.0,
        entry_timestamp=SINCE, setup_rank="B", strategy_epoch=EPOCH_ID,
        strategy_epoch_since=SINCE.isoformat())
    assert_true(rec["strategy_epoch_id"] == EPOCH_ID, repr(rec))
    assert_true(rec["setup_rank"] == "B", repr(rec))
    assert_true(rec["strategy_epoch_since_utc"] == SINCE.isoformat(), repr(rec))


def test_epoch_is_a_semantic_field_for_event_equivalence(tmp_path):
    """Two entries differing only by epoch are NOT the same event payload."""
    p = str(Path(tmp_path) / "t.jsonl")
    base = dict(client_order_id="C1", entry_order_id="E1", symbol="NVDA",
                side="BUY", qty=10, entry_fill=100.0, sl=98.0, tp=104.0,
                risk_per_share=2.0, entry_timestamp=SINCE)
    a = tel.build_entry_record(strategy_epoch="EPOCH_A", **base)
    b = tel.build_entry_record(strategy_epoch="EPOCH_B", **base)
    assert_true(a["event_id"] == b["event_id"], "same trade identity")
    tel.append_event(p, a)
    raised = None
    try:
        tel.append_event(p, b)
    except tel.TelemetryConflictError as e:
        raised = e
    assert_true(raised is not None,
                "epoch must be semantic: a differing epoch is a conflict, "
                "not an idempotent duplicate")


def test_exporter_schema_carries_the_epoch_prospectively():
    import export_closed_trades as ex
    assert_true("strategy_epoch_id" in ex.FIELDS,
                "closed_trades.csv schema must include strategy_epoch_id")
    assert_true("strategy_epoch_id" in ex._SETUP_METADATA_FIELDS,
                "the journal->export join must carry it")


def test_historical_closed_trades_are_untouched():
    """No backfill: existing rows keep blank epoch ids."""
    rows = list(csv.DictReader(open(ROOT / "closed_trades.csv", encoding="utf-8")))
    assert_true(len(rows) == 19, "history must still hold 19 rows: %d" % len(rows))
    stamped = [r for r in rows if (r.get("strategy_epoch_id") or "").strip()]
    assert_true(not stamped,
                "no historical row may carry an epoch id: %r" % stamped)


# =========================================================================
# 18-23. epoch membership - fail closed
# =========================================================================
def test_pre_epoch_trade_cannot_join_by_closing_later():
    """Membership is fixed by the OPEN."""
    t = trade(SINCE - datetime.timedelta(days=1))
    t["closed_at"] = "2099-01-01T00:00:00+00:00"     # closes long after
    out = readiness([t])
    assert_true(out["trades"] == 0,
                "a pre-epoch open must never join by closing later")


def test_post_timestamp_trade_without_epoch_id_is_excluded():
    out = readiness([trade(SINCE + datetime.timedelta(hours=1), epoch="")])
    assert_true(out["trades"] == 0,
                "a missing epoch id must fail closed")


def test_post_timestamp_trade_with_wrong_epoch_id_is_excluded():
    out = readiness([trade(SINCE + datetime.timedelta(hours=1),
                           epoch="SOME_OTHER_EPOCH")])
    assert_true(out["trades"] == 0, "a foreign epoch id must fail closed")


def test_stamped_but_opened_before_activation_is_excluded():
    """A stamp cannot backdate membership."""
    out = readiness([trade(SINCE - datetime.timedelta(seconds=1))])
    assert_true(out["trades"] == 0,
                "opened before activation must be excluded even when stamped")


def test_correct_epoch_rank_a_counts():
    out = readiness([trade(SINCE + datetime.timedelta(hours=1), rank="A")])
    assert_true(out["trades"] == 1 and out["a_trades"] == 1, repr(out))
    assert_true(out["r_eligible_trades"] == 1, repr(out))
    assert_true(out["remaining_r_eligible_trades"] == 99, repr(out))


def test_correct_epoch_rank_b_counts():
    out = readiness([trade(SINCE + datetime.timedelta(hours=1), rank="B")])
    assert_true(out["trades"] == 1 and out["b_trades"] == 1, repr(out))
    assert_true(out["a_trades"] == 0, repr(out))


def test_unknown_rank_never_counts_as_a_or_b_and_fails_closed():
    rows = [trade(SINCE + datetime.timedelta(hours=1), rank="A"),
            trade(SINCE + datetime.timedelta(hours=2), rank=""),
            trade(SINCE + datetime.timedelta(hours=3), rank="C")]
    out = readiness(rows)
    assert_true(out["a_trades"] == 1, repr(out))
    assert_true(out["b_trades"] == 0, "UNKNOWN must never become B: %r" % out)
    assert_true(out["unknown_rank_trades"] == 2, repr(out))
    assert_true(any("unknown_setup_rank" in f for f in out["data_quality_failures"]),
                "UNKNOWN rank must raise a data-quality failure: %r" % out)


def test_r_ineligible_epoch_trade_does_not_advance_the_gate():
    rows = [trade(SINCE + datetime.timedelta(hours=1), r=None)]
    out = readiness(rows)
    assert_true(out["trades"] == 1, "it is a real trade")
    assert_true(out["r_eligible_trades"] == 0,
                "a missing R must not buy gate progress")
    assert_true(out["remaining_r_eligible_trades"] == 100, repr(out))
    assert_true(any("r_ineligible" in f for f in out["data_quality_failures"]),
                repr(out["data_quality_failures"]))


# =========================================================================
# 24-26. zero-sample semantics
# =========================================================================
def test_current_epoch_starts_at_zero_of_one_hundred():
    out = readiness([])
    assert_true(out["trades"] == 0, repr(out))
    assert_true(out["r_eligible_trades"] == 0, repr(out))
    assert_true(out["remaining_r_eligible_trades"] == 100, repr(out))
    assert_true(out["a_trades"] == 0 and out["b_trades"] == 0, repr(out))
    assert_true(out["meets_trade_target"] is False, repr(out))


def test_real_history_yields_exactly_zero_current_epoch_trades():
    """The 14 canonical / 19 full-history trades must not leak in."""
    rows = list(csv.DictReader(open(ROOT / "closed_trades.csv", encoding="utf-8")))
    out = readiness(rows)
    assert_true(len(rows) == 19, "precondition: 19 historical rows")
    assert_true(out["trades"] == 0,
                "no historical trade may enter the new epoch: %r" % out["trades"])
    assert_true(out["remaining_r_eligible_trades"] == 100, repr(out))


def test_undefined_zero_sample_metrics_are_null_not_zero():
    out = readiness([])
    for field in ("expectancy_r", "profit_factor", "win_rate",
                  "max_drawdown_pct"):
        assert_true(out[field] is None,
                    "%s must be null at zero sample, got %r" % (field, out[field]))
    assert_true(out["max_consecutive_losses"] == 0,
                "the longest losing run in an empty sequence is a defined 0")


def test_profit_factor_stays_null_without_a_loss():
    rows = [trade(SINCE + datetime.timedelta(hours=1), r=2.0, pnl=200.0)]
    out = readiness(rows)
    assert_true(out["profit_factor"] is None,
                "PF is undefined with no losing trade: %r" % out["profit_factor"])
    assert_true(out["expectancy_r"] == 2.0, repr(out["expectancy_r"]))


def test_small_subgroups_are_flagged_insufficient():
    rows = [trade(SINCE + datetime.timedelta(hours=i), rank="B") for i in range(3)]
    out = readiness(rows)
    assert_true(out["b_insufficient_sample"] is True,
                "3 B-tier trades is an insufficient sample")
    assert_true(out["insufficient_sample"] is True, repr(out))


# =========================================================================
# 27-28. scopes and the live verdict
# =========================================================================
def test_full_and_canonical_history_remain_available():
    """The new scope is additive - historical analysis is untouched."""
    from analysis import live_readiness
    assert_true(hasattr(live_readiness, "compute_readiness"),
                "the historical readiness path must still exist")
    source = (ROOT / "analysis" / "live_readiness.py").read_text(encoding="utf-8")
    assert_true("canonical_since" in source,
                "canonical scope must remain implemented")
    rows = list(csv.DictReader(open(ROOT / "closed_trades.csv", encoding="utf-8")))
    assert_true(len(rows) == 19, "full history remains readable")


def test_live_remains_blocked():
    cfg = _config()
    assert_true(cfg["live_gates"]["go_live"] is False, "GO_LIVE must stay false")
    assert_true(cfg["mode"] == "paper", "mode must stay paper")
    out = readiness([])
    assert_true(out["meets_trade_target"] is False,
                "0/100 cannot satisfy the trade gate")


def test_no_live_gate_was_weakened():
    gates = _config()["live_gates"]
    assert_true(gates["min_trades_before_live"] == 100, repr(gates))
    assert_true(gates["min_expectancy_r_before_live"] == 0.1, repr(gates))
    assert_true(gates["min_profit_factor_before_live"] == 1.25, repr(gates))
    assert_true(gates["max_backtest_dd_before_live"] == 8.0, repr(gates))
    assert_true(gates["max_consecutive_losses"] == 5, repr(gates))


# =========================================================================
# 30. production telemetry stays absent
# =========================================================================
def test_production_telemetry_file_is_not_modified_by_these_tests(
        production_telemetry_baseline):
    """Byte-identical to session start.

    Previously asserted absence, which stopped being a valid expectation once a
    real authorized entry created the file. Creation is still caught, because a
    session-start fingerprint of "missing" differs from any present file.
    """
    production = tel.telemetry_path()
    baseline_path, baseline = production_telemetry_baseline
    assert_true(os.path.abspath(baseline_path) == os.path.abspath(production),
                "baseline path %r does not match %r" % (baseline_path, production))
    current = conftest.fingerprint(production)
    assert_true(current == baseline,
                "these tests changed the production telemetry log: "
                "session start %r -> now %r" % (baseline, current))
    assert_true(not os.path.isfile(production + tel.LOCK_SUFFIX),
                "no production telemetry lock may be left behind")
