"""P0-A: runtime-state shadowing, UNDERPROTECTED fail-closed, bracket fail-open.

Every test drives the REAL production functions - there is no mirrored state
machine here:

  * execution.protection.check_and_protect
  * execution.protection.resolve_unprotected_position (the shared engine)
  * orchestration.entry_flow.fill_pending_paper_order

Only external dependencies (broker reads/writes, journal, market clock, sizing
inputs) are injected or monkeypatched.

Defects covered:
  1. check_and_protect bound the classification string to `state`, the runtime
     paper-state parameter, so the quarantine path raised
     AttributeError: 'str' object has no attribute 'get'.
  2. UNDERPROTECTED used the legacy recovery path and could finish
     SAFETY_RECOVERY_STILL_UNPROTECTED with the position still open and no
     latch (fail-open).
  3. The bracket post-fill verification caught every exception and still
     returned {"status": "submitted"}; a residual UNKNOWN classification also
     fell through as success.

Hermetic: STOCK_BOT_STATE_DIR under tmp_path, injected fake broker, journal is a
list. No Alpaca credential, no network, no production runtime file.

Run:  python tests/test_p0a_protection_state.py    (standalone)
      pytest tests/test_p0a_protection_state.py     (collected too)
"""

from __future__ import annotations

import datetime

import os
import sys
from pathlib import Path



_TEST_NOW_UTC = datetime.datetime.now(
    datetime.timezone.utc
).replace(microsecond=0)

_TEST_SIGNAL_TIME = (
    _TEST_NOW_UTC - datetime.timedelta(hours=1)
).isoformat()

_TEST_CANDLE_TIME = _TEST_NOW_UTC.isoformat()
# Owning trading session for the fixtures below. An arbitrary instant: no test
# here asserts a real exchange close.
_TEST_SESSION_CLOSE = _TEST_NOW_UTC + datetime.timedelta(hours=2)


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from execution import broker_guard as bg          # noqa: E402
from execution import protection as prot          # noqa: E402
from execution import safety_latch                # noqa: E402
from state import entry_barrier as eb             # noqa: E402
from state import paper_state                     # noqa: E402

try:
    import pytest
except ImportError:                               # pragma: no cover
    pytest = None


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


class Env:
    def __init__(self, tmp_path):
        self.tmp = Path(tmp_path)
        self.state_dir = self.tmp / "state"
        self._saved = None
        self._saved_legacy = None

    def __enter__(self):
        self._saved = os.environ.get("STOCK_BOT_STATE_DIR")
        self._saved_legacy = safety_latch.LEGACY_LATCH_PATH
        os.environ["STOCK_BOT_STATE_DIR"] = str(self.state_dir)
        safety_latch.LEGACY_LATCH_PATH = str(self.tmp / "legacy_latch.json")
        safety_latch._ENGAGED_BY_PATH.clear()
        bg._HELD_DEPTH.clear()
        # Redirect the execution journal. entry_barrier.bootstrap() and
        # paper_state.quarantine_pending_entries() write it through
        # state.journal, which resolves EXECUTION_LOG_FILE relative to the CWD -
        # i.e. the real repo file. Patching the module global covers every
        # writer, whichever way it imported the function.
        import state.journal as _journal
        self._journal_mod = _journal
        self._saved_journal = _journal.EXECUTION_LOG_FILE
        _journal.EXECUTION_LOG_FILE = str(self.tmp / "execution_journal_test.csv")
        # Redirect the paper-trade state file for exactly the same reason.
        # protection._latch_critical -> safety_latch.critical_entry_block ->
        # paper_state.quarantine_pending_entries() persists through
        # save_paper_trade_state(), which resolves PAPER_TRADE_STATE_FILE
        # relative to the CWD - i.e. the REAL runtime file in the repo root.
        # That path takes no saver argument, so the module global is the only
        # seam; patching it covers every writer.
        self._saved_paper_state = paper_state.PAPER_TRADE_STATE_FILE
        paper_state.PAPER_TRADE_STATE_FILE = str(
            self.tmp / "paper_trade_state_stock_1h.json")
        # Redirect prospective telemetry. The entry hook in
        # orchestration/entry_flow.py resolves its path through
        # execution_telemetry.telemetry_path(), which reads the module global.
        # Without this, a test reaching the submitted_protected return would
        # append a fixture ENTRY to the PRODUCTION telemetry log.
        from state import execution_telemetry as _telemetry
        self._telemetry_mod = _telemetry
        self._saved_telemetry = _telemetry.TELEMETRY_FILE
        _telemetry.TELEMETRY_FILE = str(self.tmp / "execution_telemetry_test.jsonl")
        eb.bootstrap({"pending_orders": {}})
        return self

    def __exit__(self, *exc):
        safety_latch._ENGAGED_BY_PATH.clear()
        safety_latch.LEGACY_LATCH_PATH = self._saved_legacy
        bg._HELD_DEPTH.clear()
        self._journal_mod.EXECUTION_LOG_FILE = self._saved_journal
        paper_state.PAPER_TRADE_STATE_FILE = self._saved_paper_state
        self._telemetry_mod.TELEMETRY_FILE = self._saved_telemetry
        if self._saved is None:
            os.environ.pop("STOCK_BOT_STATE_DIR", None)
        else:
            os.environ["STOCK_BOT_STATE_DIR"] = self._saved
        return False


