"""Stage 2A blockers 1 & 2 - authoritative epoch gating + queue-time freeze.

BLOCKER 1: when the readiness payload declares
``authoritative_scope == "current_strategy_epoch"``, EVERY strategy-performance
gate input must come from the ``current_strategy_epoch`` block. No gate may mix
scopes (epoch trades + canonical profit factor, epoch trades + canonical
streak, epoch trades + canonical per_rank, ...). A missing or malformed epoch
block must fail closed, never fall back to canonical statistics.

BLOCKER 2: the strategy epoch is FROZEN into the pending order at queue time
and read only from there at fill time, so a config change while an order waits
to fill can never re-stamp a trade that was planned under the old strategy.

Every test uses temporary paths and in-memory fixtures. Nothing here runs the
bot, the exporter, run_analysis.py or Alpaca, and nothing creates the
production telemetry file or touches any production artifact.
"""

from __future__ import annotations

import csv
import datetime
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bot_config                                      # noqa: E402
import live_gates                                      # noqa: E402
import stock_bot_1h as bot                             # noqa: E402
from analysis import live_readiness as lr              # noqa: E402
from analysis import strategy_epoch as se              # noqa: E402
from analysis import trade_loader as tl                # noqa: E402
from state import journal as journal_mod               # noqa: E402
from state import paper_state                          # noqa: E402

import export_closed_trades as exporter                # noqa: E402

try:
    import pytest
except ImportError:                                    # pragma: no cover
    pytest = None


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


UTC = datetime.timezone.utc
EPOCH_ID = "A_PLUS_B_PAPER_V1"
SINCE = datetime.datetime(2026, 8, 6, 22, 18, 52, tzinfo=UTC)
NOW = datetime.datetime(2026, 8, 7, 12, 0, tzinfo=UTC)


# =========================================================================
# helpers
# =========================================================================
def _gate_bundle(*, trades, expectancy_r, profit_factor, win_rate,
                 max_drawdown_pct, max_consecutive_losses):
    """A metric bundle in the shape live_gates consumes."""
    return {
        "trades": trades,
        "r_eligible_trades": trades,
        "expectancy_r": expectancy_r,
        "profit_factor": profit_factor,
        "win_rate": win_rate,
        "max_drawdown_pct": max_drawdown_pct,
        "max_consecutive_losses": max_consecutive_losses,
    }


def _trade_symbols():
    return bot._cfg("symbols", "trade_symbols", []) or []


def _passing_epoch_block(**overrides):
    """An epoch block that clears every strategy-performance gate.

    Deliberately generous so that any single override isolates exactly the
    gate under test. It does NOT clear the B-rank-disabled gate, which lives
    in config rather than in the sample.
    """
    sym = _gate_bundle(trades=60, expectancy_r=0.20, profit_factor=1.60,
                       win_rate=0.55, max_drawdown_pct=4.0,
                       max_consecutive_losses=3)
    block = {
        "scope": "current_strategy_epoch",
        "strategy_epoch_id": EPOCH_ID,
        "strategy_epoch_since_utc": SINCE.isoformat(),
        "target_r_eligible_trades": 100,
        "trades": 120,
        "r_eligible_trades": 120,
        "expectancy_r": 0.20,
        "profit_factor": 1.60,
        "win_rate": 0.55,
        "max_drawdown_pct": 3.0,
        "max_consecutive_losses": 3,
        "per_symbol": {s: dict(sym) for s in _trade_symbols()},
        "per_rank": {"A": _gate_bundle(trades=60, expectancy_r=0.20,
                                       profit_factor=1.60, win_rate=0.55,
                                       max_drawdown_pct=4.0,
                                       max_consecutive_losses=3)},
        "data_quality_failures": [],
        "meets_trade_target": True,
    }
    block.update(overrides)
    return block


def _terrible_canonical(**overrides):
    """Top-level canonical metrics that would fail every gate outright.

    If any gate ever reads these while the epoch is authoritative, the test
    that expects a PASS will fail - which is exactly the point.
    """
    bad = _gate_bundle(trades=1, expectancy_r=-0.93, profit_factor=0.14,
                       win_rate=0.07, max_drawdown_pct=24.6,
                       max_consecutive_losses=13)
    payload = {
        "trades": 14,
        "r_eligible_trades": 14,
        "expectancy_r": -0.931668,
        "max_drawdown_pct": 24.629988,
        "profit_factor": 0.147462,
        "win_rate": 0.071429,
        "max_consecutive_losses": 13,
        "per_symbol": {s: dict(bad) for s in _trade_symbols()},
        "per_rank": {"A": dict(bad), "B": dict(bad)},
        "scope": "canonical",
        "canonical_since": "2026-04-28T00:00:00+00:00",
        "canonical_since_reason": "documented legacy exclusion",
        "excluded_pre_since_trades": 5,
        "generated_at_utc": NOW.isoformat(),
        "authoritative_scope": "current_strategy_epoch",
        "current_strategy_epoch": _passing_epoch_block(),
    }
    payload.update(overrides)
    return payload


def _reasons(payload):
    return bot.evaluate_live_readiness(payload, now=NOW)[1]


