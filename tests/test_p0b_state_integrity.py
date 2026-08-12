"""P0-B: durable safety-state integrity + entry-generation race closure.

Every test calls the REAL production functions. There is no mirrored state
machine here:

  * state.entry_barrier.advance_generation
  * state.entry_barrier.record_episode
  * state.paper_state.queue_pending_paper_order
  * orchestration.entry_flow.fill_pending_paper_order
  * execution.safety_latch.critical_entry_block   (the shared transition)

Defects closed:
  1. advance_generation() overwrote damaged barrier state, destroying the
     evidence and turning a critical unknown into a healthy-looking barrier.
  2. record_episode() replaced an unreadable ledger with a fresh empty one,
     destroying the whole idempotency history.
  3. Entry-side critical paths engaged the latch WITHOUT advancing the
     generation or quarantining pending entries.
  4. The generation was validated ~290 lines before the submit and never
     re-read inside the environment mutation lock.
  5. Queue authorization (latch check -> generation read -> pending creation)
     was not atomic with the lock, so a latch racing a queue left an
     executable pending entry behind.

Race methodology: real `python` subprocesses. Process A pauses at a file
sentinel while holding no lock; Process B runs the real critical transition;
A then proceeds and must be blocked by the in-lock re-check. Nothing is
simulated with threads.

Hermetic: STOCK_BOT_STATE_DIR + the execution journal redirected under
tmp_path, fake broker ports only, no Alpaca, no network, no production file.
"""

from __future__ import annotations

import datetime

import json
import os
import subprocess
import sys
import time
from pathlib import Path



_TEST_NOW_UTC = datetime.datetime.now(
    datetime.timezone.utc
).replace(microsecond=0)

_TEST_SIGNAL_TIME = (
    _TEST_NOW_UTC - datetime.timedelta(hours=1)
).isoformat()

_TEST_CANDLE_TIME = _TEST_NOW_UTC.isoformat()

# Owning trading session for these fixtures. An arbitrary instant.
_TEST_SESSION_CLOSE = __import__("datetime").datetime(
    2026, 6, 6, 20, 0, tzinfo=__import__("datetime").timezone.utc)


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from execution import broker_guard as bg          # noqa: E402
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
        import state.journal as _journal
        self._journal_mod = _journal
        self._saved_journal = _journal.EXECUTION_LOG_FILE
        _journal.EXECUTION_LOG_FILE = str(self.tmp / "execution_journal_test.csv")
        self._cwd = os.getcwd()
        os.chdir(self.tmp)                # paper state file lands in tmp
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
        os.chdir(self._cwd)
        self._telemetry_mod.TELEMETRY_FILE = self._saved_telemetry
        safety_latch._ENGAGED_BY_PATH.clear()
        safety_latch.LEGACY_LATCH_PATH = self._saved_legacy
        bg._HELD_DEPTH.clear()
        self._journal_mod.EXECUTION_LOG_FILE = self._saved_journal
        if self._saved is None:
            os.environ.pop("STOCK_BOT_STATE_DIR", None)
        else:
            os.environ["STOCK_BOT_STATE_DIR"] = self._saved
        return False


SIGNAL_TIME = _TEST_SIGNAL_TIME
CANDLE_TIME = _TEST_CANDLE_TIME

SETUP = {"direction": "BUY", "entry": 100.0, "sl": 95.0, "tp": 110.0, "atr": 1.0,
         "position_size": 10, "risk_dollars": 50.0, "setup_rank": "A",
         "metadata": {}}


def trusted_state():
    st = paper_state._default_paper_state()
    st[paper_state._STATE_TRUSTED_KEY] = True
    return st


