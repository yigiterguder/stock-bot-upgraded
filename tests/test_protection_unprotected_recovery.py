"""P0 safety tests: the UNPROTECTED branch must reach ONE verified terminal outcome.

Covers ``execution/protection.py``'s ``check_and_protect`` /
``resolve_unprotected_position`` and the ``execution/safety_latch.py`` runtime
latch that a CRITICAL_UNRESOLVED verdict engages.

The invariant under test: when the protection layer finishes an open UNPROTECTED
position, exactly one of the following is true, and each of the three was
VERIFIED against the broker rather than assumed:

  1. the position still exists AND stop coverage is sufficient
     (FULLY_PROTECTED / STOP_ONLY_PROTECTED),
  2. the position no longer exists (FLAT_VERIFIED),
  3. neither could be verified (CRITICAL_UNRESOLVED) - and then an explicit,
     persistent runtime safety latch blocks ALL subsequent new entries.

An UNKNOWN classification, a raised exception, a failed stop attach, or a failed
flatten must never be reported as a normal success.

Hermetic by construction:
  * every broker/journal call is served by the in-memory ``FakeBroker`` injected
    through ``broker=`` - no network, no Alpaca client, no credentials,
  * the execution journal is a Python list, so the real
    ``execution_journal_*.csv`` is never opened,
  * the safety latch always gets an explicit ``latch_path`` under ``tmp_path``,
    so the production ``runtime_safety_latch.json`` is never created,
  * no strategy / risk / config value is read or written.
``test_no_production_state_files_are_touched`` enforces the last three.

Run:  python tests/test_protection_unprotected_recovery.py   (standalone)
      pytest tests/test_protection_unprotected_recovery.py    (collected too)
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent      # repo root
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from execution import protection as prot          # noqa: E402
from execution import safety_latch                # noqa: E402

try:                                              # pytest is optional (standalone mode)
    import pytest
except ImportError:                               # pragma: no cover
    pytest = None


# ---------------------------------------------------------------------------
# fakes - no network, no SDK, no credentials, no files
# ---------------------------------------------------------------------------
class FakePosition:
    def __init__(self, side="long", qty="10", avg_entry_price="100.0",
                 current_price="100.0"):
        self.side = side
        self.qty = qty
        self.avg_entry_price = avg_entry_price
        self.current_price = current_price


class FakeOrder:
    def __init__(self, *, order_type="stop", status="new", side="sell", qty=0,
                 stop_price=None, limit_price=None, oid="o1", legs=None):
        self.order_type = order_type
        self.status = status
        self.side = side
        self.qty = qty
        self.stop_price = stop_price
        self.limit_price = limit_price
        self.id = oid
        self.legs = legs or []


def stop_order(qty, *, status="new", sp=95.0, oid="stop-1"):
    return FakeOrder(order_type="stop", status=status, qty=qty, stop_price=sp, oid=oid)


def limit_order(qty, *, status="new", lp=110.0, oid="tp-1"):
    return FakeOrder(order_type="limit", status=status, qty=qty, limit_price=lp, oid=oid)


class FakeBroker:
    """In-memory broker + journal double implementing protection's port names.

    Only the names ``execution.protection._op`` looks up are provided; anything
    else would fall back to the real delegators, which is exactly what we do NOT
    want a test to reach. Every call is recorded so a test can assert on what
    was (and was not) submitted.
    """

    ATR_PERIOD = 14

    def __init__(self, position=None, orders=None, *,
                 stop_submit_returns="sl-order-1",
                 stop_submit_raises=None,
                 orders_after_stop=None,
                 flatten_returns=None,
                 flatten_raises=None,
                 flatten_clears_position=True,
                 position_read_raises=None,
                 orders_read_raises=None):
        self.position = position
        self.orders = list(orders or [])
        self.stop_submit_returns = stop_submit_returns
        self.stop_submit_raises = stop_submit_raises
        self.orders_after_stop = orders_after_stop
        self.flatten_returns = (
            {"status": "submitted", "order_id": "flat-1"}
            if flatten_returns is None else flatten_returns
        )
        self.flatten_raises = flatten_raises
        self.flatten_clears_position = flatten_clears_position
        self.position_read_raises = position_read_raises
        self.orders_read_raises = orders_read_raises

        self.calls = []            # every port call, in order
        self.stop_submits = []     # (symbol, sl_price)
        self.flatten_calls = []    # symbol
        self.journal = []          # (event_type, symbol, fields)
        self.entry_orders = []     # MUST stay empty: recovery opens no risk

    # ---- broker reads ----
    def get_open_position(self, symbol):
        self.calls.append(("get_open_position", symbol))
        if self.position_read_raises is not None:
            raise self.position_read_raises
        return self.position

    def get_orders_for_protection(self, symbol):
        self.calls.append(("get_orders_for_protection", symbol))
        if self.orders_read_raises is not None:
            raise self.orders_read_raises
        return list(self.orders)

    # ---- ATR-derived stop recovery inputs (the REAL
    # recover_unprotected_position runs on top of these) ----
    def fetch_candles(self, symbol):
        self.calls.append(("fetch_candles", symbol))
        return [{"high": 101.0, "low": 99.0, "close": 100.0} for _ in range(30)]

    def calculate_atr_series(self, candles, period):
        self.calls.append(("calculate_atr_series", period))
        return [1.0] * len(candles)

    def _compute_sl_tp(self, direction, entry, atr):
        self.calls.append(("_compute_sl_tp", direction))
        if direction == "BUY":
            return entry - 2 * atr, entry + 4 * atr
        return entry + 2 * atr, entry - 4 * atr

    def submit_stop_loss_order(self, symbol, position, sl_price, **kwargs):
        self.calls.append(("submit_stop_loss_order", symbol))
        self.stop_submits.append((symbol, sl_price))
        if self.stop_submit_raises is not None:
            raise self.stop_submit_raises
        if self.orders_after_stop is not None:
            self.orders = list(self.orders_after_stop)
        return self.stop_submit_returns

    # ---- flatten ----
    def flatten_position_for_symbol(self, symbol):
        self.calls.append(("flatten_position_for_symbol", symbol))
        self.flatten_calls.append(symbol)
        if self.flatten_raises is not None:
            raise self.flatten_raises
        if self.flatten_clears_position:
            self.position = None
            self.orders = []
        return self.flatten_returns

    # ---- journal (a list, never the real CSV) ----
    def append_execution_journal(self, event_type, symbol, **fields):
        self.journal.append((event_type, symbol, fields))

    # ---- NEW-ENTRY primitive: recovery must never reach it ----
    def submit_alpaca_bracket_order(self, *args, **kwargs):  # pragma: no cover
        self.entry_orders.append((args, kwargs))
        raise AssertionError("recovery must never submit a new entry order")

    # ---- assertions helpers ----
    def event_types(self):
        return [event for event, _symbol, _fields in self.journal]

    def call_count(self, name):
        return sum(1 for c in self.calls if c[0] == name)


def _latch(tmp_path):
    """A latch file path scoped to this test only."""
    return str(Path(tmp_path) / "runtime_safety_latch.json")


def _run(symbol, broker, tmp_path, *, position=None, orders=None,
         recovered_set=None):
    """Drive the real entry point, check_and_protect, with the fake broker."""
    pos = broker.position if position is None else position
    return prot.check_and_protect(
        symbol,
        pos,
        [] if orders is None else orders,
        set() if recovered_set is None else recovered_set,
        broker=broker,
        latch_path=_latch(tmp_path),
    )


def _resolve(symbol, broker, tmp_path, *, position=None, orders=None,
             recovered_set=None):
    """Drive resolve_unprotected_position directly (returns the outcome dict)."""
    pos = broker.position if position is None else position
    return prot.resolve_unprotected_position(
        symbol,
        pos,
        [] if orders is None else orders,
        direction="BUY",
        position_qty=10.0,
        recovered_set=recovered_set,
        broker=broker,
        latch_path=_latch(tmp_path),
    )


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


if pytest is not None:
    @pytest.fixture(autouse=True)
    def _isolate_runtime_state(monkeypatch, tmp_path):
        """Redirect the runtime state dir (safety latch + broker lock files)
        into tmp_path so nothing is ever created under the real one."""
        monkeypatch.setenv("STOCK_BOT_STATE_DIR", str(tmp_path / "runtime"))
        import state.journal as _journal
        monkeypatch.setattr(_journal, "EXECUTION_LOG_FILE",
                            str(tmp_path / "execution_journal_test.csv"))

    @pytest.fixture(autouse=True)
    def _no_sleep(monkeypatch):
        """Bounded-retry polling is tested for its LOGIC, not its wall clock.

        Function-scoped monkeypatch, so it is restored after every test and is
        safe under pytest-xdist (one worker process per test stream).
        """
        monkeypatch.setattr(time, "sleep", lambda *_a, **_k: None)

    @pytest.fixture(autouse=True)
    def _isolate_latch(tmp_path):
        """Drop this test's in-process latch mirror so nothing leaks between tests."""
        yield
        safety_latch._ENGAGED_BY_PATH.pop(
            os.path.abspath(_latch(tmp_path)), None
        )