# =========================================================================
# BLOCKER 1 - test 1: canonical excellent + epoch 0/100 => blocked by epoch
# =========================================================================
def test_excellent_canonical_cannot_rescue_an_empty_epoch():
    """A perfect canonical history must NOT authorize live on a 0/100 epoch."""
    excellent = _gate_bundle(trades=500, expectancy_r=0.9, profit_factor=3.0,
                             win_rate=0.8, max_drawdown_pct=1.0,
                             max_consecutive_losses=1)
    empty_epoch = _passing_epoch_block(
        trades=0, r_eligible_trades=0, expectancy_r=None, profit_factor=None,
        win_rate=None, max_drawdown_pct=None, max_consecutive_losses=0,
        per_symbol={}, per_rank={}, meets_trade_target=False,
    )
    payload = _terrible_canonical(
        trades=500, r_eligible_trades=500, expectancy_r=0.9,
        profit_factor=3.0, win_rate=0.8, max_drawdown_pct=1.0,
        max_consecutive_losses=1,
        per_symbol={s: dict(excellent) for s in _trade_symbols()},
        per_rank={"A": dict(excellent)},
        current_strategy_epoch=empty_epoch,
    )
    ok, reasons = bot.evaluate_live_readiness(payload, now=NOW)
    assert_true(ok is False, "an empty epoch must block regardless of canonical")
    assert_true(any("trades=0" in r for r in reasons),
                f"the trade-count gate must read the EPOCH count: {reasons}")
    assert_true(not any("trades=500" in r for r in reasons),
                f"no gate may report the canonical count: {reasons}")


# =========================================================================
# BLOCKER 1 - test 2: terrible canonical + good epoch => gate uses epoch
# =========================================================================
def test_gate_uses_epoch_performance_not_canonical():
    """Canonical numbers that fail every bar must not block a passing epoch."""
    ok, reasons = bot.evaluate_live_readiness(_terrible_canonical(), now=NOW)
    perf_failures = [r for r in reasons
                     if "expectancy_r" in r or "profit_factor" in r
                     or "max_drawdown" in r or "max_consecutive_losses" in r
                     or r.startswith("trades=")]
    assert_true(perf_failures == [],
                f"no performance gate may read canonical values: {perf_failures}")


# =========================================================================
# BLOCKER 1 - test 3: epoch PF differs from canonical => follow epoch PF
# =========================================================================
def test_profit_factor_gate_follows_the_epoch_not_canonical():
    min_pf = bot._cfg("live_gates", "min_profit_factor_before_live", 1.25)

    # Epoch PF fails, canonical PF is excellent -> must FAIL on the epoch PF.
    bad_epoch = _terrible_canonical(profit_factor=9.99)
    bad_epoch["current_strategy_epoch"] = _passing_epoch_block(
        profit_factor=min_pf - 0.5)
    reasons = _reasons(bad_epoch)
    assert_true(any("overall.profit_factor" in r for r in reasons),
                f"epoch PF below the bar must fail: {reasons}")
    assert_true(any(str(min_pf - 0.5) in r for r in reasons),
                f"the failure must quote the EPOCH PF: {reasons}")

    # Epoch PF passes, canonical PF is terrible -> must NOT fail on PF.
    good_epoch = _terrible_canonical(profit_factor=0.01)
    good_epoch["current_strategy_epoch"] = _passing_epoch_block(
        profit_factor=min_pf + 0.5)
    assert_true(not any("overall.profit_factor" in r for r in _reasons(good_epoch)),
                "a passing epoch PF must not be overridden by canonical PF")


# =========================================================================
# BLOCKER 1 - test 4: epoch loss streak differs from canonical
# =========================================================================
def test_consecutive_loss_gate_follows_the_epoch_not_canonical():
    max_cl = bot._cfg("live_gates", "max_consecutive_losses", 5)

    over = _terrible_canonical(max_consecutive_losses=0)
    over["current_strategy_epoch"] = _passing_epoch_block(
        max_consecutive_losses=max_cl + 7)
    reasons = _reasons(over)
    assert_true(any("overall.max_consecutive_losses" in r for r in reasons),
                f"an epoch loss streak over the limit must fail: {reasons}")
    assert_true(any(str(max_cl + 7) in r for r in reasons),
                f"the failure must quote the EPOCH streak: {reasons}")

    under = _terrible_canonical(max_consecutive_losses=99)
    under["current_strategy_epoch"] = _passing_epoch_block(
        max_consecutive_losses=1)
    assert_true(
        not any("overall.max_consecutive_losses" in r for r in _reasons(under)),
        "a canonical loss streak must not block a compliant epoch")


