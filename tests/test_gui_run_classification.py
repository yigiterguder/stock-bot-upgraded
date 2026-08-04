"""GUI run-classification regression tests.

Reproduces the exact observed defect: a bot run that exited 0 while the broker
was completely unreadable was displayed as status "ok".

    exit_code    = 0
    status       = ok                      <-- WRONG
    equity       = UNKNOWN / UNKNOWN
    positions    = UNKNOWN - authentication failed
    orders       = UNKNOWN - authentication failed
    auth_errors  = 116
    broker_errors= 60

A process exit code of 0 proves only that the interpreter exited normally. It
must never determine trading-run success. These tests drive the REAL
gui_backend classification and launch-gate code.
"""

from __future__ import annotations

import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gui_backend.controller import DesktopApi            # noqa: E402
from gui_backend.process_manager import ProcessManager   # noqa: E402
from gui_backend.status_reader import (                  # noqa: E402
    StatusReader, UNKNOWN, FAILURE_STATUSES,
    STATUS_OK, STATUS_FAILED, STATUS_STOPPED,
    STATUS_FAILED_BROKER_AUTH, STATUS_FAILED_BROKER_STATE_UNKNOWN,
    STATUS_CHILD_BROKER_AUTH_MISMATCH, STATUS_INCOMPLETE_SUMMARY,
)

try:
    import pytest
except ImportError:                                      # pragma: no cover
    pytest = None


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


class FakeConfig:
    TRADING_MODE = "paper"
    GO_LIVE = False
    B_TIER_TRADE_ENABLED = False
    RISK_PER_TRADE = 0.005
    MAX_OPEN_PLUS_PENDING = 2
    TRADE_SYMBOLS = ["AAPL"]
    WATCH_SYMBOLS = []
    DISABLED_SYMBOLS = []
    DATA_SOURCE = "alpaca"
    MAX_PENDING_AGE_HOURS = 6
    STRATEGY_VERSION = "STOCK_1H_V1"


class FakeLatch:
    def entry_verdict(self, identity, path=None):
        return None


class FakeBarrier:
    def read_generation(self):
        return ("t", "OK", "")


class FakeProc:
    def __init__(self, pid=4242):
        self.pid = pid
        self.stdout = iter([])

    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        pass

    def kill(self):
        pass


def _api(tmp_path):
    (tmp_path / "stock_bot_1h.py").write_text("# fake\n", encoding="utf-8")
    reader = StatusReader(tmp_path, config_module=FakeConfig,
                          latch_module=FakeLatch(), barrier_module=FakeBarrier(),
                          runtime_module=FakeConfig)
    calls = []

    def popen(argv, **kwargs):
        calls.append({"argv": list(argv), "kwargs": dict(kwargs)})
        return FakeProc()

    manager = ProcessManager(tmp_path, popen=popen, environ={"PATH": "x"})
    return DesktopApi(tmp_path, process_manager=manager,
                      status_reader=reader), calls


def _observed_lines(auth_errors=116, broker_errors=60):
    """Console lines producing exactly the observed error counts."""
    lines = []
    for i in range(auth_errors):
        lines.append({"text": "[ALPACA ERROR] AAPL account retrieval failed: "
                              "401 Authorization Required (try %d)" % i})
    for i in range(broker_errors):
        lines.append({"text": "[ALPACA] get_all_positions failed: "
                              "connection reset (try %d)" % i})
    return lines


# ===== the exact observed run ============================================
def test_regression_exit_zero_with_auth_errors_is_failed_broker_auth(tmp_path):
    api, _calls = _api(tmp_path)
    summary = api.status.summarize_run(
        _observed_lines(), {"exit_code": 0, "status": "ok",
                            "manually_stopped": False})

    assert_true(len(summary["auth_errors"]) == 116,
                "expected 116 auth errors, got %d" % len(summary["auth_errors"]))
    assert_true(len(summary["broker_errors"]) >= 60,
                "expected >=60 broker errors, got %d" % len(summary["broker_errors"]))
    assert_true(summary["exit_code"] == 0, "the observed exit code was 0")
    assert_true(summary["status"] == STATUS_FAILED_BROKER_AUTH,
                "exit 0 + auth errors must be FAILED_BROKER_AUTH, got %r"
                % summary["status"])
    assert_true(summary["status"] != STATUS_OK,
                "this run must NEVER be classified OK")
    assert_true(summary["failed"] is True, "the run must be flagged failed")
    assert_true(UNKNOWN in str(summary["open_positions"]),
                "positions must stay UNKNOWN: %r" % (summary["open_positions"],))
    assert_true(UNKNOWN in str(summary["open_orders"]),
                "orders must stay UNKNOWN: %r" % (summary["open_orders"],))
    assert_true(summary["equity_start"] == UNKNOWN
                and summary["equity_end"] == UNKNOWN,
                "equity must stay UNKNOWN when the account was unreadable")


