"""GUI controller / status-reader unit tests.

Drives the REAL gui_backend.controller.DesktopApi and
gui_backend.status_reader.StatusReader with injected fakes. No Alpaca call, no
network, no real subprocess, no production runtime file is touched.
"""

from __future__ import annotations

import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gui_backend.controller import DesktopApi          # noqa: E402
from gui_backend.process_manager import ProcessManager  # noqa: E402
from gui_backend.status_reader import StatusReader, UNKNOWN  # noqa: E402

try:
    import pytest
except ImportError:                                    # pragma: no cover
    pytest = None


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


class FakeConfig:
    TRADING_MODE = "paper"
    GO_LIVE = False
    B_TIER_TRADE_ENABLED = False
    RISK_PER_TRADE = 0.005
    MAX_OPEN_PLUS_PENDING = 3
    TRADE_SYMBOLS = ["AAPL", "MSFT"]
    WATCH_SYMBOLS = ["GOOGL"]
    DISABLED_SYMBOLS = []
    DATA_SOURCE = "alpaca"
    MAX_PENDING_AGE_HOURS = 6
    STRATEGY_VERSION = "STOCK_1H_V1"


class FakeLatch:
    def __init__(self, verdict=None):
        self._verdict = verdict

    def entry_verdict(self, identity, path=None):
        return self._verdict


class FakeBarrier:
    def __init__(self, status="OK"):
        self._status = status

    def read_generation(self):
        return ("token", self._status, "")


class FakeProc:
    def __init__(self, pid=101, never_exits=True):
        self.pid = pid
        self.stdout = iter([])
        self.never_exits = never_exits
        self.terminated = self.killed = False

    def poll(self):
        return None if self.never_exits and not self.killed else 0

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


class VerifiedClient:
    """Fully readable paper broker: auth + account + positions + orders.

    start_paper_run() performs a FRESH probe of all four before launching, so
    every launch test must inject this - otherwise the probe would attempt a
    real network call.
    """

    def get_account(self):
        return type("A", (), {"status": "ACTIVE", "equity": "96581.87"})()

    def get_all_positions(self):
        return []

    def get_orders(self, *a, **k):
        return []


def _launch(api):
    return api.start_paper_run(client_factory=VerifiedClient)


def _api(tmp_path, config=None, latch=None, barrier=None, proc=None,
         startfile=None):
    (tmp_path / "stock_bot_1h.py").write_text("# fake bot\n", encoding="utf-8")
    reader = StatusReader(tmp_path, config_module=config or FakeConfig,
                          latch_module=latch or FakeLatch(),
                          barrier_module=barrier or FakeBarrier())
    calls = []

    def popen(argv, **kwargs):
        calls.append({"argv": list(argv), "kwargs": dict(kwargs)})
        return proc or FakeProc()

    manager = ProcessManager(tmp_path, popen=popen, environ={"PATH": "x"})
    api = DesktopApi(tmp_path, process_manager=manager, status_reader=reader,
                     startfile=startfile)
    return api, calls


# ===== safety gate ========================================================
def test_paper_mode_is_required_to_launch(tmp_path):
    class LiveMode(FakeConfig):
        TRADING_MODE = "live"
    api, calls = _api(tmp_path, config=LiveMode)
    result = _launch(api)
    assert_true(result["ok"] is False, f"a non-paper mode must block: {result}")
    assert_true(result["error_type"] == "SAFETY_GATE_BLOCKED", f"{result}")
    assert_true(calls == [], "nothing may be launched when the gate blocks")


def test_go_live_true_is_refused(tmp_path):
    class GoLive(FakeConfig):
        GO_LIVE = True
    api, calls = _api(tmp_path, config=GoLive)
    result = _launch(api)
    assert_true(result["ok"] is False, f"GO_LIVE=True must block: {result}")
    assert_true(any("GO_LIVE" in r for r in result["reasons"]), f"{result}")
    assert_true(calls == [], "nothing may be launched when GO_LIVE is True")