# ===========================================================================
# 1. stop attaches, broker verifies coverage -> protected, NO flatten
# ===========================================================================
def test_stop_attaches_and_broker_verifies_protection_no_flatten(tmp_path):
    broker = FakeBroker(
        FakePosition(qty="10"),
        orders=[],
        stop_submit_returns="sl-order-1",
        orders_after_stop=[stop_order(10)],
    )

    pos, orders = _run("AAPL", broker, tmp_path)

    assert_true(broker.stop_submits, "the ATR-derived stop recovery must run")
    assert_true(broker.flatten_calls == [],
                f"a verified-protected position must NOT be flattened: {broker.flatten_calls}")
    assert_true("SAFETY_RECOVERY_OK" in broker.event_types(),
                f"terminal verdict must be journaled: {broker.event_types()}")
    assert_true(pos is not None and len(orders) == 1,
                "the refreshed broker view must be returned")
    assert_true(not safety_latch.is_engaged(path=_latch(tmp_path)),
                "a protected outcome must not latch new entries")

    result = _resolve("AAPL", FakeBroker(
        FakePosition(qty="10"), orders=[], orders_after_stop=[stop_order(10)],
    ), tmp_path)
    assert_true(result["outcome"] == prot.OUTCOME_STOP_ONLY_PROTECTED,
                f"expected STOP_ONLY_PROTECTED, got {result['outcome']}")
    assert_true(result["flatten_called"] is False, "flatten must not be called")