def test_semantic_failure_overrides_exit_code_zero(tmp_path):
    api, _calls = _api(tmp_path)
    for marker in ("401 Authorization Required", "unauthorized",
                   "authentication failed", "Invalid API key"):
        summary = api.status.summarize_run(
            [{"text": "[ALPACA ERROR] " + marker}], {"exit_code": 0})
        assert_true(summary["status"] == STATUS_FAILED_BROKER_AUTH,
                    "%r must classify as FAILED_BROKER_AUTH, got %r"
                    % (marker, summary["status"]))


def test_broker_errors_without_auth_is_state_unknown(tmp_path):
    api, _calls = _api(tmp_path)
    summary = api.status.summarize_run(
        [{"text": "[ALPACA] get_orders failed: connection reset"}],
        {"exit_code": 0})
    assert_true(summary["status"] == STATUS_FAILED_BROKER_STATE_UNKNOWN,
                "broker errors must be FAILED_BROKER_STATE_UNKNOWN, got %r"
                % summary["status"])
    assert_true(summary["status"] != STATUS_OK, "must never be OK")


def test_unobserved_broker_summary_is_incomplete_never_ok(tmp_path):
    """REPLACES test_unverifiable_positions_or_orders_alone_is_state_unknown.

    OLD BEHAVIOUR
        Any run whose positions/orders were not positively parsed classified as
        FAILED_BROKER_STATE_UNKNOWN.

    NEW BEHAVIOUR
        FAILED_BROKER_STATE_UNKNOWN is reserved for EVIDENCE that a broker query
        failed. The mere absence of a broker summary is INCOMPLETE_SUMMARY.

    WHY THE OLD ASSERTION IS INCOMPATIBLE
        The old parser could only verify broker state from the ACCOUNT CLEANUP
        MODE tokens (open_positions=[...] / working_orders=[...]), which a
        normal run never prints. So EVERY healthy run - including the three real
        logs in logs/gui_runs/ - was reported as a broker failure. Keeping the
        old assertion would require keeping that false-positive.

    REPLACEMENT INVARIANT (strictly stronger - it pins the exact status AND
    keeps the safety property the old test existed to protect)
        an unobserved broker summary is (a) never OK, (b) never "verified",
        (c) exactly INCOMPLETE_SUMMARY, and (d) still leaves positions/orders
        rendered as UNKNOWN rather than as an empty/none state.
    """
    api, _calls = _api(tmp_path)
    summary = api.status.summarize_run([], {"exit_code": 0})
    assert_true(summary["status"] == STATUS_INCOMPLETE_SUMMARY,
                "an unobserved broker summary must be INCOMPLETE_SUMMARY, got %r"
                % summary["status"])
    assert_true(summary["status"] != STATUS_OK,
                "an unverified run must NEVER be OK")
    assert_true(summary["verified"] is False,
                "an unverified run must not be marked verified")
    assert_true(summary["positions_verified"] is False
                and summary["orders_verified"] is False,
                "nothing was observed, so nothing may be marked verified: %r"
                % (summary,))
    for field in ("open_positions_display", "open_orders_display"):
        assert_true(summary[field] == UNKNOWN,
                    "%s must stay UNKNOWN, never NONE: %r"
                    % (field, summary[field]))


