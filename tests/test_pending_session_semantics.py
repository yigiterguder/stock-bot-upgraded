"""Pending orders are SAME-SESSION ONLY.

A pending may fill on a later execution opportunity in the regular trading
session that queued it, and never in a later session. Previously the only
expiry was a 6h wall-clock age measured from the signal bar, which aged
straight through the overnight closure: a pending queued late in a session
could not reach the next session's first opportunity (~17.5h away), so it was
cancelled the next morning for the wrong reason and with no durable record.

The owning session is identified by ``clock.next_close`` from Alpaca's exchange
calendar, normalized to UTC. That is authoritative for early closes, holidays,
weekends and DST, so nothing here - and nothing in the implementation -
hardcodes an exchange close time, a weekday or a session length.

Three states, deliberately distinct:

    same session        -> continue, existing gates decide
    KNOWN different     -> expire, journal, delete
    UNKNOWN / clock err -> BLOCK, retain, stop evaluating

The third is why the session gate sits before the age gate: if an unknown
session fell through, a transient broker outage would let the wall-clock age
gate delete the pending by the back door.

Every path here is tmp_path / in-memory. Nothing runs the bot or the exporter,
contacts a broker, or reads or writes any production artifact.
"""

from __future__ import annotations

import csv
import datetime
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import stock_bot_1h as bot                              # noqa: E402
from orchestration import entry_flow                    # noqa: E402
from state import journal as journal_mod                # noqa: E402
from state import paper_state                           # noqa: E402

try:
    import pytest
except ImportError:                                     # pragma: no cover
    pytest = None


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


UTC = datetime.timezone.utc

# Fake sessions. Values are arbitrary instants: no test asserts a real
# exchange close time, and none may be derived from the wall clock.
SESSION_A = datetime.datetime(2026, 8, 10, 20, 0, tzinfo=UTC)   # normal close
SESSION_B = datetime.datetime(2026, 8, 11, 20, 0, tzinfo=UTC)   # next day
SESSION_EARLY = datetime.datetime(2026, 11, 27, 18, 0, tzinfo=UTC)  # half day
SESSION_MONDAY = datetime.datetime(2026, 8, 17, 20, 0, tzinfo=UTC)  # post-weekend
SESSION_DST = datetime.datetime(2026, 11, 2, 21, 0, tzinfo=UTC)     # post-DST

# The 6h age gate is wall-clock by design (unchanged this stage), so a
# pending that must survive it needs a signal inside that window. This is
# the ONLY use of the real clock here; no session/calendar value is ever
# derived from it.
def _fresh_signal_time(hours_ago=1.0):
    return (datetime.datetime.now(UTC)
            - datetime.timedelta(hours=hours_ago)).isoformat()


ANCIENT_SIGNAL_TIME = "2026-08-01T00:00:00+00:00"   # far beyond 6h
CANDLE_TIME = "2026-08-10T19:00:00+00:00"


class _FakeLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _isolate(monkeypatch, tmp_path):
    """Redirect every persistent side effect into tmp_path."""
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
    return tmp_path / "journal.csv"


def _queue(monkeypatch, tmp_path, session_close=SESSION_A, signal_time=None):
    signal_time = signal_time or _fresh_signal_time()
    journal_path = _isolate(monkeypatch, tmp_path)
    state = paper_state._default_paper_state()
    setup = {"direction": "BUY", "atr": 2.25, "entry": 100.0, "sl": 97.0,
             "tp": 106.0, "position_size": 10, "risk_dollars": 30.0,
             "setup_rank": "B", "metadata": {"atr_regime": "normal"}}
    ok = paper_state.queue_pending_paper_order(
        state, "AMZN", setup, signal_time,
        strategy_epoch_id="A_PLUS_B_PAPER_V1",
        strategy_epoch_since_utc="2026-08-06T22:18:52Z",
        strategy_epoch_config_identity="c" * 64,
        pending_session_close_utc=(session_close.isoformat()
                                   if session_close else ""))
    return ok, state, journal_path


def _fake_session(monkeypatch, session_close, is_open=True, raises=None):
    """Fake ONLY the broker clock. No wall-clock time is involved."""
    def _session():
        if raises is not None:
            return None, False, "alpaca_clock_failed %s" % type(raises).__name__
        if session_close is None:
            return None, is_open, "alpaca_clock_next_close_unusable=None"
        return session_close, is_open, "session_close=%s" % session_close.isoformat()

    monkeypatch.setattr(bot, "current_market_session", _session)
    monkeypatch.setattr(bot, "is_us_market_open_now",
                        lambda *a, **k: (is_open, "faked is_open=%s" % is_open))


def _drive(state, candle_time=CANDLE_TIME):
    return entry_flow.fill_pending_paper_order(
        state, "AMZN", {"date": candle_time, "open": 100.0})


def _rows(path):
    if not Path(path).is_file():
        return []
    return list(csv.DictReader(open(path, newline="", encoding="utf-8")))


def _events(path, name):
    return [r for r in _rows(path) if r["event_type"] == name]