# ===========================================================================
# Defect 1 - advance_generation() must never overwrite damaged state
# Production: entry_barrier.advance_generation, read_generation, _preserve_corrupt
# ===========================================================================
def test_corrupt_generation_advance_refuses_and_preserves(tmp_path):
    with Env(tmp_path):
        gen_path = Path(eb.generation_path())
        gen_path.write_text("{ corrupt", encoding="utf-8")
        before = gen_path.read_bytes()

        result = eb.advance_generation("test_reason")

        assert_true(result is None,
                    f"advance must refuse over corrupt state, got {result!r}")
        assert_true(gen_path.read_bytes() == before,
                    "the original damaged bytes must be unchanged")
        assert_true(eb.read_generation()[1] == eb.STATUS_CORRUPT,
                    "the state must still read as corrupt (not silently healed)")
        assert_true(list(gen_path.parent.glob("*.bak")),
                    "a forensic copy must be preserved")


def test_missing_after_init_advance_refuses_and_does_not_recreate(tmp_path):
    with Env(tmp_path):
        os.remove(eb.generation_path())
        result = eb.advance_generation("test_reason")
        assert_true(result is None,
                    f"advance must refuse when missing-after-init, got {result!r}")
        assert_true(not os.path.exists(eb.generation_path()),
                    "advance must NOT recreate the generation file")
        assert_true(eb.read_generation()[1] == eb.STATUS_MISSING_AFTER_INIT,
                    "the critical missing state must persist")


def test_partial_bootstrap_advance_refuses(tmp_path):
    with Env(tmp_path):
        os.remove(eb.marker_path())          # generation present, marker gone
        before = Path(eb.generation_path()).read_bytes()
        result = eb.advance_generation("test_reason")
        assert_true(result is None,
                    f"advance must refuse on partial bootstrap, got {result!r}")
        assert_true(Path(eb.generation_path()).read_bytes() == before,
                    "the partial-bootstrap generation must be untouched")
        assert_true(eb.read_generation()[1] == eb.STATUS_PARTIAL_BOOTSTRAP,
                    "the partial state must persist")


def test_healthy_generation_still_advances(tmp_path):
    """Control: the fix must not break the normal path."""
    with Env(tmp_path):
        before = eb.require_generation()
        after = eb.advance_generation("normal")
        assert_true(after is not None and after != before,
                    f"a healthy barrier must still advance: {before} -> {after}")


# ===========================================================================
# Defect 2 - record_episode() must never overwrite an unreadable ledger
# Production: entry_barrier.record_episode, _read_ledger, ledger_present_but_unreadable
# ===========================================================================
def test_corrupt_ledger_record_episode_refuses_and_preserves(tmp_path):
    with Env(tmp_path):
        ledger = Path(eb.ledger_path())
        ledger.write_text('{"E-old": {"status": "CONSUMED"} ', encoding="utf-8")
        before = ledger.read_bytes()

        ok = eb.record_episode("E-new", eb.STATE_PREPARED)

        assert_true(ok is False,
                    "record_episode must return False over an unreadable ledger")
        assert_true(ledger.read_bytes() == before,
                    "the original ledger bytes must be unchanged")
        assert_true(list(ledger.parent.glob("*EPISODE_LEDGER_UNREADABLE*.bak")),
                    "a forensic copy of the damaged ledger must exist")
        assert_true(eb.episode_status("E-new") == eb.LEDGER_UNREADABLE,
                    "the ledger must still read as unreadable")


def test_absent_ledger_first_record_succeeds(tmp_path):
    with Env(tmp_path):
        if os.path.exists(eb.ledger_path()):
            os.remove(eb.ledger_path())
        assert_true(eb.ledger_present_but_unreadable() is False,
                    "an ABSENT ledger is not an unreadable one")
        ok = eb.record_episode("E-first", eb.STATE_PREPARED)
        assert_true(ok is True,
                    "a legitimately absent ledger must initialize as empty")
        assert_true(eb.episode_status("E-first") == eb.STATE_PREPARED,
                    "the first record must be readable back")


# ===========================================================================
# Defect 3 - one shared critical-entry-block transition
# Production: safety_latch.critical_entry_block, entry_barrier.advance_generation,
#             paper_state.quarantine_pending_entries, entry_flow.fill_pending_paper_order
# ===========================================================================
class _FakeAccount:
    account_number = "PA-P0B-0001"