def test_evidence_of_a_failed_broker_query_is_still_state_unknown(tmp_path):
    """The status the replaced test guarded still exists, and still fires."""
    api, _calls = _api(tmp_path)
    summary = api.status.summarize_run(
        [{"text": "[ALPACA] get_all_positions failed: connection reset"}],
        {"exit_code": 0})
    assert_true(summary["status"] == STATUS_FAILED_BROKER_STATE_UNKNOWN,
                "a demonstrably failed broker query must still be "
                "FAILED_BROKER_STATE_UNKNOWN, got %r" % summary["status"])
    assert_true(summary["failed"] is True, "it is a real failure")


def test_auth_failure_takes_precedence_over_broker_state(tmp_path):
    api, _calls = _api(tmp_path)
    summary = api.status.summarize_run(
        [{"text": "[ALPACA ERROR] 401 unauthorized"},
         {"text": "[ALPACA] get_orders failed: boom"}], {"exit_code": 0})
    assert_true(summary["status"] == STATUS_FAILED_BROKER_AUTH,
                "auth failure must win, got %r" % summary["status"])


def test_clean_verified_run_is_still_ok(tmp_path):
    """Control: a genuinely clean run must not be mis-flagged."""
    api, _calls = _api(tmp_path)
    summary = api.status.summarize_run(
        [{"text": "[PORTFOLIO] open_positions=[] working_orders=[] "
                  "pending_orders=[]"}],
        {"exit_code": 0, "manually_stopped": False})
    assert_true(summary["status"] == STATUS_OK,
                "a verified clean run must be OK, got %r" % summary["status"])
    assert_true(summary["failed"] is False, "a clean run is not a failure")


def test_manual_stop_and_nonzero_exit_are_classified(tmp_path):
    api, _calls = _api(tmp_path)
    verified = [{"text": "[PORTFOLIO] open_positions=[] working_orders=[] "
                         "pending_orders=[]"}]
    stopped = api.status.summarize_run(verified, {"exit_code": 0,
                                                  "manually_stopped": True})
    assert_true(stopped["status"] == STATUS_STOPPED, repr(stopped["status"]))
    failed = api.status.summarize_run(verified, {"exit_code": 1})
    assert_true(failed["status"] == STATUS_FAILED, repr(failed["status"]))
    assert_true(STATUS_STOPPED not in FAILURE_STATUSES,
                "a manual stop is not a broker failure")


def test_failure_statuses_are_exactly_the_documented_set():
    assert_true(FAILURE_STATUSES == frozenset({
        STATUS_FAILED, STATUS_FAILED_BROKER_AUTH,
        STATUS_FAILED_BROKER_STATE_UNKNOWN,
        STATUS_CHILD_BROKER_AUTH_MISMATCH}),
        "unexpected failure set: %r" % (FAILURE_STATUSES,))
    assert_true(STATUS_OK not in FAILURE_STATUSES, "OK is not a failure")


# ===== pre-launch broker readiness =======================================
class _ReadyClient:
    def __init__(self, account=True, positions=True, orders=True,
                 auth_error=None):
        self._account, self._positions = account, positions
        self._orders, self._auth_error = orders, auth_error

    def get_account(self):
        if self._auth_error:
            raise RuntimeError(self._auth_error)
        if not self._account:
            return None
        return type("A", (), {"status": "ACTIVE", "equity": "96581.87"})()

    def get_all_positions(self):
        if self._positions is False:
            raise RuntimeError("positions unavailable")
        return []

    def get_orders(self, *a, **k):
        if self._orders is False:
            raise RuntimeError("orders unavailable")
        return []


def test_launch_requires_auth_account_positions_and_orders(tmp_path):
    api, calls = _api(tmp_path)
    cases = {
        "auth fails": _ReadyClient(auth_error="401 Authorization Required"),
        "positions fail": _ReadyClient(positions=False),
        "orders fail": _ReadyClient(orders=False),
    }
    for label, client in cases.items():
        result = api.start_paper_run(client_factory=lambda c=client: c)
        assert_true(result["ok"] is False,
                    "%s: launch must be refused, got %r" % (label, result))
        assert_true(result["error_type"] == "BROKER_NOT_VERIFIED",
                    "%s: unexpected error type: %r" % (label, result))
        assert_true(calls == [],
                    "%s: nothing may be launched: %r" % (label, calls))