# =========================================================================
# 1-2. queue + same-session eligibility
# =========================================================================
def test_pending_queues_with_its_owning_session_frozen(monkeypatch, tmp_path):
    ok, state, _ = _queue(monkeypatch, tmp_path)
    assert_true(ok is True, "the entry must queue")
    pending = state["pending_orders"]["AMZN"]
    assert_true(pending["pending_session_close_utc"] == SESSION_A.isoformat(),
                repr(pending.get("pending_session_close_utc")))


def test_same_session_pending_is_not_expired(monkeypatch, tmp_path):
    """A later opportunity in the SAME session must proceed past the gate."""
    _, state, journal_path = _queue(monkeypatch, tmp_path)
    _fake_session(monkeypatch, SESSION_A, is_open=True)
    # live_entries_allowed is the next gate; stub it to stop cleanly there so
    # this test isolates the session decision.
    monkeypatch.setattr(bot, "live_entries_allowed", lambda *a, **k: (False, ["stub"]))

    result = _drive(state)
    assert_true(result["status"] == "live_readiness_block",
                f"the session gate must have passed through: {result}")
    assert_true("AMZN" in state["pending_orders"],
                "a same-session pending must be preserved")
    assert_true(_events(journal_path, "PENDING_EXPIRED_SESSION_ENDED") == [],
                "no expiry may be journalled for a same-session pending")


def test_equivalent_timezone_representations_are_the_same_session(monkeypatch, tmp_path):
    """Identity is an INSTANT, not a string."""
    as_offset = SESSION_A.astimezone(datetime.timezone(datetime.timedelta(hours=-4)))
    assert_true(as_offset.isoformat() != SESSION_A.isoformat(),
                "sanity: the two renderings must differ textually")

    _, state, journal_path = _queue(monkeypatch, tmp_path, session_close=as_offset)
    _fake_session(monkeypatch, SESSION_A, is_open=True)
    monkeypatch.setattr(bot, "live_entries_allowed", lambda *a, **k: (False, ["stub"]))

    result = _drive(state)
    assert_true(result["status"] == "live_readiness_block",
                f"differently-rendered same instant must match: {result}")
    assert_true("AMZN" in state["pending_orders"], "pending must survive")


def test_session_identity_is_stable_across_repeated_reads(monkeypatch, tmp_path):
    _, state, _ = _queue(monkeypatch, tmp_path)
    _fake_session(monkeypatch, SESSION_A, is_open=True)
    monkeypatch.setattr(bot, "live_entries_allowed", lambda *a, **k: (False, ["stub"]))
    seen = set()
    for _ in range(3):
        seen.add(bot.current_market_session()[0])
        _drive(state)
    assert_true(seen == {SESSION_A}, f"identity drifted within a session: {seen}")
    assert_true("AMZN" in state["pending_orders"], "pending must survive")


# =========================================================================
# 3-7. session change expires, across every calendar shape
# =========================================================================
def _expiry_case(monkeypatch, tmp_path, queued_in, now_in):
    _, state, journal_path = _queue(monkeypatch, tmp_path, session_close=queued_in)
    _fake_session(monkeypatch, now_in, is_open=True)
    # If the session gate were bypassed, this would submit. It must never run.
    monkeypatch.setattr(bot, "live_entries_allowed",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("evaluation continued past a dead session")))
    result = _drive(state)
    return result, state, journal_path


def test_next_trading_day_cannot_submit_a_previous_session_pending(monkeypatch, tmp_path):
    result, state, journal_path = _expiry_case(monkeypatch, tmp_path, SESSION_A, SESSION_B)
    assert_true(result["status"] == "rejected_session_ended", repr(result))
    assert_true("AMZN" not in state["pending_orders"], "the pending must be removed")
    rows = _events(journal_path, "PENDING_EXPIRED_SESSION_ENDED")
    assert_true(len(rows) == 1, f"exactly one expiry event: {rows}")
    assert_true(rows[0]["reason"] == "session_ended", repr(rows[0]["reason"]))
    assert_true(rows[0]["status"] == "expired_session_ended", repr(rows[0]["status"]))
    assert_true(SESSION_A.isoformat() in rows[0]["reason_detail"]
                and SESSION_B.isoformat() in rows[0]["reason_detail"],
                f"both sessions must be recorded: {rows[0]['reason_detail']}")


def test_weekend_boundary_expires(monkeypatch, tmp_path):
    result, state, _ = _expiry_case(monkeypatch, tmp_path, SESSION_A, SESSION_MONDAY)
    assert_true(result["status"] == "rejected_session_ended", repr(result))
    assert_true("AMZN" not in state["pending_orders"], "pending must not survive a weekend")


def test_holiday_boundary_expires(monkeypatch, tmp_path):
    """A holiday simply means the next session's close is further away."""
    holiday_gap = datetime.datetime(2026, 11, 27, 18, 0, tzinfo=UTC)
    result, state, _ = _expiry_case(monkeypatch, tmp_path, SESSION_A, holiday_gap)
    assert_true(result["status"] == "rejected_session_ended", repr(result))
    assert_true("AMZN" not in state["pending_orders"], "pending must not survive a holiday")