class _FakeTradingClient:
    """Blocks every real network path; authorized_submit resolves identity here."""

    def get_account(self):
        return _FakeAccount()


def _drive_entry(monkeypatch, state, *, post_position, post_orders=(),
                 position_raises=None, advance_before_submit=False):
    import stock_bot_1h as bot
    from orchestration import entry_flow

    candle = {"date": _TEST_CANDLE_TIME, "open": 100.0}
    calls = {"n": 0}

    def fake_position(symbol):
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        if position_raises is not None:
            raise position_raises
        return post_position

    _fake_bracket_submit = _make_bracket_submit(advance_before_submit)

    patches = {
        "live_entries_allowed": lambda *a, **k: (True, []),
        "is_us_market_open_now": lambda *a, **k: (True, "open"),
        # Pendings are same-session only. These tests target the generation
        # barrier and post-fill transitions, so the session is faked as
        # unchanged and the pending is stamped to match below.
        "current_market_session": lambda: (_TEST_SESSION_CLOSE, True, "faked session"),
        "has_open_position": lambda s: False, "has_open_order": lambda s: False,
        "get_alpaca_account_snapshot": lambda: {
            "equity": 100000.0, "buying_power": 100000.0, "cash": 100000.0},
        "fetch_candles": lambda s, **k: [
            {"date": _TEST_CANDLE_TIME, "open": 100.0, "high": 101.0,
             "low": 99.0, "close": 100.0}],
        "data_is_entry_safe": lambda s: (True, "ok"),
        "check_live_setup": lambda *a, **k: {"direction": "BUY"},
        "get_daily_equity_guard": lambda st, eq: (True, 0.0),
        "calculate_safe_qty": lambda **k: (10, 50.0, 5.0, 1000.0),
        "estimate_total_open_exposure": lambda: 0.0,
        "projected_exposure_exceeds_cap": lambda *a, **k: False,
        # Fakes ONLY the broker call. It routes through the real
        # broker_guard.authorized_submit with the guard the production code
        # passes, so the production _reconcile_entry / _persist_submitted
        # closures really run inside the real environment mutation lock.
        "submit_alpaca_bracket_order": _fake_bracket_submit,
        # No real TradingClient may ever be constructed by this test.
        "get_trading_client": lambda: _FakeTradingClient(),
        "_extract_bracket_leg_ids": lambda o: ("tp-1", "sl-1"),
        "wait_for_order_terminal_or_timeout": lambda *a, **k: (None, "filled"),
        "get_open_position": fake_position,
        "get_open_orders": lambda s: [],
        "get_orders_for_protection": lambda s: list(post_orders),
        "print_alpaca_position": lambda *a, **k: None,
        "print_alpaca_orders": lambda *a, **k: None,
        "get_recent_fill_activities": lambda s, **k: [],
        "print_recent_fill_activities": lambda *a, **k: None,
        "check_and_protect": lambda *a, **k: (None, []),
        "get_order_by_client_order_id": lambda c: (_ for _ in ()).throw(
            Exception("order not found")),
    }
    for name, value in patches.items():
        monkeypatch.setattr(bot, name, value)
    # Stamp the owning session on any pending built before this field existed,
    # so these tests reach the behaviour they actually assert.
    _p = state.get("pending_orders", {}).get("AAPL")
    if _p is not None and not _p.get("pending_session_close_utc"):
        _p["pending_session_close_utc"] = _TEST_SESSION_CLOSE.isoformat()
    return entry_flow.fill_pending_paper_order(state, "AAPL", candle)


def _make_bracket_submit(advance_before_submit):
    """Fakes ONLY the broker call, keeping the real authorized_submit path.

    The production _reconcile_entry / _persist_submitted closures therefore run
    inside the real environment mutation lock. When ``advance_before_submit`` is
    set, the generation is advanced immediately before the lock is taken - i.e.
    exactly the window a peer's critical transition occupies.
    """
    def _submit(**kw):
        if advance_before_submit:
            eb.advance_generation("peer_critical_transition")
        return bg.authorized_submit(
            bg.RISK_INCREASING_ENTRY, "test bracket",
            lambda: type("O", (), {"id": "PARENT-1", "legs": []})(),
            identity={"fingerprint": "fp-p0b", "environment": "paper",
                      "account_id": "PA-P0B-0001", "deployment": "T"},
            **(kw.get("guard") or {}))
    return _submit


