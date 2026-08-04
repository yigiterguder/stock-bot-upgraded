"""P0 Phase 1 residual: write-ahead entry state, ledger-unreadable intent rules,
bootstrap crash consistency, stale protective episodes.

Four gaps closed here:

  1. WRITE-AHEAD SUBMISSION STATE. A durable PREPARED record is written before
     the broker is called. A post-submit persistence failure is never an
     ordinary success: the broker is re-queried by deterministic
     client_order_id and the run either recovers or records
     SUBMISSION_OUTCOME_UNKNOWN and latches.
  2. LEDGER-UNREADABLE IS INTENT-SPECIFIC. An entry blocks. A protective stop
     and a flatten fall through to BROKER evidence and can never report
     ALREADY_PROTECTED / FLAT_VERIFIED / FLATTEN_ALREADY_WORKING from a local
     ledger they could not read.
  3. BOOTSTRAP CRASH CONSISTENCY. The durable marker is written BEFORE the
     generation, so no interrupted bootstrap can be mistaken for a clean
     install. Every partial state fails closed and is preserved.
  4. STALE PROTECTIVE EPISODE. A duplicate client-order-id rejection is a
     reconciliation signal, not protection. An episode already submitted while
     coverage is still insufficient is rotated.

Crash methodology: real `python` subprocesses are killed with SIGKILL /
TerminateProcess at a chosen point (no cleanup handler runs), then the parent
inspects the durable state left behind. Nothing is simulated.

Hermetic: STOCK_BOT_STATE_DIR under tmp_path; fake brokers only; no network, no
credentials, no production runtime file.

Run:  python tests/test_phase1_residual.py    (standalone)
      pytest tests/test_phase1_residual.py     (collected too)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from execution import broker_guard as bg          # noqa: E402
from execution import protection as prot          # noqa: E402
from execution import safety_latch                # noqa: E402
from state import entry_barrier as eb             # noqa: E402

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
        self.state = self.tmp / "state"
        self._saved = None
        self._saved_legacy = None

    def __enter__(self):
        self._saved = os.environ.get("STOCK_BOT_STATE_DIR")
        self._saved_legacy = safety_latch.LEGACY_LATCH_PATH
        os.environ["STOCK_BOT_STATE_DIR"] = str(self.state)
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
        return self

    def __exit__(self, *exc):
        safety_latch._ENGAGED_BY_PATH.clear()
        safety_latch.LEGACY_LATCH_PATH = self._saved_legacy
        bg._HELD_DEPTH.clear()
        self._journal_mod.EXECUTION_LOG_FILE = self._saved_journal
        if self._saved is None:
            os.environ.pop("STOCK_BOT_STATE_DIR", None)
        else:
            os.environ["STOCK_BOT_STATE_DIR"] = self._saved
        return False


# ===========================================================================
# 1. write-ahead submission state
# ===========================================================================
class EntryHarness:
    """The write-ahead entry state machine, driven against a fake broker.

    Mirrors entry_flow's reconcile / submit / on_success trio exactly, so the
    state transitions under test are the real ones.
    """

    def __init__(self, *, coid="COID-1", episode="E-test",
                 persist_fails=False, broker_lookup="missing",
                 existing_order=False):
        self.coid, self.episode = coid, episode
        self.persist_fails = persist_fails
        self.broker_lookup = broker_lookup      # "found" | "missing" | "error"
        self.existing_order = existing_order
        self.submits = []
        self.transitions = []
        self.latched = False

    def _record(self, state, **meta):
        # Models a TRANSIENT post-submit persistence failure: the
        # BROKER_SUBMITTED/CONSUMED write fails, and the recovery path's
        # SUBMITTED_VERIFIED retry is allowed to succeed. That is exactly the
        # "query the broker, recover the state" branch under test.
        if self.persist_fails and state in (eb.STATE_BROKER_SUBMITTED,
                                            eb.STATE_CONSUMED):
            return False
        ok = eb.record_episode(self.episode, state, client_order_id=self.coid, **meta)
        if ok:
            self.transitions.append(state)
        return ok

    def _lookup(self):
        if self.broker_lookup == "found":
            return True, object()
        if self.broker_lookup == "error":
            return None, None
        return False, None

    def _fail_unknown(self, detail):
        eb.record_episode(self.episode, eb.STATE_OUTCOME_UNKNOWN,
                          client_order_id=self.coid, detail=detail)
        self.transitions.append(eb.STATE_OUTCOME_UNKNOWN)
        self.latched = True
        safety_latch.engage("AAPL", safety_latch.REASON_CRITICAL_UNRESOLVED,
                            detail=f"SUBMISSION_OUTCOME_UNKNOWN: {detail}")

    def reconcile(self):
        recorded = eb.episode_status(self.episode)
        if recorded == eb.LEDGER_UNREADABLE:
            return {"status": "ledger_unreadable_block"}
        if recorded in eb.RESOLVED_STATES:
            return {"status": "already_submitted"}
        if recorded in eb.IN_FLIGHT_STATES:
            found, _ = self._lookup()
            if found is True:
                self._record(eb.STATE_SUBMITTED_VERIFIED, recovered="restart")
                return {"status": "recovered_existing_order"}
            if found is None:
                self._fail_unknown("broker unreadable while reconciling")
                return {"status": eb.STATE_OUTCOME_UNKNOWN}
        if self.existing_order:
            return {"status": "already_working"}
        if not self._record(eb.STATE_PREPARED):
            return {"status": "prepare_persist_failed"}
        return None

    def submit(self):
        self.submits.append(self.coid)
        return type("O", (), {"id": "broker-1"})()

    def on_success(self, result):
        if self._record(eb.STATE_BROKER_SUBMITTED,
                        broker_order_id=getattr(result, "id", "")):
            self._record(eb.STATE_CONSUMED, broker_order_id=getattr(result, "id", ""))
            return
        found, _ = self._lookup()
        if found is True:
            if self._record(eb.STATE_SUBMITTED_VERIFIED, recovered="retry"):
                return
            self._fail_unknown("broker confirmed but state unpersistable")
            return
        if found is None:
            self._fail_unknown("persistence failed and broker unreadable")
            return
        self._fail_unknown("persistence failed and broker reports no such order")

    def run(self):
        return bg.authorized_submit(
            bg.RISK_INCREASING_ENTRY, "entry", self.submit,
            identity={"fingerprint": "fp1", "environment": "paper",
                      "account_id": "PA1", "deployment": "T"},
            reconcile=self.reconcile, on_success=self.on_success)


def test_post_submit_persist_fails_broker_lookup_recovers_no_duplicate(tmp_path):
    with Env(tmp_path):
        eb.bootstrap({"pending_orders": {}})
        h = EntryHarness(persist_fails=True, broker_lookup="found")
        h.run()
        assert_true(len(h.submits) == 1,
                    f"exactly one broker submission expected, got {h.submits}")
        assert_true(eb.STATE_PREPARED in h.transitions,
                    f"PREPARED must precede the broker call: {h.transitions}")
        assert_true(h.latched is False,
                    "a recovered submission must NOT latch")
        assert_true(eb.episode_status(h.episode) == eb.STATE_SUBMITTED_VERIFIED,
                    f"broker-confirmed recovery must land on SUBMITTED_VERIFIED, "
                    f"got {eb.episode_status(h.episode)}")
        assert_true(h.transitions == [eb.STATE_PREPARED, eb.STATE_SUBMITTED_VERIFIED],
                    f"expected PREPARED -> SUBMITTED_VERIFIED, got {h.transitions}")


def test_post_submit_persist_fails_broker_unreadable_is_outcome_unknown(tmp_path):
    with Env(tmp_path):
        eb.bootstrap({"pending_orders": {}})
        h = EntryHarness(persist_fails=True, broker_lookup="error")
        h.run()
        assert_true(len(h.submits) == 1,
                    f"total submit count must stay 1, got {h.submits}")
        assert_true(eb.STATE_OUTCOME_UNKNOWN in h.transitions,
                    f"expected SUBMISSION_OUTCOME_UNKNOWN: {h.transitions}")
        assert_true(eb.episode_status(h.episode) == eb.STATE_OUTCOME_UNKNOWN,
                    "the unknown outcome must be durably recorded")
        assert_true(h.latched is True, "an unverifiable outcome must latch")
        assert_true(safety_latch.is_engaged(),
                    "the latch must block further risk-increasing entries")


def test_prepared_then_crash_before_broker_submits_at_most_once(tmp_path):
    """PREPARED exists but no broker order: restart may submit exactly once."""
    with Env(tmp_path):
        eb.bootstrap({"pending_orders": {}})
        eb.record_episode("E-crash1", eb.STATE_PREPARED, client_order_id="COID-C1")

        h = EntryHarness(coid="COID-C1", episode="E-crash1", broker_lookup="missing")
        h.run()
        assert_true(len(h.submits) == 1,
                    f"restart must submit exactly once, got {h.submits}")
        assert_true(eb.episode_status("E-crash1") == eb.STATE_CONSUMED,
                    f"final state should be CONSUMED, got {eb.episode_status('E-crash1')}")


def test_prepared_then_crash_after_broker_does_not_resubmit(tmp_path):
    """PREPARED plus a real broker order: restart must NOT resubmit."""
    with Env(tmp_path):
        eb.bootstrap({"pending_orders": {}})
        eb.record_episode("E-crash2", eb.STATE_PREPARED, client_order_id="COID-C2")

        h = EntryHarness(coid="COID-C2", episode="E-crash2", broker_lookup="found")
        h.run()
        assert_true(h.submits == [],
                    f"restart must NOT resubmit an order the broker already has: {h.submits}")
        assert_true(eb.episode_status("E-crash2") == eb.STATE_SUBMITTED_VERIFIED,
                    f"expected SUBMITTED_VERIFIED, got {eb.episode_status('E-crash2')}")


def test_corrupt_episode_ledger_blocks_entry(tmp_path):
    with Env(tmp_path):
        eb.bootstrap({"pending_orders": {}})
        Path(eb.ledger_path()).write_text("{ not json", encoding="utf-8")
        assert_true(eb.episode_status("E-x") == eb.LEDGER_UNREADABLE,
                    "an unreadable ledger must be reported as such")
        h = EntryHarness(episode="E-x")
        outcome = h.run()
        assert_true(h.submits == [],
                    f"an unreadable ledger must block the entry: {h.submits}")
        assert_true(outcome["status"] == "ledger_unreadable_block",
                    f"the block must be explicit, not 'already_submitted': {outcome}")


# ===========================================================================
# 2. ledger-unreadable is intent-specific (protective stop / flatten)
# ===========================================================================
def _corrupt_ledger():
    Path(eb.ledger_path()).write_text("{ not json", encoding="utf-8")


def test_unreadable_ledger_with_broker_coverage_returns_protected_no_submit(tmp_path):
    with Env(tmp_path):
        eb.bootstrap({"pending_orders": {}})
        _corrupt_ledger()
        broker = _FakeBroker(_FakePosition(qty="10"), orders=[_stop(10)])
        status, _episode = prot.recover_unprotected_position(
            "AAPL", broker.position, broker, identity=_IDENT)
        assert_true(status == "already_protected",
                    f"broker-confirmed coverage must return protected, got {status}")
        assert_true(broker.stop_submits == [],
                    f"no stop may be submitted when already covered: {broker.stop_submits}")


def test_unreadable_ledger_without_coverage_does_not_return_protected(tmp_path):
    with Env(tmp_path):
        eb.bootstrap({"pending_orders": {}})
        _corrupt_ledger()
        broker = _FakeBroker(_FakePosition(qty="10"), orders=[])
        status, _ = prot.recover_unprotected_position(
            "AAPL", broker.position, broker, identity=_IDENT)
        assert_true(status != "already_protected",
                    f"no coverage must never read as protected, got {status}")
        assert_true(broker.stop_submits,
                    "the safe recovery path must still attempt a stop")
        coid_episode = broker.stop_submits[-1][2]
        assert_true(coid_episode is None,
                    "with an unreadable ledger the stop uses the deterministic "
                    f"clock-free fallback id, got {coid_episode!r}")


def test_unreadable_ledger_with_flat_broker_returns_flat_verified(tmp_path):
    with Env(tmp_path):
        eb.bootstrap({"pending_orders": {}})
        _corrupt_ledger()
        broker = _FakeBroker(position=None, orders=[])
        outcome = prot.resolve_unprotected_position(
            "AAPL", _FakePosition(qty="10"), [], direction="BUY", position_qty=10.0,
            broker=broker, identity=_IDENT, verify_sleep_seconds=0,
            flatten_verify_sleep_seconds=0)
        assert_true(outcome["outcome"] == prot.OUTCOME_FLAT_VERIFIED,
                    f"broker-confirmed flat must be FLAT_VERIFIED, got {outcome['outcome']}")
        assert_true(broker.flatten_calls == [],
                    "nothing to flatten when the broker says flat")


def test_unreadable_ledger_with_unreadable_broker_is_not_a_successful_flatten(tmp_path):
    with Env(tmp_path):
        eb.bootstrap({"pending_orders": {}})
        _corrupt_ledger()
        broker = _FakeBroker(_FakePosition(qty="10"), orders=[],
                             position_read_raises=ConnectionError("down"),
                             orders_read_raises=ConnectionError("down"))
        outcome = prot.resolve_unprotected_position(
            "AAPL", _FakePosition(qty="10"), [], direction="BUY", position_qty=10.0,
            broker=broker, identity=_IDENT, verify_sleep_seconds=0,
            flatten_verify_sleep_seconds=0)
        assert_true(outcome["outcome"] == prot.OUTCOME_CRITICAL_UNRESOLVED,
                    f"an unreadable broker must be CRITICAL_UNRESOLVED, got {outcome['outcome']}")
        assert_true(outcome["outcome"] != prot.OUTCOME_FLAT_VERIFIED,
                    "an unreadable ledger + unreadable broker must never be FLAT_VERIFIED")
        assert_true("flatten_already_working" not in str(outcome),
                    "FLATTEN_ALREADY_WORKING must require broker evidence")
        assert_true(safety_latch.is_engaged(), "the latch must engage")


# ===========================================================================
# 3. bootstrap crash consistency
# ===========================================================================
_CRASH_WORKER = r'''
import os, sys, time
sys.path.insert(0, sys.argv[1])
os.environ["STOCK_BOT_STATE_DIR"] = sys.argv[2]
from state import entry_barrier as eb

# Write the durable marker exactly as bootstrap does, then hang. The parent
# kills this process, reproducing "died between the marker and the generation".
eb._write_atomic(eb.marker_path(), {"initialized_at_utc": "2026-01-01T00:00:00+00:00",
                                    "schema_version": eb.BARRIER_SCHEMA_VERSION,
                                    "deployment": "T"})
open(os.path.join(sys.argv[2], "READY"), "w").close()
time.sleep(120)
'''


def test_kill_between_marker_and_generation_cannot_trigger_clean_bootstrap(tmp_path):
    """Real SIGKILL between the two durable writes. Must NOT look like a fresh install."""
    with Env(tmp_path) as env:
        env.state.mkdir(parents=True, exist_ok=True)
        script = Path(tmp_path) / "crash_worker.py"
        script.write_text(_CRASH_WORKER, encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, str(script), str(ROOT), str(env.state)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            ready = env.state / "READY"
            deadline = time.time() + 60
            while time.time() < deadline and not ready.exists():
                time.sleep(0.05)
            assert_true(ready.exists(), "the crash worker never wrote the marker")
            proc.kill()
            proc.wait(timeout=30)
        finally:
            if proc.poll() is None:  # pragma: no cover
                proc.kill()

        assert_true(eb.is_initialized(), "the durable marker must be present")
        token, status, _ = eb.read_generation()
        assert_true(token is None and status == eb.STATUS_MISSING_AFTER_INIT,
                    f"marker-without-generation must be critical, got {status}")

        result = eb.bootstrap({"pending_orders": {}})
        assert_true(result["bootstrapped"] is False,
                    "an interrupted bootstrap must NEVER be re-bootstrapped")
        assert_true(result["status"] == eb.STATUS_MISSING_AFTER_INIT,
                    f"unexpected refusal status: {result['status']}")


def test_partial_bootstrap_generation_without_marker_fails_closed_and_preserves(tmp_path):
    with Env(tmp_path):
        eb.bootstrap({"pending_orders": {}})
        os.remove(eb.marker_path())            # generation present, marker gone

        token, status, _ = eb.read_generation()
        assert_true(token is None and status == eb.STATUS_PARTIAL_BOOTSTRAP,
                    f"generation-without-marker must be PARTIAL_BOOTSTRAP, got {status}")

        raised = False
        try:
            eb.require_generation()
        except eb.GenerationUnavailable as e:
            raised = e.status == eb.STATUS_PARTIAL_BOOTSTRAP
        assert_true(raised, "partial bootstrap must fail closed")

        backups = list(Path(eb.generation_path()).parent.glob("*.bak"))
        assert_true(backups, "the partial state must be preserved forensically")
        assert_true(os.path.exists(eb.generation_path()),
                    "the original generation file must NOT be deleted")

        result = eb.bootstrap({"pending_orders": {}})
        assert_true(result["bootstrapped"] is False,
                    "no automatic bootstrap over a partial state")


def test_bootstrap_partial_state_matrix(tmp_path):
    """Every documented (marker, generation) combination behaves as specified."""
    outcomes = {}
    with Env(tmp_path):
        gen, marker = eb.generation_path(), eb.marker_path()

        # a) neither present -> clean install allowed
        outcomes["neither"] = eb.read_generation()[1]
        # b) both valid
        eb.bootstrap({"pending_orders": {}})
        outcomes["both_valid"] = eb.read_generation()[1]
        # c) marker present, generation missing
        os.remove(gen)
        outcomes["marker_only"] = eb.read_generation()[1]
        # d) generation present, marker missing
        eb.bootstrap({"pending_orders": {}})           # refused; rebuild by hand
        Path(gen).write_text(json.dumps({
            "schema_version": eb.BARRIER_SCHEMA_VERSION, "generation": "t" * 32,
        }), encoding="utf-8")
        os.remove(marker)
        outcomes["generation_only"] = eb.read_generation()[1]
        # e) marker corrupt
        Path(marker).write_text("{ nope", encoding="utf-8")
        outcomes["marker_corrupt"] = eb.read_generation()[1]
        # f) generation corrupt
        Path(marker).write_text(json.dumps(
            {"initialized_at_utc": "x", "schema_version": 1}), encoding="utf-8")
        Path(gen).write_text("{ nope", encoding="utf-8")
        outcomes["generation_corrupt"] = eb.read_generation()[1]

    expected = {
        "neither": eb.STATUS_MISSING_UNINITIALIZED,
        "both_valid": eb.STATUS_OK,
        "marker_only": eb.STATUS_MISSING_AFTER_INIT,
        "generation_only": eb.STATUS_PARTIAL_BOOTSTRAP,
        "marker_corrupt": eb.STATUS_MARKER_CORRUPT,
        "generation_corrupt": eb.STATUS_CORRUPT,
    }
    assert_true(outcomes == expected,
                f"partial-state matrix mismatch:\n got={outcomes}\n want={expected}")


# ===========================================================================
# 4. stale protective episode
# ===========================================================================
def test_duplicate_coid_rejection_with_no_coverage_is_not_success(tmp_path):
    with Env(tmp_path):
        eb.bootstrap({"pending_orders": {}})
        position = _FakePosition(qty="10")
        # A prior attempt already submitted under the stored episode...
        first = eb.protection_episode_id("AAPL", position)
        eb.mark_protection_submitted("AAPL", position, first)

        # ...yet the broker still shows NO coverage, and the submit is rejected
        # as a duplicate client_order_id.
        broker = _FakeBroker(position, orders=[], stop_submit_returns=False)
        status, episode = prot.recover_unprotected_position(
            "AAPL", position, broker, identity=_IDENT)

        assert_true(status != "already_protected",
                    f"a duplicate-coid rejection is not protection, got {status}")
        assert_true(status == "failed",
                    f"the rejection must route onward to flatten, got {status}")
        assert_true(episode is None,
                    f"a rejected submit yields no protection order id, got {episode}")
        submitted_episode = broker.stop_submits[-1][2] if broker.stop_submits else None
        assert_true(submitted_episode is not None and submitted_episode != first,
                    f"the retry must carry a ROTATED episode id, got "
                    f"{submitted_episode} (stale was {first})")
        assert_true(eb.protection_episode_id("AAPL", position) == submitted_episode,
                    "the rotated episode must be the persisted one going forward")


def test_stale_episode_cannot_suppress_protection_for_a_later_position(tmp_path):
    with Env(tmp_path):
        eb.bootstrap({"pending_orders": {}})
        position = _FakePosition(qty="10", avg_entry_price="100.0")
        stale = eb.protection_episode_id("AAPL", position)
        eb.mark_protection_submitted("AAPL", position, stale)

        # A later, identical-looking position with NO broker coverage.
        broker = _FakeBroker(_FakePosition(qty="10", avg_entry_price="100.0"),
                             orders=[], stop_submit_returns="sl-new")
        status, episode = prot.recover_unprotected_position(
            "AAPL", broker.position, broker, identity=_IDENT)

        assert_true(status == "stop_only_attached",
                    f"protection must still be established, got {status}")
        assert_true(episode != stale,
                    "a stale episode must not be reused for a later position")
        assert_true(len(broker.stop_submits) == 1,
                    f"exactly one stop must be submitted: {broker.stop_submits}")


def test_full_coverage_short_circuits_before_any_episode_work(tmp_path):
    with Env(tmp_path):
        eb.bootstrap({"pending_orders": {}})
        broker = _FakeBroker(_FakePosition(qty="10"), orders=[_stop(10)])
        status, _ = prot.recover_unprotected_position(
            "AAPL", broker.position, broker, identity=_IDENT)
        assert_true(status == "already_protected",
                    f"sufficient coverage must short-circuit, got {status}")
        assert_true(broker.stop_submits == [], "no stop may be submitted")


# ---- fakes ---------------------------------------------------------------
_IDENT = {"fingerprint": "fp-res-1", "environment": "paper",
          "account_id": "PA-RES", "deployment": "T"}


class _FakePosition:
    def __init__(self, side="long", qty="10", avg_entry_price="100.0",
                 current_price="100.0"):
        self.side, self.qty = side, qty
        self.avg_entry_price, self.current_price = avg_entry_price, current_price


class _FakeOrder:
    def __init__(self, order_type="stop", status="new", qty=0, stop_price=95.0):
        self.order_type, self.status, self.qty = order_type, status, qty
        self.stop_price, self.limit_price, self.id, self.legs = stop_price, None, "o1", []
        self.side = "sell"


def _stop(qty):
    return _FakeOrder(qty=qty)


class _FakeBroker:
    ATR_PERIOD = 14

    def __init__(self, position=None, orders=None, *, stop_submit_returns="sl-1",
                 flatten_returns=None, flatten_clears_position=True,
                 position_read_raises=None, orders_read_raises=None):
        self.position = position
        self.orders = list(orders or [])
        self.stop_submit_returns = stop_submit_returns
        self.flatten_returns = flatten_returns or {"status": "submitted"}
        self.flatten_clears_position = flatten_clears_position
        self.position_read_raises = position_read_raises
        self.orders_read_raises = orders_read_raises
        self.stop_submits, self.flatten_calls, self.journal = [], [], []

    def get_account(self):
        return type("_A", (), {"account_number": "PA-RES"})()

    def get_open_position(self, symbol):
        if self.position_read_raises is not None:
            raise self.position_read_raises
        return self.position

    def get_orders_for_protection(self, symbol):
        if self.orders_read_raises is not None:
            raise self.orders_read_raises
        return list(self.orders)

    def fetch_candles(self, symbol):
        return [{"high": 101.0, "low": 99.0, "close": 100.0}] * 30

    def calculate_atr_series(self, candles, period):
        return [1.0] * len(candles)

    def _compute_sl_tp(self, direction, entry, atr):
        return entry - 2 * atr, entry + 4 * atr

    def submit_stop_loss_order(self, symbol, position, sl_price, **kwargs):
        self.stop_submits.append((symbol, sl_price, kwargs.get("episode_id")))
        return self.stop_submit_returns

    def flatten_position_for_symbol(self, symbol):
        self.flatten_calls.append(symbol)
        if self.flatten_clears_position:
            self.position = None
        return self.flatten_returns

    def append_execution_journal(self, event, symbol, **fields):
        self.journal.append((event, symbol, fields))


def _run_standalone():
    import shutil
    import tempfile
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failures = []
    for name, fn in tests:
        workdir = Path(tempfile.mkdtemp(prefix="residual_"))
        try:
            fn(workdir)
            print(f"[PASS] {name}")
        except Exception as e:
            failures.append(name)
            print(f"[FAIL] {name}: {type(e).__name__}: {e}")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
    print(f"\n=== Phase 1 residual tests: {len(tests) - len(failures)}"
          f"/{len(tests)} passed ===")
    print("RESULT:", "ALL PASS" if not failures else f"FAILURES: {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(_run_standalone())