def test_broker_verified_bracket_counts_as_protected(tmp_path):
    """A stop that only becomes visible AFTER a failed submit is real protection.

    This is the documented broker eventual-consistency false negative
    (SAFETY_RECOVERY_AUDIT.md events 11-12): the bracket child stop was already
    pending, so the compensating submit was rejected. The verdict is decided by
    the broker re-query, so the healthy position is NOT flattened.
    """
    broker = FakeBroker(
        FakePosition(qty="10"),
        orders=[],
        stop_submit_returns=False,                     # duplicate stop rejected
        orders_after_stop=[stop_order(10), limit_order(10)],
    )

    result = _resolve("AMZN", broker, tmp_path)

    assert_true(result["attach_status"] == "failed",
                f"submit returned False -> attach failed, got {result['attach_status']}")
    assert_true(result["outcome"] == prot.OUTCOME_FULLY_PROTECTED,
                f"broker-verified bracket must be FULLY_PROTECTED, got {result['outcome']}")
    assert_true(broker.flatten_calls == [],
                "a broker-verified protected position must never be flattened")


# ===========================================================================
# 2. stop submit returns False -> flatten -> broker verifies position is gone
# ===========================================================================
def test_stop_submit_false_then_flatten_verified_flat(tmp_path):
    broker = FakeBroker(
        FakePosition(qty="10"),
        orders=[],
        stop_submit_returns=False,        # broker rejected the stop
        orders_after_stop=[],             # still no protection visible
        flatten_clears_position=True,     # flatten really closes it
    )

    pos, orders = _run("AAPL", broker, tmp_path)

    assert_true(broker.flatten_calls == ["AAPL"],
                f"unverifiable protection must flatten exactly once: {broker.flatten_calls}")
    assert_true(prot.OUTCOME_FLAT_VERIFIED in broker.event_types(),
                f"FLAT_VERIFIED must be journaled: {broker.event_types()}")
    assert_true(pos is None and orders == [], "a flat position must be returned as flat")
    assert_true(not safety_latch.is_engaged(path=_latch(tmp_path)),
                "a verified flat position is resolved; it must not latch")


def test_recover_unprotected_position_maps_false_submit_to_failed(tmp_path):
    """The real recovery helper, driven end-to-end on the injected broker."""
    broker = FakeBroker(FakePosition(qty="10"), stop_submit_returns=False)
    status, order_id = prot.recover_unprotected_position(
        "AAPL", broker.position, broker=broker
    )
    assert_true(status == "failed", f"a False submit must be 'failed', got {status}")
    assert_true(order_id is None, f"no order id on failure, got {order_id}")
    assert_true(broker.stop_submits, "the stop submit must have been attempted")