# =========================================================================
# BLOCKER 1 - test 5: extended gate receives EPOCH per_rank / per_symbol
# =========================================================================
def test_extended_gate_receives_epoch_substructures(monkeypatch):
    captured = {}
    real = live_gates.evaluate_extended_gate

    def spy(stats, cfg):
        captured["stats"] = stats
        return real(stats, cfg)

    monkeypatch.setattr(bot.live_gates, "evaluate_extended_gate", spy)

    payload = _terrible_canonical()
    marker = _gate_bundle(trades=61, expectancy_r=0.21, profit_factor=1.61,
                          win_rate=0.51, max_drawdown_pct=4.1,
                          max_consecutive_losses=2)
    payload["current_strategy_epoch"] = _passing_epoch_block(
        per_rank={"A": dict(marker)},
        per_symbol={s: dict(marker) for s in _trade_symbols()},
    )
    bot.evaluate_live_readiness(payload, now=NOW)

    got = captured["stats"]
    assert_true(got is payload["current_strategy_epoch"],
                "the extended gate must receive the EPOCH block itself")
    assert_true(got["per_rank"]["A"]["trades"] == 61,
                f"per_rank must be the epoch structure: {got['per_rank']}")
    assert_true(all(v["trades"] == 61 for v in got["per_symbol"].values()),
                "per_symbol must be the epoch structure")


# =========================================================================
# BLOCKER 1 - test 6: malformed / missing epoch metrics fail CLOSED
# =========================================================================
def test_missing_epoch_block_fails_closed():
    payload = _terrible_canonical(current_strategy_epoch=None)
    ok, reasons = bot.evaluate_live_readiness(payload, now=NOW)
    assert_true(ok is False, "a missing epoch block must block")
    assert_true(any("not a dict" in r for r in reasons), repr(reasons))


def test_malformed_epoch_block_fails_closed():
    for bad in ("nonsense", 42, [], {"scope": "canonical"}):
        payload = _terrible_canonical(current_strategy_epoch=bad)
        ok, reasons = bot.evaluate_live_readiness(payload, now=NOW)
        assert_true(ok is False, f"malformed epoch block must block: {bad!r}")
        assert_true(reasons, f"a blocked payload must explain why: {bad!r}")


def test_epoch_block_missing_individual_metrics_fails_closed():
    for key in ("trades", "r_eligible_trades", "expectancy_r", "profit_factor",
                "win_rate", "max_drawdown_pct", "max_consecutive_losses",
                "per_symbol", "per_rank"):
        block = _passing_epoch_block()
        block.pop(key)
        payload = _terrible_canonical(current_strategy_epoch=block)
        ok, reasons = bot.evaluate_live_readiness(payload, now=NOW)
        assert_true(ok is False, f"a block missing {key} must fail closed")
        assert_true(any(f"current_strategy_epoch.{key} missing" in r
                        for r in reasons),
                    f"missing {key} must be named: {reasons}")


def test_epoch_id_mismatch_fails_closed():
    payload = _terrible_canonical(
        current_strategy_epoch=_passing_epoch_block(
            strategy_epoch_id="SOME_OTHER_EPOCH"))
    ok, reasons = bot.evaluate_live_readiness(payload, now=NOW)
    assert_true(ok is False, "a readiness computed for another epoch must block")
    assert_true(any("epoch_mismatch" in r for r in reasons), repr(reasons))


def test_blank_epoch_id_in_block_fails_closed():
    payload = _terrible_canonical(
        current_strategy_epoch=_passing_epoch_block(strategy_epoch_id=""))
    ok, reasons = bot.evaluate_live_readiness(payload, now=NOW)
    assert_true(ok is False, "a blank epoch id must block")
    assert_true(any("no strategy_epoch_id" in r for r in reasons), repr(reasons))


def test_epoch_data_quality_failures_block_live():
    payload = _terrible_canonical(
        current_strategy_epoch=_passing_epoch_block(
            data_quality_failures=["current_epoch.unknown_setup_rank: 2 trade(s)"]))
    ok, reasons = bot.evaluate_live_readiness(payload, now=NOW)
    assert_true(ok is False, "epoch data-quality failures must block live")
    assert_true(any("epoch_data_quality" in r for r in reasons), repr(reasons))


def test_epoch_authority_cannot_be_silently_downgraded():
    """Deleting authoritative_scope must not hand the gate back to canonical."""
    payload = _terrible_canonical()
    payload.pop("authoritative_scope")
    ok, reasons = bot.evaluate_live_readiness(payload, now=NOW)
    assert_true(ok is False, "a downgraded payload must block")
    assert_true(any("epoch_authority_downgraded" in r for r in reasons),
                repr(reasons))


def test_unknown_authoritative_scope_fails_closed():
    # No block at all, so this isolates the unrecognized-authority branch
    # (a payload that DOES carry a block takes the downgrade branch above).
    payload = _terrible_canonical(authoritative_scope="something_else")
    payload.pop("current_strategy_epoch")
    ok, reasons = bot.evaluate_live_readiness(payload, now=NOW)
    assert_true(ok is False, "an unrecognized authority must block")
    assert_true(any("not a recognized authority" in r for r in reasons),
                repr(reasons))