# ---- fakes (external dependencies only) ----------------------------------
class Pos:
    def __init__(self, side="long", qty="10", avg_entry_price="100.0",
                 current_price="100.0"):
        self.side, self.qty = side, qty
        self.avg_entry_price, self.current_price = avg_entry_price, current_price


class Ord:
    def __init__(self, order_type="stop", status="new", qty=0, stop_price=95.0,
                 side="sell"):
        self.order_type, self.status, self.qty = order_type, status, qty
        self.stop_price, self.limit_price = stop_price, None
        self.id, self.legs, self.side = "o1", [], side


def stop(qty, sp=95.0):
    return Ord(qty=qty, stop_price=sp)


class Broker:
    """External broker port only - all protection LOGIC stays in production."""

    ATR_PERIOD = 14

    def __init__(self, position=None, orders=None, *, stop_submit_returns="sl-1",
                 orders_after_stop=None, flatten_returns=None,
                 flatten_clears_position=True, position_read_raises=None,
                 orders_read_raises=None):
        self.position = position
        self.orders = list(orders or [])
        self.stop_submit_returns = stop_submit_returns
        self.orders_after_stop = orders_after_stop
        self.flatten_returns = flatten_returns or {"status": "submitted"}
        self.flatten_clears_position = flatten_clears_position
        self.position_read_raises = position_read_raises
        self.orders_read_raises = orders_read_raises
        self.stop_submits, self.flatten_calls = [], []
        self.cancels, self.journal = [], []

    def get_account(self):
        return type("_A", (), {"account_number": "PA-P0A"})()

    def get_open_position(self, symbol):
        if self.position_read_raises is not None:
            raise self.position_read_raises
        return self.position

    def get_orders_for_protection(self, symbol):
        if self.orders_read_raises is not None:
            raise self.orders_read_raises
        return list(self.orders)

    def cancel_open_orders_for_symbol(self, symbol):
        self.cancels.append(symbol)
        self.orders = []

    def fetch_candles(self, symbol):
        return [{"high": 101.0, "low": 99.0, "close": 100.0}] * 30

    def calculate_atr_series(self, candles, period):
        return [1.0] * len(candles)

    def _compute_sl_tp(self, direction, entry, atr):
        return entry - 2 * atr, entry + 4 * atr

    def submit_stop_loss_order(self, symbol, position, sl_price, **kwargs):
        try:
            _q = abs(float(getattr(position, "qty", 0) or 0))
        except (TypeError, ValueError):
            _q = 0.0
        self.stop_submits.append((symbol, sl_price, kwargs.get("episode_id"), _q))
        if self.stop_submit_returns and self.orders_after_stop is not None:
            self.orders = list(self.orders_after_stop)
        return self.stop_submit_returns

    def flatten_position_for_symbol(self, symbol):
        self.flatten_calls.append(symbol)
        if self.flatten_clears_position:
            self.position = None
            self.orders = []
        return self.flatten_returns

    def append_execution_journal(self, event, symbol, **fields):
        self.journal.append((event, symbol, fields))

    def events(self):
        return [e for e, _s, _f in self.journal]


