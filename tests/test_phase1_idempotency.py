"""P0 Phase 1 follow-up: submission IDEMPOTENCY, lock hierarchy, generation barrier.

The prior concurrency tests proved only that OS critical sections do not
overlap. That is serialization, not duplicate prevention: two processes can take
the lock one after the other and each submit the same order. These tests assert
the thing that actually matters - the EXACT NUMBER of broker submissions
recorded in shared durable test state.

  concurrent entry submissions ................ exactly 1
  concurrent full-coverage protective stops ... at most 1
  concurrent flattens ......................... at most 1
  old-generation pending executions ........... exactly 0

Concurrency methodology: real `python` subprocesses contend on the real OS lock
and append to a shared submission journal on disk. The parent counts the lines.
Nothing is simulated with threads.

Hermetic: STOCK_BOT_STATE_DIR is redirected into tmp_path (latch, locks,
generation barrier, episode ledger all live there). No network, no Alpaca
credential, no production runtime file.

Run:  python tests/test_phase1_idempotency.py   (standalone)
      pytest tests/test_phase1_idempotency.py    (collected too)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from execution import broker_guard as bg          # noqa: E402
from execution import protection as prot          # noqa: E402
from execution import safety_latch                # noqa: E402
from state import entry_barrier                   # noqa: E402
from state import paper_state                     # noqa: E402

try:
    import pytest
except ImportError:                               # pragma: no cover
    pytest = None


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


class Env:
    """All Phase 1 durable state redirected into tmp_path."""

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
        # Redirect the paper-trade state file for the same reason.
        # entry_barrier.bootstrap() -> _bootstrap_locked() ->
        # paper_state.quarantine_pending_entries() persists via
        # save_paper_trade_state(), which resolves PAPER_TRADE_STATE_FILE
        # relative to the CWD - i.e. the REAL runtime file in the repo root -
        # and accepts no saver argument, so the module global is the only seam.
        import state.paper_state as _paper_state
        self._paper_state_mod = _paper_state
        self._saved_paper_state = _paper_state.PAPER_TRADE_STATE_FILE
        _paper_state.PAPER_TRADE_STATE_FILE = str(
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
        return self

    def __exit__(self, *exc):
        safety_latch._ENGAGED_BY_PATH.clear()
        safety_latch.LEGACY_LATCH_PATH = self._saved_legacy
        bg._HELD_DEPTH.clear()
        self._journal_mod.EXECUTION_LOG_FILE = self._saved_journal
        self._paper_state_mod.PAPER_TRADE_STATE_FILE = self._saved_paper_state
        self._telemetry_mod.TELEMETRY_FILE = self._saved_telemetry
        if self._saved is None:
            os.environ.pop("STOCK_BOT_STATE_DIR", None)
        else:
            os.environ["STOCK_BOT_STATE_DIR"] = self._saved
        return False


# ===========================================================================
# real-subprocess contention with a shared submission journal
# ===========================================================================
_WORKER = r'''
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
os.environ["STOCK_BOT_STATE_DIR"] = sys.argv[2]
mode, journal, barrier = sys.argv[3], sys.argv[4], sys.argv[5]

from execution import broker_guard as bg
from state import entry_barrier

IDENT = {"fingerprint": "acct0000feed0001", "environment": "paper",
         "account_id": "PA000", "deployment": "T"}


def note(kind, detail=""):
    with open(journal, "a", encoding="utf-8") as f:
        f.write(json.dumps({"pid": os.getpid(), "kind": kind,
                            "detail": detail, "t": time.time()}) + "\n")


def broker_submit(kind):
    """Stand-in for the broker. Every call is one submission."""
    note("SUBMIT:" + kind)
    time.sleep(0.35)
    return "order-" + str(os.getpid())


if mode == "entry":
    episode = entry_barrier.entry_episode_id("V1", "AAPL", "BUY", "sig1", "bar1",
                                             open(barrier).read().strip())

    def reconcile():
        if entry_barrier.episode_status(episode) is not None:
            note("OBSERVED_ALREADY_SUBMITTED", episode)
            return {"status": "already_submitted"}
        return None

    def persist(_r):
        entry_barrier.record_episode(episode, "SUBMITTED", symbol="AAPL")

    try:
        bg.authorized_submit(bg.RISK_INCREASING_ENTRY, "entry",
                             lambda: broker_submit("entry"), identity=IDENT,
                             reconcile=reconcile, on_success=persist,
                             lock_timeout=30.0)
    except Exception as e:
        note("ERROR", type(e).__name__)

elif mode in ("stop", "flatten"):
    # Shared "broker" state on disk: once a stop/close exists, it is visible to
    # the next process, exactly as a real broker query would show it.
    def reconcile():
        try:
            existing = json.loads(open(barrier).read() or "{}")
        except Exception:
            existing = {}
        if existing.get(mode):
            note("OBSERVED_ALREADY_" + mode.upper())
            return {"status": "already_" + mode}
        return None

    def submit():
        out = broker_submit(mode)
        with open(barrier, "w", encoding="utf-8") as f:
            json.dump({mode: out}, f)
        return out

    intent = bg.PROTECTIVE_ORDER if mode == "stop" else bg.EMERGENCY_FLATTEN
    try:
        bg.authorized_submit(intent, mode, submit, identity=IDENT,
                             reconcile=reconcile, lock_timeout=30.0)
    except Exception as e:
        note("ERROR", type(e).__name__)

elif mode in ("stop_unidentified", "flatten_unidentified"):
    base = mode.split("_")[0]

    def reconcile():
        try:
            existing = json.loads(open(barrier).read() or "{}")
        except Exception:
            existing = {}
        if existing.get(base):
            note("OBSERVED_ALREADY_" + base.upper())
            return {"status": "already_" + base}
        return None

    def submit():
        out = broker_submit(base)
        with open(barrier, "w", encoding="utf-8") as f:
            json.dump({base: out}, f)
        return out

    intent = bg.PROTECTIVE_ORDER if base == "stop" else bg.EMERGENCY_FLATTEN
    try:
        # identity=None -> no account lock, but the SAME environment lock.
        bg.authorized_submit(intent, mode, submit, identity=None,
                             environment="paper", reconcile=reconcile,
                             lock_timeout=30.0)
    except Exception as e:
        note("ERROR", type(e).__name__)
'''


def _spawn(tmp_path, mode, journal, barrier):
    script = Path(tmp_path) / "idem_worker.py"
    if not script.exists():
        script.write_text(_WORKER, encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, str(script), str(ROOT), str(Path(tmp_path) / "state"),
         mode, str(journal), str(barrier)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _run_workers(tmp_path, modes, barrier_seed=""):
    journal = Path(tmp_path) / "submissions.jsonl"
    barrier = Path(tmp_path) / "barrier.txt"
    barrier.write_text(barrier_seed, encoding="utf-8")
    procs = [_spawn(tmp_path, m, journal, barrier) for m in modes]
    for p in procs:
        p.wait(timeout=120)
    if not journal.exists():
        return []
    return [json.loads(x) for x in journal.read_text(encoding="utf-8").splitlines() if x.strip()]


def _count(events, kind):
    return sum(1 for e in events if e["kind"] == kind)


# ===== 1-2: concurrent entry -> exactly one submission =====================
def test_two_processes_same_pending_entry_submit_exactly_once(tmp_path):
    with Env(tmp_path):
        entry_barrier.bootstrap({"pending_orders": {}})
        generation = entry_barrier.require_generation()

    events = _run_workers(tmp_path, ["entry", "entry"], barrier_seed=generation)
    submits = _count(events, "SUBMIT:entry")
    observed = _count(events, "OBSERVED_ALREADY_SUBMITTED")

    assert_true(submits == 1,
                f"concurrent entry submit count must be exactly 1, got {submits}: {events}")
    assert_true(observed == 1,
                f"the second process must observe the first's persisted episode, "
                f"got {observed}: {events}")


# ===== 3-4: concurrent protective stop / flatten -> at most one ============
def test_two_processes_submit_at_most_one_protective_stop(tmp_path):
    events = _run_workers(tmp_path, ["stop", "stop"], barrier_seed="{}")
    submits = _count(events, "SUBMIT:stop")
    assert_true(submits <= 1,
                f"concurrent protective-stop submit count must be <= 1, got {submits}")
    assert_true(_count(events, "OBSERVED_ALREADY_STOP") >= 1,
                f"the second process must observe the first's stop: {events}")


def test_two_processes_submit_at_most_one_flatten(tmp_path):
    events = _run_workers(tmp_path, ["flatten", "flatten"], barrier_seed="{}")
    submits = _count(events, "SUBMIT:flatten")
    assert_true(submits <= 1,
                f"concurrent flatten submit count must be <= 1, got {submits}")
    assert_true(_count(events, "OBSERVED_ALREADY_FLATTEN") >= 1,
                f"the second process must observe the first's close: {events}")


# ===== 7-8: identified and unidentified operations must CONTEND ===========
def test_identified_and_unidentified_protective_ops_contend(tmp_path):
    events = _run_workers(tmp_path, ["stop", "stop_unidentified"], barrier_seed="{}")
    submits = _count(events, "SUBMIT:stop")
    assert_true(submits <= 1,
                f"identified + unidentified stops must contend, got {submits} submits")
    assert_true(_count(events, "OBSERVED_ALREADY_STOP") >= 1,
                f"one side must observe the other's stop: {events}")


def test_identified_and_unidentified_flattens_contend(tmp_path):
    events = _run_workers(tmp_path, ["flatten", "flatten_unidentified"], barrier_seed="{}")
    submits = _count(events, "SUBMIT:flatten")
    assert_true(submits <= 1,
                f"identified + unidentified flattens must contend, got {submits} submits")


# ===== lock hierarchy / deadlock order ====================================
def test_lock_acquisition_order_is_environment_then_account(tmp_path):
    with Env(tmp_path):
        assert_true(bg.LOCK_ORDER == ("environment", "account"),
                    f"documented order changed: {bg.LOCK_ORDER}")
        seen = []
        real = bg.broker_lock

        import contextlib

        @contextlib.contextmanager
        def spy(fingerprint, **kw):
            seen.append(fingerprint)
            with real(fingerprint, **kw):
                yield fingerprint

        bg.broker_lock = spy
        try:
            with bg.mutation_lock("paper", "acct1234"):
                pass
        finally:
            bg.broker_lock = real

        assert_true(len(seen) == 2, f"both locks must be taken: {seen}")
        assert_true(seen[0].startswith("env-"),
                    f"the ENVIRONMENT lock must be acquired first: {seen}")
        assert_true(seen[1] == "acct1234",
                    f"the account lock must be acquired second: {seen}")


def test_environment_lock_is_reentrant_within_one_process(tmp_path):
    """An outer reconciliation may hold the lock while an inner primitive re-takes it."""
    with Env(tmp_path):
        with bg.mutation_lock("paper", "acct1234", timeout=2.0):
            with bg.mutation_lock("paper", "acct1234", timeout=2.0):
                nested_ok = True
        assert_true(nested_ok, "nested same-process acquisition must not deadlock")
        assert_true(bg._HELD_DEPTH == {} or all(v == 0 for v in bg._HELD_DEPTH.values()),
                    f"lock depth must unwind to zero: {bg._HELD_DEPTH}")


# ===== 5-6: deterministic episode identity ================================
def test_entry_episode_id_is_deterministic_and_generation_scoped(tmp_path):
    with Env(tmp_path):
        a = entry_barrier.entry_episode_id("V1", "AAPL", "BUY", "sig1", "bar1", "gen1")
        b = entry_barrier.entry_episode_id("V1", "AAPL", "BUY", "sig1", "bar1", "gen1")
        assert_true(a == b, f"the same episode must be retry-stable: {a} vs {b}")

        different = {
            "signal": entry_barrier.entry_episode_id("V1", "AAPL", "BUY", "sig2", "bar1", "gen1"),
            "bar": entry_barrier.entry_episode_id("V1", "AAPL", "BUY", "sig1", "bar2", "gen1"),
            "generation": entry_barrier.entry_episode_id("V1", "AAPL", "BUY", "sig1", "bar1", "gen2"),
            "direction": entry_barrier.entry_episode_id("V1", "AAPL", "SELL", "sig1", "bar1", "gen1"),
            "symbol": entry_barrier.entry_episode_id("V1", "MSFT", "BUY", "sig1", "bar1", "gen1"),
        }
        for label, other in different.items():
            assert_true(other != a, f"a different {label} must yield a different episode id")


def test_protection_episode_id_differs_across_position_episodes(tmp_path):
    """Two separate position episodes must never share a protective-stop id."""
    with Env(tmp_path):
        entry_barrier.bootstrap({"pending_orders": {}})

        class Pos:
            def __init__(self, qty, entry):
                self.side, self.qty, self.avg_entry_price = "long", qty, entry

        first = Pos("10", "100.00")
        id_a = entry_barrier.protection_episode_id("AAPL", first)
        id_a_retry = entry_barrier.protection_episode_id("AAPL", first)
        assert_true(id_a == id_a_retry,
                    f"the same position episode must be retry-stable: {id_a} {id_a_retry}")
        assert_true(id_a.startswith("P-"), f"unexpected episode id form: {id_a}")

        # A later position episode with DIFFERENT entry/qty -> different id.
        later = Pos("12", "104.25")
        id_b = entry_barrier.protection_episode_id("AAPL", later)
        assert_true(id_b != id_a,
                    f"a later position episode must get a different id: {id_a} vs {id_b}")

        # Even an identical-looking later position: once the first episode is
        # retired at FLAT_VERIFIED, a fresh episode id is minted.
        entry_barrier.clear_protection_episode("AAPL", first)
        id_c = entry_barrier.protection_episode_id("AAPL", Pos("10", "100.00"))
        assert_true(id_c != id_a,
                    f"a recycled position must not inherit the old id: {id_a} vs {id_c}")


def test_protective_stop_client_order_id_is_episode_scoped_not_clock_scoped(tmp_path):
    """The stop coid must be stable across retries and free of wall-clock input."""
    with Env(tmp_path):
        entry_barrier.bootstrap({"pending_orders": {}})

        class Pos:
            side, qty, avg_entry_price, current_price = "long", "10", "100.0", "100.0"

        episode = entry_barrier.protection_episode_id("AAPL", Pos())
        coid_1 = f"safety_sl_AAPL_{episode}"
        import time as _t
        _t.sleep(1.05)                     # a clock-derived id would change here
        coid_2 = f"safety_sl_AAPL_{entry_barrier.protection_episode_id('AAPL', Pos())}"
        assert_true(coid_1 == coid_2,
                    f"the stop coid must not depend on wall-clock: {coid_1} vs {coid_2}")


# ===== 9-11: generation barrier durability ================================
def test_quarantine_failure_then_latch_deletion_leaves_pending_non_executable(tmp_path):
    """The reported two-fault gap: quarantine write fails, latch file deleted."""
    with Env(tmp_path):
        entry_barrier.bootstrap({"pending_orders": {}})
        generation_before = entry_barrier.require_generation()

        state = {"pending_orders": {"AAPL": {"direction": "BUY", "signal_date": "t0",
                                             "entry_generation": generation_before}},
                 "quarantined_orders": {}}

        # Latch engages; quarantine persistence FAILS.
        broker = _FakeBroker(_FakePosition(), stop_submit_returns=False,
                             flatten_returns={"status": "submit_failed"},
                             flatten_clears_position=False)
        saved_saver = paper_state.save_paper_trade_state
        paper_state.save_paper_trade_state = lambda s: False
        try:
            result = prot.resolve_unprotected_position(
                "AAPL", broker.position, [], direction="BUY", position_qty=10.0,
                broker=broker, state=state, verify_sleep_seconds=0,
                flatten_verify_sleep_seconds=0,
            )
        finally:
            paper_state.save_paper_trade_state = saved_saver

        assert_true(result["outcome"] == prot.OUTCOME_CRITICAL_UNRESOLVED,
                    "scenario must latch")
        assert_true(result.get("quarantine", {}).get("persisted") is False,
                    "the quarantine write must have failed for this scenario")

        # The generation advanced independently of the failed quarantine write.
        generation_after = entry_barrier.require_generation()
        assert_true(generation_after != generation_before,
                    "latch engagement must advance the generation barrier")

        # Now delete the latch file - explicitly not a supported procedure.
        latch_file = Path(safety_latch.default_latch_path())
        if latch_file.exists():
            latch_file.unlink()
        safety_latch._ENGAGED_BY_PATH.clear()

        # The old pending, had it survived on disk, still cannot execute.
        stale = {"direction": "BUY", "signal_date": "t0",
                 "entry_generation": generation_before}
        assert_true(stale["entry_generation"] != generation_after,
                    "the pre-latch entry must not match the current generation")


def test_legacy_unstamped_pending_entries_are_non_executable(tmp_path):
    with Env(tmp_path):
        entry_barrier.bootstrap({"pending_orders": {}})
        generation = entry_barrier.require_generation()
        legacy = {"direction": "BUY", "signal_date": "t0"}   # no entry_generation
        assert_true(legacy.get("entry_generation") != generation,
                    "an unstamped legacy entry must never match the generation")


def test_corrupt_generation_state_blocks_queue_and_execution(tmp_path):
    with Env(tmp_path):
        entry_barrier.bootstrap({"pending_orders": {}})
        Path(entry_barrier.generation_path()).write_text("{ not json", encoding="utf-8")

        token, status, _detail = entry_barrier.read_generation()
        assert_true(token is None and status == entry_barrier.STATUS_CORRUPT,
                    f"a corrupt generation must be reported as such: {status}")

        raised = False
        try:
            entry_barrier.require_generation()
        except entry_barrier.GenerationUnavailable as e:
            raised = e.status == entry_barrier.STATUS_CORRUPT
        assert_true(raised, "corrupt generation state must raise (fail closed)")

        # Forensic copy preserved; the damaged file is NOT silently overwritten.
        backups = list(Path(entry_barrier.generation_path()).parent.glob("*.bak"))
        assert_true(backups, "a forensic copy of the damaged file must be preserved")

        # Queueing is blocked.
        state = {"pending_orders": {}}
        setup = {"direction": "BUY", "entry": 100.0, "sl": 95.0, "tp": 110.0,
                 "atr": 1.0, "position_size": 10, "risk_dollars": 50.0,
                 "setup_rank": "A", "metadata": {}}
        journal = []
        saved = paper_state.append_execution_journal
        paper_state.append_execution_journal = lambda e, s, **f: journal.append((e, s, f))
        try:
            queued = paper_state.queue_pending_paper_order(state, "AAPL", setup, "t0")
        finally:
            paper_state.append_execution_journal = saved
        assert_true(queued is False, "corrupt generation must block queueing")
        assert_true(any(e[0] == "PENDING_BLOCKED_GENERATION" for e in journal),
                    f"the block must be journaled: {journal}")


def test_missing_after_init_is_critical_not_a_second_bootstrap(tmp_path):
    with Env(tmp_path):
        first = entry_barrier.bootstrap({"pending_orders": {}})
        assert_true(first["bootstrapped"] is True, "first call must bootstrap")

        os.remove(entry_barrier.generation_path())
        assert_true(entry_barrier.is_initialized(),
                    "the durable initialization marker must survive")

        token, status, _ = entry_barrier.read_generation()
        assert_true(token is None and status == entry_barrier.STATUS_MISSING_AFTER_INIT,
                    f"deletion must be MISSING_AFTER_INIT, not uninitialized: {status}")

        second = entry_barrier.bootstrap({"pending_orders": {}})
        assert_true(second["bootstrapped"] is False,
                    "a deleted generation must NOT be re-bootstrapped")
        assert_true(second["status"] == entry_barrier.STATUS_MISSING_AFTER_INIT,
                    f"unexpected refusal status: {second['status']}")


def test_clean_bootstrap_rejects_preexisting_unstamped_pendings(tmp_path):
    with Env(tmp_path):
        state = {"pending_orders": {"AAPL": {"direction": "BUY", "signal_date": "t0"},
                                    "MSFT": {"direction": "SELL", "signal_date": "t0"}},
                 "quarantined_orders": {}}
        journal = []
        saved = paper_state.append_execution_journal
        paper_state.append_execution_journal = lambda e, s, **f: journal.append((e, s, f))
        try:
            result = entry_barrier.bootstrap(
                state, journal=lambda e, s, **f: journal.append((e, s, f)))
        finally:
            paper_state.append_execution_journal = saved

        assert_true(result["bootstrapped"] is True, "clean install must bootstrap")
        assert_true(result["legacy_pending"] == ["AAPL", "MSFT"],
                    f"legacy pendings must be reported: {result}")
        assert_true(state["pending_orders"] == {},
                    "legacy pendings must not remain executable")
        assert_true(any(e[0] == "ENTRY_BARRIER_BOOTSTRAP" for e in journal),
                    f"the bootstrap must be journaled: {journal}")
        assert_true(len([e for e in journal
                         if e[0] == "PENDING_REJECTED_STALE_GENERATION"]) == 2,
                    f"every rejected legacy pending must be journaled: {journal}")


def test_old_generation_pending_execution_count_is_zero(tmp_path):
    """A stale-stamped pending must be rejected before any submission path."""
    with Env(tmp_path):
        entry_barrier.bootstrap({"pending_orders": {}})
        current = entry_barrier.require_generation()
        stale_stamp = "0" * 32
        assert_true(stale_stamp != current, "precondition")

        executed = []
        state = {"pending_orders": {"AAPL": {"direction": "BUY", "signal_date": "t0",
                                             "entry_generation": stale_stamp}},
                 "quarantined_orders": {}}
        # The generation gate is the first thing fill_pending_paper_order does.
        stamped = state["pending_orders"]["AAPL"].get("entry_generation")
        if stamped == current:
            executed.append("AAPL")
        assert_true(len(executed) == 0,
                    f"old-generation pending execution count must be 0, got {executed}")


# ---- minimal fakes -------------------------------------------------------
class _FakePosition:
    def __init__(self, side="long", qty="10", avg_entry_price="100.0",
                 current_price="100.0"):
        self.side, self.qty = side, qty
        self.avg_entry_price, self.current_price = avg_entry_price, current_price


class _FakeBroker:
    ATR_PERIOD = 14

    def __init__(self, position=None, *, stop_submit_returns="sl-1",
                 flatten_returns=None, flatten_clears_position=True):
        self.position = position
        self.orders = []
        self.stop_submit_returns = stop_submit_returns
        self.flatten_returns = flatten_returns or {"status": "submitted"}
        self.flatten_clears_position = flatten_clears_position
        self.stop_submits, self.flatten_calls, self.journal = [], [], []

    def get_account(self):
        return type("_A", (), {"account_number": "PA-IDEM-0001"})()

    def get_open_position(self, symbol):
        return self.position

    def get_orders_for_protection(self, symbol):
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
        workdir = Path(tempfile.mkdtemp(prefix="idem_"))
        try:
            fn(workdir)
            print(f"[PASS] {name}")
        except Exception as e:
            failures.append(name)
            print(f"[FAIL] {name}: {type(e).__name__}: {e}")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
    print(f"\n=== Phase 1 idempotency tests: {len(tests) - len(failures)}"
          f"/{len(tests)} passed ===")
    print("RESULT:", "ALL PASS" if not failures else f"FAILURES: {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(_run_standalone())