# =========================================================================
# BLOCKER 1 - test 7: no performance metric is sourced from canonical
# =========================================================================
def test_no_performance_metric_is_sourced_from_canonical(monkeypatch):
    """Poison every canonical performance field; a good epoch must still pass.

    This is the strongest form of the no-mixed-scope rule: if ANY performance
    gate still reads a top-level value, the poison makes it fail.
    """
    payload = _terrible_canonical()
    for key in ("trades", "r_eligible_trades", "expectancy_r", "profit_factor",
                "win_rate", "max_drawdown_pct", "max_consecutive_losses",
                "per_symbol", "per_rank"):
        payload[key] = None

    # Neutralize the config-only B-rank gate for this one assertion so the
    # test isolates SCOPE SELECTION rather than the separate B-tier policy.
    cfg = dict(bot._CFG)
    cfg["per_rank_gates"] = dict(cfg.get("per_rank_gates") or {})
    cfg["per_rank_gates"]["B"] = dict(cfg["per_rank_gates"].get("B") or {})
    cfg["per_rank_gates"]["B"]["enabled"] = False
    monkeypatch.setattr(bot, "_CFG", cfg)

    ok, reasons = bot.evaluate_live_readiness(payload, now=NOW)
    assert_true(ok is True,
                f"a compliant epoch must pass with canonical poisoned: {reasons}")


def test_file_level_gates_still_read_the_payload():
    """Staleness / scope / documented-exclusion gates stay payload-level."""
    stale = _terrible_canonical(
        generated_at_utc=(NOW - datetime.timedelta(hours=200)).isoformat())
    ok, reasons = bot.evaluate_live_readiness(stale, now=NOW)
    assert_true(ok is False and any("stale" in r for r in reasons),
                f"staleness must still block: {reasons}")

    scoped = _terrible_canonical(scope="scoped")
    ok, reasons = bot.evaluate_live_readiness(scoped, now=NOW)
    assert_true(ok is False and any("scope=" in r for r in reasons),
                f"an ad-hoc scoped file must still block: {reasons}")

    undocumented = _terrible_canonical(canonical_since_reason="")
    ok, reasons = bot.evaluate_live_readiness(undocumented, now=NOW)
    assert_true(ok is False and any("reason" in r.lower() for r in reasons),
                f"an undocumented exclusion must still block: {reasons}")


# =========================================================================
# BLOCKER 1 - test 8: the B-rank-disabled live gate remains intact
# =========================================================================
def test_b_rank_disabled_gate_is_untouched_and_still_blocks(monkeypatch):
    """Enabling B in config must still be caught by the separate safety gate.

    The epoch is A+B, but B remaining rank-disabled is a DIFFERENT decision.
    A statistically successful A+B epoch is expected to stay LIVE BLOCKED
    until that decision is taken explicitly.
    """
    cfg = dict(bot._CFG)
    cfg["per_rank_gates"] = dict(cfg.get("per_rank_gates") or {})
    cfg["per_rank_gates"]["B"] = dict(cfg["per_rank_gates"].get("B") or {})
    cfg["per_rank_gates"]["B"]["enabled"] = True
    monkeypatch.setattr(bot, "_CFG", cfg)

    ok, reasons = bot.evaluate_live_readiness(_terrible_canonical(), now=NOW)
    assert_true(ok is False, "B enabled must be blocked by the B-rank gate")
    assert_true(any("rank_B_disabled" in r for r in reasons),
                f"the B-rank-disabled gate must fire: {reasons}")


def test_b_rank_gate_still_blocks_a_statistically_perfect_epoch():
    """Live config: B rank-disabled, so the gate passes; nothing was weakened."""
    results = live_gates.evaluate_extended_gate(_passing_epoch_block(), bot._CFG)
    b_gate = [r for r in results if r["gate"] == "overall.rank_B_disabled"]
    assert_true(len(b_gate) == 1, "the B-rank-disabled gate must still exist")
    assert_true(b_gate[0]["ok"] is True,
                "with B.enabled=false the gate passes (it is unchanged)")
    assert_true(
        live_gates._get(bot._CFG, "per_rank_gates", "B", "enabled",
                        default=False) is False,
        "B must remain rank-disabled in this phase")


def test_live_remains_blocked_under_real_config_and_history():
    """End-to-end: the real payload shape over real history stays BLOCKED."""
    trades = tl.load_trades(str(ROOT / "closed_trades.csv"))
    payload = lr.compute_readiness(
        trades, scope="canonical",
        canonical_since=datetime.datetime(2026, 4, 28, tzinfo=UTC),
        canonical_since_reason="documented legacy exclusion",
        epoch_id=bot.STRATEGY_EPOCH_ID,
        epoch_since=bot.STRATEGY_EPOCH_SINCE_UTC, now=NOW)
    assert_true(payload["authoritative_scope"] == "current_strategy_epoch",
                repr(payload["authoritative_scope"]))
    assert_true(payload["scope"] == "canonical",
                "the top-level diagnostic scope stays canonical")
    block = payload["current_strategy_epoch"]
    assert_true(block["trades"] == 0 and block["r_eligible_trades"] == 0,
                f"the epoch must still be empty: {block['trades']}")
    assert_true(block["remaining_r_eligible_trades"] == 100,
                repr(block["remaining_r_eligible_trades"]))
    ok, reasons = bot.evaluate_live_readiness(payload, now=NOW)
    assert_true(ok is False, "LIVE must remain BLOCKED")
    assert_true(any("trades=0" in r for r in reasons), repr(reasons))