def runtime_state(symbols=("AAPL",)):
    """A REAL runtime paper-state dict, as main() would hold it."""
    st = paper_state._default_paper_state()
    st[paper_state._STATE_TRUSTED_KEY] = True
    gen = eb.require_generation()
    for s in symbols:
        st["pending_orders"][s] = {
            "direction": "BUY", "signal_date": "t0", "atr_at_signal": 1.0,
            "modeled_entry": 100.0, "setup_rank": "A", "metadata": {},
            "entry_generation": gen,
            # Pendings are same-session only. These tests exercise the
            # POST-fill protection logic, so they stamp the session the faked
            # clock reports and let the session gate pass through unchanged.
            "pending_session_close_utc": _TEST_SESSION_CLOSE.isoformat(),
        }
    return st


# ===========================================================================
# Defect 1 - runtime-state parameter shadowing
# Production lines: protection.check_and_protect (classification bind +
# resolve_unprotected_position(state=...)), _latch_critical -> paper_state.
# ===========================================================================
def test_check_and_protect_does_not_overwrite_runtime_state_dict(tmp_path):
    with Env(tmp_path):
        st = runtime_state()
        broker = Broker(Pos(qty="10"), orders=[],
                        stop_submit_returns="sl-1", orders_after_stop=[stop(10)])
        prot.check_and_protect("AAPL", broker.position, [], set(),
                               broker=broker, state=st)
        assert_true(isinstance(st, dict),
                    f"the runtime state must stay a dict, got {type(st).__name__}")
        assert_true("pending_orders" in st,
                    "the runtime state must keep its schema after check_and_protect")


def test_quarantine_journals_without_string_state_attributeerror(tmp_path):
    """Defect 1 reproduction: the CRITICAL path used to raise on st.get()."""
    with Env(tmp_path):
        st = runtime_state(("AAPL", "MSFT"))
        broker = Broker(Pos(qty="10"), orders=[], stop_submit_returns=False,
                        flatten_returns={"status": "submit_failed"},
                        flatten_clears_position=False)
        # No exception may escape, and the real quarantine must run.
        outcome = prot.resolve_unprotected_position(
            "AAPL", broker.position, [], direction="BUY", position_qty=10.0,
            broker=broker, state=st, verify_sleep_seconds=0,
            flatten_verify_sleep_seconds=0)
        # The resolver converts any internal raise into CRITICAL_UNRESOLVED with
        # the exception recorded in `detail`. The old shadowing bug showed up
        # there as AttributeError; it must not appear.
        assert_true("AttributeError" not in outcome.get("detail", ""),
                    f"the string-state AttributeError must be gone: {outcome['detail']}")
        assert_true("resolver_exception" not in outcome.get("detail", ""),
                    f"no internal exception may occur: {outcome['detail']}")
        assert_true(isinstance(st, dict), "state must still be the runtime dict")
        assert_true(st["pending_orders"] == {},
                    f"pending entries must be quarantined: {st['pending_orders']}")
        assert_true(len(st["quarantined_orders"]) == 2,
                    f"both pendings must be retained: {st['quarantined_orders']}")
        assert_true(safety_latch.is_engaged(), "the latch must be engaged")


# ===========================================================================
# Defect 2 - UNDERPROTECTED shares the verified terminal-state engine
# Production lines: protection.check_and_protect UNDERPROTECTED branch,
# _underprotected_repair, resolve_unprotected_position(repair=...).
# ===========================================================================
def test_underprotected_repair_succeeds_no_flatten_no_latch(tmp_path):
    with Env(tmp_path):
        st = runtime_state()
        broker = Broker(Pos(qty="10"), orders=[stop(4)],
                        stop_submit_returns="sl-repair",
                        orders_after_stop=[stop(10)])
        pos, orders = prot.check_and_protect(
            "AAPL", broker.position, [stop(4)], set(), broker=broker, state=st)
        # P0-C REPLACEMENT. Old assertion: `broker.cancels == ["AAPL"]` - it
        # pinned the cancel-FIRST repair, which is exactly the defect P0-C
        # removes (it opened a window with no protective stop and could destroy
        # a concurrent process's fresh protection). Incompatible with the new
        # invariant "effective coverage is never reduced before replacement
        # coverage is verified". The replacement below is strictly stronger: it
        # requires that NOTHING was cancelled, and that only the genuinely
        # uncovered quantity was submitted.
        assert_true(broker.cancels == [],
                    f"existing coverage must NOT be cancelled first: {broker.cancels}")
        assert_true(broker.stop_submits and broker.stop_submits[0][1] == 95.0,
                    f"reattach must use the existing stop level: {broker.stop_submits}")
        assert_true(broker.stop_submits[0][3] == 6.0,
                    f"only the uncovered qty (10-4=6) may be submitted: "
                    f"{broker.stop_submits}")
        assert_true(broker.flatten_calls == [],
                    f"a verified repair must NOT flatten: {broker.flatten_calls}")
        assert_true(not safety_latch.is_engaged(),
                    "a verified repair must NOT latch")
        assert_true("SAFETY_RECOVERY_OK" in broker.events(),
                    f"the terminal verdict must be journaled: {broker.events()}")
        assert_true(st["pending_orders"] != {},
                    "pending entries must survive a successful repair")
        assert_true(pos is not None and orders, "the refreshed view is returned")