def test_b_tier_enabled_no_longer_blocks_a_paper_launch(tmp_path):
    """Stage 2B-1b: B-tier state is not a launch-safety question.

    This assertion previously required B-tier to be DISABLED. That invariant
    came from a period when B-tier execution was itself switched off, so a
    B-tier signal reaching execution would have been unintended. Under the
    approved A+B paper epoch, B-tier execution is part of the strategy being
    measured, and mode=paper + GO_LIVE=False are what actually prevent a
    real-money order. Keeping the old rule would have blocked every paper run
    of the very strategy the epoch exists to evaluate.
    """
    class BTier(FakeConfig):
        B_TIER_TRADE_ENABLED = True
    api, calls = _api(tmp_path, config=BTier)
    result = _launch(api)
    assert_true(result["ok"] is True,
                f"the approved A+B paper config must launch: {result}")
    assert_true(not any("B-tier" in r for r in result.get("reasons") or []),
                f"B-tier must not appear as a blocking reason: {result}")
    assert_true(len(calls) == 1, f"exactly one launch: {calls}")


def test_b_tier_disabled_is_also_permitted(tmp_path):
    """The rule was REMOVED, not inverted: B-tier off must not block either."""
    class NoBTier(FakeConfig):
        B_TIER_TRADE_ENABLED = False
    api, calls = _api(tmp_path, config=NoBTier)
    result = _launch(api)
    assert_true(result["ok"] is True,
                f"B-tier disabled must not block a paper launch: {result}")
    assert_true(not any("B-tier" in r for r in result.get("reasons") or []),
                f"B-tier must never be a launch reason: {result}")
    assert_true(len(calls) == 1, f"exactly one launch: {calls}")


def test_safety_gate_ignores_b_tier_in_both_states(tmp_path):
    """The gate's verdict and reasons must be identical either way."""
    verdicts = {}
    for enabled in (True, False):
        class Cfg(FakeConfig):
            B_TIER_TRADE_ENABLED = enabled
        reader = StatusReader(tmp_path, config_module=Cfg,
                              latch_module=FakeLatch(), barrier_module=FakeBarrier())
        gate = reader.safety_gate()
        verdicts[enabled] = (gate["allowed"], tuple(gate["reasons"]))
        # The setting is still REPORTED - removed from the gate, not hidden.
        assert_true(gate["config"]["b_tier_enabled"] is enabled,
                    f"b_tier_enabled must still be surfaced: {gate['config']}")
    assert_true(verdicts[True] == verdicts[False],
                f"B-tier must not influence the gate at all: {verdicts}")
    assert_true(verdicts[True][0] is True,
                f"a clean paper config must be allowed: {verdicts}")


def test_mode_and_go_live_still_hard_block_with_b_tier_enabled(tmp_path):
    """Removing the B-tier clause must not weaken the genuine invariants."""
    class LiveModeBTier(FakeConfig):
        TRADING_MODE = "live"
        B_TIER_TRADE_ENABLED = True
    api, calls = _api(tmp_path, config=LiveModeBTier)
    result = _launch(api)
    assert_true(result["ok"] is False, f"a non-paper mode must still block: {result}")
    assert_true(any("paper" in r for r in result["reasons"]), f"{result}")
    assert_true(calls == [], "nothing may launch when the mode is not paper")

    class GoLiveBTier(FakeConfig):
        GO_LIVE = True
        B_TIER_TRADE_ENABLED = True
    second_root = tmp_path / "b"
    second_root.mkdir()
    api2, calls2 = _api(second_root, config=GoLiveBTier)
    result2 = _launch(api2)
    assert_true(result2["ok"] is False, f"GO_LIVE=True must still block: {result2}")
    assert_true(any("GO_LIVE" in r for r in result2["reasons"]), f"{result2}")
    assert_true(calls2 == [], "nothing may launch when GO_LIVE is True")


def test_launch_command_is_unchanged_by_the_gate_fix(tmp_path):
    """The run path itself must be byte-identical to before."""
    class BTier(FakeConfig):
        B_TIER_TRADE_ENABLED = True
    api, calls = _api(tmp_path, config=BTier)
    result = _launch(api)
    assert_true(result["ok"] is True, f"{result}")
    argv = calls[0]["argv"]
    assert_true(argv[0] == sys.executable, f"must use sys.executable: {argv}")
    assert_true(argv[1].endswith("stock_bot_1h.py"),
                f"must launch the hourly bot: {argv}")
    assert_true(len(argv) == 2, f"no extra argument may be introduced: {argv}")