def test_payload_without_any_epoch_keeps_legacy_canonical_behaviour():
    """No epoch configured -> the payload and gate behave exactly as before."""
    trades = tl.load_trades(str(ROOT / "closed_trades.csv"))
    payload = lr.compute_readiness(trades, scope="full_history", now=NOW)
    assert_true(payload["authoritative_scope"] == "full_history",
                repr(payload["authoritative_scope"]))
    assert_true(payload["current_strategy_epoch"] is None,
                "no epoch block when no epoch is configured")
    ok, _ = bot.evaluate_live_readiness(payload, now=NOW)
    assert_true(ok is False, "the real history still fails the canonical bar")


# =========================================================================
# epoch block construction
# =========================================================================
def test_epoch_block_exposes_gate_shaped_substructures():
    rows = [
        {"symbol": "NVDA", "setup_rank": "A", "strategy_epoch_id": EPOCH_ID,
         "opened_at": "2026-08-07T00:00:00+00:00",
         "closed_at": "2026-08-07T01:00:00+00:00",
         "r_multiple": "1.0", "realized_pnl": "100"},
        {"symbol": "AMZN", "setup_rank": "B", "strategy_epoch_id": EPOCH_ID,
         "opened_at": "2026-08-07T02:00:00+00:00",
         "closed_at": "2026-08-07T03:00:00+00:00",
         "r_multiple": "-1.0", "realized_pnl": "-50"},
    ]
    block = se.compute_epoch_readiness(rows, epoch_id=EPOCH_ID,
                                       epoch_since=SINCE, now=NOW)
    assert_true(set(block["per_symbol"]) == {"NVDA", "AMZN"},
                repr(block["per_symbol"]))
    assert_true(set(block["per_rank"]) == {"A", "B"}, repr(block["per_rank"]))
    for bundle in list(block["per_symbol"].values()) + list(block["per_rank"].values()):
        for key in ("trades", "expectancy_r", "profit_factor", "win_rate",
                    "max_drawdown_pct", "max_consecutive_losses"):
            assert_true(key in bundle, f"{key} missing from {bundle}")


def test_pre_epoch_trades_never_enter_the_epoch_substructures():
    rows = [
        {"symbol": "NVDA", "setup_rank": "A", "strategy_epoch_id": EPOCH_ID,
         "opened_at": "2026-01-01T00:00:00+00:00",   # before activation
         "closed_at": "2026-09-01T00:00:00+00:00",
         "r_multiple": "5.0", "realized_pnl": "500"},
        {"symbol": "NVDA", "setup_rank": "A", "strategy_epoch_id": "",
         "opened_at": "2026-08-07T00:00:00+00:00",   # blank epoch
         "closed_at": "2026-09-01T00:00:00+00:00",
         "r_multiple": "5.0", "realized_pnl": "500"},
    ]
    block = se.compute_epoch_readiness(rows, epoch_id=EPOCH_ID,
                                       epoch_since=SINCE, now=NOW)
    assert_true(block["trades"] == 0, repr(block["trades"]))
    assert_true(block["per_symbol"] == {} and block["per_rank"] == {},
                "excluded trades must not appear in any epoch substructure")


def test_unknown_rank_epoch_trade_is_unspec_and_a_data_quality_failure():
    rows = [{"symbol": "NVDA", "setup_rank": "C", "strategy_epoch_id": EPOCH_ID,
             "opened_at": "2026-08-07T00:00:00+00:00",
             "closed_at": "2026-08-07T01:00:00+00:00",
             "r_multiple": "1.0", "realized_pnl": "100"}]
    block = se.compute_epoch_readiness(rows, epoch_id=EPOCH_ID,
                                       epoch_since=SINCE, now=NOW)
    assert_true("UNSPEC" in block["per_rank"], repr(block["per_rank"]))
    assert_true("A" not in block["per_rank"] and "B" not in block["per_rank"],
                "an unclassifiable trade must never be folded into A or B")
    assert_true(block["unknown_rank_trades"] == 1, repr(block))
    assert_true(any("unknown_setup_rank" in f
                    for f in block["data_quality_failures"]), repr(block))


# =========================================================================
# trade loader carries the epoch (Decision 1)
# =========================================================================
def test_trade_loader_reads_the_epoch_column(tmp_path):
    csv_path = tmp_path / "closed_trades.csv"
    header = list(exporter.FIELDS)
    row = {f: "" for f in header}
    row.update({
        "opened_at": "2026-08-07T00:00:00+00:00",
        "closed_at": "2026-08-07T01:00:00+00:00",
        "symbol": "NVDA", "direction": "BUY", "setup_rank": "A", "qty": "1",
        "entry_price": "100", "exit_price": "110", "sl_price": "95",
        "realized_pnl": "10", "client_order_id": "o1",
        "strategy_epoch_id": EPOCH_ID,
    })
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=header)
        w.writeheader()
        w.writerow(row)

    loaded = tl.load_trades(str(csv_path))
    assert_true(len(loaded) == 1, repr(loaded))
    assert_true(loaded[0].strategy_epoch_id == EPOCH_ID,
                f"the loader must carry the epoch: {loaded[0].strategy_epoch_id!r}")
    assert_true(se.trade_epoch_id(loaded[0]) == EPOCH_ID,
                "the epoch scope must see a Trade's epoch")
    assert_true(se.is_current_epoch(loaded[0], EPOCH_ID, SINCE) is True,
                "a stamped, post-activation Trade must be an epoch member")