def test_early_close_session_is_its_own_session(monkeypatch, tmp_path):
    """A half day has a different close, so it is a different session."""
    result, state, _ = _expiry_case(monkeypatch, tmp_path, SESSION_EARLY, SESSION_A)
    assert_true(result["status"] == "rejected_session_ended", repr(result))

    # ...and an early-close session compared with itself is the SAME session.
    (tmp_path / "b").mkdir()
    _, state2, _ = _queue(monkeypatch, tmp_path / "b", session_close=SESSION_EARLY)
    _fake_session(monkeypatch, SESSION_EARLY, is_open=True)
    monkeypatch.setattr(bot, "live_entries_allowed", lambda *a, **k: (False, ["stub"]))
    assert_true(_drive(state2)["status"] == "live_readiness_block",
                "an early-close session must match itself")


def test_dst_shifted_session_is_handled_by_absolute_instants(monkeypatch, tmp_path):
    """After a DST change the UTC close moves; that is a different session."""
    result, state, _ = _expiry_case(monkeypatch, tmp_path, SESSION_A, SESSION_DST)
    assert_true(result["status"] == "rejected_session_ended", repr(result))
    assert_true(SESSION_DST.hour != SESSION_A.hour,
                "sanity: the fixture must actually model a UTC shift")


# =========================================================================
# 8-9. clock failure must BLOCK, never expire, never fall through
# =========================================================================
def test_clock_exception_retains_the_pending_and_submits_nothing(monkeypatch, tmp_path):
    _, state, journal_path = _queue(monkeypatch, tmp_path)
    _fake_session(monkeypatch, None, raises=RuntimeError("broker down"))
    monkeypatch.setattr(bot, "live_entries_allowed",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("evaluation continued despite unknown session")))

    result = _drive(state)
    assert_true(result["status"] == "session_unknown_block", repr(result))
    assert_true("AMZN" in state["pending_orders"],
                "a transient clock failure must NEVER destroy a pending")
    rows = _events(journal_path, "PENDING_BLOCKED_SESSION_UNKNOWN")
    assert_true(len(rows) == 1, f"one deterministic block event: {rows}")
    assert_true(rows[0]["status"] == "blocked_session_unknown", repr(rows[0]))
    assert_true(_events(journal_path, "PENDING_EXPIRED_SESSION_ENDED") == [],
                "unknown must never be recorded as ended")


def test_unknown_session_does_not_reach_the_age_gate(monkeypatch, tmp_path):
    """The back-door the ordering exists to close.

    The pending is far older than the 6h limit. If an unknown session fell
    through, the age gate would delete it - a broker outage destroying intent.
    """
    _, state, journal_path = _queue(monkeypatch, tmp_path,
                                    signal_time=ANCIENT_SIGNAL_TIME)
    _fake_session(monkeypatch, None, raises=RuntimeError("broker down"))

    result = _drive(state)
    assert_true(result["status"] == "session_unknown_block", repr(result))
    assert_true("AMZN" in state["pending_orders"],
                "the age gate must not have run")
    assert_true(_events(journal_path, "PENDING_EXPIRED_AGE") == [],
                "no age expiry may occur while the session is unknown")


def test_unusable_next_close_is_unknown_not_ended(monkeypatch, tmp_path):
    _, state, journal_path = _queue(monkeypatch, tmp_path)
    _fake_session(monkeypatch, None, is_open=True)      # next_close unusable
    result = _drive(state)
    assert_true(result["status"] == "session_unknown_block", repr(result))
    assert_true("AMZN" in state["pending_orders"], "pending must be retained")


def test_unknown_overnight_then_expires_when_the_clock_recovers(monkeypatch, tmp_path):
    """Outage across the boundary: retained while unknown, expired on recovery."""
    _, state, journal_path = _queue(monkeypatch, tmp_path)

    _fake_session(monkeypatch, None, raises=RuntimeError("broker down"))
    assert_true(_drive(state)["status"] == "session_unknown_block", "run 1")
    assert_true("AMZN" in state["pending_orders"], "retained while unknown")

    # Clock recovers the next session. It must expire BEFORE any submission.
    _fake_session(monkeypatch, SESSION_B, is_open=True)
    monkeypatch.setattr(bot, "live_entries_allowed",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("submission attempted after session end")))
    assert_true(_drive(state)["status"] == "rejected_session_ended", "run 2")
    assert_true("AMZN" not in state["pending_orders"], "expired on recovery")
    assert_true(len(_events(journal_path, "PENDING_EXPIRED_SESSION_ENDED")) == 1,
                "exactly one expiry event across both runs")


# =========================================================================
# 10. is_open=False alone must NOT expire
# =========================================================================
def test_closed_market_in_the_same_session_blocks_but_does_not_expire(monkeypatch, tmp_path):
    """A mid-session halt: market closed, session unchanged, pending survives."""
    _, state, journal_path = _queue(monkeypatch, tmp_path)
    _fake_session(monkeypatch, SESSION_A, is_open=False)
    monkeypatch.setattr(bot, "live_entries_allowed", lambda *a, **k: (True, []))

    result = _drive(state)
    assert_true(result is None,
                f"the market-open gate must handle this, got {result!r}")
    assert_true("AMZN" in state["pending_orders"],
                "is_open=False alone must never expire a pending")
    assert_true(_events(journal_path, "PENDING_EXPIRED_SESSION_ENDED") == [],
                "a halt is not a session end")


