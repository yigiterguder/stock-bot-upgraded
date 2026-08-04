"""GUI process-manager unit tests. No real subprocess, no Alpaca, no network.

Every test drives the REAL gui_backend.process_manager code with a fake Popen,
so the single-run guarantee, the argv construction, the bounded buffer and the
exact-PID stop are all exercised as production would run them.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gui_backend import process_manager as pm     # noqa: E402
from gui_backend.process_manager import (          # noqa: E402
    BoundedOutputBuffer, ProcessManager, ProcessManagerError,
)

try:
    import pytest
except ImportError:                                # pragma: no cover
    pytest = None


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


class FakeProc:
    """Minimal Popen stand-in with scriptable lifetime."""

    def __init__(self, pid=4242, lines=(), exit_code=0, never_exits=False):
        self.pid = pid
        self.stdout = iter(list(lines))
        self._exit_code = exit_code
        self._never_exits = never_exits
        self.terminated = False
        self.killed = False
        self._done = False

    def poll(self):
        return None if (self._never_exits and not self.killed) else (
            self._exit_code if self._done or not self._never_exits else None)

    def wait(self, timeout=None):
        self._done = True
        return self._exit_code

    def terminate(self):
        self.terminated = True
        if not self._never_exits:
            self._done = True

    def kill(self):
        self.killed = True
        self._done = True


class Recorder:
    """Captures the exact Popen call the manager makes."""

    def __init__(self, proc=None):
        self.calls = []
        self._proc = proc or FakeProc()

    def __call__(self, argv, **kwargs):
        self.calls.append({"argv": list(argv), "kwargs": dict(kwargs)})
        return self._proc


def _manager(tmp_path, proc=None, environ=None):
    (tmp_path / "stock_bot_1h.py").write_text("# fake bot\n", encoding="utf-8")
    rec = Recorder(proc)
    return ProcessManager(tmp_path, popen=rec, environ=environ), rec


# ===== single-run enforcement =============================================
def test_only_one_managed_process_may_run(tmp_path):
    mgr, _rec = _manager(tmp_path, FakeProc(pid=1, never_exits=True))
    mgr.start()
    raised = False
    try:
        mgr.start()
    except ProcessManagerError as e:
        raised = "already running" in str(e)
    assert_true(raised, "a second launch must be rejected while one is running")


def test_pytest_cannot_overlap_a_bot_run(tmp_path):
    mgr, _rec = _manager(tmp_path, FakeProc(pid=7, never_exits=True))
    mgr.start()
    raised = False
    try:
        mgr.run_command([sys.executable, "-m", "pytest", "tests", "-q"], "pytest")
    except ProcessManagerError:
        raised = True
    assert_true(raised, "pytest must not run concurrently with the bot")


def test_verifier_command_cannot_overlap_a_bot_run(tmp_path):
    mgr, _rec = _manager(tmp_path, FakeProc(pid=8, never_exits=True))
    mgr.start()
    raised = False
    try:
        mgr.run_command([sys.executable, "verify_x.py"], "verifier")
    except ProcessManagerError:
        raised = True
    assert_true(raised, "verifiers must not run concurrently with the bot")


# ===== bot path validation ================================================
def test_only_stock_bot_1h_may_be_launched(tmp_path):
    mgr, _rec = _manager(tmp_path)
    (tmp_path / "stock_bot_daily.py").write_text("# never\n", encoding="utf-8")
    for forbidden in ("stock_bot_daily.py", "run_analysis.py", "anything.py"):
        raised = False
        try:
            mgr.resolve_bot_path(forbidden)
        except ProcessManagerError:
            raised = True
        assert_true(raised, f"{forbidden} must never be launchable")
    assert_true(mgr.resolve_bot_path("stock_bot_1h.py").name == "stock_bot_1h.py",
                "the hourly bot must resolve")


def test_missing_bot_script_is_refused(tmp_path):
    mgr = ProcessManager(tmp_path, popen=Recorder())
    raised = False
    try:
        mgr.resolve_bot_path("stock_bot_1h.py")
    except ProcessManagerError as e:
        raised = "not found" in str(e)
    assert_true(raised, "a missing bot script must be refused")


def test_no_call_path_references_the_daily_bot(tmp_path):
    """Static guarantee: the GUI layer never names stock_bot_daily."""
    for name in ("process_manager.py", "controller.py", "status_reader.py",
                 "__init__.py"):
        text = (ROOT / "gui_backend" / name).read_text(encoding="utf-8")
        offending = [ln for ln in text.splitlines()
                     if "stock_bot_daily" in ln and "never" not in ln.lower()]
        assert_true(not offending,
                    f"gui_backend/{name} must not reference the daily bot: {offending}")
    app = (ROOT / "desktop_app.py").read_text(encoding="utf-8")
    assert_true("stock_bot_daily" not in app,
                "desktop_app.py must not reference the daily bot")
    assert_true("stock_bot_daily" not in
                (ROOT / "gui" / "app.js").read_text(encoding="utf-8"),
                "the frontend must not reference the daily bot")


# ===== subprocess construction ============================================
def test_launch_uses_sys_executable_list_argv_and_project_cwd(tmp_path):
    mgr, rec = _manager(tmp_path)
    mgr.start()
    call = rec.calls[0]
    assert_true(call["argv"][0] == sys.executable,
                f"must launch through sys.executable: {call['argv']}")
    assert_true(call["argv"][1].endswith("stock_bot_1h.py"),
                f"must launch the hourly bot: {call['argv']}")
    assert_true(isinstance(call["argv"], list), "argv must be a list, never a string")
    assert_true(call["kwargs"]["cwd"] == str(Path(tmp_path).resolve()),
                f"cwd must be the project root: {call['kwargs']['cwd']}")
    assert_true(call["kwargs"]["stdout"] is subprocess.PIPE,
                "stdout must be captured")
    assert_true(call["kwargs"]["stderr"] is subprocess.STDOUT,
                "stderr must be preserved (merged into stdout)")


def test_shell_true_is_never_used(tmp_path):
    mgr, rec = _manager(tmp_path)
    mgr.start()
    assert_true(rec.calls[0]["kwargs"].get("shell") in (None, False),
                "shell=True must never be used")
    source = (ROOT / "gui_backend" / "process_manager.py").read_text(encoding="utf-8")
    assert_true("shell=True" not in source,
                "shell=True must not appear in the process manager source")
    ctrl = (ROOT / "gui_backend" / "controller.py").read_text(encoding="utf-8")
    assert_true("shell=True" not in ctrl,
                "shell=True must not appear in the controller source")


def test_auxiliary_commands_must_use_sys_executable(tmp_path):
    mgr, _rec = _manager(tmp_path)
    raised = False
    try:
        mgr.run_command(["python", "-m", "pytest"], "pytest")
    except ProcessManagerError as e:
        raised = "sys.executable" in str(e)
    assert_true(raised, "a bare 'python' command must be refused")


def test_environment_is_sanitized_and_pins_paper(tmp_path):
    env = {"ALPACA_API_KEY": "AKSECRETKEY123", "GO_LIVE": "true",
           "TRADING_MODE": "live", "PATH": "x"}
    mgr, rec = _manager(tmp_path, environ=env)
    mgr.start()
    child_env = rec.calls[0]["kwargs"]["env"]
    assert_true("GO_LIVE" not in child_env,
                "a GO_LIVE override must be stripped from the child env")
    assert_true("TRADING_MODE" not in child_env,
                "a TRADING_MODE override must be stripped from the child env")
    assert_true(child_env.get("STOCK_BOT_GUI_MANAGED") == "1",
                "the child must be marked GUI-managed")


# ===== PID tracking and stop ==============================================
def test_exact_child_pid_is_tracked(tmp_path):
    mgr, _rec = _manager(tmp_path, FakeProc(pid=31337, never_exits=True))
    record = mgr.start()
    assert_true(record["pid"] == 31337, f"the exact PID must be recorded: {record}")
    assert_true(mgr.current_pid() == 31337, "current_pid must expose the child PID")


def test_stop_terminates_only_the_managed_process(tmp_path):
    proc = FakeProc(pid=999, never_exits=True)
    mgr, _rec = _manager(tmp_path, proc)
    mgr.start()
    result = mgr.stop(timeout=0.2)
    assert_true(result["ok"] is True, f"stop must succeed: {result}")
    assert_true(result["pid"] == 999, f"stop must report the owned PID: {result}")
    assert_true(proc.terminated, "graceful terminate must be attempted first")
    assert_true(proc.killed, "an unresponsive child must be killed by exact PID")
    source = (ROOT / "gui_backend" / "process_manager.py").read_text(encoding="utf-8")
    for banned in ("taskkill", "pkill", "killall", "psutil.process_iter"):
        assert_true(banned not in source,
                    f"{banned} must never be used to stop processes")


def test_stop_with_no_process_is_a_safe_no_op(tmp_path):
    mgr, _rec = _manager(tmp_path)
    result = mgr.stop()
    assert_true(result["ok"] is False, "stopping nothing must report failure")
    assert_true("no managed process" in result["reason"], f"unexpected: {result}")


def test_shutdown_cleans_up_only_the_owned_process(tmp_path):
    proc = FakeProc(pid=555, never_exits=True)
    mgr, _rec = _manager(tmp_path, proc)
    mgr.start()
    result = mgr.shutdown()
    assert_true(result["ok"] is True, f"shutdown must clean up: {result}")
    assert_true(proc.terminated or proc.killed,
                "the owned child must be terminated on shutdown")


def test_shutdown_without_a_child_is_a_no_op(tmp_path):
    mgr, _rec = _manager(tmp_path)
    assert_true(mgr.shutdown()["ok"] is True,
                "shutdown with no child must succeed quietly")


# ===== output buffer ======================================================
def test_output_buffer_is_bounded():
    buf = BoundedOutputBuffer(max_lines=10)
    for i in range(100):
        buf.append(f"line {i}")
    assert_true(len(buf) == 10, f"buffer must be bounded to 10, got {len(buf)}")
    lines, cursor = buf.read_since(0)
    assert_true(lines[-1]["text"] == "line 99", "the newest line must survive")
    assert_true(cursor == 100, f"the cursor must keep counting: {cursor}")


def test_output_cursor_returns_only_new_lines():
    buf = BoundedOutputBuffer(max_lines=100)
    buf.append("a")
    first, cursor = buf.read_since(0)
    buf.append("b")
    second, _ = buf.read_since(cursor)
    assert_true([x["text"] for x in first] == ["a"], f"unexpected: {first}")
    assert_true([x["text"] for x in second] == ["b"], f"unexpected: {second}")


def test_subprocess_output_including_errors_is_preserved(tmp_path):
    lines = ["hello\n", "Traceback (most recent call last):\n", "ValueError: boom\n"]
    mgr, _rec = _manager(tmp_path, FakeProc(pid=3, lines=lines, exit_code=1))
    mgr.start()
    mgr._reader.join(timeout=5)
    text = "\n".join(x["text"] for x in mgr.read_output(0)["lines"])
    assert_true("Traceback (most recent call last):" in text,
                f"stderr content must be preserved: {text}")
    assert_true("ValueError: boom" in text, "the error line must be preserved")
    assert_true("exit_code=1" in text, "the non-zero exit code must be recorded")


def test_credentials_are_redacted_from_child_output(tmp_path):
    secret = "AK_SUPER_SECRET_VALUE_1234"
    env = {"ALPACA_API_KEY": secret, "PATH": "x"}
    lines = [f"connecting with key {secret}\n"]
    mgr, _rec = _manager(tmp_path, FakeProc(pid=5, lines=lines), environ=env)
    mgr.start()
    mgr._reader.join(timeout=5)
    text = "\n".join(x["text"] for x in mgr.read_output(0)["lines"])
    assert_true(secret not in text, "a credential must never reach the buffer")
    assert_true(pm.REDACTED in text, f"the value must be redacted: {text}")


def test_redact_helper_scrubs_every_secret_key():
    env = {k: f"value-of-{k}" for k in pm.SECRET_ENV_KEYS}
    line = " ".join(env.values())
    scrubbed = pm.redact(line, env)
    for value in env.values():
        assert_true(value not in scrubbed, f"{value} leaked through redact()")


def test_clear_output_empties_the_buffer(tmp_path):
    mgr, _rec = _manager(tmp_path)
    mgr.buffer.append("x")
    mgr.clear_output()
    assert_true(len(mgr.buffer) == 0, "clear must empty the buffer")