def test_post_fill_broker_failure_runs_the_shared_critical_transition(tmp_path, monkeypatch):
    with Env(tmp_path):
        st = trusted_state()
        assert_true(paper_state.queue_pending_paper_order(st, "AAPL", SETUP, SIGNAL_TIME) is True,
                    "precondition: the pending entry must queue")
        assert_true(paper_state.queue_pending_paper_order(st, "MSFT", SETUP, SIGNAL_TIME) is True,
                    "precondition: a second pending entry must queue")
        gen_before = eb.require_generation()

        result = _drive_entry(monkeypatch, st, post_position=object(),
                              position_raises=ConnectionError("broker down"))

        assert_true(result["status"] == "critical_protection_unresolved",
                    f"expected critical_protection_unresolved, got {result}")
        block = result.get("critical_block")
        assert_true(isinstance(block, dict),
                    "the shared transition result must be returned")
        assert_true(block["latched"] and block["latch_persisted"],
                    f"the latch must be engaged and persisted: {block}")
        assert_true(block["generation_invalidated"] is True,
                    f"the generation must be invalidated: {block}")
        assert_true(eb.require_generation() != gen_before,
                    "the durable generation must actually have changed")
        assert_true(block["quarantine_persisted"] is True,
                    f"the quarantine must be persisted: {block}")
        # AAPL's own pending intent is consumed by its (successful) submit
        # before the post-fill block; every entry that is STILL pending must be
        # quarantined, and nothing executable may remain.
        assert_true(block["quarantined"] == ["MSFT"],
                    f"every still-pending entry must be quarantined: {block}")
        assert_true(st["pending_orders"] == {},
                    f"no executable pending may remain: {st['pending_orders']}")
        assert_true("MSFT" in str(st["quarantined_orders"]),
                    f"the quarantined entry must be retained: {st['quarantined_orders']}")


def test_submission_outcome_unknown_uses_the_same_shared_transition(tmp_path):
    with Env(tmp_path):
        st = trusted_state()
        paper_state.queue_pending_paper_order(st, "AAPL", SETUP, SIGNAL_TIME)
        gen_before = eb.require_generation()

        block = safety_latch.critical_entry_block(
            "AAPL", eb.STATE_OUTCOME_UNKNOWN, "COID-1: broker unreadable",
            state=st)

        assert_true(block["latched"] and block["latch_persisted"],
                    f"latch must engage+persist: {block}")
        assert_true(block["generation_invalidated"] is True,
                    f"generation must be invalidated: {block}")
        assert_true(eb.require_generation() != gen_before, "generation changed")
        assert_true(block["quarantined"] == ["AAPL"],
                    f"pending entries must be quarantined: {block}")
        assert_true(block["reason"] == eb.STATE_OUTCOME_UNKNOWN,
                    f"the terminal reason must be reported: {block}")


def test_critical_transition_does_not_overwrite_corrupt_generation(tmp_path):
    with Env(tmp_path):
        st = trusted_state()
        gen_path = Path(eb.generation_path())
        gen_path.write_text("{ corrupt", encoding="utf-8")
        before = gen_path.read_bytes()

        block = safety_latch.critical_entry_block(
            "AAPL", "CRITICAL_UNRESOLVED", "test", state=st)

        assert_true(block["latched"] is True,
                    "the latch must still engage even when the barrier is damaged")
        assert_true(block["generation_invalidated"] is False,
                    f"invalidation must report failure, not success: {block}")
        assert_true(gen_path.read_bytes() == before,
                    "the corrupt generation must NOT be overwritten")
        assert_true(eb.read_generation()[1] == eb.STATUS_CORRUPT,
                    "the damage plus the latch keep the deployment fail-closed")