# ===========================================================================
# 3. stop submit raises -> flatten succeeds
# ===========================================================================
def test_stop_submit_raises_then_flatten_verified_flat(tmp_path):
    broker = FakeBroker(
        FakePosition(qty="10"),
        orders=[],
        stop_submit_raises=RuntimeError("alpaca 403 insufficient qty"),
        flatten_clears_position=True,
    )

    result = _resolve("TSLA", broker, tmp_path)

    assert_true(result["attach_status"] == "exception:RuntimeError",
                f"a raising submit must be recorded, got {result['attach_status']}")
    assert_true(result["outcome"] == prot.OUTCOME_FLAT_VERIFIED,
                f"expected FLAT_VERIFIED, got {result['outcome']}")
    assert_true(broker.flatten_calls == ["TSLA"], "flatten must run after the exception")
    assert_true(not safety_latch.is_engaged(path=_latch(tmp_path)),
                "a verified flat position must not latch")


# ===========================================================================
# 4. a stop appears but covers fewer shares than the position -> flatten
# ===========================================================================
def test_partial_stop_coverage_takes_the_flatten_path(tmp_path):
    broker = FakeBroker(
        FakePosition(qty="10"),
        orders=[],
        stop_submit_returns="sl-order-1",      # submit "succeeded"...
        orders_after_stop=[stop_order(4)],     # ...but only covers 4 of 10
        flatten_clears_position=True,
    )

    result = _resolve("MSFT", broker, tmp_path)

    assert_true(result["attach_status"] == "stop_only_attached",
                "the submit itself reported success")
    assert_true(broker.flatten_calls == ["MSFT"],
                f"short stop coverage must still flatten: {broker.flatten_calls}")
    assert_true(result["outcome"] == prot.OUTCOME_FLAT_VERIFIED,
                f"expected FLAT_VERIFIED, got {result['outcome']}")


# ===========================================================================
# 5. flatten submission fails -> CRITICAL_UNRESOLVED
# ===========================================================================
def test_flatten_submit_failure_is_critical_unresolved(tmp_path):
    broker = FakeBroker(
        FakePosition(qty="10"),
        orders=[],
        stop_submit_returns=False,
        flatten_returns={"status": "submit_failed"},
        flatten_clears_position=False,          # position survives
    )

    result = _resolve("GOOGL", broker, tmp_path)

    assert_true(result["outcome"] == prot.OUTCOME_CRITICAL_UNRESOLVED,
                f"expected CRITICAL_UNRESOLVED, got {result['outcome']}")
    assert_true(result["flatten_status"] == "submit_failed",
                f"flatten status must be recorded, got {result['flatten_status']}")
    assert_true(result["latched"] is True, "CRITICAL_UNRESOLVED must engage the latch")
    assert_true(safety_latch.is_engaged(path=_latch(tmp_path)),
                "the latch must be readable after engaging")
    assert_true(prot.OUTCOME_CRITICAL_UNRESOLVED in broker.event_types(),
                f"the terminal verdict must be journaled: {broker.event_types()}")


def test_flatten_raising_is_critical_unresolved(tmp_path):
    broker = FakeBroker(
        FakePosition(qty="10"),
        orders=[],
        stop_submit_returns=False,
        flatten_raises=RuntimeError("connection reset"),
        flatten_clears_position=False,
    )

    result = _resolve("META", broker, tmp_path)

    assert_true(result["outcome"] == prot.OUTCOME_CRITICAL_UNRESOLVED,
                f"a raising flatten must be CRITICAL_UNRESOLVED, got {result['outcome']}")
    assert_true(result["flatten_status"] == "exception:RuntimeError",
                f"the exception must be recorded, got {result['flatten_status']}")
    assert_true(safety_latch.is_engaged(path=_latch(tmp_path)), "latch must be engaged")