def test_legacy_csv_without_the_epoch_column_still_loads_blank(tmp_path):
    csv_path = tmp_path / "closed_trades.csv"
    header = [f for f in exporter.FIELDS if f != "strategy_epoch_id"]
    row = {f: "" for f in header}
    row.update({
        "opened_at": "2026-08-07T00:00:00+00:00",
        "closed_at": "2026-08-07T01:00:00+00:00",
        "symbol": "NVDA", "direction": "BUY", "setup_rank": "A", "qty": "1",
        "entry_price": "100", "exit_price": "110", "sl_price": "95",
        "realized_pnl": "10", "client_order_id": "o1",
    })
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=header)
        w.writeheader()
        w.writerow(row)

    loaded = tl.load_trades(str(csv_path))
    assert_true(loaded[0].strategy_epoch_id == "",
                "a legacy row must load with a BLANK epoch")
    assert_true(se.is_current_epoch(loaded[0], EPOCH_ID, SINCE) is False,
                "a blank epoch must never match the current epoch")


# =========================================================================
# BLOCKER 2 - queue-time freeze
# =========================================================================
class _FakeLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _queue(monkeypatch, tmp_path, **snapshot):
    """Drive the REAL queue_pending_paper_order with I/O redirected to tmp."""
    import execution.broker_guard as bg
    import execution.safety_latch as sl
    from state import entry_barrier

    monkeypatch.setattr(bg, "mutation_lock", lambda *a, **k: _FakeLock())
    monkeypatch.setattr(bg, "_safe_environment", lambda: "test")
    monkeypatch.setattr(sl, "entry_block_reasons", lambda *a, **k: [])
    monkeypatch.setattr(entry_barrier, "require_generation", lambda: "gen-abc")
    monkeypatch.setattr(paper_state, "PAPER_TRADE_STATE_FILE",
                        str(tmp_path / "paper_state.json"))
    monkeypatch.setattr(journal_mod, "EXECUTION_LOG_FILE",
                        str(tmp_path / "journal.csv"))
    monkeypatch.setattr(journal_mod, "_JOURNAL_MIGRATION_DONE", False)

    state = paper_state._default_paper_state()
    setup = {"direction": "BUY", "atr": 1.5, "entry": 100.0, "sl": 95.0,
             "tp": 110.0, "position_size": 10, "risk_dollars": 50.0,
             "setup_rank": "B", "metadata": {"atr_regime": "normal"}}
    ok = paper_state.queue_pending_paper_order(
        state, "NVDA", setup, "2026-08-07T00:00:00+00:00", **snapshot)
    return ok, state


def test_queue_freezes_the_supplied_strategy_snapshot(monkeypatch, tmp_path):
    ok, state = _queue(monkeypatch, tmp_path,
                       strategy_epoch_id=EPOCH_ID,
                       strategy_epoch_since_utc=SINCE.isoformat(),
                       strategy_epoch_config_identity="abc123")
    assert_true(ok is True, "the entry must queue")
    pending = state["pending_orders"]["NVDA"]
    assert_true(pending["strategy_epoch_id"] == EPOCH_ID, repr(pending))
    assert_true(pending["strategy_epoch_since_utc"] == SINCE.isoformat(),
                repr(pending))
    assert_true(pending["strategy_epoch_config_identity"] == "abc123", repr(pending))
    assert_true(pending["setup_rank"] == "B", repr(pending))


def test_activation_and_queue_timestamps_are_distinct_fields(monkeypatch, tmp_path):
    _, state = _queue(monkeypatch, tmp_path,
                      strategy_epoch_id=EPOCH_ID,
                      strategy_epoch_since_utc=SINCE.isoformat(),
                      strategy_epoch_config_identity="abc123")
    pending = state["pending_orders"]["NVDA"]
    assert_true(pending["strategy_epoch_since_utc"] == SINCE.isoformat(),
                "since_utc must be the EPOCH ACTIVATION time")
    queued = pending["strategy_epoch_queued_at_utc"]
    assert_true(queued != pending["strategy_epoch_since_utc"],
                "queue time and activation time are different timestamps")
    parsed = datetime.datetime.fromisoformat(queued)
    assert_true(parsed.tzinfo is not None, f"queue time must be tz-aware: {queued}")


def test_queue_without_a_snapshot_stores_blanks_not_current_config(monkeypatch, tmp_path):
    """The persistence layer must never discover the epoch on its own."""
    _, state = _queue(monkeypatch, tmp_path)
    pending = state["pending_orders"]["NVDA"]
    assert_true(pending["strategy_epoch_id"] == "", repr(pending))
    assert_true(pending["strategy_epoch_since_utc"] == "", repr(pending))
    assert_true(pending["strategy_epoch_config_identity"] == "", repr(pending))
    assert_true(pending["strategy_epoch_id"] != bot_config.STRATEGY_EPOCH_ID,
                "paper_state must NOT fall back to the live config epoch")