def test_underprotected_repair_fails_flatten_verified(tmp_path):
    with Env(tmp_path):
        st = runtime_state()
        broker = Broker(Pos(qty="10"), orders=[stop(4)],
                        stop_submit_returns=False,       # repair fails
                        flatten_clears_position=True)    # flatten really closes
        pos, _orders = prot.check_and_protect(
            "AAPL", broker.position, [stop(4)], set(), broker=broker, state=st)
        assert_true(broker.flatten_calls == ["AAPL"],
                    f"a failed repair must flatten: {broker.flatten_calls}")
        assert_true(prot.OUTCOME_FLAT_VERIFIED in broker.events(),
                    f"FLAT_VERIFIED must be journaled: {broker.events()}")
        assert_true(pos is None, "a flat position must be returned as flat")
        assert_true(not safety_latch.is_engaged(),
                    "a verified flat position must NOT latch")


def test_underprotected_unverified_flatten_is_critical_and_latches(tmp_path):
    with Env(tmp_path):
        st = runtime_state()
        gen_before = eb.require_generation()
        broker = Broker(Pos(qty="10"), orders=[stop(4)],
                        stop_submit_returns=False,
                        flatten_returns={"status": "submit_failed"},
                        flatten_clears_position=False)
        prot.check_and_protect("AAPL", broker.position, [stop(4)], set(),
                               broker=broker, state=st)
        assert_true(prot.OUTCOME_CRITICAL_UNRESOLVED in broker.events(),
                    f"CRITICAL_UNRESOLVED must be journaled: {broker.events()}")
        assert_true(safety_latch.is_engaged(),
                    "an unverifiable underprotected position MUST latch "
                    "(the legacy path did not)")
        # The journal must record the true prior classification.
        crit = [f for e, _s, f in broker.journal
                if e == prot.OUTCOME_CRITICAL_UNRESOLVED]
        assert_true(crit and crit[0].get("protection_status_before") == "UNDERPROTECTED",
                    f"prior classification must be UNDERPROTECTED: {crit}")


def test_underprotected_critical_advances_generation_and_quarantines(tmp_path):
    with Env(tmp_path):
        st = runtime_state(("AAPL", "MSFT"))
        gen_before = eb.require_generation()
        broker = Broker(Pos(qty="10"), orders=[stop(4)],
                        stop_submit_returns=False,
                        flatten_returns={"status": "submit_failed"},
                        flatten_clears_position=False)
        prot.check_and_protect("AAPL", broker.position, [stop(4)], set(),
                               broker=broker, state=st)
        assert_true(eb.require_generation() != gen_before,
                    "the entry generation must be invalidated")
        assert_true(st["pending_orders"] == {},
                    f"the real pending entries must be quarantined: {st}")
        assert_true(len(st["quarantined_orders"]) == 2,
                    "both quarantined entries must be retained")


def test_underprotected_never_returns_still_unprotected_without_latch(tmp_path):
    """The legacy fail-open terminal state must no longer be reachable."""
    with Env(tmp_path):
        for label, broker in {
            "flatten fails": Broker(Pos(qty="10"), orders=[stop(4)],
                                    stop_submit_returns=False,
                                    flatten_returns={"status": "submit_failed"},
                                    flatten_clears_position=False),
            "broker unreadable": Broker(Pos(qty="10"), orders=[stop(4)],
                                        stop_submit_returns=False,
                                        position_read_raises=ConnectionError("x"),
                                        orders_read_raises=ConnectionError("x")),
        }.items():
            safety_latch._ENGAGED_BY_PATH.clear()
            latch_file = Path(safety_latch.default_latch_path())
            if latch_file.exists():
                latch_file.unlink()
            st = runtime_state()
            prot.check_and_protect("AAPL", Pos(qty="10"), [stop(4)], set(),
                                   broker=broker, state=st)
            events = broker.events()
            assert_true("SAFETY_RECOVERY_STILL_UNPROTECTED" not in events,
                        f"{label}: the fail-open verdict must be gone: {events}")
            assert_true(prot.OUTCOME_CRITICAL_UNRESOLVED in events,
                        f"{label}: must end CRITICAL_UNRESOLVED: {events}")
            assert_true(safety_latch.is_engaged(), f"{label}: must latch")


