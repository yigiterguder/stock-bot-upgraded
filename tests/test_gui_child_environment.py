"""GUI child-environment, run-log and preflight/child mismatch regression tests.

Observed defect: the pre-launch probe reported ALPACA AUTH: OK / BROKER:
READABLE, but the child stock_bot_1h.py run behaved as if it had no working
credentials - and the Last Run Summary was being reconciled against the stale
historical scheduled_runs.log rather than the actual child output.

These tests drive the REAL gui_backend code:
  * process_manager.build_child_environment / credential_presence
  * ProcessManager.child_environment / start / current_run_lines
  * StatusReader.broker_readiness / classify_run / summarize_run
  * DesktopApi.start_paper_run / get_last_run / get_status
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gui_backend import process_manager as pm             # noqa: E402
from gui_backend.controller import DesktopApi             # noqa: E402
from gui_backend.process_manager import ProcessManager    # noqa: E402
from gui_backend.status_reader import (                   # noqa: E402
    StatusReader, UNKNOWN, STATUS_OK, STATUS_FAILED_BROKER_AUTH,
    STATUS_FAILED_BROKER_STATE_UNKNOWN, STATUS_CHILD_BROKER_AUTH_MISMATCH,
)

try:
    import pytest
except ImportError:                                       # pragma: no cover
    pytest = None


KEY = "AKTESTKEY0000000001"
SECRET = "SKTESTSECRET000000002"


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
    def __init__(self, pid=777, lines=(), exit_code=0):
        self.pid = pid
        self.stdout = iter(list(lines))
        self._exit = exit_code
        self._done = False

    def poll(self):
        return self._exit if self._done else None

    def wait(self, timeout=None):
        self._done = True
        return self._exit

    def terminate(self):
        self._done = True

    def kill(self):
        self._done = True


class VerifiedClient:
    """A broker whose auth, account, positions and orders all read cleanly."""

    def __init__(self, environ=None):
        self.environ = environ

    def get_account(self):
        return type("A", (), {"status": "ACTIVE", "equity": "96581.87"})()

    def get_all_positions(self):
        return []

    def get_orders(self, *a, **k):
        return []


def _env(**extra):
    base = {"PATH": "x", "SYSTEMROOT": "C:/Windows",
            "ALPACA_API_KEY": KEY, "ALPACA_API_SECRET": SECRET}
    base.update(extra)
    return base


def _api(tmp_path, environ=None, child_lines=(), exit_code=0):
    (tmp_path / "stock_bot_1h.py").write_text("# fake bot\n", encoding="utf-8")
    reader = StatusReader(tmp_path, config_module=FakeConfig,
                          latch_module=FakeLatch(), barrier_module=FakeBarrier(),
                          runtime_module=FakeConfig)
    calls = []
    proc = FakeProc(lines=child_lines, exit_code=exit_code)

    def popen(argv, **kwargs):
        calls.append({"argv": list(argv), "kwargs": dict(kwargs)})
        return proc

    manager = ProcessManager(tmp_path, popen=popen,
                             environ=_env() if environ is None else environ)
    api = DesktopApi(tmp_path, process_manager=manager, status_reader=reader)
    return api, calls, manager


# ===== 1. the child receives BOTH Alpaca variables =======================
def test_child_environment_preserves_both_alpaca_variables(tmp_path):
    api, calls, _mgr = _api(tmp_path)
    result = api.start_paper_run(client_factory=VerifiedClient)
    assert_true(result["ok"] is True, "the launch must succeed: %r" % (result,))

    child_env = calls[0]["kwargs"]["env"]
    assert_true(child_env.get("ALPACA_API_KEY") == KEY,
                "ALPACA_API_KEY must reach the child unchanged")
    assert_true(child_env.get("ALPACA_API_SECRET") == SECRET,
                "ALPACA_API_SECRET must reach the child unchanged")


def test_environment_is_a_full_copy_not_a_stripped_subset(tmp_path):
    source = _env(SOMETHING_ELSE="keep-me")
    env = pm.build_child_environment(source)
    for key, value in source.items():
        assert_true(env.get(key) == value,
                    "%s must survive into the child environment" % key)
    assert_true(env["STOCK_BOT_GUI_MANAGED"] == "1",
                "the child must be marked GUI-managed")


def test_sanitization_never_removes_required_credentials(tmp_path):
    """Only mode-overrides are stripped. Credentials are re-asserted."""
    source = _env(GO_LIVE="true", TRADING_MODE="live",
                  B_TIER_TRADE_ENABLED="true")
    env = pm.build_child_environment(source)
    for key in ("GO_LIVE", "TRADING_MODE", "B_TIER_TRADE_ENABLED"):
        assert_true(key not in env, "%s override must be stripped" % key)
    for key in pm.REQUIRED_CHILD_CREDENTIALS:
        assert_true(env.get(key) == source[key],
                    "%s must NEVER be removed by sanitization" % key)
    assert_true(not any(k in pm._MODE_OVERRIDE_KEYS
                        for k in pm.REQUIRED_CHILD_CREDENTIALS),
                "no credential name may appear in the strip-list")


def test_credential_presence_is_booleans_only(tmp_path):
    api, _calls, _mgr = _api(tmp_path)
    presence = api.get_credential_presence()
    assert_true(presence == {"alpaca_key_present": True,
                             "alpaca_secret_present": True},
                "presence must be exactly two booleans: %r" % (presence,))
    blob = repr(presence)
    assert_true(KEY not in blob and SECRET not in blob,
                "no credential value may appear")
    assert_true(str(len(KEY)) not in blob and KEY[:4] not in blob,
                "no length or prefix may appear")


def test_missing_credentials_report_false_not_a_value(tmp_path):
    env = {"PATH": "x"}
    presence = pm.credential_presence(env)
    assert_true(presence == {"alpaca_key_present": False,
                             "alpaca_secret_present": False},
                "absent credentials must report False: %r" % (presence,))


# ===== 2. probe and child share ONE environment source ===================
def test_probe_and_child_use_the_same_environment_source(tmp_path):
    seen = {}

    def probe_client(environ=None):
        return VerifiedClient()

    api, calls, mgr = _api(tmp_path)
    # The controller must hand the child environment to the probe.
    original = api.status.broker_readiness

    def spy(client_factory=None, environ=None):
        seen["environ"] = environ
        return original(client_factory=client_factory, environ=environ)

    api.status.broker_readiness = spy
    api.start_paper_run(client_factory=VerifiedClient)

    assert_true(seen.get("environ") is not None,
                "the probe must be given an explicit environment")
    assert_true(seen["environ"].get("ALPACA_API_KEY") == KEY,
                "the probe must read the SAME key the child receives")
    assert_true(seen["environ"] == calls[0]["kwargs"]["env"],
                "probe and child environments must be identical")


def test_credentials_never_appear_in_any_returned_payload(tmp_path):
    api, _calls, _mgr = _api(tmp_path)
    api.start_paper_run(client_factory=VerifiedClient)
    blob = (repr(api.get_status()) + repr(api.get_last_run())
            + repr(api.get_config()) + repr(api.get_credential_presence())
            + repr(api.test_authentication(client_factory=VerifiedClient)))
    assert_true(KEY not in blob, "the API key leaked into a payload")
    assert_true(SECRET not in blob, "the API secret leaked into a payload")


# ===== 3. CHILD_BROKER_AUTH_MISMATCH =====================================
def test_preflight_ok_but_child_unauthorized_is_mismatch(tmp_path):
    api, _calls, _mgr = _api(tmp_path)
    for marker in ("unauthorized", "401 Authorization Required",
                   "authentication failed"):
        summary = api.status.summarize_run(
            [{"text": "[ALPACA ERROR] " + marker}],
            {"exit_code": 0, "preflight_ok": True})
        assert_true(summary["status"] == STATUS_CHILD_BROKER_AUTH_MISMATCH,
                    "%r after a good preflight must be "
                    "CHILD_BROKER_AUTH_MISMATCH, got %r"
                    % (marker, summary["status"]))
        assert_true(summary["status"] != STATUS_OK, "never OK")
        assert_true(summary["status"] != STATUS_FAILED_BROKER_STATE_UNKNOWN,
                    "must not degrade to the generic unknown status")
        assert_true(summary["failed"] is True, "must be flagged failed")


def test_without_preflight_the_same_output_is_plain_auth_failure(tmp_path):
    api, _calls, _mgr = _api(tmp_path)
    summary = api.status.summarize_run(
        [{"text": "[ALPACA ERROR] 401 unauthorized"}],
        {"exit_code": 0, "preflight_ok": False})
    assert_true(summary["status"] == STATUS_FAILED_BROKER_AUTH,
                "no preflight -> plain FAILED_BROKER_AUTH, got %r"
                % summary["status"])


def test_end_to_end_mismatch_through_the_real_api(tmp_path):
    """Verified preflight, then the child prints 401 -> mismatch."""
    child_lines = ["[ALPACA ERROR] get_account failed: "
                   "401 Authorization Required\n"]
    api, _calls, mgr = _api(tmp_path, child_lines=child_lines)
    result = api.start_paper_run(client_factory=VerifiedClient)
    assert_true(result["ok"] is True, "preflight must have passed: %r" % (result,))
    mgr._reader.join(timeout=5)

    summary = api.get_last_run()
    assert_true(summary["status"] == STATUS_CHILD_BROKER_AUTH_MISMATCH,
                "expected CHILD_BROKER_AUTH_MISMATCH, got %r" % summary["status"])
    assert_true(summary["status"] != STATUS_OK, "never OK")


# ===== 4. dedicated per-run log ==========================================
def test_run_output_is_written_to_its_own_gui_run_log(tmp_path):
    child_lines = ["hello from the bot\n", "[PORTFOLIO] slots_used=0\n"]
    api, calls, mgr = _api(tmp_path, child_lines=child_lines)
    api.start_paper_run(client_factory=VerifiedClient)
    mgr._reader.join(timeout=5)

    log_path = mgr.run_log_path()
    assert_true(log_path is not None, "a run log must be created")
    log = Path(log_path)
    assert_true(log.is_file(), "the run log file must exist: %s" % log)
    assert_true(log.parent.name == "gui_runs"
                and log.parent.parent.name == "logs",
                "the log must live in logs/gui_runs: %s" % log)
    assert_true(log.parent.parent.parent == Path(tmp_path).resolve(),
                "the log must live inside the project root: %s" % log)
    assert_true(len(log.stem) == 15 and log.stem[8] == "_",
                "the log name must be YYYYMMDD_HHMMSS: %s" % log.name)

    text = log.read_text(encoding="utf-8")
    assert_true("hello from the bot" in text,
                "the exact child stdout must be persisted")
    assert_true("[PORTFOLIO] slots_used=0" in text,
                "every parsed line must be persisted")
    assert_true("command" in text and "stock_bot_1h.py" in text,
                "the full child command must be recorded")
    assert_true("cwd" in text and str(Path(tmp_path).resolve()) in text,
                "the cwd must be recorded")
    assert_true("exit_code" in text, "the exit code must be recorded")
    assert_true("alpaca_key_present      : True" in text,
                "presence booleans must be recorded")
    assert_true(KEY not in text and SECRET not in text,
                "a credential VALUE must never be written to the run log")


def test_run_log_path_is_reported_in_the_summary(tmp_path):
    api, _calls, mgr = _api(tmp_path, child_lines=["x\n"])
    api.start_paper_run(client_factory=VerifiedClient)
    mgr._reader.join(timeout=5)
    summary = api.get_last_run()
    assert_true(summary.get("run_log") == str(mgr.run_log_path()),
                "the summary must expose the run-log path: %r" % (summary,))
    assert_true(summary.get("cwd") == str(Path(tmp_path).resolve()),
                "the summary must expose the child cwd: %r" % (summary,))


# ===== 5. the parser reads ONLY the current child run ====================
def test_summary_parses_only_the_current_run_not_earlier_output(tmp_path):
    api, _calls, mgr = _api(tmp_path, child_lines=[
        "[PORTFOLIO] open_positions=[] working_orders=[] pending_orders=[]\n"])
    # Pollute the buffer with a PREVIOUS run's auth disaster.
    for _ in range(50):
        mgr.buffer.append("[ALPACA ERROR] 401 Authorization Required")

    api.start_paper_run(client_factory=VerifiedClient)
    mgr._reader.join(timeout=5)

    summary = api.get_last_run()
    assert_true(summary["auth_errors"] == [],
                "the previous run's auth errors must NOT be parsed: %r"
                % (summary["auth_errors"],))
    assert_true(summary["status"] == STATUS_OK,
                "only the current clean run should be classified: %r"
                % summary["status"])


def test_current_run_lines_excludes_prior_buffer_content(tmp_path):
    api, _calls, mgr = _api(tmp_path, child_lines=["fresh line\n"])
    mgr.buffer.append("stale line from an earlier run")
    api.start_paper_run(client_factory=VerifiedClient)
    mgr._reader.join(timeout=5)
    texts = [x["text"] for x in mgr.current_run_lines()]
    assert_true(not any("stale line" in t for t in texts),
                "stale lines must be excluded: %r" % (texts,))
    assert_true(any("fresh line" in t for t in texts),
                "the current run's output must be included: %r" % (texts,))


def test_parser_never_reads_scheduled_runs_log(tmp_path):
    """The historical scheduler log must never feed the summary."""
    logs = Path(tmp_path) / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "scheduled_runs.log").write_text(
        "[ALPACA ERROR] 401 Authorization Required\n" * 40, encoding="utf-8")

    api, _calls, mgr = _api(tmp_path, child_lines=[
        "[PORTFOLIO] open_positions=[] working_orders=[] pending_orders=[]\n"])
    api.start_paper_run(client_factory=VerifiedClient)
    mgr._reader.join(timeout=5)

    summary = api.get_last_run()
    assert_true(summary["auth_errors"] == [],
                "scheduled_runs.log must never be parsed: %r" % (summary,))
    for module in ("gui_backend/status_reader.py", "gui_backend/controller.py",
                   "gui_backend/process_manager.py"):
        text = (ROOT / module).read_text(encoding="utf-8")
        assert_true("scheduled_runs" not in text,
                    "%s must never reference scheduled_runs.log" % module)


# ===== 6. equity handling ================================================
def test_missing_equity_end_stays_unknown_and_never_zero(tmp_path):
    """Equity ends are line-anchored now.

    OLD BEHAVIOUR
        Any line matching a generic ``equity <number>`` pattern contributed an
        equity value; the FIRST match became the start and the LAST the end.

    NEW BEHAVIOUR
        equity_start comes only from ``[ALPACA EQUITY START]`` and equity_end
        only from ``[ALPACA EQUITY END]``.

    WHY THE OLD FIXTURE IS INCOMPATIBLE
        ``[ACCOUNT] equity=96581.87`` is not a line the bot emits for either
        end, and positional matching is exactly the defect: in a real run it
        made the ``[EQUITY DELTA] +$0.00`` line the run's END equity.

    REPLACEMENT INVARIANT (stronger)
        the real START line still parses, a missing END still stays UNKNOWN and
        never zero, AND a present delta line - which contains "end=$..." text -
        still cannot manufacture an end value.
    """
    api, _calls, _mgr = _api(tmp_path)
    summary = api.status.summarize_run(
        [{"text": "[ALPACA EQUITY START] $96581.87"},
         {"text": "[EQUITY DELTA] +$0.00 (start=$96581.87 -> end=$96581.87)"},
         {"text": "Symbols with open Alpaca positions: NONE"},
         {"text": "Symbols with open Alpaca orders: NONE"}],
        {"exit_code": 0})
    assert_true(summary["equity_start"] == 96581.87,
                "the start equity was parsed: %r" % (summary["equity_start"],))
    assert_true(summary["equity_end"] == UNKNOWN,
                "a missing end equity must stay UNKNOWN, got %r"
                % (summary["equity_end"],))
    assert_true(summary["equity_end"] not in (0, 0.0, "0"),
                "the end equity must never become zero")
    assert_true(summary["equity_delta"] == UNKNOWN,
                "no delta without BOTH ends, got %r" % (summary["equity_delta"],))
    assert_true("EQUITY_DELTA_WITHOUT_ENDS" in summary["parser_warnings"],
                "the unusable delta line must be reported, not silently used: %r"
                % (summary["parser_warnings"],))


def test_delta_is_only_computed_when_both_ends_were_parsed(tmp_path):
    """Same replacement rationale as the test above: real anchored lines.

    REPLACEMENT INVARIANT (stronger)
        both ends parse from their own lines, the delta is their arithmetic
        difference, AND neither end is influenced by ordering of unrelated
        lines that merely contain the word "equity".
    """
    api, _calls, _mgr = _api(tmp_path)
    summary = api.status.summarize_run(
        [{"text": "[ALPACA EQUITY START] $100.00"},
         {"text": "[ACCOUNT] equity=999999.99"},      # must be ignored entirely
         {"text": "[ALPACA EQUITY END] $110.50"},
         {"text": "Symbols with open Alpaca positions: NONE"},
         {"text": "Symbols with open Alpaca orders: NONE"}],
        {"exit_code": 0})
    assert_true(summary["equity_start"] == 100.0, repr(summary["equity_start"]))
    assert_true(summary["equity_end"] == 110.5, repr(summary["equity_end"]))
    assert_true(summary["equity_delta"] == 10.5,
                "delta must be computed from two parsed ends: %r"
                % (summary["equity_delta"],))


def test_broker_query_failure_is_unknown_never_none(tmp_path):
    api, _calls, _mgr = _api(tmp_path)
    summary = api.status.summarize_run(
        [{"text": "[ALPACA ERROR] get_all_positions failed: 401 unauthorized"}],
        {"exit_code": 0})
    for field in ("open_positions", "open_orders"):
        value = str(summary[field])
        assert_true(UNKNOWN in value,
                    "%s must be UNKNOWN, got %r" % (field, summary[field]))
        assert_true(value.upper() not in ("NONE", "[]", "0"),
                    "%s must never render as NONE/empty/zero: %r"
                    % (field, summary[field]))