# ===========================================================================
# Defects 4 + 5 - real subprocess races
# ===========================================================================
_WORKER = r'''
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
os.environ["STOCK_BOT_STATE_DIR"] = sys.argv[2]
mode, workdir, sentinel = sys.argv[3], sys.argv[4], sys.argv[5]
os.chdir(workdir)

import state.journal as _journal
_journal.EXECUTION_LOG_FILE = os.path.join(workdir, "journal.csv")

from execution import safety_latch
from state import entry_barrier as eb
from state import paper_state

import datetime

SIGNAL_TIME = (
    datetime.datetime.now(datetime.timezone.utc)
    - datetime.timedelta(hours=1)
).replace(microsecond=0).isoformat()
SETUP = {"direction": "BUY", "entry": 100.0, "sl": 95.0, "tp": 110.0, "atr": 1.0,
         "position_size": 10, "risk_dollars": 50.0, "setup_rank": "A",
         "metadata": {}}


def note(kind, detail=""):
    with open(os.path.join(workdir, "events.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"pid": os.getpid(), "kind": kind,
                            "detail": str(detail)}) + "\n")


if mode == "critical_b":
    st = paper_state.load_paper_trade_state()
    block = safety_latch.critical_entry_block("AAPL", "CRITICAL_UNRESOLVED",
                                              "peer process", state=st)
    note("B_CRITICAL_DONE", block["generation_invalidated"])
    open(sentinel, "w").close()

elif mode == "queue_a":
    # A reads the (healthy) barrier, then waits for B to latch+advance, then
    # calls the REAL queue function. It must not create an executable entry.
    eb.require_generation()
    note("A_EARLY_CHECK_PASSED")
    deadline = time.time() + 60
    while time.time() < deadline and not os.path.exists(sentinel):
        time.sleep(0.05)
    st = paper_state.load_paper_trade_state()
    queued = paper_state.queue_pending_paper_order(st, "AAPL", SETUP, SIGNAL_TIME)
    note("A_QUEUE_RESULT", queued)
    note("A_PENDING_IN_MEMORY", list(st["pending_orders"]))
    reloaded = paper_state.load_paper_trade_state()
    note("A_PENDING_ON_DISK", list(reloaded["pending_orders"]))
'''


def _spawn(tmp_path, mode, sentinel):
    script = Path(tmp_path) / "p0b_worker.py"
    if not script.exists():
        script.write_text(_WORKER, encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, str(script), str(ROOT), str(Path(tmp_path) / "state"),
         mode, str(tmp_path), str(sentinel)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _events(tmp_path):
    f = Path(tmp_path) / "events.jsonl"
    if not f.exists():
        return []
    return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]


def test_queue_race_latch_engaged_after_early_check_creates_no_entry(tmp_path):
    """Process A starts queueing; B engages the critical block; A must fail."""
    with Env(tmp_path):
        sentinel = Path(tmp_path) / "B_DONE"
        a = _spawn(tmp_path, "queue_a", sentinel)
        time.sleep(0.5)                            # let A pass its early check
        b = _spawn(tmp_path, "critical_b", sentinel)
        b.wait(timeout=120)
        a.wait(timeout=120)

    ev = {e["kind"]: e["detail"] for e in _events(tmp_path)}
    assert_true(ev.get("A_EARLY_CHECK_PASSED") is not None,
                f"A must have passed its early check first: {ev}")
    assert_true(str(ev.get("A_QUEUE_RESULT")) == "False",
                f"the queue must be refused after the latch: {ev}")
    assert_true(str(ev.get("A_PENDING_IN_MEMORY")) == "[]",
                f"no in-memory pending entry may survive: {ev}")
    assert_true(str(ev.get("A_PENDING_ON_DISK")) == "[]",
                f"no on-disk pending entry may survive: {ev}")