# =========================================================================
# 11-13. age gate, ordering, journal evidence, idempotency
# =========================================================================
def test_session_mismatch_wins_over_the_age_gate(monkeypatch, tmp_path):
    """Both would fire; the session reason must be the one recorded."""
    _, state, journal_path = _queue(monkeypatch, tmp_path,
                                    signal_time=ANCIENT_SIGNAL_TIME)
    _fake_session(monkeypatch, SESSION_B, is_open=True)

    result = _drive(state)
    assert_true(result["status"] == "rejected_session_ended", repr(result))
    assert_true(len(_events(journal_path, "PENDING_EXPIRED_SESSION_ENDED")) == 1, "session event")
    assert_true(_events(journal_path, "PENDING_EXPIRED_AGE") == [],
                "the age gate must not also fire")


def test_six_hour_age_gate_still_expires_within_one_session(monkeypatch, tmp_path):
    """The intraday backstop is unchanged in threshold and in basis."""
    _, state, journal_path = _queue(monkeypatch, tmp_path,
                                    signal_time=ANCIENT_SIGNAL_TIME)
    _fake_session(monkeypatch, SESSION_A, is_open=True)   # SAME session

    result = _drive(state)
    assert_true(result["status"] == "rejected_pending_too_old", repr(result))
    assert_true("AMZN" not in state["pending_orders"], "the pending must be removed")
    rows = _events(journal_path, "PENDING_EXPIRED_AGE")
    assert_true(len(rows) == 1, f"the age-out must now leave evidence: {rows}")
    assert_true(rows[0]["reason"] == "pending_too_old", repr(rows[0]["reason"]))
    assert_true("limit_hours=6" in rows[0]["reason_detail"],
                f"the limit must be recorded: {rows[0]['reason_detail']}")


def test_threshold_is_unchanged():
    assert_true(bot.MAX_PENDING_AGE_HOURS == 6,
                f"the 6h threshold must not change: {bot.MAX_PENDING_AGE_HOURS}")


def test_repeat_run_after_expiry_is_idempotent(monkeypatch, tmp_path):
    """No resurrection, no duplicate event."""
    _, state, journal_path = _queue(monkeypatch, tmp_path)
    _fake_session(monkeypatch, SESSION_B, is_open=True)

    first = _drive(state)
    assert_true(first["status"] == "rejected_session_ended", repr(first))
    second = _drive(state)
    assert_true(second is None,
                f"a removed pending must yield None, got {second!r}")
    third = _drive(state)
    assert_true(third is None, repr(third))
    assert_true("AMZN" not in state["pending_orders"], "no resurrection")
    assert_true(len(_events(journal_path, "PENDING_EXPIRED_SESSION_ENDED")) == 1,
                "exactly one expiry event across three runs")


# =========================================================================
# 14. legacy pending
# =========================================================================
def test_legacy_pending_without_a_session_expires_fail_closed(monkeypatch, tmp_path):
    _, state, journal_path = _queue(monkeypatch, tmp_path, session_close=None)
    pending = state["pending_orders"]["AMZN"]
    assert_true(pending["pending_session_close_utc"] == "", repr(pending))

    _fake_session(monkeypatch, SESSION_A, is_open=True)
    monkeypatch.setattr(bot, "live_entries_allowed",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("a legacy pending must never submit")))

    result = _drive(state)
    assert_true(result["status"] == "rejected_legacy_no_session", repr(result))
    assert_true("AMZN" not in state["pending_orders"], "it must be removed")
    rows = _events(journal_path, "PENDING_EXPIRED_LEGACY_NO_SESSION")
    assert_true(len(rows) == 1, f"one deterministic legacy event: {rows}")
    assert_true(rows[0]["reason"] == "legacy_pending_no_session", repr(rows[0]))


def test_legacy_pending_never_adopts_the_current_session(monkeypatch, tmp_path):
    """The whole point: absence must not be read as "belongs to today"."""
    _, state, _ = _queue(monkeypatch, tmp_path, session_close=None)
    _fake_session(monkeypatch, SESSION_A, is_open=True)
    _drive(state)
    assert_true("AMZN" not in state["pending_orders"],
                "an unprovable owner must never be adopted into the live session")


def test_a_pending_record_missing_the_key_entirely_is_legacy(monkeypatch, tmp_path):
    """Records written before the field existed have no key at all."""
    _, state, journal_path = _queue(monkeypatch, tmp_path)
    del state["pending_orders"]["AMZN"]["pending_session_close_utc"]
    _fake_session(monkeypatch, SESSION_A, is_open=True)

    result = _drive(state)
    assert_true(result["status"] == "rejected_legacy_no_session", repr(result))
    assert_true(len(_events(journal_path, "PENDING_EXPIRED_LEGACY_NO_SESSION")) == 1,
                "a missing key must be treated as legacy, not as a match")