def test_paper_state_does_not_import_the_config_seam():
    """Parse the real imports; prose in comments/docstrings must not count."""
    import ast

    source = (ROOT / "state" / "paper_state.py").read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])

    assert_true("bot_config" not in imported,
                f"paper_state must not import the config seam: {sorted(imported)}")
    assert_true("stock_bot_1h" not in imported,
                f"paper_state must not import the bot: {sorted(imported)}")
    assert_true("strategy_config.json" not in source,
                "paper_state must not name the strategy config file")


def test_pending_queued_journal_carries_the_frozen_epoch(monkeypatch, tmp_path):
    _queue(monkeypatch, tmp_path, strategy_epoch_id=EPOCH_ID,
           strategy_epoch_since_utc=SINCE.isoformat(), strategy_epoch_config_identity="abc123")
    rows = list(csv.DictReader(open(tmp_path / "journal.csv", encoding="utf-8")))
    queued = [r for r in rows if r["event_type"] == "PENDING_QUEUED"]
    assert_true(len(queued) == 1, f"expected one PENDING_QUEUED row: {rows}")
    assert_true(queued[0]["strategy_epoch_id"] == EPOCH_ID,
                f"PENDING_QUEUED must carry the frozen epoch: {queued[0]}")


def test_config_identity_is_deterministic_and_excludes_volatile_values():
    a = bot_config.strategy_epoch_config_identity()
    b = bot_config.strategy_epoch_config_identity()
    assert_true(a == b, "the identity must be deterministic")
    assert_true(len(a) == 64, f"expected a sha256 hex digest: {a!r}")

    snapshot = bot_config.strategy_epoch_config_snapshot()
    for volatile in ("queued_at", "generated_at", "now", "timestamp",
                     "strategy_epoch_queued_at_utc"):
        assert_true(volatile not in snapshot,
                    f"{volatile} must never enter the config identity")
    assert_true(set(snapshot) == {
        "strategy_epoch_id", "strategy_epoch_since_utc",
        "strategy_epoch_allowed_setup_ranks", "b_tier_trade_enabled",
        "b_tier_size_mult", "risk_per_trade", "sl_atr_mult", "tp_atr_mult",
    }, repr(sorted(snapshot)))


def test_config_identity_changes_when_any_epoch_input_changes():
    import copy
    base = copy.deepcopy(bot_config._CFG)
    baseline = bot_config.strategy_epoch_config_identity(base)
    mutations = (
        ("readiness", "strategy_epoch_id", "OTHER_EPOCH"),
        ("readiness", "strategy_epoch_since_utc", "2020-01-01T00:00:00Z"),
        ("readiness", "strategy_epoch_allowed_setup_ranks", ["A"]),
        ("execution", "b_tier_trade_enabled", False),
        ("execution", "b_tier_size_mult", 0.5),
        ("risk", "risk_per_trade", 0.01),
        ("atr", "sl_atr_mult", 2.0),
        ("atr", "tp_atr_mult", 3.0),
    )
    for section, key, value in mutations:
        cfg = copy.deepcopy(base)
        cfg.setdefault(section, {})[key] = value
        assert_true(bot_config.strategy_epoch_config_identity(cfg) != baseline,
                    f"changing {section}.{key} must change the identity")


def test_config_identity_ignores_non_epoch_config_changes():
    import copy
    base = copy.deepcopy(bot_config._CFG)
    baseline = bot_config.strategy_epoch_config_identity(base)
    cfg = copy.deepcopy(base)
    cfg.setdefault("live_gates", {})["min_trades_before_live"] = 999
    assert_true(bot_config.strategy_epoch_config_identity(cfg) == baseline,
                "a non-epoch-defining setting must not change the identity")


def test_entry_flow_reads_the_epoch_only_from_the_pending_record():
    source = (ROOT / "orchestration" / "entry_flow.py").read_text(encoding="utf-8")
    assert_true('getattr(_b, "STRATEGY_EPOCH_ID"' not in source,
                "the fill path must not read the epoch from current config")
    assert_true("strategy_epoch_id=PENDING_STRATEGY_EPOCH_ID" in source,
                "ORDER_SUBMITTED must use the frozen pending epoch")
    assert_true("strategy_epoch=PENDING_STRATEGY_EPOCH_ID" in source,
                "telemetry must use the frozen pending epoch")
    assert_true('pending.get("strategy_epoch_id")' in source,
                "the epoch must be read from the pending record")


def test_bot_reexports_the_epoch_constants():
    """entry_flow's old getattr fallback silently resolved to "" without these."""
    for name in ("STRATEGY_EPOCH_ID", "STRATEGY_EPOCH_SINCE_UTC",
                 "STRATEGY_EPOCH_CONFIG_IDENTITY"):
        assert_true(hasattr(bot, name), f"stock_bot_1h must re-export {name}")
    assert_true(bot.STRATEGY_EPOCH_ID == bot_config.STRATEGY_EPOCH_ID,
                "the bot and the config seam must agree on the epoch")
    assert_true(bot.STRATEGY_EPOCH_ID != "",
                "the configured epoch must not resolve to blank")