# ===========================================================================
# 6. flatten reports success but the broker still returns the position
# ===========================================================================
def test_flatten_reports_success_but_position_remains_is_critical(tmp_path):
    broker = FakeBroker(
        FakePosition(qty="10"),
        orders=[],
        stop_submit_returns=False,
        flatten_returns={"status": "submitted", "order_id": "flat-1"},
        flatten_clears_position=False,          # broker still shows the position
    )

    result = _resolve("NVDA", broker, tmp_path)

    assert_true(result["flatten_status"] == "submitted",
                "the flatten submit itself reported success")
    assert_true(result["outcome"] == prot.OUTCOME_CRITICAL_UNRESOLVED,
                f"an unverified flatten must NOT count as success, got {result['outcome']}")
    assert_true(result["flatten_verify_attempts"] >= 1,
                "the position must be re-queried after the flatten")
    assert_true(safety_latch.is_engaged(path=_latch(tmp_path)), "latch must be engaged")


# ===========================================================================
# 7. broker verification raises repeatedly -> CRITICAL_UNRESOLVED
# ===========================================================================
def test_broker_verification_raises_repeatedly_is_critical(tmp_path):
    broker = FakeBroker(
        FakePosition(qty="10"),
        orders=[],
        stop_submit_returns="sl-order-1",
        position_read_raises=ConnectionError("broker unreachable"),
        orders_read_raises=ConnectionError("broker unreachable"),
    )

    result = _resolve("AAPL", broker, tmp_path)

    assert_true(result["outcome"] == prot.OUTCOME_CRITICAL_UNRESOLVED,
                f"an unreadable broker must be CRITICAL_UNRESOLVED, got {result['outcome']}")
    assert_true(result["verify_attempts"] == 3,
                f"verification must use its bounded retries, got {result['verify_attempts']}")
    assert_true(result["flatten_verify_attempts"] == 3,
                f"post-flatten verification must retry too, got {result['flatten_verify_attempts']}")
    # REPLACES the pre-follow-up assertion `flatten_calls == ["AAPL"]`.
    # That assertion is logically incompatible with the in-lock flatten
    # reconciliation: when the broker cannot be read we can neither confirm the
    # position nor rule out an equivalent close already working, so submitting a
    # blind close would risk double-closing a position another process is
    # already closing. The safety-relevant property is unchanged and is asserted
    # below - the run still ends CRITICAL_UNRESOLVED with the latch engaged.
    assert_true(broker.flatten_calls == [],
                f"an unreadable broker must NOT get a blind flatten: {broker.flatten_calls}")
    assert_true(result["flatten_status"].startswith("reconcile_failed"),
                f"the reconciliation failure must be recorded: {result['flatten_status']}")
    assert_true(safety_latch.is_engaged(path=_latch(tmp_path)), "latch must be engaged")


def test_unknown_classification_never_reports_success(tmp_path):
    """Position readable, ORDERS unreadable -> coverage unknown -> never 'protected'."""
    broker = FakeBroker(
        FakePosition(qty="10"),
        orders=[],
        stop_submit_returns="sl-order-1",
        orders_read_raises=TimeoutError("orders endpoint timeout"),
        flatten_clears_position=False,
    )

    result = _resolve("AAPL", broker, tmp_path)

    assert_true(result["outcome"] not in prot.PROTECTED_STATES,
                f"unknown coverage must never read as protected, got {result['outcome']}")
    assert_true(result["outcome"] == prot.OUTCOME_CRITICAL_UNRESOLVED,
                f"expected CRITICAL_UNRESOLVED, got {result['outcome']}")


# ===========================================================================
# 8. the position is already absent during verification -> FLAT_VERIFIED
# ===========================================================================
def test_position_already_absent_is_flat_verified(tmp_path):
    stale_position = FakePosition(qty="10")
    broker = FakeBroker(
        position=None,                 # broker: nothing there anymore
        orders=[],
        stop_submit_returns=False,
    )

    result = _resolve("AAPL", broker, tmp_path, position=stale_position)

    assert_true(result["outcome"] == prot.OUTCOME_FLAT_VERIFIED,
                f"expected FLAT_VERIFIED, got {result['outcome']}")
    assert_true(broker.flatten_calls == [],
                f"nothing to flatten when the position is already gone: {broker.flatten_calls}")
    assert_true(prot.OUTCOME_FLAT_VERIFIED in broker.event_types(),
                f"FLAT_VERIFIED must be journaled: {broker.event_types()}")
    assert_true(not safety_latch.is_engaged(path=_latch(tmp_path)),
                "a verified-flat position must not latch")