# =========================================================================
# 15. no hardcoded calendar assumptions
# =========================================================================
def test_implementation_hardcodes_no_exchange_calendar_values():
    import re

    for rel in ("stock_bot_1h.py", "orchestration/entry_flow.py",
                "state/paper_state.py"):
        source = (ROOT / rel).read_text(encoding="utf-8")
        # Only inspect the session machinery, not unrelated pre-existing code.
        for marker in ("def current_market_session", "def normalize_utc",
                       "Same-session ownership"):
            if marker not in source:
                continue
            block = source[source.index(marker):][:4000]
            for banned in ("America/New_York", "US/Eastern", "weekday(",
                           "isoweekday(", "timedelta(hours=6.5)"):
                assert_true(banned not in block,
                            f"{rel}: session logic must not hardcode {banned!r}")


def test_session_source_is_the_broker_calendar_only():
    source = (ROOT / "stock_bot_1h.py").read_text(encoding="utf-8")
    block = source[source.index("def current_market_session"):][:2500]
    assert_true("get_clock()" in block,
                "the session must come from the authoritative broker clock")
    assert_true("next_close" in block, "identity must be the session close")
    for banned in ("pandas_market_calendars", "exchange_calendars",
                   "import holidays", "requests.", "urlopen"):
        assert_true(banned not in block,
                    f"no new external calendar dependency: {banned!r}")


def test_unknown_session_is_distinct_from_a_closed_market():
    """None means UNKNOWN; is_open is reported separately."""
    class _Clock:
        is_open = False
        next_close = SESSION_A

    class _Client:
        def get_clock(self):
            return _Clock()

    import contextlib
    prev = bot.get_trading_client
    bot.get_trading_client = lambda: _Client()
    try:
        close, is_open, _ = bot.current_market_session()
    finally:
        bot.get_trading_client = prev
    assert_true(close == SESSION_A,
                "a closed market still has a known session identity")
    assert_true(is_open is False, "is_open must be reported honestly")


def test_clock_failure_yields_unknown_not_a_session():
    class _Client:
        def get_clock(self):
            raise RuntimeError("broker down")

    prev = bot.get_trading_client
    bot.get_trading_client = lambda: _Client()
    try:
        close, is_open, detail = bot.current_market_session()
    finally:
        bot.get_trading_client = prev
    assert_true(close is None, "a failure must yield UNKNOWN")
    assert_true(is_open is False, "a failure must never report open")
    assert_true("alpaca_clock_failed" in detail, repr(detail))


# =========================================================================
# 16-20. everything else must be untouched
# =========================================================================
def test_frozen_epoch_and_config_identity_survive_the_session_change(monkeypatch, tmp_path):
    _, state, _ = _queue(monkeypatch, tmp_path)
    pending = state["pending_orders"]["AMZN"]
    assert_true(pending["strategy_epoch_id"] == "A_PLUS_B_PAPER_V1", repr(pending))
    assert_true(pending["strategy_epoch_config_identity"] == "c" * 64, repr(pending))
    assert_true(pending["strategy_epoch_since_utc"] == "2026-08-06T22:18:52Z",
                repr(pending))


def test_pending_schema_grew_append_only(monkeypatch, tmp_path):
    _, state, _ = _queue(monkeypatch, tmp_path)
    keys = set(state["pending_orders"]["AMZN"])
    baseline = {"direction", "signal_date", "atr_at_signal", "modeled_entry",
                "setup_rank", "metadata", "entry_generation",
                "strategy_epoch_id", "strategy_epoch_since_utc",
                "strategy_epoch_config_identity", "strategy_epoch_queued_at_utc"}
    assert_true(baseline <= keys, f"a pre-existing key was dropped: {baseline - keys}")
    assert_true(keys - baseline == {"pending_session_close_utc"},
                f"unexpected new key(s): {keys - baseline}")


def test_paper_state_still_never_computes_the_session(monkeypatch, tmp_path):
    """The persistence layer persists what it is handed - nothing more."""
    import ast

    source = (ROOT / "state" / "paper_state.py").read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert_true("stock_bot_1h" not in imported, sorted(imported))
    assert_true("current_market_session" not in source,
                "paper_state must not resolve the session itself")

    _, state, _ = _queue(monkeypatch, tmp_path, session_close=None)
    assert_true(state["pending_orders"]["AMZN"]["pending_session_close_utc"] == "",
                "an unsupplied session must stay blank, never be invented")


def test_open_position_management_is_untouched():
    """Only the ENTRY path changed; protection and exits are elsewhere."""
    source = (ROOT / "orchestration" / "entry_flow.py").read_text(encoding="utf-8")
    marker = "Same-session ownership"
    block = source[source.index(marker):source.index("candle_time = candle[")]
    for banned in ("check_and_protect", "flatten_position_for_symbol",
                   "cancel_open_orders_for_symbol", "submit_alpaca_bracket_order",
                   "get_open_position"):
        assert_true(banned not in block,
                    f"the session gate must not touch position management: {banned}")