def test_queued_entry_is_durably_saved_before_the_lock_releases(tmp_path):
    with Env(tmp_path):
        st = trusted_state()
        ok = paper_state.queue_pending_paper_order(st, "AAPL", SETUP, SIGNAL_TIME)
        assert_true(ok is True, "the queue must succeed on a clean barrier")
        reloaded = paper_state.load_paper_trade_state()
        assert_true("AAPL" in reloaded["pending_orders"],
                    f"the pending entry must be on disk already: {reloaded['pending_orders']}")
        assert_true(reloaded["pending_orders"]["AAPL"]["entry_generation"]
                    == eb.require_generation(),
                    "the persisted stamp must be the current generation")


def test_queue_persist_failure_leaves_no_pending_entry(tmp_path, monkeypatch):
    with Env(tmp_path):
        st = trusted_state()
        journal = []
        monkeypatch.setattr(paper_state, "save_paper_trade_state", lambda s: False)
        monkeypatch.setattr(paper_state, "append_execution_journal",
                            lambda e, s, **f: journal.append((e, s, f)))

        ok = paper_state.queue_pending_paper_order(st, "AAPL", SETUP, SIGNAL_TIME)

        assert_true(ok is False, "a failed persist must report failure")
        assert_true(st["pending_orders"] == {},
                    f"the in-memory entry must be rolled back: {st['pending_orders']}")
        events = [e for e, _s, _f in journal]
        assert_true("PENDING_QUEUED" not in events,
                    f"PENDING_QUEUED must NOT be emitted: {events}")
        assert_true("PENDING_QUEUE_PERSIST_FAILED" in events,
                    f"the failure must be journaled: {events}")
        on_disk = paper_state.load_paper_trade_state()
        assert_true(on_disk["pending_orders"] == {},
                    f"nothing may reach disk: {on_disk['pending_orders']}")


def test_in_lock_generation_recheck_blocks_a_stale_entry(tmp_path, monkeypatch):
    """Defect 4: generation advances between the early check and the submit."""
    with Env(tmp_path):
        st = trusted_state()
        paper_state.queue_pending_paper_order(st, "AAPL", SETUP, SIGNAL_TIME)
        result = _drive_entry(monkeypatch, st, post_position=None,
                              advance_before_submit=True)
        assert_true(result["status"] == "stale_generation_block",
                    f"the in-lock re-check must block the stale entry, got {result}")
        assert_true(st["pending_orders"] == {},
                    "the stale pending intent must be quarantined")


def test_in_lock_recheck_blocks_even_after_latch_file_deletion(tmp_path, monkeypatch):
    """Defect 4 + test 10: deleting the latch does not restore the generation."""
    with Env(tmp_path):
        st = trusted_state()
        paper_state.queue_pending_paper_order(st, "AAPL", SETUP, SIGNAL_TIME)

        # A peer runs the real shared critical transition, then someone deletes
        # the latch file (explicitly NOT a supported procedure).
        safety_latch.critical_entry_block("MSFT", "CRITICAL_UNRESOLVED",
                                          "peer", state=None)
        latch = Path(safety_latch.default_latch_path())
        if latch.exists():
            latch.unlink()
        safety_latch._ENGAGED_BY_PATH.clear()
        assert_true(safety_latch.entry_verdict(None) is None,
                    "precondition: the latch file really was removed")

        result = _drive_entry(monkeypatch, st, post_position=None)
        assert_true(result["status"] == "stale_generation_block",
                    f"the generation mismatch alone must still block: {result}")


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
        workdir = Path(tempfile.mkdtemp(prefix="p0b_"))
        mp = _MP()
        try:
            fn(workdir, mp) if fn.__code__.co_argcount == 2 else fn(workdir)
            print(f"[PASS] {name}")
        except Exception as e:
            failures.append(name)
            print(f"[FAIL] {name}: {type(e).__name__}: {e}")
        finally:
            mp.undo()
            shutil.rmtree(workdir, ignore_errors=True)
    print(f"\n=== P0-B state-integrity tests: {len(tests) - len(failures)}"
          f"/{len(tests)} passed ===")
    print("RESULT:", "ALL PASS" if not failures else f"FAILURES: {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(_run_standalone())