def test_account_balance_alone_does_not_satisfy_the_launch_gate(tmp_path):
    """A readable equity/balance must NOT be accepted as broker verification."""
    api, calls = _api(tmp_path)
    client = _ReadyClient(positions=False, orders=False)
    ready = api.status.broker_readiness(client_factory=lambda: client)
    assert_true(ready["auth_ok"] is True and ready["account_ok"] is True,
                "the account/balance read succeeded: %r" % (ready,))
    assert_true(ready["equity"] == "96581.87",
                "equity was readable: %r" % (ready,))
    assert_true(ready["ok"] is False,
                "a readable balance alone must NOT satisfy readiness")
    assert_true(ready["broker_state"] == UNKNOWN, repr(ready))
    result = api.start_paper_run(client_factory=lambda: client)
    assert_true(result["ok"] is False and calls == [],
                "the launch must still be refused: %r" % (result,))


def test_fully_verified_broker_permits_the_launch(tmp_path):
    api, calls = _api(tmp_path)
    result = api.start_paper_run(client_factory=_ReadyClient)
    assert_true(result["ok"] is True,
                "a verified broker must launch: %r" % (result,))
    assert_true(len(calls) == 1, "exactly one launch: %r" % (calls,))


def test_run_button_stays_blocked_until_broker_is_verified(tmp_path):
    api, _calls = _api(tmp_path)
    status = api.get_status()
    assert_true(status["launch"]["allowed"] is False,
                "an unverified broker must keep Run disabled")
    assert_true(status["broker"]["state"] == UNKNOWN,
                "broker state must start UNKNOWN: %r" % (status["broker"],))
    assert_true(any("not verified" in r for r in status["launch"]["reasons"]),
                "the reason must be explicit: %r" % (status["launch"]["reasons"],))

    api.check_launch_readiness(client_factory=_ReadyClient)
    status = api.get_status()
    assert_true(status["launch"]["allowed"] is True,
                "a verified broker must enable Run: %r" % (status["launch"],))
    assert_true(status["broker"]["state"] == "READABLE", repr(status["broker"]))


def test_failed_readiness_keeps_broker_state_unknown_in_status(tmp_path):
    api, _calls = _api(tmp_path)
    api.check_launch_readiness(
        client_factory=lambda: _ReadyClient(auth_error="401 unauthorized"))
    status = api.get_status()
    assert_true(status["broker"]["state"] == UNKNOWN, repr(status["broker"]))
    assert_true(status["launch"]["allowed"] is False, repr(status["launch"]))
    assert_true(status["broker"]["positions_ok"] in (False, None),
                "positions must never read as verified: %r" % (status["broker"],))


def test_auth_probe_reports_the_full_surface_without_secrets(tmp_path):
    api, _calls = _api(tmp_path)
    result = api.test_authentication(client_factory=_ReadyClient)
    for field in ("auth_ok", "account_ok", "positions_ok", "orders_ok"):
        assert_true(result[field] is True,
                    "%s must be verified: %r" % (field, result))
    assert_true(result["broker_state"] == "READABLE", repr(result))
    blob = repr(result).lower()
    assert_true("api_key" not in blob and "secret" not in blob,
                "the probe result must never contain credentials")


def test_config_gate_still_blocks_even_with_a_verified_broker(tmp_path):
    """Broker verification never overrides the paper/GO_LIVE/B-tier gate."""
    class GoLive(FakeConfig):
        GO_LIVE = True

    (tmp_path / "stock_bot_1h.py").write_text("# fake\n", encoding="utf-8")
    reader = StatusReader(tmp_path, config_module=GoLive,
                          latch_module=FakeLatch(), barrier_module=FakeBarrier(),
                          runtime_module=GoLive)
    calls = []
    manager = ProcessManager(
        tmp_path, popen=lambda argv, **kw: calls.append(argv) or FakeProc(),
        environ={"PATH": "x"})
    api = DesktopApi(tmp_path, process_manager=manager, status_reader=reader)

    result = api.start_paper_run(client_factory=_ReadyClient)
    assert_true(result["ok"] is False, "GO_LIVE=True must block: %r" % (result,))
    assert_true(result["error_type"] == "SAFETY_GATE_BLOCKED", repr(result))
    assert_true(calls == [], "nothing may be launched: %r" % (calls,))