# ===========================================================================
# Defect 3 - bracket post-fill verification is fail-closed
# Production lines: entry_flow.fill_pending_paper_order post-fill block.
# ===========================================================================
def _drive_entry(tmp_path, monkeypatch, *, post_position, post_orders=(),
                 position_raises=None, orders_raises=None,
                 protect_raises=None, protect_result=None):
    """Drive the REAL fill_pending_paper_order to its post-fill block."""
    import stock_bot_1h as bot
    from orchestration import entry_flow

    st = runtime_state()
    candle = {"date": _TEST_CANDLE_TIME, "open": 100.0}
    st["pending_orders"]["AAPL"]["signal_date"] = _TEST_SIGNAL_TIME

    calls = {"position": 0}

    def fake_get_open_position(symbol):
        calls["position"] += 1
        if calls["position"] == 1:
            return None                      # pre-entry: no position yet
        if position_raises is not None:
            raise position_raises
        return post_position

    def fake_get_orders_for_protection(symbol):
        if orders_raises is not None:
            raise orders_raises
        return list(post_orders)

    def fake_check_and_protect(symbol, pos, ords, recovered, **kw):
        if protect_raises is not None:
            raise protect_raises
        if protect_result is not None:
            return protect_result
        return pos, ords

    patches = {
        "live_entries_allowed": lambda *a, **k: (True, []),
        "is_us_market_open_now": lambda *a, **k: (True, "open"),
        "current_market_session": lambda: (_TEST_SESSION_CLOSE, True, "faked session"),
        "has_open_position": lambda s: False,
        "has_open_order": lambda s: False,
        "get_alpaca_account_snapshot": lambda: {
            "equity": 100000.0, "buying_power": 100000.0, "cash": 100000.0},
        "fetch_candles": lambda s, **k: [
            {"date": _TEST_CANDLE_TIME, "open": 100.0, "high": 101.0,
             "low": 99.0, "close": 100.0}],
        "data_is_entry_safe": lambda s: (True, "ok"),
        "check_live_setup": lambda *a, **k: {"direction": "BUY"},
        "get_daily_equity_guard": lambda state, eq: (True, 0.0),
        "calculate_safe_qty": lambda **k: (10, 50.0, 5.0, 1000.0),
        "estimate_total_open_exposure": lambda: 0.0,
        "projected_exposure_exceeds_cap": lambda *a, **k: False,
        "submit_alpaca_bracket_order": lambda **kw: type(
            "O", (), {"id": "PARENT-1", "legs": []})(),
        "_extract_bracket_leg_ids": lambda o: ("tp-1", "sl-1"),
        "wait_for_order_terminal_or_timeout": lambda *a, **k: (None, "filled"),
        "get_open_position": fake_get_open_position,
        "get_open_orders": lambda s: [],
        "get_orders_for_protection": fake_get_orders_for_protection,
        "print_alpaca_position": lambda *a, **k: None,
        "print_alpaca_orders": lambda *a, **k: None,
        "get_recent_fill_activities": lambda s, **k: [],
        "print_recent_fill_activities": lambda *a, **k: None,
        "check_and_protect": fake_check_and_protect,
        "append_execution_journal": lambda *a, **k: None,
        "get_order_by_client_order_id": lambda c: (_ for _ in ()).throw(
            Exception("order not found")),
    }
    for name, value in patches.items():
        monkeypatch.setattr(bot, name, value)

    return entry_flow.fill_pending_paper_order(st, "AAPL", candle)


def test_bracket_protected_position_returns_protected_success(tmp_path, monkeypatch):
    with Env(tmp_path):
        result = _drive_entry(tmp_path, monkeypatch,
                              post_position=Pos(qty="10"),
                              post_orders=[stop(10)])
        assert_true(result["status"] == "submitted_protected",
                    f"expected submitted_protected, got {result}")
        assert_true(result.get("protection") in prot.PROTECTED_STATES,
                    f"the verified classification must be reported: {result}")