def test_unchanged_execution_parameters():
    """Rank, risk, geometry, caps and cooldown are untouched by this stage."""
    import json

    cfg = json.load(open(ROOT / "strategy_config.json", encoding="utf-8"))
    assert_true(cfg["execution"]["max_pending_age_hours"] == 6, repr(cfg["execution"]))
    assert_true(cfg["execution"]["b_tier_size_mult"] == 0.25, repr(cfg["execution"]))
    assert_true(cfg["execution"]["max_entry_drift_pct"] == 0.01, repr(cfg["execution"]))
    assert_true(cfg["risk"]["risk_per_trade"] == 0.005, repr(cfg["risk"]))
    assert_true(cfg["atr"]["sl_atr_mult"] == 1.5, repr(cfg["atr"]))
    assert_true(cfg["atr"]["tp_atr_mult"] == 2.0, repr(cfg["atr"]))
    assert_true(cfg["mode"] == "paper" and cfg["live_gates"]["go_live"] is False,
                "safety posture must be unchanged")


def test_queue_log_no_longer_promises_the_next_session():
    source = (ROOT / "stock_bot_1h.py").read_text(encoding="utf-8")
    assert_true("submits on next valid market-open 1h candle" not in source,
                "the misleading queue wording must be gone")
    assert_true("submits next valid market-open 1h candle" not in source,
                "the misleading result wording must be gone")
    assert_true("current regular session" in source,
                "the replacement wording must state the session scope")
    assert_true("expires at session end" in source,
                "the operator must be told the pending dies at session end")


# =========================================================================
# FORENSIC REVIEW 1 - a pending may be created ONLY in an open session
# =========================================================================
# A closed-market queue is the load-bearing hole: clock.next_close then points
# at the NEXT session, so an old signal would silently acquire tomorrow's
# session identity and become eligible tomorrow - exactly what same-session
# ownership exists to prevent.

def _queue_source():
    return (ROOT / "stock_bot_1h.py").read_text(encoding="utf-8")


def _queue_block():
    """The queue decision block in main()."""
    src = _queue_source()
    start = src.index("A pending may be created ONLY inside an authoritatively")
    return src[start:start + 2600]


def test_queue_requires_an_authoritatively_open_session():
    block = _queue_block()
    assert_true("_sess_close is None or not _sess_open" in block,
                "queueing must require BOTH a known session and is_open")
    assert_true("queue_pending_paper_order(" in block,
                "sanity: the queue call must live in this block")
    guard = block.index("_sess_close is None or not _sess_open")
    call = block.index("queue_pending_paper_order(")
    assert_true(guard < call, "the guard must precede the queue call")


def test_queue_reads_openness_and_identity_from_one_clock_call():
    """Two calls would leave a window for the close boundary to slip through."""
    block = _queue_block()
    assert_true(block.count("current_market_session()") == 1,
                "exactly one authoritative read at queue time")
    assert_true("is_us_market_open_now()" not in block,
                "openness must come from the same call as the identity")


def test_queue_stamps_the_open_sessions_close(monkeypatch, tmp_path):
    """A: market open -> queue succeeds, frozen with the CURRENT close."""
    ok, state, journal_path = _queue(monkeypatch, tmp_path, session_close=SESSION_A)
    assert_true(ok is True, "an open session must queue")
    assert_true(state["pending_orders"]["AMZN"]["pending_session_close_utc"]
                == SESSION_A.isoformat(), repr(state["pending_orders"]["AMZN"]))
    rows = _events(journal_path, "PENDING_QUEUED")
    assert_true(len(rows) == 1, repr(rows))
    assert_true(rows[0]["pending_session_close_utc"] == SESSION_A.isoformat(),
                "PENDING_QUEUED must record the owning session")


def test_closed_market_cannot_acquire_the_next_sessions_identity():
    """B + D: the closed-market branch must refuse, not stamp next_close.

    Modelled on the real hazard: a Tuesday-after-close signal must not be
    handed Wednesday's session. The guard rejects on `not _sess_open` before
    the queue call, so `_sess_close` - which at that moment IS the next
    session's close - can never reach the pending record.
    """
    block = _queue_block()
    reject = block.index("_sess_close is None or not _sess_open")
    stamp = block.index("pending_session_close_utc=_sess_close.isoformat()")
    assert_true(reject < stamp,
                "the closed-market rejection must precede any stamping")
    assert_true("queue_skip_reason" in block[reject:stamp],
                "a closed session must set a deterministic skip reason")
    guarded = block[reject:stamp]
    assert_true("else:" in guarded,
                "stamping must sit in the else-branch of the open-session guard")


def test_clock_failure_at_queue_time_creates_no_pending():
    """C: unknown session must refuse to queue rather than stamp blank."""
    block = _queue_block()
    assert_true("_sess_close is None" in block,
                "an unknown session must be rejected at queue time")
    assert_true('pending_session_close_utc=""' not in block,
                "a blank session must never be fabricated at queue time")


def test_queue_refusal_submits_nothing():
    """E: the refusal path only skips queueing; it never reaches the broker."""
    block = _queue_block()
    reject = block.index("[ENTRY BLOCK]")
    stamp = block.index("queue_pending_paper_order(")
    refusal = block[reject:stamp]
    for banned in ("submit_alpaca_bracket_order", "authorized_submit",
                   "fill_pending_paper_order", "get_trading_client"):
        assert_true(banned not in refusal,
                    "the refusal path must not reach the broker: %s" % banned)