# ===========================================================================
# 9. same symbol twice in one run -> no duplicate recovery / flatten order
# ===========================================================================
def test_same_symbol_twice_in_one_run_submits_no_duplicate_orders(tmp_path):
    broker = FakeBroker(
        FakePosition(qty="10"),
        orders=[],
        stop_submit_returns=False,
        flatten_returns={"status": "submit_failed"},
        flatten_clears_position=False,   # stays unresolved so nothing "resets"
    )
    recovered = set()

    _run("AAPL", broker, tmp_path, recovered_set=recovered)
    first_stops = len(broker.stop_submits)
    first_flattens = len(broker.flatten_calls)

    _run("AAPL", broker, tmp_path, recovered_set=recovered)

    assert_true(first_stops == 1 and len(broker.stop_submits) == 1,
                f"one recovery order per symbol per run, got {broker.stop_submits}")
    assert_true(first_flattens == 1 and len(broker.flatten_calls) == 1,
                f"one flatten per symbol per run, got {broker.flatten_calls}")
    assert_true(broker.entry_orders == [],
                "recovery must never submit a new entry order")

    # The resolver carries its own guard too, so a direct second call (e.g. the
    # post-fill verification path) cannot double-submit either.
    broker2 = FakeBroker(
        FakePosition(qty="10"), orders=[], stop_submit_returns=False,
        flatten_returns={"status": "submit_failed"}, flatten_clears_position=False,
    )
    shared = set()
    _resolve("AAPL", broker2, tmp_path, recovered_set=shared)
    _resolve("AAPL", broker2, tmp_path, recovered_set=shared)
    assert_true(len(broker2.stop_submits) == 1,
                f"resolver guard must block a duplicate recovery: {broker2.stop_submits}")
    assert_true(len(broker2.flatten_calls) == 1,
                f"resolver guard must block a duplicate flatten: {broker2.flatten_calls}")


# ===========================================================================
# 10. CRITICAL_UNRESOLVED blocks every subsequent new-entry permission check
# ===========================================================================
def test_critical_unresolved_blocks_all_subsequent_new_entry_checks(tmp_path):
    import stock_bot_1h as bot

    latch_path = _latch(tmp_path)

    allowed_before, reasons_before = bot.live_entries_allowed(latch_path=latch_path)
    assert_true(allowed_before is True and reasons_before == [],
                f"entries must be allowed before the latch: {reasons_before}")

    broker = FakeBroker(
        FakePosition(qty="10"),
        orders=[],
        stop_submit_returns=False,
        flatten_returns={"status": "submit_failed"},
        flatten_clears_position=False,
    )
    result = _resolve("AAPL", broker, tmp_path)
    assert_true(result["outcome"] == prot.OUTCOME_CRITICAL_UNRESOLVED,
                f"scenario must produce CRITICAL_UNRESOLVED, got {result['outcome']}")

    for attempt in (1, 2, 3):
        allowed, reasons = bot.live_entries_allowed(latch_path=latch_path)
        assert_true(allowed is False,
                    f"new entries must stay blocked (attempt {attempt})")
        assert_true(any("latch" in r.lower() for r in reasons),
                    f"the block reason must name the latch: {reasons}")

    # A fresh process (no in-process mirror) must still be blocked by the file.
    safety_latch._ENGAGED_BY_PATH.pop(os.path.abspath(latch_path), None)
    assert_true(os.path.exists(latch_path), "the latch must have been persisted")
    allowed, reasons = bot.live_entries_allowed(latch_path=latch_path)
    assert_true(allowed is False,
                "the persisted latch must block a fresh process too")

    # Phase 1: there is NO supported clear. operator_ack is not authorization.
    for ack in (False, True):
        outcome = safety_latch.clear(path=latch_path, operator_ack=ack)
        assert_true(outcome["cleared"] is False,
                    f"clear(operator_ack={ack}) must refuse: {outcome}")
        assert_true(outcome["status"] == safety_latch.CLEAR_UNAVAILABLE,
                    f"unexpected clear status: {outcome}")
    assert_true(bot.live_entries_allowed(latch_path=latch_path)[0] is False,
                "the latch must stay engaged after every refused clear")


def test_unreadable_latch_file_fails_closed(tmp_path):
    latch_path = _latch(tmp_path)
    Path(latch_path).write_text("{not valid json", encoding="utf-8")
    safety_latch._ENGAGED_BY_PATH.pop(os.path.abspath(latch_path), None)

    assert_true(safety_latch.is_engaged(path=latch_path),
                "an unreadable latch file must count as ENGAGED (fail closed)")
    reasons = safety_latch.entry_block_reasons(path=latch_path)
    assert_true(reasons and safety_latch.REASON_FILE_UNREADABLE in reasons[0],
                f"the reason must name the unreadable file: {reasons}")


