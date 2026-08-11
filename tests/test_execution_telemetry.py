"""Phase 1A prospective execution telemetry - focused tests.

Every test writes only under tmp_path. The production telemetry artifact
(execution_telemetry_stock_1h_v1.jsonl) is never created or modified here; a
guard test asserts that explicitly.

Telemetry is observational: these tests pin that a telemetry failure cannot
change a trading decision, an order, a stop, a size, a reconciliation result or
a process exit status.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import conftest                                     # noqa: E402
from state import execution_telemetry as tel        # noqa: E402

try:
    import pytest
except ImportError:                                 # pragma: no cover
    pytest = None


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


UTC = datetime.timezone.utc
ENTRY_TS = datetime.datetime(2026, 8, 4, 14, 45, tzinfo=UTC)
RUN_TIME = datetime.datetime(2026, 8, 5, 20, 0, tzinfo=UTC)


def log(tmp_path, name="t.jsonl"):
    return str(Path(tmp_path) / name)


def entry(coid="COID-1", eoid="EOID-1", symbol="NVDA", side="BUY", qty=10.0,
          fill=100.0, sl=98.0, tp=104.0, ts=ENTRY_TS):
    return tel.build_entry_record(
        client_order_id=coid, entry_order_id=eoid, symbol=symbol, side=side,
        qty=qty, entry_fill=fill, sl=sl, tp=tp, risk_per_share=abs(fill - sl),
        entry_timestamp=ts)


def bar(date, o, h, l, c):
    return {"date": date, "open": o, "high": h, "low": l, "close": c}


# =========================================================================
# 1-2. identity
# =========================================================================
def test_event_ids_are_stable_and_deterministic():
    a = tel.entry_event_id("C1", "E1")
    assert_true(a == tel.entry_event_id("C1", "E1"), "entry id must be stable")
    assert_true(a != tel.entry_event_id("C1", "E2"), "entry id binds entry_order_id")
    b = tel.observation_event_id("C1", ENTRY_TS)
    assert_true(b == tel.observation_event_id("C1", ENTRY_TS), "obs id stable")
    assert_true(b != tel.observation_event_id("C2", ENTRY_TS), "obs id binds coid")
    assert_true(b != tel.observation_event_id("C1", RUN_TIME), "obs id binds bar")
    expected = hashlib.sha256(b"v1|ENTRY|C1|E1").hexdigest()[:32]
    assert_true(a == expected, "documented formula must hold: %r" % a)


def test_closure_event_id_excludes_exit_order_id():
    """exit_order_id availability must not mint a second closure identity."""
    a = tel.closure_event_id("C1", "E1")
    assert_true(a == hashlib.sha256(b"v1|CLOSURE|C1|E1").hexdigest()[:32], a)
    r1 = tel.build_closure_record(client_order_id="C1", entry_order_id="E1",
                                  exit_order_id=None, exit_reason="stop_loss")
    r2 = tel.build_closure_record(client_order_id="C1", entry_order_id="E1",
                                  exit_order_id="X-999", exit_reason="stop_loss")
    assert_true(r1["event_id"] == r2["event_id"],
                "closure identity must ignore exit_order_id")
    assert_true(r2["exit_order_id"] == "X-999", "but it must be in the payload")


def test_two_trades_on_the_same_symbol_do_not_collide(tmp_path):
    p = log(tmp_path)
    tel.append_event(p, entry(coid="C1", eoid="E1", symbol="NVDA"))
    tel.append_event(p, entry(coid="C2", eoid="E2", symbol="NVDA"))
    state = tel.replay(p)
    assert_true(len(state["active"]) == 2, "both episodes must exist")

    # Symbol alone is ambiguous -> no observation, no fabrication.
    ep, reason = tel.match_active_episode(state["active"], "NVDA", 10.0, 100.0,
                                          "long")
    assert_true(ep is None and reason == "MULTIPLE_ACTIVE_EPISODES",
                "two active episodes must be ambiguous: %r" % reason)


def test_symbol_is_never_the_identity(tmp_path):
    p = log(tmp_path)
    tel.append_event(p, entry(coid="C1", eoid="E1", symbol="NVDA"))
    state = tel.replay(p)
    assert_true("C1" in state["active"], "episodes are keyed by client_order_id")
    assert_true("NVDA" not in state["active"], "never keyed by symbol")


# =========================================================================
# 3. idempotency
# =========================================================================
def physical_lines(path):
    if not os.path.isfile(path):
        return 0
    with open(path, encoding="utf-8") as f:
        return sum(1 for line in f if line.strip())


def test_repeated_identical_append_writes_exactly_one_physical_line(tmp_path):
    """REPLACES test_repeated_identical_append_is_idempotent.

    OLD ASSERTION
        duplicate_events == 2, i.e. three physical lines were written and two
        were ignored at replay.

    WHY IT WAS REPLACED
        that documented the defect rather than preventing it. The authoritative
        invariant is PHYSICAL: one deterministic event_id -> at most one line.

    REPLACEMENT INVARIANT (strictly stronger)
        three identical appends leave exactly ONE line on disk, the repeats
        report APPEND_SKIPPED_DUPLICATE, and replay sees no duplicates at all.
    """
    p = log(tmp_path)
    rec = entry()
    first = tel.append_event(p, rec)
    second = tel.append_event(p, rec)
    third = tel.append_event(p, rec)

    assert_true(first == tel.APPEND_WRITTEN, "first append writes: %r" % first)
    assert_true(second == tel.APPEND_SKIPPED_DUPLICATE, repr(second))
    assert_true(third == tel.APPEND_SKIPPED_DUPLICATE, repr(third))
    assert_true(physical_lines(p) == 1,
                "exactly one physical line, got %d" % physical_lines(p))

    state = tel.replay(p)
    assert_true(len(state["active"]) == 1, "one episode only")
    assert_true(state["duplicate_events"] == 0,
                "nothing to de-duplicate at replay: %r" % state["duplicate_events"])


def test_key_order_differences_do_not_create_a_second_line(tmp_path):
    """Canonical comparison ignores formatting, not semantics."""
    p = log(tmp_path)
    rec = entry()
    tel.append_event(p, rec)
    reordered = {k: rec[k] for k in sorted(rec, reverse=True)}
    assert_true(list(reordered) != list(rec), "key order must actually differ")
    result = tel.append_event(p, reordered)
    assert_true(result == tel.APPEND_SKIPPED_DUPLICATE, repr(result))
    assert_true(physical_lines(p) == 1,
                "re-ordered keys must not add a line: %d" % physical_lines(p))


def test_differing_emitted_at_is_still_an_equivalent_payload(tmp_path):
    """emitted_at is volatile wall clock and is excluded from equivalence."""
    p = log(tmp_path)
    rec = entry()
    tel.append_event(p, rec)
    later = dict(rec, emitted_at="2099-01-01T00:00:00+00:00")
    assert_true(tel.append_event(p, later) == tel.APPEND_SKIPPED_DUPLICATE,
                "only emitted_at differs - still the same event")
    assert_true(physical_lines(p) == 1, physical_lines(p))


def test_repeated_observation_of_the_same_bar_is_idempotent(tmp_path):
    p = log(tmp_path)
    tel.append_event(p, entry())
    ep = tel.replay(p)["active"]["COID-1"]
    obs = tel.build_observation_record(
        episode=ep, bar_start=RUN_TIME, bar_close=RUN_TIME, open_=100, high=101,
        low=99, close=100.5)
    tel.append_event(p, obs)
    tel.append_event(p, obs)
    state = tel.replay(p)
    assert_true(state["active"]["COID-1"]["observations"] == 1,
                "the same bar must be counted once")


# =========================================================================
# 4-7. excursion math
# =========================================================================
def test_extrema_update_across_bars(tmp_path):
    p = log(tmp_path)
    tel.append_event(p, entry())                 # BUY 100, sl 98, rps 2
    for start, o, h, l, c in (
            (datetime.datetime(2026, 8, 4, 15, tzinfo=UTC), 100, 103, 99.5, 102),
            (datetime.datetime(2026, 8, 4, 16, tzinfo=UTC), 102, 106, 101, 105),
            (datetime.datetime(2026, 8, 4, 17, tzinfo=UTC), 105, 105.5, 96, 97)):
        ep = tel.replay(p)["active"]["COID-1"]
        tel.append_event(p, tel.build_observation_record(
            episode=ep, bar_start=start, bar_close=start, open_=o, high=h,
            low=l, close=c))
    ep = tel.replay(p)["active"]["COID-1"]
    assert_true(ep["high"] == 106, "highest observed: %r" % ep["high"])
    assert_true(ep["low"] == 96, "lowest observed: %r" % ep["low"])
    assert_true(ep["mfe_price"] == 106, "MFE price: %r" % ep["mfe_price"])
    assert_true(ep["mae_price"] == 96, "MAE price: %r" % ep["mae_price"])
    assert_true(ep["mfe_r"] == 3.0, "MFE R = (106-100)/2: %r" % ep["mfe_r"])
    assert_true(ep["mae_r"] == -2.0, "MAE R = (96-100)/2: %r" % ep["mae_r"])


def test_buy_mae_mfe():
    out = tel.bar_excursion("BUY", entry_fill=100.0, risk_per_share=2.0,
                            high=104.0, low=97.0)
    assert_true(out["mfe_r"] == 2.0, repr(out))
    assert_true(out["mae_r"] == -1.5, repr(out))
    assert_true(out["mfe_price"] == 104.0 and out["mae_price"] == 97.0, repr(out))


def test_sell_mae_mfe():
    """For a SELL the favourable direction is DOWN and adverse is UP."""
    out = tel.bar_excursion("SELL", entry_fill=100.0, risk_per_share=2.0,
                            high=104.0, low=97.0)
    assert_true(out["mfe_r"] == 1.5, "favourable = entry-low: %r" % out)
    assert_true(out["mae_r"] == -2.0, "adverse = entry-high: %r" % out)
    assert_true(out["mfe_price"] == 97.0 and out["mae_price"] == 104.0, repr(out))


def test_r_uses_initial_risk_not_current_price():
    """R must always divide by the INITIAL risk per share."""
    near = tel.bar_excursion("BUY", 100.0, 2.0, high=110.0, low=100.0)
    assert_true(near["mfe_r"] == 5.0, "10/2 = 5R: %r" % near)
    # Same prices, different initial risk -> different R. Nothing rescales.
    wide = tel.bar_excursion("BUY", 100.0, 5.0, high=110.0, low=100.0)
    assert_true(wide["mfe_r"] == 2.0, "10/5 = 2R: %r" % wide)


def test_explicit_zero_excursion_is_a_real_zero():
    out = tel.bar_excursion("BUY", 100.0, 2.0, high=100.0, low=100.0)
    assert_true(out["mae_r"] == 0.0 and out["mae_r"] is not None,
                "a bar that never moved is a real 0.0: %r" % out)
    assert_true(out["mfe_r"] == 0.0 and out["mfe_r"] is not None, repr(out))


def test_missing_price_stays_none_never_zero():
    for high, low in ((None, 99.0), (101.0, None), (None, None)):
        out = tel.bar_excursion("BUY", 100.0, 2.0, high=high, low=low)
        for key in ("mae_r", "mfe_r", "mae_price", "mfe_price"):
            assert_true(out[key] is None,
                        "%s must be None when a price is missing, got %r"
                        % (key, out[key]))


def test_missing_risk_leaves_r_none_but_keeps_prices():
    out = tel.bar_excursion("BUY", 100.0, None, high=104.0, low=97.0)
    assert_true(out["mae_r"] is None and out["mfe_r"] is None, repr(out))
    assert_true(out["mae_price"] == 97.0, "prices still observed: %r" % out)


# =========================================================================
# bar semantics / eligibility
# =========================================================================
def test_normalize_bar_start_and_close_labels():
    label = "2026-08-04T15:00:00+00:00"
    s, c = tel.normalize_bar(label, "start")
    assert_true(s.hour == 15 and c.hour == 16, "start-labelled: %s %s" % (s, c))
    s, c = tel.normalize_bar(label, "close")
    assert_true(s.hour == 14 and c.hour == 15, "close-labelled: %s %s" % (s, c))


def test_entry_bar_is_always_excluded():
    """A bar that began before the fill can never be eligible."""
    entry_ts = datetime.datetime(2026, 8, 4, 15, 30, tzinfo=UTC)
    s, c = tel.normalize_bar("2026-08-04T15:00:00+00:00", "start")   # contains entry
    assert_true(tel.bar_is_eligible(s, c, entry_ts, RUN_TIME) is False,
                "the entry-containing bar must be excluded")
    s2, c2 = tel.normalize_bar("2026-08-04T16:00:00+00:00", "start")
    assert_true(tel.bar_is_eligible(s2, c2, entry_ts, RUN_TIME) is True,
                "the next full bar must be eligible")


def test_incomplete_bar_is_not_eligible():
    entry_ts = datetime.datetime(2026, 8, 4, 14, tzinfo=UTC)
    run = datetime.datetime(2026, 8, 4, 16, 30, tzinfo=UTC)
    s, c = tel.normalize_bar("2026-08-04T16:00:00+00:00", "start")   # closes 17:00
    assert_true(tel.bar_is_eligible(s, c, entry_ts, run) is False,
                "a bar that has not closed by run time is ineligible")


def test_first_full_bar_uses_the_observed_grid_not_clock_rounding():
    """Bars need not align to integer UTC hours."""
    bars = [bar("2026-08-04T14:37:00+00:00", 1, 1, 1, 1),
            bar("2026-08-04T15:37:00+00:00", 1, 1, 1, 1),
            bar("2026-08-04T16:37:00+00:00", 1, 1, 1, 1)]
    entry_ts = datetime.datetime(2026, 8, 4, 15, 40, tzinfo=UTC)
    first = tel.first_full_bar_start_after_entry(bars, entry_ts, "start")
    assert_true(first == datetime.datetime(2026, 8, 4, 16, 37, tzinfo=UTC),
                "must snap to the observed grid, got %s" % first)


# =========================================================================
# 10-12. closure
# =========================================================================
def test_closure_finalizes_exactly_once(tmp_path):
    p = log(tmp_path)
    tel.append_event(p, entry())
    ep = tel.replay(p)["active"]["COID-1"]
    rec = tel.build_closure_record(client_order_id="COID-1", entry_order_id="EOID-1",
                                   episode=ep, exit_reason="stop_loss",
                                   exit_fill=98.0, sl=98.0, tp=104.0, qty=10)
    tel.append_event(p, rec)
    before = physical_lines(p)
    assert_true(tel.append_event(p, rec) == tel.APPEND_SKIPPED_DUPLICATE,
                "the repeat must be skipped, not appended")
    assert_true(physical_lines(p) == before,
                "a repeated closure must add no physical line")
    state = tel.replay(p)
    assert_true(not state["active"], "the episode must be closed")
    assert_true(len(state["closed"]) == 1, "closed exactly once")
    assert_true(state["duplicate_events"] == 0,
                "no physical duplicate exists to count: %r"
                % state["duplicate_events"])


def test_stop_slippage_from_expected_trigger():
    ep = {"side": "BUY", "risk_per_share": 2.0}
    rec = tel.build_closure_record(
        client_order_id="C", entry_order_id="E", episode=ep,
        exit_reason="stop_loss", exit_fill=96.0, sl=98.0, tp=104.0, qty=10)
    assert_true(rec["expected_exit_trigger"] == 98.0, repr(rec))
    assert_true(rec["exit_slippage_per_share"] == -2.0,
                "filled 2.00 below the stop: %r" % rec["exit_slippage_per_share"])
    assert_true(rec["exit_slippage_total"] == -20.0, repr(rec["exit_slippage_total"]))
    assert_true(rec["exit_slippage_r"] == -1.0, repr(rec["exit_slippage_r"]))


def test_no_expected_trigger_means_no_invented_slippage():
    ep = {"side": "BUY", "risk_per_share": 2.0}
    rec = tel.build_closure_record(
        client_order_id="C", entry_order_id="E", episode=ep,
        exit_reason="manual_flatten", exit_fill=96.0, sl=98.0, tp=104.0, qty=10)
    assert_true(rec["expected_exit_trigger"] is None,
                "a non-bracket exit has no trigger")
    assert_true(rec["exit_slippage_r"] is None, "slippage must stay UNKNOWN")
    assert_true(any("no_expected_trigger" in w for w in rec["warnings"]), rec)


def test_gap_through_stop_requires_an_observed_bar_open():
    ep = {"side": "BUY", "risk_per_share": 2.0}
    rec = tel.build_closure_record(
        client_order_id="C", entry_order_id="E", episode=ep,
        exit_reason="stop_loss", exit_fill=94.0, sl=98.0, tp=104.0, qty=10)
    assert_true(rec["gap_through_stop"] is None,
                "never inferred from slippage alone: %r" % rec["gap_through_stop"])
    assert_true(rec["gap_amount"] is None, repr(rec["gap_amount"]))
    assert_true(any("exit_bar_open_unavailable" in w for w in rec["warnings"]), rec)

    gapped = tel.build_closure_record(
        client_order_id="C", entry_order_id="E",
        episode=dict(ep, exit_bar_open=94.5), exit_reason="stop_loss",
        exit_fill=94.0, sl=98.0, tp=104.0, qty=10)
    assert_true(gapped["gap_through_stop"] is True, repr(gapped))
    assert_true(gapped["gap_amount"] == -3.5, repr(gapped["gap_amount"]))
    assert_true(gapped["gap_amount_r"] == -1.75, repr(gapped["gap_amount_r"]))


def test_overnight_boundary_recorded_independently(tmp_path):
    p = log(tmp_path)
    tel.append_event(p, entry())
    ep = tel.replay(p)["active"]["COID-1"]
    tel.append_event(p, tel.build_observation_record(
        episode=ep, bar_start=datetime.datetime(2026, 8, 5, 14, tzinfo=UTC),
        bar_close=datetime.datetime(2026, 8, 5, 15, tzinfo=UTC),
        open_=100, high=101, low=99, close=100, overnight_boundary=True))
    ep = tel.replay(p)["active"]["COID-1"]
    assert_true(ep["overnight_boundary"] is True,
                "the boundary must survive replay independently of gaps")


def test_closure_without_entry_is_marked_incomplete():
    rec = tel.build_closure_record(client_order_id="C", entry_order_id="E",
                                   episode=None, exit_reason="stop_loss",
                                   exit_fill=98.0, sl=98.0)
    assert_true(rec["telemetry_status"] == tel.STATUS_INCOMPLETE_NO_ENTRY, rec)
    assert_true(rec["mae_r"] is None and rec["mfe_r"] is None,
                "never fabricate excursion for a historical trade")


# =========================================================================
# 5. replay conflicts
# =========================================================================
def test_conflicting_entry_is_excluded_not_overwritten(tmp_path):
    p = log(tmp_path)
    tel.append_event(p, entry(coid="C1", eoid="E1", qty=10.0))
    conflicting = entry(coid="C1", eoid="E1", qty=999.0)   # same id, different qty
    conflicting["event_id"] = tel.event_id("ENTRY", "C1", "E1", "variant")
    tel.append_event(p, conflicting)
    state = tel.replay(p)
    assert_true("C1" in state["conflicting"], "the conflict must be reported")
    assert_true("C1" not in state["active"],
                "a conflicting episode must not be observable")
    ep, reason = tel.match_active_episode(state["active"], "NVDA", 10.0, 100.0, "long")
    assert_true(ep is None, "no guessed binding: %r" % reason)


def test_same_event_id_different_content_is_rejected_at_write_time(tmp_path):
    """REPLACES test_same_event_id_different_content_is_reported.

    OLD BEHAVIOUR
        the conflicting payload was appended and only surfaced at replay, so a
        write-time conflict was hidden behind "first wins".

    NEW BEHAVIOUR
        append_event refuses it: nothing is written and TelemetryConflictError
        is raised to the bounded caller.

    REPLACEMENT INVARIANT (stronger: pins BOTH rejection and non-mutation)
    """
    p = log(tmp_path)
    a = entry(coid="C1", eoid="E1", qty=10.0)
    b = entry(coid="C1", eoid="E1", qty=11.0)
    b["event_id"] = a["event_id"]                 # forced collision
    tel.append_event(p, a)
    before = physical_lines(p)

    raised = None
    try:
        tel.append_event(p, b)
    except tel.TelemetryConflictError as e:
        raised = e
    assert_true(raised is not None, "a payload conflict must raise")
    assert_true(physical_lines(p) == before == 1,
                "the conflicting payload must NOT be appended: %d"
                % physical_lines(p))

    # The stored payload is untouched - not silently replaced.
    assert_true(tel.replay(p)["active"]["C1"]["qty"] == 10.0,
                "the original payload must remain authoritative")
    # And the boundary swallows it.
    assert_true(tel.safe_emit(p, b, warn=lambda m: None) is False,
                "safe_emit must report a conflict as failure")


def test_replay_still_reports_a_pre_existing_colliding_event_id(tmp_path):
    """Replay keeps its tolerant diagnostics for a log written elsewhere."""
    p = log(tmp_path)
    a = entry(coid="C1", eoid="E1", qty=10.0)
    b = entry(coid="C1", eoid="E1", qty=11.0)
    b["event_id"] = a["event_id"]
    # Written directly, bypassing append_event, to simulate a legacy/foreign log.
    with open(p, "w", encoding="utf-8") as f:
        for rec in (a, b):
            f.write(json.dumps(rec, sort_keys=True) + "\n")
    state = tel.replay(p)
    assert_true(state["conflicting_event_ids"],
                "replay must still report the collision: %r" % state)


def test_corrupt_tail_line_does_not_discard_valid_records(tmp_path):
    p = log(tmp_path)
    tel.append_event(p, entry())
    with open(p, "a", encoding="utf-8") as f:
        f.write('{"event": "BAR_OBSERVATION", "event_id": "x", trunc')
    state = tel.replay(p)
    assert_true(len(state["active"]) == 1, "the valid ENTRY must survive")
    assert_true(len(state["corrupt_lines"]) == 1,
                "the torn tail must be reported: %r" % state["corrupt_lines"])


# =========================================================================
# 4. matching gates
# =========================================================================
def test_position_mismatch_blocks_observation(tmp_path):
    p = log(tmp_path)
    tel.append_event(p, entry(qty=10.0, fill=100.0, side="BUY"))
    active = tel.replay(p)["active"]
    cases = {
        "QTY_MISMATCH": (99.0, 100.0, "long"),
        "ENTRY_PRICE_MISMATCH": (10.0, 130.0, "long"),
        "SIDE_MISMATCH": (10.0, 100.0, "short"),
        "MISSING_SIDE": (10.0, 100.0, None),
        "MISSING_QTY": (None, 100.0, "long"),
    }
    for expected, (qty, avg, side) in cases.items():
        ep, reason = tel.match_active_episode(active, "NVDA", qty, avg, side)
        assert_true(ep is None and reason == expected,
                    "expected %s, got %r" % (expected, reason))


def test_matching_position_binds_the_episode(tmp_path):
    p = log(tmp_path)
    tel.append_event(p, entry(qty=10.0, fill=100.0, side="BUY"))
    active = tel.replay(p)["active"]
    ep, reason = tel.match_active_episode(active, "NVDA", 10.0, 100.004, "long")
    assert_true(ep is not None and reason is None,
                "within tolerance must bind: %r" % reason)
    assert_true(ep["client_order_id"] == "COID-1", repr(ep))


def test_position_side_is_authoritative_in_the_installed_sdk():
    """Documented fact the matching gate depends on."""
    from alpaca.trading.models import Position
    fields = getattr(Position, "model_fields", None) or getattr(Position, "__fields__", {})
    assert_true("side" in fields, "Position.side must exist")
    assert_true(fields["side"].is_required(), "Position.side must be required")


# =========================================================================
# 14-15. failure isolation
# =========================================================================
def test_write_failure_is_swallowed_and_warned(tmp_path):
    missing = str(Path(tmp_path) / "no_such_dir" / "t.jsonl")
    warnings = []
    ok = tel.safe_emit(missing, entry(), warn=warnings.append)
    assert_true(ok is False, "a failed emit reports False")
    assert_true(warnings and "[TELEMETRY WARN]" in warnings[0],
                "the failure must warn: %r" % warnings)
    assert_true("Traceback" not in " ".join(warnings), "no stack trace in output")


def test_safe_emit_never_raises(tmp_path):
    """The boundary contract is 'never raises' - not 'always fails'.

    A record with an unusual value still serialises (json.dumps uses
    default=str deliberately, so telemetry is robust to odd payloads); what
    must never happen is an exception escaping into the caller.
    """
    for record in (None, {}, {"no_event_id": 1}, {"event_id": "x", "v": object()}):
        try:
            result = tel.safe_emit(log(tmp_path), record, warn=lambda m: None)
        except Exception as e:                   # noqa: BLE001
            raise AssertionError("safe_emit raised on %r: %r" % (record, e))
        assert_true(result in (True, False), "must return a bool: %r" % result)

    # Records that cannot identify themselves are always rejected.
    for invalid in (None, {}, {"no_event_id": 1}):
        assert_true(tel.safe_emit(log(tmp_path), invalid, warn=lambda m: None)
                    is False, "record without event_id must be refused: %r"
                    % (invalid,))


def test_malformed_log_does_not_break_replay(tmp_path):
    p = log(tmp_path)
    with open(p, "w", encoding="utf-8") as f:
        f.write("not json at all\n[]\n{}\n")
        f.write(json.dumps({"event": "ENTRY", "event_id": "e"}) + "\n")
    state = tel.replay(p)
    assert_true(state["active"] == {}, "no episode from malformed input")
    assert_true(len(state["corrupt_lines"]) >= 3, repr(state["corrupt_lines"]))


def test_replay_of_missing_file_is_empty(tmp_path):
    state = tel.replay(log(tmp_path, "nope.jsonl"))
    assert_true(state["active"] == {} and state["corrupt_lines"] == [], repr(state))


# =========================================================================
# 3. cross-process append safety
# =========================================================================
def test_concurrent_appends_produce_intact_lines(tmp_path):
    p = log(tmp_path)
    errors = []

    def worker(n):
        try:
            for k in range(10):
                rec = entry(coid="C%d-%d" % (n, k), eoid="E%d-%d" % (n, k))
                tel.append_event(p, rec)
        except Exception as e:                   # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert_true(not errors, "no append should fail: %r" % errors)
    state = tel.replay(p)
    assert_true(state["corrupt_lines"] == [],
                "concurrent appends must not tear a line: %r" % state["corrupt_lines"])
    assert_true(len(state["active"]) == 40,
                "all 40 episodes must be present: %d" % len(state["active"]))


def test_concurrent_writers_of_the_SAME_event_produce_one_line(tmp_path):
    """The headline invariant, under real concurrency."""
    p = log(tmp_path)
    rec = entry(coid="RACE", eoid="RACE-E")
    outcomes, errors = [], []

    def worker():
        try:
            outcomes.append(tel.append_event(p, rec))
        except tel.TelemetryError as e:
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert_true(not errors, "no writer should fail: %r" % errors)
    assert_true(physical_lines(p) == 1,
                "exactly ONE physical line under 8 concurrent writers, got %d"
                % physical_lines(p))
    assert_true(outcomes.count(tel.APPEND_WRITTEN) == 1,
                "exactly one writer may claim the write: %r" % outcomes)
    assert_true(outcomes.count(tel.APPEND_SKIPPED_DUPLICATE) == 7, repr(outcomes))
    assert_true(tel.replay(p)["corrupt_lines"] == [], "no torn line")


def test_lookup_and_append_share_one_critical_section(tmp_path):
    """A writer must not be able to observe the log while another appends."""
    import ast

    source = (ROOT / "state" / "execution_telemetry.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "append_event")
    calls = [getattr(c.func, "id", None) or getattr(c.func, "attr", None)
             for c in ast.walk(fn) if isinstance(c, ast.Call)]
    assert_true("_acquire_lock" in calls, "the lock must be acquired")
    assert_true("_existing_canonical_for" in calls, "the lookup must happen here")
    # The lookup must sit inside the try guarded by the lock, i.e. textually
    # after _acquire_lock and before _release_lock.
    body = source[source.index("def append_event"):]
    acquire = body.index("_acquire_lock(lock_path)")
    lookup = body.index("_existing_canonical_for(path, event)")
    write = body.index('open(path, "ab")')
    release = body.index("_release_lock(lock_path)")
    assert_true(acquire < lookup < write < release,
                "order must be acquire -> lookup -> append -> release")


def test_malformed_existing_log_fails_the_append_closed(tmp_path):
    p = log(tmp_path)
    tel.append_event(p, entry(coid="C1", eoid="E1"))
    with open(p, "a", encoding="utf-8") as f:
        f.write('{"event": "ENTRY", "event_id": "x", truncated')
    before = Path(p).read_bytes()

    raised = None
    try:
        tel.append_event(p, entry(coid="C2", eoid="E2"))
    except tel.TelemetryCorruptLogError as e:
        raised = e
    assert_true(raised is not None,
                "a malformed log must fail the append closed")
    assert_true(Path(p).read_bytes() == before,
                "the log must not be modified, truncated or repaired")
    assert_true(tel.safe_emit(p, entry(coid="C3", eoid="E3"),
                              warn=lambda m: None) is False,
                "the boundary must swallow it as a failure")
    assert_true(Path(p).read_bytes() == before, "still untouched")


def test_record_without_event_id_in_log_also_fails_closed(tmp_path):
    p = log(tmp_path)
    with open(p, "w", encoding="utf-8") as f:
        f.write(json.dumps({"event": "ENTRY", "symbol": "NVDA"}) + "\n")
    raised = None
    try:
        tel.append_event(p, entry())
    except tel.TelemetryCorruptLogError as e:
        raised = e
    assert_true(raised is not None,
                "an unkeyable record makes the event-id set unknowable")


def test_replay_remains_tolerant_of_the_same_corruption(tmp_path):
    """Read-only diagnostics keep working even though writes fail closed."""
    p = log(tmp_path)
    tel.append_event(p, entry())
    with open(p, "a", encoding="utf-8") as f:
        f.write("{not json")
    state = tel.replay(p)
    assert_true(len(state["active"]) == 1, "the valid record still replays")
    assert_true(len(state["corrupt_lines"]) == 1, repr(state["corrupt_lines"]))


def test_old_lock_is_not_deleted_because_of_age(tmp_path):
    """No age/mtime/pid heuristic may break a lock."""
    p = log(tmp_path)
    lock = p + tel.LOCK_SUFFIX
    with open(lock, "w", encoding="utf-8") as f:
        f.write("999999 1970-01-01T00:00:00+00:00")
    ancient = time.time() - (86400 * 30)          # 30 days old
    os.utime(lock, (ancient, ancient))
    try:
        raised = None
        try:
            tel.append_event(p, entry())
        except tel.TelemetryLockError as e:
            raised = e
        assert_true(raised is not None,
                    "an ancient lock must still block, not be broken")
        assert_true(os.path.exists(lock),
                    "the lock must NOT be deleted automatically")
        assert_true(physical_lines(p) == 0, "nothing may be written")
        assert_true(not hasattr(tel, "LOCK_STALE_SECONDS"),
                    "the stale-deletion heuristic must be gone")
    finally:
        os.unlink(lock)


def test_append_resumes_after_manual_lock_removal(tmp_path):
    p = log(tmp_path)
    lock = p + tel.LOCK_SUFFIX
    with open(lock, "w", encoding="utf-8") as f:
        f.write("999999 orphan")
    assert_true(tel.safe_emit(p, entry(), warn=lambda m: None) is False,
                "blocked while the orphan lock exists")
    os.unlink(lock)                               # the manual operator step
    assert_true(tel.append_event(p, entry()) == tel.APPEND_WRITTEN,
                "append must resume once the lock is cleared")
    assert_true(physical_lines(p) == 1, physical_lines(p))


def test_orphan_lock_does_not_alter_trading_or_export_control_flow(tmp_path):
    """Telemetry failure is observational: callers see a warning, nothing else."""
    p = log(tmp_path)
    lock = p + tel.LOCK_SUFFIX
    with open(lock, "w", encoding="utf-8") as f:
        f.write("999999 orphan")
    try:
        warnings = []
        result = tel.safe_emit(p, entry(), warn=warnings.append)
        assert_true(result is False, "reports failure")
        assert_true(warnings and "[TELEMETRY WARN]" in warnings[0],
                    "warns: %r" % warnings)
        assert_true("Traceback" not in " ".join(warnings),
                    "no stack trace in normal output")
        assert_true(physical_lines(p) == 0, "and writes nothing")
    finally:
        os.unlink(lock)


def test_lock_contention_times_out_bounded(tmp_path):
    p = log(tmp_path)
    lock = p + tel.LOCK_SUFFIX
    with open(lock, "w", encoding="utf-8") as f:
        f.write("999999")
    try:
        raised = None
        started = datetime.datetime.now()
        try:
            tel.append_event(p, entry())
        except tel.TelemetryLockError as e:
            raised = e
        elapsed = (datetime.datetime.now() - started).total_seconds()
        assert_true(raised is not None, "a held lock must raise TelemetryLockError")
        assert_true(elapsed < tel.LOCK_TIMEOUT_SECONDS + 2.0,
                    "the wait must be bounded, took %.1fs" % elapsed)
        # And the boundary still swallows it.
        assert_true(tel.safe_emit(p, entry(), warn=lambda m: None) is False,
                    "safe_emit must swallow a lock failure")
    finally:
        os.unlink(lock)


def test_lock_is_released_after_a_successful_append(tmp_path):
    p = log(tmp_path)
    tel.append_event(p, entry())
    assert_true(not os.path.exists(p + tel.LOCK_SUFFIX), "the lock must be released")


def test_lock_file_is_not_authoritative_state(tmp_path):
    p = log(tmp_path)
    tel.append_event(p, entry())
    with open(p + tel.LOCK_SUFFIX, "w", encoding="utf-8") as f:
        f.write("junk")
    try:
        state = tel.replay(p)
        assert_true(len(state["active"]) == 1,
                    "replay must ignore the lock file entirely")
    finally:
        os.unlink(p + tel.LOCK_SUFFIX)


# =========================================================================
# 9. production artifact must never be touched by tests
# =========================================================================
def test_tests_never_modify_the_production_telemetry_file(
        production_telemetry_baseline):
    """Production telemetry must be byte-identical to its session-start state.

    This used to assert the file was ABSENT. That was only ever true before any
    real entry existed; the first authorized paper entry legitimately created
    it, and an absence assertion would then demand deleting genuine trading
    evidence to go green.

    The state-relative form is strictly stronger. Absent-then-present is still
    a failure (creation), and it additionally catches truncation, appending,
    in-place rewriting and deletion of a file that legitimately exists.
    """
    production = tel.telemetry_path()
    assert_true(Path(production).name == "execution_telemetry_stock_1h_v1.jsonl",
                "unexpected production path: %r" % production)

    baseline_path, baseline = production_telemetry_baseline
    assert_true(os.path.abspath(baseline_path) == os.path.abspath(production),
                "baseline path %r does not match the module path %r"
                % (baseline_path, production))

    current = conftest.fingerprint(production)
    assert_true(current == baseline,
                "tests changed the production telemetry artifact: "
                "session start %r -> now %r" % (baseline, current))
    # A lock is transient by construction; one left behind means an aborted
    # write, and would block the next real run.
    assert_true(not os.path.isfile(production + tel.LOCK_SUFFIX),
                "no production lock file may be left behind")


def test_completeness_summary_is_descriptive_only(tmp_path):
    p = log(tmp_path)
    tel.append_event(p, entry())
    ep = tel.replay(p)["active"]["COID-1"]
    tel.append_event(p, tel.build_closure_record(
        client_order_id="COID-1", entry_order_id="EOID-1", episode=ep,
        exit_reason="stop_loss", exit_fill=98.0, sl=98.0, tp=104.0, qty=10))
    s = tel.completeness_summary(p)
    assert_true(s["instrumented_closed_trades"] == 1, repr(s))
    assert_true(s["telemetry_schema_version"] == "v1", repr(s))
    blob = json.dumps(s).lower()
    for banned in ("recommend", "verdict", "ready", "should", "suggest"):
        assert_true(banned not in blob,
                    "the summary must not advise: %r" % banned)


# =========================================================================
# 20. no strategy/eligibility change
# =========================================================================
def test_hooks_are_observational_only():
    """Telemetry must not appear in any conditional that gates trading."""
    import re
    for module, hook in (("orchestration/entry_flow.py", "_telemetry"),
                         ("stock_bot_1h.py", "_emit_telemetry_observations"),
                         ("export_closed_trades.py", "_finalize_telemetry_closures")):
        source = (ROOT / module).read_text(encoding="utf-8")
        assert_true(hook in source, "%s must contain the hook" % module)
        for line in source.splitlines():
            s = line.strip()
            if not s.startswith(("if ", "elif ", "while ", "return ", "assert ")):
                continue
            for token in ("telemetry", "_telemetry", "safe_emit"):
                if token in s and "TELEMETRY WARN" not in s:
                    assert_true(
                        "candidates" in s or "import" in s,
                        "telemetry must not gate control flow in %s: %s"
                        % (module, s))


def test_telemetry_module_imports_no_broker_or_strategy():
    source = (ROOT / "state" / "execution_telemetry.py").read_text(encoding="utf-8")
    for line in source.splitlines():
        s = line.strip()
        if not (s.startswith("import ") or s.startswith("from ")):
            continue
        for banned in ("alpaca", "bot_config", "live_gates", "stock_bot",
                       "execution", "orchestration", "strategy", "risk",
                       "requests", "urllib", "socket"):
            assert_true(banned not in s,
                        "telemetry must not import %r: %s" % (banned, s))


def test_no_network_or_process_calls_in_the_telemetry_module():
    import ast
    source = (ROOT / "state" / "execution_telemetry.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute):
            receiver = getattr(func.value, "id", None)
            if receiver in ("subprocess", "socket", "urllib", "requests"):
                raise AssertionError("forbidden call %s.%s" % (receiver, func.attr))
        elif isinstance(func, ast.Name) and func.id in ("exec", "eval", "__import__"):
            raise AssertionError("forbidden call %r" % func.id)