def test_closed_market_gate_still_precedes_the_session_gate():
    """The pre-existing RTH gate is untouched and still runs first."""
    src = _queue_source()
    rth = src.index('queue_skip_reason = "market closed (outside RTH)"')
    sess = src.index("A pending may be created ONLY inside an authoritatively")
    assert_true(rth < sess, "the existing market-closed gate must remain first")


# =========================================================================
# FORENSIC REVIEW 2 - the frozen session survives deletion of the pending
# =========================================================================
def test_journal_schema_carries_the_session_appended_last():
    fields = list(journal_mod._EXECUTION_JOURNAL_FIELDS)
    assert_true(fields[-1] == "pending_session_close_utc",
                "the new column must be appended LAST: %s" % fields[-3:])
    assert_true(fields.count("pending_session_close_utc") == 1,
                "exactly one such column")


def test_expiry_evidence_survives_the_deleted_pending(monkeypatch, tmp_path):
    """The whole point: the record is gone, the evidence is not."""
    _, state, journal_path = _queue(monkeypatch, tmp_path, session_close=SESSION_A)
    _fake_session(monkeypatch, SESSION_B, is_open=True)

    result = _drive(state)
    assert_true(result["status"] == "rejected_session_ended", repr(result))
    assert_true("AMZN" not in state["pending_orders"],
                "the pending record must be gone")

    queued = _events(journal_path, "PENDING_QUEUED")[0]
    expired = _events(journal_path, "PENDING_EXPIRED_SESSION_ENDED")[0]
    assert_true(queued["pending_session_close_utc"] == SESSION_A.isoformat(),
                "queued row must carry X")
    assert_true(expired["pending_session_close_utc"] == SESSION_A.isoformat(),
                "expiry row must carry the SAME X, not the observed Y")
    assert_true(SESSION_B.isoformat() in expired["reason_detail"],
                "the observed session Y must also be recorded")
    assert_true(expired["strategy_epoch_id"] == "A_PLUS_B_PAPER_V1",
                "the frozen epoch must survive too")
    assert_true(expired["strategy_epoch_config_identity"] == "c" * 64,
                "the frozen config identity must survive too")


def test_age_expiry_records_the_owning_session(monkeypatch, tmp_path):
    _, state, journal_path = _queue(monkeypatch, tmp_path,
                                    signal_time=ANCIENT_SIGNAL_TIME)
    _fake_session(monkeypatch, SESSION_A, is_open=True)
    result = _drive(state)
    assert_true(result["status"] == "rejected_pending_too_old", repr(result))
    row = _events(journal_path, "PENDING_EXPIRED_AGE")[0]
    assert_true(row["pending_session_close_utc"] == SESSION_A.isoformat(),
                "the age expiry must record the owning session")


def test_legacy_expiry_records_a_blank_session(monkeypatch, tmp_path):
    """Blank stays blank - never reconstructed from the observed session."""
    _, state, journal_path = _queue(monkeypatch, tmp_path, session_close=None)
    _fake_session(monkeypatch, SESSION_A, is_open=True)
    _drive(state)
    row = _events(journal_path, "PENDING_EXPIRED_LEGACY_NO_SESSION")[0]
    assert_true(row["pending_session_close_utc"] == "",
                "a legacy row must stay blank: %r" % row["pending_session_close_utc"])


def test_session_unknown_block_records_the_frozen_session(monkeypatch, tmp_path):
    _, state, journal_path = _queue(monkeypatch, tmp_path, session_close=SESSION_A)
    _fake_session(monkeypatch, None, raises=RuntimeError("broker down"))
    _drive(state)
    row = _events(journal_path, "PENDING_BLOCKED_SESSION_UNKNOWN")[0]
    assert_true(row["pending_session_close_utc"] == SESSION_A.isoformat(),
                "the block row must record which session was owed")


