"""P0 Phase 1: submission-boundary authorization, cross-process lock, latch identity.

Proves the Phase 1 safety boundary:

  * RISK_INCREASING_ENTRY and UNKNOWN are blocked by an engaged / corrupt /
    foreign / environment-mismatched / legacy / unverifiable latch,
  * PROTECTIVE_ORDER, RISK_REDUCING_EXIT and EMERGENCY_FLATTEN are never
    latch-blocked, but do serialize on the account lock,
  * the authoritative check happens INSIDE the account-scoped OS lock,
    immediately before the submit - an early orchestration gate is not enough,
  * pending entries are quarantined when the latch engages and cannot come back,
  * the daily bot refuses every risk-increasing action at runtime,
  * clear(operator_ack=True) cannot clear the latch.

Hermetic: STOCK_BOT_STATE_DIR is redirected into tmp_path, so the latch and every
lock file live there; the legacy latch path is monkeypatched; the journal is a
list or a tmp file. No production runtime file is read or written, no network
call is made, and no Alpaca credential is used.

Concurrency methodology: the multi-process tests spawn REAL `python` subprocesses
that contend on the REAL OS lock (msvcrt.locking on Windows, fcntl.flock on
POSIX). They record enter/exit timestamps into a shared file, and the test
asserts the critical sections never overlap. Nothing is simulated with threads.

Run:  python tests/test_phase1_entry_boundary.py   (standalone)
      pytest tests/test_phase1_entry_boundary.py    (collected too)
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
from state import paper_state                     # noqa: E402

try:
    import pytest
except ImportError:                               # pragma: no cover
    pytest = None


ACCOUNT = "PA123456789"


class FakeAccount:
    def __init__(self, account_number=ACCOUNT):
        self.account_number = account_number


def identity(account=ACCOUNT, environment="paper", deployment="STOCK_1H_V1"):
    return bg.resolve_identity(
        account_reader=lambda: FakeAccount(account),
        environment=environment,
        deployment=deployment,
    )


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


def assert_raises(exc, fn, message):
    try:
        fn()
    except exc:
        return
    except Exception as e:
        raise AssertionError(f"{message} (raised {type(e).__name__}: {e})")
    raise AssertionError(message)


class Env:
    """Redirects all Phase 1 runtime state into tmp_path. Restores on exit."""

    def __init__(self, tmp_path):
        self.tmp = Path(tmp_path)
        self.state = self.tmp / "state"
        self.legacy = self.tmp / "legacy_runtime_safety_latch.json"
        self._saved_env = None
        self._saved_legacy = None

    def __enter__(self):
        self._saved_env = os.environ.get("STOCK_BOT_STATE_DIR")
        self._saved_legacy = safety_latch.LEGACY_LATCH_PATH
        os.environ["STOCK_BOT_STATE_DIR"] = str(self.state)
        safety_latch.LEGACY_LATCH_PATH = str(self.legacy)
        safety_latch._ENGAGED_BY_PATH.clear()
        # Redirect the execution journal away from the real repo CSV (see
        # test_phase1_idempotency.Env for the rationale).
        import state.journal as _journal
        self._journal_mod = _journal
        self._saved_journal = _journal.EXECUTION_LOG_FILE
        _journal.EXECUTION_LOG_FILE = str(self.tmp / "execution_journal_test.csv")
        # Redirect the paper-trade state file for the same reason. The chain
        # protection._latch_critical -> safety_latch.critical_entry_block ->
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
        self._journal_mod.EXECUTION_LOG_FILE = self._saved_journal
        self._paper_state_mod.PAPER_TRADE_STATE_FILE = self._saved_paper_state
        self._telemetry_mod.TELEMETRY_FILE = self._saved_telemetry
        if self._saved_env is None:
            os.environ.pop("STOCK_BOT_STATE_DIR", None)
        else:
            os.environ["STOCK_BOT_STATE_DIR"] = self._saved_env
        return False

    def engage(self, ident=None, symbol="AAPL"):
        return safety_latch.engage(symbol, detail="test", identity=ident)

    def forget_in_process(self):
        """Simulate a fresh process: only the on-disk latch remains."""
        safety_latch._ENGAGED_BY_PATH.clear()


def entry(ident=None, submit=None):
    return bg.authorized_submit(
        bg.RISK_INCREASING_ENTRY, "test entry",
        submit or (lambda: "SUBMITTED"), identity=ident, lock_timeout=5.0,
    )


# ===== 1-4, 21: intent-level authorization ================================
def test_engaged_latch_blocks_direct_bracket_submission(tmp_path):
    with Env(tmp_path) as env:
        ident = identity()
        assert_true(entry(ident) == "SUBMITTED", "clean state must permit an entry")
        env.engage(ident)
        assert_raises(bg.OrderBlocked, lambda: entry(ident),
                      "an engaged latch must block RISK_INCREASING_ENTRY")


def test_unknown_intent_fails_closed(tmp_path):
    with Env(tmp_path) as env:
        ident = identity()
        env.engage(ident)
        for bad in (None, "", "typo", "risk_increasing_entry", 0):
            assert_true(bg.normalize_intent(bad) == bg.UNKNOWN,
                        f"{bad!r} must normalize to UNKNOWN")
            assert_raises(bg.OrderBlocked, lambda b=bad: bg.authorized_submit(
                b, "unclassified", lambda: "SUBMITTED", identity=ident),
                f"intent {bad!r} must be blocked")


def test_protective_and_reducing_intents_are_never_blocked(tmp_path):
    with Env(tmp_path) as env:
        ident = identity()
        env.engage(ident)
        for intent in (bg.PROTECTIVE_ORDER, bg.RISK_REDUCING_EXIT,
                       bg.EMERGENCY_FLATTEN):
            got = bg.authorized_submit(intent, f"test {intent}",
                                       lambda: "SUBMITTED", identity=ident)
            assert_true(got == "SUBMITTED",
                        f"{intent} must remain permitted under an engaged latch")


def test_new_queue_attempts_are_blocked_while_latched(tmp_path):
    with Env(tmp_path) as env:
        env.engage(identity())
        state = {"pending_orders": {}}
        setup = {"direction": "BUY", "entry": 100.0, "sl": 95.0, "tp": 110.0,
                 "atr": 1.0, "position_size": 10, "risk_dollars": 50.0,
                 "setup_rank": "A", "metadata": {}}
        journal = []
        _patch_journal(journal)
        try:
            queued = paper_state.queue_pending_paper_order(state, "AAPL", setup, "t0")
        finally:
            _unpatch_journal()
        assert_true(queued is False, "queueing must be refused while latched")
        assert_true(state["pending_orders"] == {}, "no pending entry may be created")
        assert_true(any(e[0] == "PENDING_BLOCKED_LATCH" for e in journal),
                    f"the refusal must be journaled: {journal}")


# ===== 5: early gate is not the authoritative check =======================
def test_early_gate_passes_then_peer_latches_and_boundary_blocks(tmp_path):
    """Process A clears the orchestration gate; peer B latches; A is still blocked."""
    with Env(tmp_path) as env:
        import stock_bot_1h as bot
        ident = identity()
        allowed, _ = bot.live_entries_allowed()
        assert_true(allowed is True, "process A must pass the early gate first")

        # Peer process B engages the latch in the window between gate and submit.
        env.forget_in_process()
        safety_latch.engage("MSFT", detail="peer process", identity=ident)
        env.forget_in_process()          # A never saw B's in-process state

        assert_raises(bg.OrderBlocked, lambda: entry(ident),
                      "the boundary re-read from disk must block A's submit")


# ===== 6-8, 17: real multi-process concurrency ============================
_WORKER = r'''
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
os.environ["STOCK_BOT_STATE_DIR"] = sys.argv[2]
from execution import broker_guard as bg
mode, log, fp = sys.argv[3], sys.argv[4], sys.argv[5]
hold = float(sys.argv[6])

def record(tag):
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"pid": os.getpid(), "tag": tag, "t": time.time()}) + "\n")

def submit():
    record("enter")
    time.sleep(hold)
    record("exit")
    return "ok"

intent = {"entry": bg.RISK_INCREASING_ENTRY, "stop": bg.PROTECTIVE_ORDER,
          "flatten": bg.EMERGENCY_FLATTEN, "hold": bg.PROTECTIVE_ORDER}[mode]
try:
    if mode == "hold":
        with bg.broker_lock(fp, timeout=5.0):
            record("held")
            time.sleep(hold)
    else:
        bg.authorized_submit(intent, mode, submit,
                             identity={"fingerprint": fp, "environment": "paper",
                                       "account_id": "PA123456789",
                                       "deployment": "T"},
                             lock_timeout=15.0)
except bg.OrderBlocked as e:
    record("blocked")
except bg.LockUnavailable as e:
    record("lock_unavailable")
'''


def _spawn(tmp_path, mode, log, fingerprint, hold=0.6):
    script = Path(tmp_path) / "worker.py"
    if not script.exists():
        script.write_text(_WORKER, encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, str(script), str(ROOT), str(Path(tmp_path) / "state"),
         mode, str(log), fingerprint, str(hold)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _events(log):
    if not Path(log).exists():
        return []
    return [json.loads(line) for line in
            Path(log).read_text(encoding="utf-8").splitlines() if line.strip()]


def _assert_serialized(events, label):
    """No two critical sections may overlap in wall-clock time."""
    spans = {}
    for e in events:
        if e["tag"] == "enter":
            spans[e["pid"]] = [e["t"], None]
        elif e["tag"] == "exit" and e["pid"] in spans:
            spans[e["pid"]][1] = e["t"]
    ordered = sorted((s for s in spans.values() if s[1] is not None))
    for i in range(1, len(ordered)):
        assert_true(ordered[i][0] >= ordered[i - 1][1] - 1e-6,
                    f"{label}: critical sections overlapped -> lock did not hold")
    return len(ordered)


def _concurrent(tmp_path, mode, count=2, hold=0.6):
    log = Path(tmp_path) / f"{mode}.log"
    procs = [_spawn(tmp_path, mode, log, "cafefeed0000" + mode[:4], hold)
             for _ in range(count)]
    for p in procs:
        p.wait(timeout=90)
    return _events(log)


def test_two_concurrent_processes_cannot_submit_entries_simultaneously(tmp_path):
    events = _concurrent(tmp_path, "entry")
    completed = _assert_serialized(events, "entry")
    assert_true(completed == 2, f"both workers should have run serially: {events}")


def test_two_concurrent_recovery_processes_cannot_duplicate_protective_stops(tmp_path):
    events = _concurrent(tmp_path, "stop")
    completed = _assert_serialized(events, "protective stop")
    assert_true(completed == 2, f"stop submissions must serialize: {events}")


def test_two_concurrent_recovery_processes_cannot_duplicate_flattens(tmp_path):
    events = _concurrent(tmp_path, "flatten")
    completed = _assert_serialized(events, "flatten")
    assert_true(completed == 2, f"flatten submissions must serialize: {events}")


def test_abrupt_termination_releases_lock_without_stale_pid_cleanup(tmp_path):
    """Kill a lock holder outright; the next acquirer must not need any cleanup."""
    log = Path(tmp_path) / "hold.log"
    fingerprint = "deadbeefcafe0001"
    holder = _spawn(tmp_path, "hold", log, fingerprint, hold=30.0)
    try:
        deadline = time.time() + 30
        while time.time() < deadline and not any(
                e["tag"] == "held" for e in _events(log)):
            time.sleep(0.05)
        assert_true(any(e["tag"] == "held" for e in _events(log)),
                    "the holder never acquired the lock")
        holder.kill()          # SIGKILL / TerminateProcess: no cleanup handler runs
        holder.wait(timeout=30)
    finally:
        if holder.poll() is None:  # pragma: no cover
            holder.kill()

    os.environ["STOCK_BOT_STATE_DIR"] = str(Path(tmp_path) / "state")
    try:
        with bg.broker_lock(fingerprint, timeout=15.0):
            acquired = True
    finally:
        os.environ.pop("STOCK_BOT_STATE_DIR", None)
    assert_true(acquired, "the OS must release the lock on abrupt termination")


# ===== 9-11: lock and identity failures ==================================
def test_lock_acquisition_failure_blocks_entry(tmp_path):
    with Env(tmp_path):
        ident = identity()
        saved = bg._os_lock
        bg._os_lock = lambda h: (_ for _ in ()).throw(OSError("busy"))
        try:
            assert_raises(bg.LockUnavailable,
                          lambda: bg.authorized_submit(
                              bg.RISK_INCREASING_ENTRY, "entry",
                              lambda: "SUBMITTED", identity=ident, lock_timeout=0.05),
                          "an unacquirable lock must block the entry")
        finally:
            bg._os_lock = saved


def test_lock_failure_is_not_verified_protection_or_flatten(tmp_path):
    with Env(tmp_path):
        broker = _FakeBroker(_FakePosition(), stop_submit_returns=False,
                             flatten_clears_position=True)
        saved = bg._os_lock
        bg._os_lock = lambda h: (_ for _ in ()).throw(OSError("busy"))
        try:
            result = prot.resolve_unprotected_position(
                "AAPL", broker.position, [], direction="BUY", position_qty=10.0,
                broker=broker, identity=identity(),
                guard={"lock_timeout": 0.05},
                verify_sleep_seconds=0, flatten_verify_sleep_seconds=0,
            )
        finally:
            bg._os_lock = saved
        assert_true(result["outcome"] == prot.OUTCOME_CRITICAL_UNRESOLVED,
                    f"a lock failure must not read as verified: {result['outcome']}")
        assert_true("LockUnavailable" in result["flatten_status"],
                    f"the lock failure must be recorded: {result['flatten_status']}")
        assert_true(broker.flatten_calls == [],
                    "no flatten may have reached the broker without the lock")


def test_broker_identity_read_failure_blocks_entry(tmp_path):
    with Env(tmp_path):
        def broken():
            raise ConnectionError("account endpoint down")
        assert_raises(bg.IdentityUnavailable,
                      lambda: bg.resolve_identity(account_reader=broken),
                      "an unreadable account must raise")
        assert_raises(bg.OrderBlocked,
                      lambda: bg.authorized_submit(
                          bg.RISK_INCREASING_ENTRY, "entry", lambda: "SUBMITTED",
                          account_reader=broken),
                      "unverifiable identity must block the entry")
        assert_raises(bg.IdentityUnavailable,
                      lambda: bg.resolve_identity(account_reader=lambda: FakeAccount("")),
                      "a blank account id must raise")


# ===== 12-15: latch identity verdicts ====================================
def test_foreign_account_latch_blocks_entry(tmp_path):
    with Env(tmp_path) as env:
        env.engage(identity(account="PA999999999"))
        env.forget_in_process()
        verdict = safety_latch.entry_verdict(identity(account=ACCOUNT))
        assert_true(verdict and safety_latch.REASON_FOREIGN_ACCOUNT in verdict,
                    f"a foreign-account latch must block: {verdict}")
        assert_raises(bg.OrderBlocked, lambda: entry(identity(account=ACCOUNT)),
                      "a foreign latch must block the submission boundary")


def test_environment_mismatched_latch_blocks_entry(tmp_path):
    with Env(tmp_path) as env:
        env.engage(identity(environment="live"))
        env.forget_in_process()
        verdict = safety_latch.entry_verdict(identity(environment="paper"))
        assert_true(verdict and safety_latch.REASON_ENVIRONMENT_MISMATCH in verdict,
                    f"an environment mismatch must block: {verdict}")


def test_legacy_identityless_latch_blocks_as_legacy_unknown_identity(tmp_path):
    with Env(tmp_path) as env:
        # (a) a pre-Phase-1 latch file sitting in the repo
        env.legacy.write_text(json.dumps({"engaged": True}), encoding="utf-8")
        verdict = safety_latch.entry_verdict(identity())
        assert_true(verdict and safety_latch.REASON_LEGACY_UNKNOWN_IDENTITY in verdict,
                    f"a legacy in-repo latch must block: {verdict}")
        assert_raises(bg.OrderBlocked, lambda: entry(identity()),
                      "the legacy latch must block the boundary")
        assert_true(env.legacy.exists(),
                    "the legacy latch must NOT be auto-deleted during migration")
        env.legacy.unlink()

        # (b) a current-location latch written without identity
        env.engage(None)
        env.forget_in_process()
        verdict = safety_latch.entry_verdict(identity())
        assert_true(verdict and safety_latch.REASON_LEGACY_UNKNOWN_IDENTITY in verdict,
                    f"an identity-less latch must block: {verdict}")


def test_corrupt_latch_blocks_entry(tmp_path):
    with Env(tmp_path) as env:
        path = Path(safety_latch.default_latch_path())
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{ not json", encoding="utf-8")
        env.forget_in_process()
        assert_true(safety_latch.entry_verdict(identity()) is not None,
                    "a corrupt latch must block")
        assert_raises(bg.OrderBlocked, lambda: entry(identity()),
                      "a corrupt latch must block the boundary")


def test_identity_unverifiable_against_engaged_latch_blocks(tmp_path):
    with Env(tmp_path) as env:
        env.engage(identity())
        env.forget_in_process()
        verdict = safety_latch.entry_verdict(None)
        assert_true(verdict and safety_latch.REASON_IDENTITY_UNVERIFIABLE in verdict,
                    f"unverifiable caller identity must block: {verdict}")


# ===== 16: path stability under a different working directory ============
def test_different_working_directory_resolves_same_paths(tmp_path):
    with Env(tmp_path):
        elsewhere = Path(tmp_path) / "cwd_elsewhere"
        elsewhere.mkdir()
        before = (safety_latch.default_latch_path(), bg.lock_path("abc123"),
                  bg.state_dir())
        cwd = os.getcwd()
        try:
            os.chdir(elsewhere)
            after = (safety_latch.default_latch_path(), bg.lock_path("abc123"),
                     bg.state_dir())
        finally:
            os.chdir(cwd)
        assert_true(before == after,
                    f"paths must be cwd-independent:\n  {before}\n  {after}")
        assert_true(all(os.path.isabs(p) for p in after), "paths must be absolute")
        assert_true(str(ROOT) not in after[0],
                    f"the live latch must live outside the repo: {after[0]}")


# ===== 18-20: pending-entry quarantine ===================================
def _make_state(symbols=("AAPL", "MSFT")):
    return {
        "pending_orders": {
            s: {"direction": "BUY", "signal_date": "t0", "atr_at_signal": 1.0,
                "modeled_entry": 100.0, "setup_rank": "A", "metadata": {}}
            for s in symbols
        },
        "quarantined_orders": {},
    }


_JOURNAL_SAVED = None


def _patch_journal(sink):
    global _JOURNAL_SAVED
    _JOURNAL_SAVED = paper_state.append_execution_journal
    paper_state.append_execution_journal = (
        lambda event, symbol, **f: sink.append((event, symbol, f))
    )


def _unpatch_journal():
    global _JOURNAL_SAVED
    if _JOURNAL_SAVED is not None:
        paper_state.append_execution_journal = _JOURNAL_SAVED
        _JOURNAL_SAVED = None


def test_existing_pending_entries_are_quarantined_when_latch_engages(tmp_path):
    with Env(tmp_path):
        state = _make_state()
        journal, saved = [], []
        _patch_journal(journal)
        try:
            result = paper_state.quarantine_pending_entries(
                state, "CRITICAL_UNRESOLVED:AAPL",
                saver=lambda s: (saved.append(s) or True),
            )
        finally:
            _unpatch_journal()

        assert_true(state["pending_orders"] == {},
                    f"no executable pending may remain: {state['pending_orders']}")
        assert_true(len(state["quarantined_orders"]) == 2,
                    "both entries must be retained as quarantined")
        assert_true(result["persisted"] is True and result["quarantined"] == ["AAPL", "MSFT"],
                    f"unexpected result: {result}")
        assert_true(len([e for e in journal if e[0] == "PENDING_QUARANTINED"]) == 2,
                    f"every affected entry must be journaled: {journal}")
        assert_true(saved, "the quarantine must be persisted atomically")


def test_prelatch_pending_cannot_execute_after_latch_file_deletion(tmp_path):
    with Env(tmp_path) as env:
        state = _make_state(("AAPL",))
        broker = _FakeBroker(_FakePosition(), stop_submit_returns=False,
                             flatten_returns={"status": "submit_failed"},
                             flatten_clears_position=False)
        journal, saved = [], []
        _patch_journal(journal)
        try:
            result = prot.resolve_unprotected_position(
                "AAPL", broker.position, [], direction="BUY", position_qty=10.0,
                broker=broker, identity=identity(), state=state,
                verify_sleep_seconds=0, flatten_verify_sleep_seconds=0,
            )
        finally:
            _unpatch_journal()

        assert_true(result["outcome"] == prot.OUTCOME_CRITICAL_UNRESOLVED,
                    "scenario must latch")
        assert_true(state["pending_orders"] == {},
                    "the pre-latch pending must have been quarantined at engagement")

        # Someone deletes the latch file (explicitly NOT a supported procedure).
        latch_file = Path(safety_latch.default_latch_path())
        if latch_file.exists():
            latch_file.unlink()
        env.forget_in_process()
        assert_true(safety_latch.entry_verdict(identity()) is None,
                    "precondition: deleting the file removes the latch")
        assert_true(state["pending_orders"] == {},
                    "deletion must NOT reactivate the pre-latch pending entry")
        assert_true(len(state["quarantined_orders"]) == 1,
                    "the quarantined intent stays quarantined, not executable")


def test_quarantine_write_failure_is_reported_not_silently_passed(tmp_path):
    with Env(tmp_path):
        state = _make_state(("AAPL",))
        journal = []
        _patch_journal(journal)
        try:
            result = paper_state.quarantine_pending_entries(
                state, "CRITICAL_UNRESOLVED:AAPL", saver=lambda s: False,
            )
        finally:
            _unpatch_journal()
        assert_true(result["persisted"] is False,
                    "a failed quarantine write must report persisted=False")
        assert_true(state["pending_orders"] == {},
                    "the in-memory pendings must still be removed (fail closed)")


# ===== 22-23: daily-bot freeze ===========================================
def test_daily_bot_cannot_submit_an_entry_during_the_freeze(tmp_path):
    import stock_bot_daily as daily
    # The freeze refusal is JOURNALED (daily._refuse_frozen ->
    # append_execution_journal), which appends to the real repo CSV unless the
    # journal is redirected. These two tests use no Env, so they redirect it
    # themselves.
    with Env(tmp_path):
        assert_true(daily.PHASE1_ENTRY_FREEZE is True,
                    "the freeze flag must be on")
        assert_raises(daily.DailyBotFrozen,
                      lambda: daily.submit_alpaca_bracket_order(
                          "AAPL", "BUY", 1, 110.0, 90.0, "coid"),
                      "the daily bot must refuse to submit a bracket order")


def test_daily_bot_cannot_create_or_execute_pending_entries(tmp_path):
    import stock_bot_daily as daily
    with Env(tmp_path):
        state = {"pending_orders": {}}
        assert_raises(daily.DailyBotFrozen,
                      lambda: daily.queue_pending_paper_order(
                          state, "AAPL",
                          {"direction": "BUY", "atr": 1.0, "entry": 100.0},
                          "t0"),
                      "the daily bot must refuse to create a pending entry")
        assert_true(state["pending_orders"] == {},
                    "no pending entry may be created")

        state = {"pending_orders": {"AAPL": {"direction": "BUY",
                                             "signal_date": "t0"}}}
        assert_raises(daily.DailyBotFrozen,
                      lambda: daily.fill_pending_paper_order(
                          state, "AAPL", {"date": "t1", "open": 100.0}),
                      "the daily bot must refuse to execute a pending entry")


# ===== 24: clearing is unavailable in Phase 1 ============================
def test_clear_with_operator_ack_cannot_clear_the_latch(tmp_path):
    with Env(tmp_path) as env:
        ident = identity()
        env.engage(ident)
        outcome = safety_latch.clear(operator_ack=True)
        assert_true(outcome["cleared"] is False, "clear must refuse")
        assert_true(outcome["status"] == safety_latch.CLEAR_UNAVAILABLE,
                    f"unexpected status: {outcome['status']}")
        assert_true(safety_latch.entry_verdict(ident) is not None,
                    "the latch must still be engaged after a refused clear")
        assert_raises(bg.OrderBlocked, lambda: entry(ident),
                      "entries must stay blocked after a refused clear")
        env.forget_in_process()
        assert_true(Path(safety_latch.default_latch_path()).exists(),
                    "the latch file must survive a refused clear")


# ===== 25: hermeticity ====================================================
def test_no_production_runtime_state_is_touched(tmp_path):
    watched = [ROOT / "runtime_safety_latch.json",
               ROOT / "execution_journal_stock_1h_v1.csv",
               ROOT / "paper_trade_state_stock_1h.json",
               ROOT / "paper_trade_state_stock.json",
               ROOT / "strategy_config.json"]
    before = {p: (p.exists(), p.stat().st_mtime_ns if p.exists() else None)
              for p in watched}
    with Env(tmp_path) as env:
        env.engage(identity())
        try:
            entry(identity())
        except bg.OrderBlocked:
            pass
    for p in watched:
        existed, mtime = before[p]
        assert_true(p.exists() == existed, f"{p.name}: existence changed")
        if existed:
            assert_true(p.stat().st_mtime_ns == mtime, f"{p.name}: was modified")
    assert_true(not Path(bg.state_dir()).joinpath("runtime_safety_latch.json").exists()
                or str(tmp_path) in bg.state_dir(),
                "the production latch dir must not have been written")


# ---- fakes reused from the Phase 0 recovery tests ------------------------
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
        return FakeAccount()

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
        self.stop_submits.append((symbol, sl_price))
        return self.stop_submit_returns

    def flatten_position_for_symbol(self, symbol):
        self.flatten_calls.append(symbol)
        if self.flatten_clears_position:
            self.position = None
        return self.flatten_returns

    def append_execution_journal(self, event, symbol, **fields):
        self.journal.append((event, symbol, fields))


# ---- standalone runner ---------------------------------------------------
def _run_standalone():
    import shutil
    import tempfile
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failures = []
    for name, fn in tests:
        workdir = Path(tempfile.mkdtemp(prefix="phase1_"))
        try:
            fn(workdir)
            print(f"[PASS] {name}")
        except Exception as e:
            failures.append(name)
            print(f"[FAIL] {name}: {type(e).__name__}: {e}")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
    print(f"\n=== Phase 1 entry-boundary tests: {len(tests) - len(failures)}"
          f"/{len(tests)} passed ===")
    print("RESULT:", "ALL PASS" if not failures else f"FAILURES: {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(_run_standalone())