def test_gate_fix_introduces_no_live_control(tmp_path):
    """The gate may only ever report; it must not mutate config or enable live."""
    import ast

    source = (ROOT / "gui_backend" / "status_reader.py").read_text(encoding="utf-8")
    gate_src = source[source.index("def safety_gate"):]
    gate_src = gate_src[:gate_src.index("\n    def ", 1)]
    for banned in ("GO_LIVE =", "go_live =", "b_tier_enabled =", "set_config",
                   "enable_live", "open(", "write", "json.dump", "subprocess"):
        assert_true(banned not in gate_src,
                    f"safety_gate must not contain {banned!r}")
    # It must still consult BOTH genuine invariants.
    assert_true("trading_mode" in gate_src and "go_live" in gate_src,
                "the gate must still validate mode and GO_LIVE")
    assert_true("b_tier" not in gate_src,
                "B-tier must no longer participate in the gate")
    ast.parse(source)


def test_unreadable_config_blocks_the_launch(tmp_path):
    class Broken:
        def __getattr__(self, name):
            raise RuntimeError("config exploded")
    reader = StatusReader(tmp_path, config_module=Broken(),
                          latch_module=FakeLatch(), barrier_module=FakeBarrier())
    gate = reader.safety_gate()
    assert_true(gate["allowed"] is False,
                "an unreadable config must never be treated as safe")


def test_clean_paper_config_permits_one_launch(tmp_path):
    api, calls = _api(tmp_path)
    result = _launch(api)
    assert_true(result["ok"] is True,
                f"a clean paper config + verified broker must launch: {result}")
    assert_true(len(calls) == 1, f"exactly one launch: {calls}")
    assert_true(calls[0]["argv"][0] == sys.executable, "must use sys.executable")
    assert_true(calls[0]["argv"][1].endswith("stock_bot_1h.py"),
                f"must launch the hourly bot: {calls[0]['argv']}")
    second = _launch(api)
    assert_true(second["ok"] is False and second["error_type"] == "ALREADY_RUNNING",
                f"a concurrent launch must be refused: {second}")


# ===== auth ===============================================================
def test_authentication_failure_returns_unknown_broker_state(tmp_path):
    api, _calls = _api(tmp_path)

    class Failing:
        def get_account(self):
            raise RuntimeError("401 Client Error: Unauthorized")

    result = api.status.test_authentication(client_factory=Failing)
    assert_true(result["ok"] is False, f"auth must fail: {result}")
    assert_true(result["error_type"] == "UNAUTHORIZED", f"{result}")
    assert_true(result["account_status"] is None, "no account status on failure")
    assert_true(result["equity"] is None, "no equity on failure")
    assert_true(result["broker_state"] == UNKNOWN,
                f"broker state must be UNKNOWN, never empty/zero: {result}")


def test_authentication_success_returns_structured_fields_only(tmp_path):
    api, _calls = _api(tmp_path)

    class Account:
        status = "ACTIVE"
        equity = "96581.87"
        # things that must never be surfaced
        api_key = "AK_LEAK"
        secret_key = "SK_LEAK"

    class Client:
        def get_account(self):
            return Account()

    result = api.status.test_authentication(client_factory=Client)
    assert_true(result["ok"] is True, f"auth must succeed: {result}")
    assert_true(result["account_status"] == "ACTIVE", f"{result}")
    assert_true(result["equity"] == "96581.87", f"{result}")
    assert_true(set(result) == {"ok", "account_status", "equity", "error_type",
                                "broker_state"},
                f"only structured fields may be returned: {sorted(result)}")
    blob = repr(result)
    assert_true("AK_LEAK" not in blob and "SK_LEAK" not in blob,
                "credentials must never appear in the auth result")


def test_missing_credentials_report_a_structured_error(tmp_path):
    reader = StatusReader(tmp_path, config_module=FakeConfig,
                          latch_module=FakeLatch(), barrier_module=FakeBarrier())

    class NoCreds:
        def get_account(self):
            raise RuntimeError("connection refused")

    result = reader.test_authentication(client_factory=NoCreds)
    assert_true(result["ok"] is False and result["broker_state"] == UNKNOWN,
                f"failure must report UNKNOWN broker state: {result}")