def test_every_outcome_is_terminal_and_journaled(tmp_path):
    """No scenario may end outside the closed set of terminal outcomes."""
    scenarios = {
        "protected": FakeBroker(FakePosition(qty="10"), orders=[],
                                orders_after_stop=[stop_order(10)]),
        "flat": FakeBroker(FakePosition(qty="10"), orders=[],
                           stop_submit_returns=False, flatten_clears_position=True),
        "critical": FakeBroker(FakePosition(qty="10"), orders=[],
                               stop_submit_returns=False,
                               flatten_returns={"status": "submit_failed"},
                               flatten_clears_position=False),
        "unreadable": FakeBroker(FakePosition(qty="10"), orders=[],
                                 position_read_raises=IOError("down")),
    }
    for name, broker in scenarios.items():
        result = _resolve("AAPL", broker, tmp_path)
        assert_true(result["outcome"] in prot.TERMINAL_OUTCOMES,
                    f"{name}: non-terminal outcome {result['outcome']!r}")
        assert_true(broker.journal,
                    f"{name}: every recovery must be journaled")
        assert_true("SAFETY_RECOVERY_ATTEMPT" in broker.event_types(),
                    f"{name}: the recovery action must be journaled")
        if result["outcome"] == prot.OUTCOME_CRITICAL_UNRESOLVED:
            assert_true(result["latched"] is True,
                        f"{name}: CRITICAL_UNRESOLVED must latch")
        # Phase 1 has no clear operation, so reset the test fixture directly:
        # drop the in-process mirror and remove the tmp_path latch file.
        safety_latch._ENGAGED_BY_PATH.pop(os.path.abspath(_latch(tmp_path)), None)
        if os.path.exists(_latch(tmp_path)):
            os.remove(_latch(tmp_path))


# ===========================================================================
# hermeticity guard: no production state file may be touched by these tests
# ===========================================================================
def test_no_production_state_files_are_touched(tmp_path):
    watched = [
        ROOT / safety_latch.LATCH_FILENAME,
        ROOT / "execution_journal_stock_1h_v1.csv",
        ROOT / "paper_trade_state_stock_1h.json",
        ROOT / "closed_trades.csv",
        ROOT / "strategy_config.json",
    ]
    before = {
        p: (p.exists(), p.stat().st_mtime_ns if p.exists() else None) for p in watched
    }

    broker = FakeBroker(
        FakePosition(qty="10"), orders=[], stop_submit_returns=False,
        flatten_returns={"status": "submit_failed"}, flatten_clears_position=False,
    )
    _resolve("AAPL", broker, tmp_path)

    for p in watched:
        existed, mtime = before[p]
        assert_true(p.exists() == existed,
                    f"{p.name}: existence changed (production state touched)")
        if existed:
            assert_true(p.stat().st_mtime_ns == mtime,
                        f"{p.name}: modified by a test (production state touched)")
    assert_true(not safety_latch.is_engaged(),
                "the PRODUCTION latch must never be engaged by a test")


# ---------------------------------------------------------------------------
# standalone runner (mirrors the repo's verify_*.py convention)
# ---------------------------------------------------------------------------
def _run_standalone():
    import shutil
    import tempfile

    tests = [
        (name, fn) for name, fn in sorted(globals().items())
        if name.startswith("test_") and callable(fn)
    ]
    failures = []
    real_sleep = time.sleep
    time.sleep = lambda *_a, **_k: None
    try:
        for name, fn in tests:
            workdir = Path(tempfile.mkdtemp(prefix="prot_p0_"))
            os.environ["STOCK_BOT_STATE_DIR"] = str(workdir / "runtime")
            try:
                fn(workdir)
                print(f"[PASS] {name}")
            except Exception as e:
                failures.append(name)
                print(f"[FAIL] {name}: {type(e).__name__}: {e}")
            finally:
                safety_latch._ENGAGED_BY_PATH.pop(
                    os.path.abspath(_latch(workdir)), None
                )
                shutil.rmtree(workdir, ignore_errors=True)
    finally:
        time.sleep = real_sleep

    print(f"\n=== UNPROTECTED-branch P0 safety tests: {len(tests) - len(failures)}"
          f"/{len(tests)} passed ===")
    print("RESULT:", "ALL PASS" if not failures else f"FAILURES: {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(_run_standalone())