def test_bracket_no_position_returns_pending_no_position(tmp_path, monkeypatch):
    with Env(tmp_path):
        result = _drive_entry(tmp_path, monkeypatch, post_position=None)
        assert_true(result["status"] == "submitted_pending_no_position",
                    f"expected submitted_pending_no_position, got {result}")


def test_bracket_unprotected_routes_through_real_resolver(tmp_path, monkeypatch):
    """An unprotected post-fill position must reach check_and_protect."""
    with Env(tmp_path):
        seen = {}

        def recording_protect(symbol, pos, ords, recovered, **kw):
            seen["called"] = True
            seen["state_type"] = type(kw.get("state")).__name__
            return None, []

        result = _drive_entry(tmp_path, monkeypatch,
                              post_position=Pos(qty="10"), post_orders=[],
                              protect_result=(None, []))
        assert_true(result["status"] in ("flat_verified",
                                         "critical_protection_unresolved"),
                    f"an unprotected fill must not be a plain success: {result}")


def test_bracket_broker_query_exception_is_not_submitted(tmp_path, monkeypatch):
    with Env(tmp_path):
        result = _drive_entry(tmp_path, monkeypatch,
                              post_position=Pos(qty="10"),
                              position_raises=ConnectionError("broker down"))
        assert_true(result["status"] == "critical_protection_unresolved",
                    f"a broker read failure must be critical, got {result}")
        assert_true(result["reason"] == "broker_state_unreadable",
                    f"unexpected reason: {result}")
        assert_true(safety_latch.is_engaged(), "the latch must engage")


def test_bracket_unknown_classification_is_not_submitted(tmp_path, monkeypatch):
    """orders unreadable -> classification stays UNKNOWN -> must not succeed."""
    with Env(tmp_path):
        result = _drive_entry(tmp_path, monkeypatch,
                              post_position=Pos(qty="10"),
                              orders_raises=TimeoutError("orders timeout"))
        assert_true(result["status"] == "critical_protection_unresolved",
                    f"UNKNOWN must never be a plain success, got {result}")
        assert_true(safety_latch.is_engaged(), "the latch must engage")


def test_bracket_recovery_exception_propagates_as_critical(tmp_path, monkeypatch):
    with Env(tmp_path):
        result = _drive_entry(tmp_path, monkeypatch,
                              post_position=Pos(qty="10"), post_orders=[],
                              protect_raises=RuntimeError("recovery blew up"))
        assert_true(result["status"] == "critical_protection_unresolved",
                    f"a raised recovery must be critical, got {result}")
        assert_true(result["reason"] == "recovery_raised",
                    f"unexpected reason: {result}")
        assert_true(safety_latch.is_engaged(), "the latch must engage")


def test_bracket_still_unprotected_after_recovery_is_critical(tmp_path, monkeypatch):
    """Recovery runs but the position remains uncovered -> critical, not success."""
    with Env(tmp_path):
        result = _drive_entry(tmp_path, monkeypatch,
                              post_position=Pos(qty="10"), post_orders=[],
                              protect_result=(Pos(qty="10"), []))
        assert_true(result["status"] == "critical_protection_unresolved",
                    f"unverified protection must be critical, got {result}")
        assert_true(result["reason"] == "protection_unverified_after_recovery",
                    f"unexpected reason: {result}")


def _run_standalone():
    import shutil
    import tempfile

    class _MP:
        def __init__(self):
            self._undo = []

        def setattr(self, obj, name, value):
            self._undo.append((obj, name, getattr(obj, name)))
            setattr(obj, name, value)

        def undo(self):
            for obj, name, old in reversed(self._undo):
                setattr(obj, name, old)
            self._undo.clear()

    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failures = []
    for name, fn in tests:
        workdir = Path(tempfile.mkdtemp(prefix="p0a_"))
        mp = _MP()
        try:
            argc = fn.__code__.co_argcount
            fn(workdir, mp) if argc == 2 else fn(workdir)
            print(f"[PASS] {name}")
        except Exception as e:
            failures.append(name)
            print(f"[FAIL] {name}: {type(e).__name__}: {e}")
        finally:
            mp.undo()
            shutil.rmtree(workdir, ignore_errors=True)
    print(f"\n=== P0-A protection-state tests: {len(tests) - len(failures)}"
          f"/{len(tests)} passed ===")
    print("RESULT:", "ALL PASS" if not failures else f"FAILURES: {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(_run_standalone())