def test_status_never_contains_credential_values(tmp_path):
    api, _calls = _api(tmp_path)
    blob = repr(api.get_status()) + repr(api.get_config()) + repr(api.get_last_run())
    for key in StatusReader.secret_keys():
        assert_true(f"value-of-{key}" not in blob, f"{key} value leaked")
    for token in ("ALPACA_API_KEY=", "api_secret", "secret_key"):
        assert_true(token not in blob, f"{token!r} must not appear in GUI status")


# ===== config panel is read-only ==========================================
def test_config_panel_is_read_only_and_complete(tmp_path):
    api, _calls = _api(tmp_path)
    cfg = api.get_config()
    for field in ("trading_mode", "go_live", "b_tier_enabled", "risk_per_trade",
                  "max_portfolio_slots", "symbols", "data_source",
                  "pending_age_limit_hours"):
        assert_true(field in cfg, f"config panel missing {field}: {sorted(cfg)}")
    assert_true(cfg["trading_mode"] == "paper" and cfg["go_live"] is False
                and cfg["b_tier_enabled"] is False, f"unexpected config: {cfg}")
    # Reading must not mutate the underlying module.
    assert_true(FakeConfig.GO_LIVE is False and FakeConfig.TRADING_MODE == "paper"
                and FakeConfig.B_TIER_TRADE_ENABLED is False,
                "reading the config must never mutate it")


# ===== safety state =======================================================
def test_engaged_latch_is_reported_as_blocking(tmp_path):
    api, _calls = _api(tmp_path, latch=FakeLatch("CRITICAL_UNRESOLVED: test"))
    safety = api.get_status()["safety"]
    assert_true(safety["latch_engaged"] is True, f"{safety}")
    assert_true(safety["entries_blocked"] is True,
                "an engaged latch must report entries blocked")


def test_unreadable_latch_is_never_reported_safe(tmp_path):
    class Exploding:
        def entry_verdict(self, identity, path=None):
            raise RuntimeError("latch unreadable")
    api, _calls = _api(tmp_path, latch=Exploding())
    safety = api.get_status()["safety"]
    assert_true(safety["latch_engaged"] == UNKNOWN, f"{safety}")
    assert_true(safety["entries_blocked"] is True,
                "an unreadable latch must fail closed, never report safe")


def test_damaged_generation_state_blocks(tmp_path):
    api, _calls = _api(tmp_path, barrier=FakeBarrier("GENERATION_CORRUPT"))
    safety = api.get_status()["safety"]
    assert_true(safety["entries_blocked"] is True,
                f"a corrupt generation must block: {safety}")


# ===== pytest / verifiers concurrency ====================================
def test_pytest_is_refused_while_the_bot_runs(tmp_path):
    api, _calls = _api(tmp_path)
    _launch(api)
    result = api.run_pytest()
    assert_true(result["ok"] is False and result["error_type"] == "BUSY",
                f"pytest must not overlap a bot run: {result}")


def test_verifiers_are_refused_while_the_bot_runs(tmp_path):
    api, _calls = _api(tmp_path)
    _launch(api)
    result = api.run_verifiers()
    assert_true(result["ok"] is False and result["error_type"] == "BUSY",
                f"verifiers must not overlap a bot run: {result}")


def test_pytest_command_uses_sys_executable_and_tests_dir(tmp_path):
    api, calls = _api(tmp_path)
    api.run_pytest()
    argv = calls[0]["argv"]
    assert_true(argv == [sys.executable, "-m", "pytest", "tests", "-q"],
                f"unexpected pytest argv: {argv}")


def test_verifier_discovery_is_project_root_only(tmp_path):
    api, _calls = _api(tmp_path)
    (tmp_path / "verify_alpha.py").write_text("", encoding="utf-8")
    (tmp_path / "verify_beta.py").write_text("", encoding="utf-8")
    (tmp_path / "notverify.py").write_text("", encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "verify_nested.py").write_text("", encoding="utf-8")
    found = api.list_verifiers()
    assert_true(found == ["verify_alpha.py", "verify_beta.py"],
                f"only project-root verify_*.py may be discovered: {found}")


