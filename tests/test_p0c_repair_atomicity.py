"""P0-C: underprotected-repair atomicity and stop-coverage preservation.

Every test calls the REAL production functions:

  * execution.protection.check_and_protect
  * execution.protection.resolve_unprotected_position   (shared resolver)
  * execution.protection.repair_underprotected_position (the repair engine)
  * execution.broker_guard.mutation_lock                (the real OS lock)
  * execution.safety_latch.critical_entry_block         (shared transition)

There is NO mirrored repair engine here - only an injected fake broker that
models position quantity, live orders, partial fills, exact-id cancellation and
delayed visibility.

Defect closed: the repair used to cancel the symbol's orders BEFORE submitting a
replacement, and it did so outside the broker-mutation lock. That opened a window
with no protective stop and let a stale cancel destroy a concurrent process's
fresh protection.

Invariant under test: effective broker-side stop coverage is NEVER intentionally
reduced before replacement coverage is verified, unless the position is being
reduced or flattened at the same time.

Hermetic: STOCK_BOT_STATE_DIR + execution journal under tmp_path, injected fake
broker, no Alpaca, no network, no production runtime file.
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
        self._saved = None
        self._saved_legacy = None

    def __enter__(self):
        self._saved = os.environ.get("STOCK_BOT_STATE_DIR")
        self._saved_legacy = safety_latch.LEGACY_LATCH_PATH
        os.environ["STOCK_BOT_STATE_DIR"] = str(self.tmp / "state")
        safety_latch.LEGACY_LATCH_PATH = str(self.tmp / "legacy_latch.json")
        safety_latch._ENGAGED_BY_PATH.clear()
        bg._HELD_DEPTH.clear()
        import state.journal as _journal
        self._journal_mod = _journal
        self._saved_journal = _journal.EXECUTION_LOG_FILE
        _journal.EXECUTION_LOG_FILE = str(self.tmp / "execution_journal_test.csv")
        eb.bootstrap({"pending_orders": {}})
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


IDENT = {"fingerprint": "fp-p0c", "environment": "paper",
         "account_id": "PA-P0C", "deployment": "T"}


class Pos:
    def __init__(self, qty="10", side="long", avg_entry_price="100.0",
                 current_price="100.0"):
        self.side, self.qty = side, qty
        self.avg_entry_price, self.current_price = avg_entry_price, current_price


class Ord:
    def __init__(self, oid, qty, *, order_type="stop", status="new",
                 stop_price=95.0, side="sell"):
        self.id, self.qty, self.order_type = oid, qty, order_type
        self.status, self.stop_price, self.side = status, stop_price, side
        self.limit_price, self.legs = None, []


def stop(oid, qty, sp=95.0):
    return Ord(oid, qty, stop_price=sp)


def take_profit(oid, qty, lp=110.0):
    o = Ord(oid, qty, order_type="limit", stop_price=None)
    o.limit_price = lp
    return o


class Broker:
    """Models position qty, live orders, exact-id cancellation and capability."""

    ATR_PERIOD = 14

    def __init__(self, position, orders=None, *, capability=None,
                 stop_submit_ok=True, submit_raises=None,
                 orders_after_submit=None, reduce_supported=False,
                 replace_supported=False, replace_effect=None,
                 position_read_raises=None, orders_read_raises=None,
                 cleanup_drops_coverage=False, mutate_before_cancel=None):
        self.position = position
        self.orders = list(orders or [])
        if capability is not None:
            self.STOP_CAPABILITY = capability
        self.stop_submit_ok = stop_submit_ok
        self.submit_raises = submit_raises
        self.orders_after_submit = orders_after_submit
        self.reduce_supported = reduce_supported
        self.replace_effect = replace_effect
        self.position_read_raises = position_read_raises
        self.orders_read_raises = orders_read_raises
        self.cleanup_drops_coverage = cleanup_drops_coverage
        self.mutate_before_cancel = mutate_before_cancel
        self.stop_submits, self.canceled_ids = [], []
        self.flatten_calls, self.reduce_calls, self.replace_calls = [], [], []
        self.journal = []
        self._next = 1
        if reduce_supported:
            self.reduce_position_for_symbol = self._reduce
        if replace_supported:
            self.replace_stop_order = self._replace

    # ---- reads ----
    def get_account(self):
        return type("_A", (), {"account_number": "PA-P0C"})()

    def get_open_position(self, symbol):
        if self.position_read_raises is not None:
            raise self.position_read_raises
        return self.position

    def get_orders_for_protection(self, symbol):
        if self.orders_read_raises is not None:
            raise self.orders_read_raises
        return list(self.orders)

    def get_order_by_id(self, order_id):
        if self.mutate_before_cancel is not None:
            self.mutate_before_cancel(self)
            self.mutate_before_cancel = None
        return next((o for o in self.orders if o.id == order_id), None)

    def cancel_order_by_id(self, order_id):
        self.canceled_ids.append(order_id)
        self.orders = [o for o in self.orders if o.id != order_id]
        if self.cleanup_drops_coverage:
            self.orders = [o for o in self.orders
                           if "stop" not in str(o.order_type)]

    def cancel_open_orders_for_symbol(self, symbol):   # must NOT be used here
        raise AssertionError("symbol-wide cancel is forbidden on the repair path")

    # ---- data for the ATR fallback ----
    def fetch_candles(self, symbol):
        return [{"high": 101.0, "low": 99.0, "close": 100.0}] * 30

    def calculate_atr_series(self, candles, period):
        return [1.0] * len(candles)

    def _compute_sl_tp(self, direction, entry, atr):
        return entry - 2 * atr, entry + 4 * atr

    # ---- mutations ----
    def submit_stop_loss_order(self, symbol, position, sl_price, **kwargs):
        try:
            qty = abs(float(getattr(position, "qty", 0) or 0))
        except (TypeError, ValueError):
            qty = 0.0
        self.stop_submits.append({"symbol": symbol, "qty": qty,
                                  "sl": sl_price,
                                  "episode": kwargs.get("episode_id")})
        if self.submit_raises is not None:
            raise self.submit_raises
        if not self.stop_submit_ok:
            return False
        if self.orders_after_submit is not None:
            self.orders = list(self.orders_after_submit)
        else:
            oid = f"new-{self._next}"
            self._next += 1
            self.orders = self.orders + [stop(oid, qty, sl_price)]
        return f"sl-{len(self.stop_submits)}"

    def _reduce(self, symbol, qty):
        self.reduce_calls.append((symbol, qty))
        try:
            remaining = abs(float(self.position.qty)) - float(qty)
        except (TypeError, ValueError):
            return {"status": "bad_qty"}
        self.position = Pos(qty=str(remaining))
        return {"status": "submitted"}

    def _replace(self, order_id, qty, sl_price):
        self.replace_calls.append((order_id, qty, sl_price))
        if self.replace_effect == "unknown":
            return None                      # no local proof either way
        self.orders = [o for o in self.orders if o.id != order_id]
        self.orders.append(stop("replaced-1", qty, sl_price))
        return {"status": "replaced"}

    def flatten_position_for_symbol(self, symbol):
        self.flatten_calls.append(symbol)
        self.position = None
        self.orders = []
        return {"status": "submitted"}

    def append_execution_journal(self, event, symbol, **fields):
        self.journal.append((event, symbol, fields))

    def coverage(self):
        return prot._sum_stop_closing_qty(self.orders)

    def events(self):
        return [e for e, _s, _f in self.journal]


# ===== 1. additive: submit only the uncovered qty, cancel nothing ==========
def test_partial_coverage_submits_only_uncovered_and_cancels_nothing(tmp_path):
    with Env(tmp_path):
        broker = Broker(Pos(qty="10"), orders=[stop("keep-1", 5)])
        status, _oid = prot.repair_underprotected_position(
            "AAPL", broker.position, list(broker.orders),
            broker=broker, identity=IDENT)

        assert_true(status == "stop_only_attached",
                    f"expected stop_only_attached, got {status}")
        assert_true(len(broker.stop_submits) == 1,
                    f"exactly one additive submit expected: {broker.stop_submits}")
        assert_true(broker.stop_submits[0]["qty"] == 5.0,
                    f"only the uncovered qty (10-5) may be submitted: "
                    f"{broker.stop_submits}")
        assert_true(broker.canceled_ids == [],
                    f"the existing stop must NOT be cancelled: {broker.canceled_ids}")
        assert_true(any(o.id == "keep-1" for o in broker.orders),
                    "the pre-existing valid stop must still be live")
        assert_true(broker.coverage() == 10.0,
                    f"final coverage must be full: {broker.coverage()}")


# ===== 2. coverage already full before the lock -> no mutation at all =====
def test_full_coverage_before_lock_makes_no_broker_change(tmp_path):
    with Env(tmp_path):
        broker = Broker(Pos(qty="10"), orders=[stop("s1", 10)])
        status, _ = prot.repair_underprotected_position(
            "AAPL", broker.position, [stop("stale", 4)],   # stale caller view
            broker=broker, identity=IDENT)
        assert_true(status == "already_protected",
                    f"expected already_protected, got {status}")
        assert_true(broker.stop_submits == [],
                    f"no submission may occur: {broker.stop_submits}")
        assert_true(broker.canceled_ids == [],
                    f"no cancellation may occur: {broker.canceled_ids}")


# ===== 4. additive submit fails -> existing coverage survives ==============
def test_additive_failure_preserves_existing_partial_coverage(tmp_path):
    with Env(tmp_path):
        broker = Broker(Pos(qty="10"), orders=[stop("keep-1", 5)],
                        stop_submit_ok=False)
        status, _ = prot.repair_underprotected_position(
            "AAPL", broker.position, list(broker.orders),
            broker=broker, identity=IDENT)
        assert_true(status == "failed",
                    f"a failed additive submit must route onward, got {status}")
        assert_true(broker.canceled_ids == [],
                    f"existing coverage must survive: {broker.canceled_ids}")
        assert_true(broker.coverage() == 5.0,
                    f"the protected 5 shares must remain protected: {broker.coverage()}")


def test_additive_exception_preserves_existing_partial_coverage(tmp_path):
    with Env(tmp_path):
        broker = Broker(Pos(qty="10"), orders=[stop("keep-1", 5)],
                        submit_raises=RuntimeError("insufficient qty"))
        status, _ = prot.repair_underprotected_position(
            "AAPL", broker.position, list(broker.orders),
            broker=broker, identity=IDENT)
        assert_true(status == "failed", f"expected failed, got {status}")
        assert_true(broker.coverage() == 5.0,
                    "a rejected additive submit must not reduce coverage")


# ===== 5. additive unsupported, uncovered exposure reduced safely =========
def test_additive_unsupported_reduces_only_uncovered_exposure(tmp_path):
    with Env(tmp_path):
        broker = Broker(Pos(qty="10"), orders=[stop("keep-1", 5)],
                        capability=prot.CAP_ADDITIVE_REJECTED,
                        reduce_supported=True)
        status, _ = prot.repair_underprotected_position(
            "AAPL", broker.position, list(broker.orders),
            broker=broker, identity=IDENT)

        assert_true(broker.stop_submits == [],
                    f"a declared-rejecting broker must not be probed: "
                    f"{broker.stop_submits}")
        assert_true(broker.reduce_calls == [("AAPL", 5.0)],
                    f"only the uncovered 5 shares may be reduced: {broker.reduce_calls}")
        assert_true(broker.canceled_ids == [],
                    "the protected coverage must never be cancelled")
        assert_true(status == "already_protected",
                    f"the remaining position is fully covered, got {status}")
        assert_true(abs(float(broker.position.qty) - 5.0) < 1e-9
                    and broker.coverage() == 5.0,
                    f"remaining qty must be fully covered: qty={broker.position.qty} "
                    f"coverage={broker.coverage()}")
        assert_true(broker.flatten_calls == [],
                    "a verified partial reduce must not escalate to a flatten")


# ===== 6. reduce unverifiable -> full flatten through the real resolver ====
def test_reduce_unverifiable_routes_to_flatten_and_verifies(tmp_path):
    with Env(tmp_path):
        broker = Broker(Pos(qty="10"), orders=[stop("keep-1", 5)],
                        capability=prot.CAP_ADDITIVE_REJECTED)   # no reduce
        outcome = prot.resolve_unprotected_position(
            "AAPL", broker.position, list(broker.orders), direction="BUY",
            position_qty=10.0, broker=broker, identity=IDENT,
            repair=prot._underprotected_repair(
                "AAPL", broker.position, list(broker.orders),
                broker=broker, identity=IDENT),
            protection_status_before="UNDERPROTECTED",
            verify_sleep_seconds=0, flatten_verify_sleep_seconds=0)

        assert_true(broker.flatten_calls == ["AAPL"],
                    f"the full position must be flattened: {broker.flatten_calls}")
        assert_true(outcome["outcome"] == prot.OUTCOME_FLAT_VERIFIED,
                    f"the flat state must be verified, got {outcome['outcome']}")


# ===== 7-8. atomic replace ================================================
def test_atomic_replace_supported_verifies_before_declaring_protected(tmp_path):
    with Env(tmp_path):
        broker = Broker(Pos(qty="10"), orders=[stop("old-1", 5)],
                        capability=prot.CAP_ATOMIC_REPLACE_SUPPORTED,
                        replace_supported=True)
        status, _ = prot.repair_underprotected_position(
            "AAPL", broker.position, list(broker.orders),
            broker=broker, identity=IDENT)
        assert_true(broker.replace_calls and broker.replace_calls[0][1] == 10.0,
                    f"replace must target the FULL qty: {broker.replace_calls}")
        assert_true(status == "stop_only_attached",
                    f"expected protected after verified replace, got {status}")
        assert_true(broker.coverage() == 10.0,
                    f"coverage must be broker-verified full: {broker.coverage()}")


def test_atomic_replace_unknown_result_is_decided_by_broker_requery(tmp_path):
    with Env(tmp_path):
        broker = Broker(Pos(qty="10"), orders=[stop("old-1", 5)],
                        capability=prot.CAP_ATOMIC_REPLACE_SUPPORTED,
                        replace_supported=True, replace_effect="unknown")
        status, _ = prot.repair_underprotected_position(
            "AAPL", broker.position, list(broker.orders),
            broker=broker, identity=IDENT)
        assert_true(status == "failed",
                    f"an unproven replace must never read as protected, got {status}")
        assert_true(broker.coverage() == 5.0,
                    "the original coverage must be intact for the caller")


# ===== 9. exact stale-order cancellation only =============================
def test_cleanup_cancels_only_the_exact_redundant_stop(tmp_path):
    with Env(tmp_path):
        # After the additive submit the broker shows a NEW full-size stop plus
        # the old partial one; only the strictly redundant partial is cancelled,
        # and the take-profit is untouched.
        broker = Broker(Pos(qty="10"),
                        orders=[stop("partial-1", 5), take_profit("tp-1", 10)])
        broker.orders_after_submit = [stop("partial-1", 5), stop("full-1", 10),
                                      take_profit("tp-1", 10)]
        status, _ = prot.repair_underprotected_position(
            "AAPL", broker.position, list(broker.orders),
            broker=broker, identity=IDENT)

        assert_true(status == "stop_only_attached", f"expected protected, got {status}")
        assert_true(broker.canceled_ids == ["partial-1"],
                    f"only the redundant partial stop may be cancelled: "
                    f"{broker.canceled_ids}")
        assert_true(any(o.id == "full-1" for o in broker.orders),
                    "the covering stop must remain")
        assert_true(any(o.id == "tp-1" for o in broker.orders),
                    "the take-profit must NEVER be cancelled")


# ===== 10. order changed between reconciliation and cancellation ==========
def test_changed_order_is_not_cancelled(tmp_path):
    with Env(tmp_path):
        broker = Broker(Pos(qty="10"),
                        orders=[stop("partial-1", 5)])
        broker.orders_after_submit = [stop("partial-1", 5), stop("full-1", 10)]

        def mutate(b):
            # A peer resizes the order between reconciliation and the cancel.
            b.orders = [stop("partial-1", 7) if o.id == "partial-1" else o
                        for o in b.orders]
        broker.mutate_before_cancel = mutate

        status, _ = prot.repair_underprotected_position(
            "AAPL", broker.position, list(broker.orders),
            broker=broker, identity=IDENT)
        assert_true(broker.canceled_ids == [],
                    f"a changed order must NOT be cancelled: {broker.canceled_ids}")
        assert_true(status == "stop_only_attached",
                    f"coverage is still verified full, got {status}")


# ===== 11. cleanup drops coverage -> never report protected ==============
def test_coverage_drop_after_cleanup_is_not_reported_protected(tmp_path):
    with Env(tmp_path):
        broker = Broker(Pos(qty="10"), orders=[stop("partial-1", 5)],
                        cleanup_drops_coverage=True)
        broker.orders_after_submit = [stop("partial-1", 5), stop("full-1", 10)]
        status, _ = prot.repair_underprotected_position(
            "AAPL", broker.position, list(broker.orders),
            broker=broker, identity=IDENT)
        assert_true(status == "failed",
                    f"a post-cleanup coverage drop must not read as protected, "
                    f"got {status}")


# ===== 12. unreadable broker -> no blind cancel, CRITICAL + latch =========
def test_unreadable_broker_never_cancels_and_is_critical(tmp_path):
    with Env(tmp_path):
        broker = Broker(Pos(qty="10"), orders=[stop("keep-1", 5)],
                        position_read_raises=ConnectionError("down"),
                        orders_read_raises=ConnectionError("down"))
        outcome = prot.resolve_unprotected_position(
            "AAPL", Pos(qty="10"), [stop("keep-1", 5)], direction="BUY",
            position_qty=10.0, broker=broker, identity=IDENT,
            repair=prot._underprotected_repair(
                "AAPL", Pos(qty="10"), [stop("keep-1", 5)],
                broker=broker, identity=IDENT),
            protection_status_before="UNDERPROTECTED",
            verify_sleep_seconds=0, flatten_verify_sleep_seconds=0)

        assert_true(broker.canceled_ids == [],
                    f"an unreadable broker must never be blind-cancelled: "
                    f"{broker.canceled_ids}")
        assert_true(outcome["outcome"] == prot.OUTCOME_CRITICAL_UNRESOLVED,
                    f"expected CRITICAL_UNRESOLVED, got {outcome['outcome']}")
        assert_true(safety_latch.is_engaged(), "the latch must engage")


# ===== end-to-end through the real check_and_protect ======================
def test_check_and_protect_underprotected_end_to_end(tmp_path):
    with Env(tmp_path):
        from state import paper_state
        st = paper_state._default_paper_state()
        st[paper_state._STATE_TRUSTED_KEY] = True
        broker = Broker(Pos(qty="10"), orders=[stop("keep-1", 5)])
        pos, orders = prot.check_and_protect(
            "AAPL", broker.position, [stop("keep-1", 5)], set(),
            broker=broker, state=st)
        assert_true(broker.canceled_ids == [],
                    f"no cancel-first anywhere in the real path: {broker.canceled_ids}")
        assert_true(broker.stop_submits[0]["qty"] == 5.0,
                    f"only the uncovered qty submitted: {broker.stop_submits}")
        assert_true(not safety_latch.is_engaged(),
                    "a verified repair must not latch")
        assert_true(pos is not None, "the position stays open and protected")


# ===== 3. concurrent repair: at most one new stop, no cross-cancel ========
_WORKER = r'''
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
os.environ["STOCK_BOT_STATE_DIR"] = sys.argv[2]
shared, log = sys.argv[3], sys.argv[4]
import state.journal as _journal
_journal.EXECUTION_LOG_FILE = os.path.join(os.path.dirname(log), "journal.csv")
from execution import protection as prot


def note(kind, detail=""):
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"pid": os.getpid(), "kind": kind,
                            "detail": str(detail)}) + "\n")


class Pos:
    def __init__(self, qty): self.side, self.qty = "long", str(qty)
    avg_entry_price = "100.0"; current_price = "100.0"


class Ord:
    def __init__(self, oid, qty):
        self.id, self.qty, self.order_type = oid, qty, "stop"
        self.status, self.stop_price, self.side = "new", 95.0, "sell"
        self.limit_price, self.legs = None, []


class SharedBroker:
    """Broker state on DISK, so both processes see the same orders."""
    ATR_PERIOD = 14

    def _read(self):
        try:
            return json.loads(open(shared).read())
        except Exception:
            return {"orders": [[ "seed-1", 5.0 ]]}

    def _write(self, d):
        with open(shared, "w", encoding="utf-8") as f:
            json.dump(d, f)

    def get_account(self):
        return type("A", (), {"account_number": "PA-P0C"})()

    def get_open_position(self, s): return Pos(10)

    def get_orders_for_protection(self, s):
        return [Ord(o[0], o[1]) for o in self._read()["orders"]]

    def get_order_by_id(self, oid):
        for o in self._read()["orders"]:
            if o[0] == oid:
                return Ord(o[0], o[1])
        return None

    def cancel_order_by_id(self, oid):
        note("CANCEL", oid)
        d = self._read()
        d["orders"] = [o for o in d["orders"] if o[0] != oid]
        self._write(d)

    def fetch_candles(self, s):
        return [{"high": 101.0, "low": 99.0, "close": 100.0}] * 30

    def calculate_atr_series(self, c, p): return [1.0] * len(c)

    def _compute_sl_tp(self, d, e, a): return e - 2 * a, e + 4 * a

    def submit_stop_loss_order(self, s, position, sl, **kw):
        note("SUBMIT", getattr(position, "qty", "?"))
        time.sleep(0.4)
        d = self._read()
        d["orders"].append(["added-%d" % os.getpid(), float(position.qty)])
        self._write(d)
        return "sl-%d" % os.getpid()

    def flatten_position_for_symbol(self, s):
        note("FLATTEN"); return {"status": "submitted"}

    def append_execution_journal(self, *a, **k): pass


b = SharedBroker()
status, _ = prot.repair_underprotected_position(
    "AAPL", Pos(10), b.get_orders_for_protection("AAPL"),
    broker=b, identity={"fingerprint": "fp-p0c", "environment": "paper",
                        "account_id": "PA-P0C", "deployment": "T"})
note("RESULT", status)
'''


def test_two_concurrent_repairs_submit_at_most_one_stop_and_cross_cancel_none(tmp_path):
    with Env(tmp_path):
        shared = Path(tmp_path) / "broker.json"
        shared.write_text(json.dumps({"orders": [["seed-1", 5.0]]}), encoding="utf-8")
        log = Path(tmp_path) / "events.jsonl"
        script = Path(tmp_path) / "p0c_worker.py"
        script.write_text(_WORKER, encoding="utf-8")

        procs = [subprocess.Popen(
            [sys.executable, str(script), str(ROOT), str(Path(tmp_path) / "state"),
             str(shared), str(log)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for _ in range(2)]
        for p in procs:
            p.wait(timeout=180)

        events = [json.loads(x) for x in
                  log.read_text(encoding="utf-8").splitlines() if x.strip()] \
            if log.exists() else []
        submits = [e for e in events if e["kind"] == "SUBMIT"]
        cancels = [e for e in events if e["kind"] == "CANCEL"]
        results = [e["detail"] for e in events if e["kind"] == "RESULT"]

        assert_true(len({e["pid"] for e in events}) == 2,
                    f"both workers must report: {events}")
        assert_true(len(submits) <= 1,
                    f"at most ONE new stop may be submitted: {submits}")
        assert_true("seed-1" not in [c["detail"] for c in cancels],
                    f"the pre-existing coverage must never be cancelled: {cancels}")
        assert_true(all("added-" not in c["detail"] for c in cancels),
                    f"neither process may cancel the other's fresh stop: {cancels}")
        assert_true(results, f"both repairs must reach a terminal status: {events}")


def _run_standalone():
    import shutil
    import tempfile
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failures = []
    for name, fn in tests:
        workdir = Path(tempfile.mkdtemp(prefix="p0c_"))
        try:
            fn(workdir)
            print(f"[PASS] {name}")
        except Exception as e:
            failures.append(name)
            print(f"[FAIL] {name}: {type(e).__name__}: {e}")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
    print(f"\n=== P0-C repair-atomicity tests: {len(tests) - len(failures)}"
          f"/{len(tests)} passed ===")
    print("RESULT:", "ALL PASS" if not failures else f"FAILURES: {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(_run_standalone())