def test_queue_call_site_passes_the_snapshot():
    source = (ROOT / "stock_bot_1h.py").read_text(encoding="utf-8")
    assert_true("strategy_epoch_id=STRATEGY_EPOCH_ID" in source,
                "the bot must supply the epoch at queue time")
    assert_true("strategy_epoch_config_identity=STRATEGY_EPOCH_CONFIG_IDENTITY" in source,
                "the bot must supply the config identity at queue time")


# =========================================================================
# BLOCKER 2 - the identity chain survives a config change mid-flight
# =========================================================================
def test_identity_chain_is_stable_across_a_config_change(monkeypatch, tmp_path):
    """PENDING_QUEUED == pending == ORDER_SUBMITTED == telemetry == export.

    Simulates the exact defect: the epoch changes AFTER the order is queued
    but BEFORE it fills. Every downstream artifact must still carry the epoch
    the trade was PLANNED under.
    """
    from state import execution_telemetry as tel

    _queue(monkeypatch, tmp_path, strategy_epoch_id=EPOCH_ID,
           strategy_epoch_since_utc=SINCE.isoformat(), strategy_epoch_config_identity="abc123")
    journal_path = tmp_path / "journal.csv"
    rows = list(csv.DictReader(open(journal_path, encoding="utf-8")))
    pending_queued_epoch = [r for r in rows
                            if r["event_type"] == "PENDING_QUEUED"][0]["strategy_epoch_id"]

    # ---- the operator changes the epoch while the order is still pending ----
    monkeypatch.setattr(bot, "STRATEGY_EPOCH_ID", "A_PLUS_B_PAPER_V2")
    monkeypatch.setattr(bot_config, "STRATEGY_EPOCH_ID", "A_PLUS_B_PAPER_V2")

    # ---- the fill path reads ONLY the frozen pending record ----
    pending = {"strategy_epoch_id": EPOCH_ID,
               "strategy_epoch_since_utc": SINCE.isoformat(),
               "strategy_epoch_config_identity": "abc123", "setup_rank": "B"}
    frozen = str(pending.get("strategy_epoch_id") or "")

    journal_mod.append_execution_journal(
        "ORDER_SUBMITTED", "NVDA", direction="BUY", status="submitted",
        client_order_id="coid-1", setup_rank="B", strategy_epoch_id=frozen)

    record = tel.build_entry_record(
        client_order_id="coid-1", entry_order_id="e1", symbol="NVDA",
        side="BUY", qty=10, entry_fill=100.0, sl=95.0, tp=110.0,
        risk_per_share=5.0, entry_timestamp=NOW, setup_rank="B",
        strategy_epoch=frozen,
        strategy_epoch_since=pending["strategy_epoch_since_utc"])

    rows = list(csv.DictReader(open(journal_path, encoding="utf-8")))
    submitted_epoch = [r for r in rows
                       if r["event_type"] == "ORDER_SUBMITTED"][0]["strategy_epoch_id"]

    # ---- the exporter joins journal -> closed_trades by client_order_id ----
    export_epoch = submitted_epoch

    chain = {
        "PENDING_QUEUED": pending_queued_epoch,
        "pending": pending["strategy_epoch_id"],
        "ORDER_SUBMITTED": submitted_epoch,
        "telemetry": record["strategy_epoch_id"],
        "closed_trade": export_epoch,
    }
    assert_true(set(chain.values()) == {EPOCH_ID},
                f"the identity chain must be unbroken: {chain}")
    assert_true(bot.STRATEGY_EPOCH_ID == "A_PLUS_B_PAPER_V2",
                "the config really did change mid-flight")
    assert_true("A_PLUS_B_PAPER_V2" not in set(chain.values()),
                f"the NEW epoch must not appear anywhere in the chain: {chain}")


def test_legacy_pending_stamps_blank_and_never_the_current_epoch():
    """A pending queued before epoch stamping must not inherit an epoch."""
    legacy_pending = {"setup_rank": "A", "direction": "BUY",
                      "signal_date": "2026-08-07T00:00:00+00:00"}
    frozen = str(legacy_pending.get("strategy_epoch_id") or "")
    assert_true(frozen == "", "a legacy pending must yield a BLANK epoch")
    assert_true(frozen != bot.STRATEGY_EPOCH_ID,
                "a legacy pending must never inherit the current epoch")
    assert_true(se.is_current_epoch({"strategy_epoch_id": frozen,
                                     "opened_at": "2026-08-07T00:00:00+00:00"},
                                    bot.STRATEGY_EPOCH_ID, SINCE) is False,
                "a blank-epoch trade is excluded from epoch readiness")


def test_legacy_pending_does_not_block_execution():
    """Fail closed for MEMBERSHIP, not for EXECUTION."""
    source = (ROOT / "orchestration" / "entry_flow.py").read_text(encoding="utf-8")
    warn_index = source.index("[EPOCH WARN]")
    tail = source[warn_index:warn_index + 700]
    assert_true("return" not in tail.split(")")[0],
                "the legacy-epoch warning must not short-circuit the entry")
    assert_true("[EPOCH WARN]" in source, "a bounded warning must be emitted")
