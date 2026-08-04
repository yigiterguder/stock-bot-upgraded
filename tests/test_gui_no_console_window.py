"""CREATE_NO_WINDOW regression tests for the GUI child process.

Observed: the packaged GUI launched the paper bot correctly, but Windows opened
a visible console window for the child ``python.exe`` and closed it when the run
ended.

The fix passes ``creationflags=subprocess.CREATE_NO_WINDOW`` on Windows (0
elsewhere). These tests prove the window is suppressed WITHOUT weakening
anything else: the pipes, the real-time stream, exact PID tracking and graceful
stop must all be unchanged, and the shell must never be involved.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gui_backend import process_manager as pm            # noqa: E402
from gui_backend.process_manager import ProcessManager   # noqa: E402

try:
    import pytest
except ImportError:                                      # pragma: no cover
    pytest = None


WINDOWS_CREATE_NO_WINDOW = 0x08000000


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


class FakeProc:
    def __init__(self, pid=1234, lines=(), exit_code=0, never_exits=False):
        self.pid = pid
        self.stdout = iter(list(lines))
        self._exit = exit_code
        self._never = never_exits
        self._done = False
        self.terminated = False
        self.killed = False

    def poll(self):
        if self._never and not self.killed:
            return None
        return self._exit if self._done else None

    def wait(self, timeout=None):
        self._done = True
        return self._exit

    def terminate(self):
        self.terminated = True
        if not self._never:
            self._done = True

    def kill(self):
        self.killed = True
        self._done = True


def _manager(tmp_path, proc=None):
    (tmp_path / "stock_bot_1h.py").write_text("# fake bot\n", encoding="utf-8")
    calls = []
    target = proc or FakeProc()

    def popen(argv, **kwargs):
        calls.append({"argv": list(argv), "kwargs": dict(kwargs)})
        return target

    return ProcessManager(tmp_path, popen=popen,
                          environ={"PATH": "x"}), calls, target


# ===== 1-2. platform-correct flags ======================================
def test_windows_uses_create_no_window():
    flags = pm.creation_flags("nt")
    assert_true(flags == WINDOWS_CREATE_NO_WINDOW,
                "Windows must use CREATE_NO_WINDOW (0x08000000), got %s"
                % hex(flags))
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        assert_true(flags == subprocess.CREATE_NO_WINDOW,
                    "must equal subprocess.CREATE_NO_WINDOW")


def test_non_windows_uses_zero_flags():
    for name in ("posix", "java", "other"):
        assert_true(pm.creation_flags(name) == 0,
                    "%s must use zero creation flags, got %r"
                    % (name, pm.creation_flags(name)))


def test_creation_flags_follows_the_current_platform():
    import os
    expected = (WINDOWS_CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert_true(pm.creation_flags() == expected,
                "default must follow os.name (%s), got %s"
                % (os.name, pm.creation_flags()))


def test_bot_launch_passes_creation_flags(tmp_path):
    mgr, calls, _proc = _manager(tmp_path)
    mgr.start()
    flags = calls[0]["kwargs"].get("creationflags")
    assert_true(flags is not None,
                "creationflags must be passed to Popen: %r" % (calls[0]["kwargs"],))
    assert_true(flags == pm.creation_flags(),
                "unexpected creationflags: %s" % (flags,))


def test_auxiliary_commands_also_pass_creation_flags(tmp_path):
    """pytest / verifier children must not pop a console window either."""
    mgr, calls, _proc = _manager(tmp_path)
    mgr.run_command([sys.executable, "-m", "pytest", "tests", "-q"], "pytest")
    flags = calls[0]["kwargs"].get("creationflags")
    assert_true(flags == pm.creation_flags(),
                "auxiliary commands must use the same flags: %s" % (flags,))


# ===== 3-4. the pipes are untouched =====================================
def test_stdout_remains_pipe(tmp_path):
    mgr, calls, _proc = _manager(tmp_path)
    mgr.start()
    assert_true(calls[0]["kwargs"]["stdout"] is subprocess.PIPE,
                "stdout must remain subprocess.PIPE")


def test_stderr_remains_merged_into_stdout(tmp_path):
    mgr, calls, _proc = _manager(tmp_path)
    mgr.start()
    assert_true(calls[0]["kwargs"]["stderr"] is subprocess.STDOUT,
                "stderr must remain subprocess.STDOUT (merged, never discarded)")
    assert_true(calls[0]["kwargs"]["stdout"] is not subprocess.DEVNULL,
                "output must never be discarded")
    assert_true(calls[0]["kwargs"]["stderr"] is not subprocess.DEVNULL,
                "errors must never be discarded")


def test_text_mode_and_line_buffering_are_preserved(tmp_path):
    mgr, calls, _proc = _manager(tmp_path)
    mgr.start()
    assert_true(calls[0]["kwargs"]["text"] is True, "text mode must be preserved")
    assert_true(calls[0]["kwargs"]["bufsize"] == 1,
                "line buffering must be preserved for real-time streaming")


def test_shell_is_still_never_used(tmp_path):
    mgr, calls, _proc = _manager(tmp_path)
    mgr.start()
    assert_true(calls[0]["kwargs"].get("shell") in (None, False),
                "shell=True must never be used")
    source = (ROOT / "gui_backend" / "process_manager.py").read_text(encoding="utf-8")
    assert_true("shell=True" not in source,
                "shell=True must not appear in the source")
    for banned in ("DETACHED_PROCESS", "CREATE_NEW_CONSOLE"):
        assert_true(banned not in source,
                    "%s must not be used - the child must stay a tracked child"
                    % banned)


def test_interpreter_is_still_a_real_python(tmp_path):
    mgr, calls, _proc = _manager(tmp_path)
    mgr.start()
    assert_true(calls[0]["argv"][0] == sys.executable,
                "the interpreter must still be python, got %r"
                % calls[0]["argv"][0])
    assert_true(calls[0]["argv"][1].endswith("stock_bot_1h.py"),
                "the script must still be the hourly bot: %r" % calls[0]["argv"])


# ===== 5. output still reaches the GUI buffer ===========================
def test_output_still_reaches_the_gui_buffer(tmp_path):
    lines = ["first line\n", "[PORTFOLIO] slots_used=0\n",
             "Traceback (most recent call last):\n", "ValueError: boom\n"]
    mgr, _calls, _proc = _manager(tmp_path, FakeProc(lines=lines, exit_code=1))
    mgr.start()
    mgr._reader.join(timeout=5)

    text = "\n".join(x["text"] for x in mgr.read_output(0)["lines"])
    assert_true("first line" in text, "stdout must still stream: %r" % text)
    assert_true("[PORTFOLIO] slots_used=0" in text, "every line must arrive")
    assert_true("Traceback (most recent call last):" in text,
                "merged stderr must still stream")
    assert_true("ValueError: boom" in text, "error detail must be preserved")
    assert_true("exit_code=1" in text, "the exit code must still be recorded")


def test_current_run_lines_still_scoped_to_this_run(tmp_path):
    mgr, _calls, _proc = _manager(tmp_path, FakeProc(lines=["fresh\n"]))
    mgr.buffer.append("stale line from an earlier run")
    mgr.start()
    mgr._reader.join(timeout=5)
    texts = [x["text"] for x in mgr.current_run_lines()]
    assert_true(any("fresh" in t for t in texts),
                "the current run's output must be present: %r" % (texts,))
    assert_true(not any("stale line" in t for t in texts),
                "prior output must stay excluded: %r" % (texts,))


# ===== 6. PID tracking and stop are unchanged ===========================
def test_exact_pid_is_still_tracked(tmp_path):
    mgr, _calls, _proc = _manager(tmp_path, FakeProc(pid=31337, never_exits=True))
    record = mgr.start()
    assert_true(record["pid"] == 31337, "exact PID must be recorded: %r" % (record,))
    assert_true(mgr.current_pid() == 31337, "current_pid must expose the child PID")
    assert_true(mgr.status()["pid"] == 31337, "status must expose the child PID")


def test_graceful_stop_then_kill_is_unchanged(tmp_path):
    proc = FakeProc(pid=999, never_exits=True)
    mgr, _calls, _proc = _manager(tmp_path, proc)
    mgr.start()
    result = mgr.stop(timeout=0.2)
    assert_true(result["ok"] is True, "stop must still succeed: %r" % (result,))
    assert_true(result["pid"] == 999, "stop must report the owned PID")
    assert_true(proc.terminated, "graceful terminate must still be attempted first")
    assert_true(proc.killed, "an unresponsive child must still be killed by PID")


def test_shutdown_still_cleans_up_only_the_owned_child(tmp_path):
    proc = FakeProc(pid=555, never_exits=True)
    mgr, _calls, _proc = _manager(tmp_path, proc)
    mgr.start()
    result = mgr.shutdown()
    assert_true(result["ok"] is True, "shutdown must still clean up: %r" % (result,))
    assert_true(proc.terminated or proc.killed,
                "the owned child must still be terminated")


def test_single_run_guarantee_is_unchanged(tmp_path):
    from gui_backend.process_manager import ProcessManagerError
    mgr, _calls, _proc = _manager(tmp_path, FakeProc(never_exits=True))
    mgr.start()
    raised = False
    try:
        mgr.start()
    except ProcessManagerError:
        raised = True
    assert_true(raised, "a second concurrent launch must still be rejected")


# ===== real child, real flags (Windows only) ============================
def test_real_child_runs_and_streams_with_the_flags(tmp_path):
    """End-to-end with the REAL subprocess.Popen and the real creation flags."""
    (tmp_path / "stock_bot_1h.py").write_text(
        "import sys\n"
        "print('hello from the child')\n"
        "print('to stderr', file=sys.stderr)\n",
        encoding="utf-8")
    mgr = ProcessManager(tmp_path)          # real Popen
    record = mgr.start()
    mgr._reader.join(timeout=60)

    assert_true(isinstance(record["pid"], int) and record["pid"] > 0,
                "a real PID must be tracked: %r" % (record,))
    text = "\n".join(x["text"] for x in mgr.current_run_lines())
    assert_true("hello from the child" in text,
                "real stdout must stream through the pipe: %r" % text)
    assert_true("to stderr" in text,
                "real stderr must stream through the merged pipe: %r" % text)
    assert_true("exit_code=0" in text, "the real exit code must be recorded")