def test_no_historical_row_is_backfilled(monkeypatch, tmp_path):
    """Rows written before the column existed migrate blank and stay blank."""
    journal_path = _isolate(monkeypatch, tmp_path)
    old_fields = [f for f in journal_mod._EXECUTION_JOURNAL_FIELDS
                  if f != "pending_session_close_utc"]
    with open(journal_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(old_fields)
        w.writerow(["v%d" % i for i in range(len(old_fields))])

    journal_mod._migrate_execution_journal_if_needed(
        str(journal_path), journal_mod._EXECUTION_JOURNAL_FIELDS)

    rows = list(csv.reader(open(journal_path, newline="", encoding="utf-8")))
    assert_true(rows[0] == list(journal_mod._EXECUTION_JOURNAL_FIELDS),
                "header must migrate")
    assert_true(rows[1][:len(old_fields)] == ["v%d" % i for i in range(len(old_fields))],
                "existing cells must be untouched")
    assert_true(rows[1][-1] == "", "the historical row must be blank-padded")


# =========================================================================
# FORENSIC REVIEW 3 - terminal mutation ordering + persistence failure
# =========================================================================
def _fail_saves(monkeypatch):
    monkeypatch.setattr(paper_state, "save_paper_trade_state",
                        lambda *a, **k: False)


def test_expiry_is_not_claimed_when_the_state_save_fails(monkeypatch, tmp_path):
    """A terminal row must never claim an expiry the state does not reflect."""
    _, state, journal_path = _queue(monkeypatch, tmp_path, session_close=SESSION_A)
    _fake_session(monkeypatch, SESSION_B, is_open=True)
    _fail_saves(monkeypatch)

    result = _drive(state)
    assert_true(result["status"] == "expiry_persist_failed", repr(result))
    assert_true("AMZN" in state["pending_orders"],
                "the pending must be RESTORED when persistence fails")
    assert_true(_events(journal_path, "PENDING_EXPIRED_SESSION_ENDED") == [],
                "no successful expiry may be claimed")
    rows = _events(journal_path, "PENDING_EXPIRE_PERSIST_FAILED")
    assert_true(len(rows) == 1, "the failure must be recorded: %s" % rows)
    assert_true(rows[0]["reason"] == "paper_state_persist_failed", repr(rows[0]))
    assert_true("session_ended" in rows[0]["reason_detail"],
                "the attempted transition must be named")


def test_age_expiry_is_not_claimed_when_the_state_save_fails(monkeypatch, tmp_path):
    _, state, journal_path = _queue(monkeypatch, tmp_path,
                                    signal_time=ANCIENT_SIGNAL_TIME)
    _fake_session(monkeypatch, SESSION_A, is_open=True)
    _fail_saves(monkeypatch)

    result = _drive(state)
    assert_true(result["status"] == "expiry_persist_failed", repr(result))
    assert_true("AMZN" in state["pending_orders"], "the pending must be restored")
    assert_true(_events(journal_path, "PENDING_EXPIRED_AGE") == [],
                "no age expiry may be claimed")
    assert_true(len(_events(journal_path, "PENDING_EXPIRE_PERSIST_FAILED")) == 1,
                "the failure must be recorded once")


def test_legacy_expiry_is_not_claimed_when_the_state_save_fails(monkeypatch, tmp_path):
    _, state, journal_path = _queue(monkeypatch, tmp_path, session_close=None)
    _fake_session(monkeypatch, SESSION_A, is_open=True)
    _fail_saves(monkeypatch)

    result = _drive(state)
    assert_true(result["status"] == "expiry_persist_failed", repr(result))
    assert_true("AMZN" in state["pending_orders"], "the pending must be restored")
    assert_true(_events(journal_path, "PENDING_EXPIRED_LEGACY_NO_SESSION") == [],
                "no legacy expiry may be claimed")


def test_restored_pending_expires_properly_once_saves_recover(monkeypatch, tmp_path):
    """A restored pending is a real pending: the next run expires it correctly."""
    _, state, journal_path = _queue(monkeypatch, tmp_path, session_close=SESSION_A)
    _fake_session(monkeypatch, SESSION_B, is_open=True)

    saves = {"fail": True}
    real_save = paper_state.save_paper_trade_state
    monkeypatch.setattr(paper_state, "save_paper_trade_state",
                        lambda *a, **k: False if saves["fail"] else real_save(*a, **k))

    assert_true(_drive(state)["status"] == "expiry_persist_failed", "run 1")
    assert_true("AMZN" in state["pending_orders"], "retained after failed save")

    saves["fail"] = False
    assert_true(_drive(state)["status"] == "rejected_session_ended", "run 2")
    assert_true("AMZN" not in state["pending_orders"], "expired once saves work")
    assert_true(len(_events(journal_path, "PENDING_EXPIRED_SESSION_ENDED")) == 1,
                "exactly one successful expiry across both runs")


def test_state_is_persisted_before_the_terminal_row_is_written():
    """Static ordering proof: mutate -> persist -> journal."""
    src = (ROOT / "orchestration" / "entry_flow.py").read_text(encoding="utf-8")
    start = src.index("def _expire_pending(")
    block = src[start:start + 2600]
    pop = block.index('state["pending_orders"].pop(symbol)')
    save = block.index("save_paper_trade_state(state)")
    restore = block.index('state["pending_orders"][symbol] = removed')
    success = block.index("append_execution_journal(\n            event, symbol,")
    assert_true(pop < save, "the pending must be removed before persisting")
    assert_true(save < restore, "rollback must follow a failed save")
    assert_true(save < success, "the terminal row must follow a durable save")
    assert_true(restore < success,
                "the failure path must return before the success row")


def test_every_terminal_expiry_routes_through_the_safe_transition():
    """No expiry may bypass the mutate/persist/journal helper."""
    src = (ROOT / "orchestration" / "entry_flow.py").read_text(encoding="utf-8")
    for event in ("PENDING_EXPIRED_SESSION_ENDED", "PENDING_EXPIRED_AGE",
                  "PENDING_EXPIRED_LEGACY_NO_SESSION"):
        assert_true(src.count('"%s"' % event) == 1,
                    "%s must be emitted from exactly one place" % event)
        idx = src.index('"%s"' % event)
        assert_true("_expire_pending(" in src[max(0, idx - 400):idx + 400],
                    "%s must be emitted via the safe transition helper" % event)