# ===== stop / shutdown ====================================================
def test_stop_reports_the_owned_pid(tmp_path):
    proc = FakeProc(pid=8080)
    api, _calls = _api(tmp_path, proc=proc)
    _launch(api)
    result = api.stop_run()
    assert_true(result["ok"] is True and result["pid"] == 8080, f"{result}")
    assert_true(proc.terminated, "graceful terminate must be requested")


def test_shutdown_cleans_up_the_owned_child(tmp_path):
    proc = FakeProc(pid=9090)
    api, _calls = _api(tmp_path, proc=proc)
    _launch(api)
    assert_true(api.shutdown()["ok"] is True, "shutdown must clean up")
    assert_true(proc.terminated or proc.killed, "the owned child must be stopped")


# ===== logs folder ========================================================
def test_open_logs_folder_stays_inside_the_project_root(tmp_path):
    opened = []
    api, _calls = _api(tmp_path, startfile=opened.append)
    result = api.open_logs_folder()
    assert_true(result["ok"] is True, f"opening logs must succeed: {result}")
    resolved = Path(result["path"]).resolve()
    assert_true(resolved.parent == Path(tmp_path).resolve(),
                f"logs must live in the project root: {resolved}")
    assert_true(resolved.is_dir(), "the logs directory must be created")
    assert_true(opened == [str(resolved)], f"exactly one open call: {opened}")


# ===== run summary ========================================================
def test_failed_broker_query_is_never_rendered_as_zero(tmp_path):
    api, _calls = _api(tmp_path)
    lines = [{"text": "[ALPACA ERROR] get_account failed: 401 unauthorized"}]
    summary = api.status.summarize_run(lines, {"exit_code": 1})
    assert_true(UNKNOWN in str(summary["open_positions"]),
                f"positions must be UNKNOWN after an auth failure: {summary}")
    assert_true(UNKNOWN in str(summary["open_orders"]),
                f"orders must be UNKNOWN after an auth failure: {summary}")
    assert_true(summary["open_positions"] not in (0, "0", [], "none", "NONE"),
                "a failed query must never render as zero/none")
    assert_true(summary["auth_errors"], "the auth error must be surfaced")


def test_summary_reports_unknown_when_nothing_was_observed(tmp_path):
    api, _calls = _api(tmp_path)
    summary = api.status.summarize_run([], {})
    for field in ("equity_start", "equity_end", "open_positions", "open_orders",
                  "pending_orders", "closest_symbol"):
        assert_true(summary[field] == UNKNOWN,
                    f"{field} must default to UNKNOWN, got {summary[field]!r}")


def test_summary_redacts_credentials_from_captured_lines(tmp_path):
    api, _calls = _api(tmp_path)
    import os
    os.environ["ALPACA_API_KEY"] = "AK_TEST_LEAK_VALUE"
    try:
        summary = api.status.summarize_run(
            [{"text": "[ALPACA ERROR] key AK_TEST_LEAK_VALUE rejected"}], {})
    finally:
        os.environ.pop("ALPACA_API_KEY", None)
    assert_true("AK_TEST_LEAK_VALUE" not in repr(summary),
                "a credential must never survive into the run summary")


# ===== no live-trading surface ===========================================
def test_controller_exposes_no_live_trading_entry_point():
    public = [n for n in dir(DesktopApi) if not n.startswith("_")]
    for name in public:
        low = name.lower()
        assert_true("live" not in low or low == "list_verifiers",
                    f"suspicious live-trading API surface: {name}")
        assert_true("order" not in low and "buy" not in low and "sell" not in low,
                    f"the GUI must expose no order-placing API: {name}")
    source = (ROOT / "gui_backend" / "controller.py").read_text(encoding="utf-8")
    for banned in ("GO_LIVE = True", "go_live=True", "submit_alpaca_bracket_order",
                   "submit_stop_loss_order", "flatten_position_for_symbol"):
        assert_true(banned not in source,
                    f"the controller must not reference {banned!r}")
