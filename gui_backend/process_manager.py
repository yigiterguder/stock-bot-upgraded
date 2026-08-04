"""Single-run child-process supervision for the desktop GUI.

Owns exactly one GUI-managed child process at a time. Everything risky about
running a trading bot from a button lives here:

  * ONE run at a time, enforced by a lock held across creation and termination,
  * the launchable script is validated by resolved path - only stock_bot_1h.py,
  * ``sys.executable`` + list argv; the shell is never invoked,
  * stdout and stderr are both captured (stderr merged and visibly prefixed);
    on Windows CREATE_NO_WINDOW hides the child console without touching
    the pipes or the real-time stream,
  * output goes into a thread-safe BOUNDED buffer, so a runaway run cannot
    exhaust memory,
  * credential values are redacted from every line before it can be read,
  * stop terminates ONLY the exact PID this manager created - never a scan for
    "python" processes.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path


DEFAULT_MAX_LINES = 5000
GRACEFUL_TIMEOUT_SECONDS = 10.0

# Environment variables whose VALUES must never appear in GUI-visible text.
SECRET_ENV_KEYS = (
    "ALPACA_API_KEY", "ALPACA_API_SECRET", "ALPACA_SECRET_KEY",
    "APCA_API_KEY_ID", "APCA_API_SECRET_KEY", "ALPACA_KEY", "ALPACA_SECRET",
)

REDACTED = "***REDACTED***"


class ProcessManagerError(RuntimeError):
    """A launch/stop was refused. Message is safe to show in the GUI."""


def _utc_now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def secret_values(environ=None):
    """Non-empty credential VALUES to scrub from anything GUI-visible."""
    environ = os.environ if environ is None else environ
    out = []
    for key in SECRET_ENV_KEYS:
        value = environ.get(key)
        if value and len(value) >= 4:
            out.append(value)
    return out


def redact(text, environ=None):
    """Remove credential values from a line. Applied to ALL child output."""
    if not text:
        return text
    for value in secret_values(environ):
        if value in text:
            text = text.replace(value, REDACTED)
    return text


# Credentials the child REQUIRES. These are never removed from the child
# environment - "sanitization" applies to displayed output and returned API
# payloads only, never to what stock_bot_1h.py needs to reach the broker.
REQUIRED_CHILD_CREDENTIALS = ("ALPACA_API_KEY", "ALPACA_API_SECRET")

# Only these are stripped: overrides that could flip the child out of paper.
# No credential name appears here.
_MODE_OVERRIDE_KEYS = (
    "GO_LIVE", "STOCK_BOT_GO_LIVE", "TRADING_MODE",
    "STOCK_BOT_TRADING_MODE", "B_TIER_TRADE_ENABLED",
)


def build_child_environment(environ=None):
    """The EXACT environment handed to the child process.

    Starts from a full copy of the parent environment so the child inherits the
    credentials it needs, then removes ONLY mode-override variables. The Alpaca
    credentials are explicitly re-asserted afterwards so no future edit to the
    strip-list can silently break the child's broker access.

    This same dict is what the pre-launch broker probe reads, so the probe and
    the child can never disagree about which credentials are in play.
    """
    source = os.environ if environ is None else environ
    child_env = dict(source)                      # os.environ.copy() semantics

    for key in _MODE_OVERRIDE_KEYS:
        child_env.pop(key, None)

    # Explicitly preserve the credentials the child requires.
    for key in REQUIRED_CHILD_CREDENTIALS:
        value = source.get(key)
        if value:
            child_env[key] = value

    child_env["STOCK_BOT_GUI_MANAGED"] = "1"
    child_env["PYTHONUNBUFFERED"] = "1"
    return child_env


def creation_flags(os_name=None):
    """Windows: CREATE_NO_WINDOW. Everywhere else: 0.

    The child is a real ``python.exe``, so Windows gives it a console window by
    default - it flashes up for the whole run and vanishes when the run ends.
    CREATE_NO_WINDOW suppresses that window WITHOUT touching the pipes: stdout
    stays PIPE, stderr stays merged into stdout, and the GUI keeps streaming
    every line in real time. It is deliberately NOT a detach flag and not a
    shell invocation - the child stays a normal tracked child of the GUI, so
    exact PID tracking and graceful stop are unchanged.
    """
    name = os.name if os_name is None else os_name
    if name == "nt":
        # getattr keeps this importable on non-Windows, where the flag is absent.
        return getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return 0


def credential_presence(environ=None):
    """Presence booleans ONLY. No value, length, prefix, or hash. Ever."""
    env = os.environ if environ is None else environ
    return {
        "alpaca_key_present": bool(env.get("ALPACA_API_KEY")),
        "alpaca_secret_present": bool(env.get("ALPACA_API_SECRET")),
    }


# Backwards-compatible alias. Sanitization of the CHILD environment is a
# misnomer we no longer use anywhere: the child gets what it needs.
sanitized_environment = build_child_environment


class BoundedOutputBuffer:
    """Thread-safe, bounded, monotonically-indexed line buffer."""

    def __init__(self, max_lines=DEFAULT_MAX_LINES):
        self._max = int(max_lines)
        self._lines = deque(maxlen=self._max)
        self._lock = threading.Lock()
        self._next_index = 0

    def append(self, line):
        with self._lock:
            self._lines.append({"i": self._next_index, "text": line})
            self._next_index += 1

    def read_since(self, cursor):
        """Lines with index >= cursor, plus the new cursor."""
        with self._lock:
            items = [x for x in self._lines if x["i"] >= int(cursor or 0)]
            return items, self._next_index

    def clear(self):
        with self._lock:
            self._lines.clear()

    def __len__(self):
        with self._lock:
            return len(self._lines)

    @property
    def max_lines(self):
        return self._max


class ProcessManager:
    """Supervises at most ONE GUI-owned child process."""

    ALLOWED_SCRIPTS = ("stock_bot_1h.py",)

    def __init__(self, project_root, max_lines=DEFAULT_MAX_LINES,
                 popen=None, environ=None):
        self.project_root = Path(project_root).resolve()
        self.buffer = BoundedOutputBuffer(max_lines)
        self._popen = popen or subprocess.Popen
        self._environ = environ
        self._lock = threading.RLock()
        self._proc = None
        self._reader = None
        self._label = None
        self._last_run = {}
        self._start_time = None
        self._manually_stopped = False
        # Index into the buffer where the CURRENT run's output begins. The
        # parser reads only from here, so a summary can never be built from a
        # previous run's lines (and never from the historical scheduler log).
        self._run_buffer_start = 0
        self._run_log_path = None
        self._run_log_handle = None

    # ---- introspection ----
    def is_running(self):
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def current_pid(self):
        with self._lock:
            return None if self._proc is None else self._proc.pid

    def current_label(self):
        with self._lock:
            return self._label

    def status(self):
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            return {
                "running": running,
                "pid": self._proc.pid if self._proc is not None else None,
                "label": self._label,
                "started_at": self._start_time,
                "buffered_lines": len(self.buffer),
                "max_lines": self.buffer.max_lines,
                "last_run": dict(self._last_run),
            }

    def last_run(self):
        with self._lock:
            return dict(self._last_run)

    def child_environment(self):
        """The EXACT environment the child receives.

        The pre-launch broker probe reads its credentials from this same dict,
        so the supervisor and the child can never disagree about which
        credentials are in play.
        """
        return build_child_environment(self._environ)

    def credential_presence(self):
        """Presence booleans for the child environment. Values never leave."""
        return credential_presence(self.child_environment())

    # ---- launching ----
    def python_executable(self):
        """A REAL python interpreter for the child.

        ``sys.executable`` is correct when running from source. Under a
        PyInstaller build it is the GUI executable itself, which would re-launch
        the panel instead of running the bot, so a genuine interpreter from the
        project venv is required and the launch is refused if none exists.
        """
        if not getattr(sys, "frozen", False):
            return sys.executable

        # Frozen: sys.executable is the control panel itself. Borrow the real
        # interpreter from the operational project venv instead.
        from gui_backend.paths import venv_interpreter
        interpreter = venv_interpreter(self.project_root)
        if interpreter is None:
            raise ProcessManagerError(
                "no Python interpreter found for the child process. The "
                "packaged panel needs .venv/Scripts/python.exe in the project "
                "folder (%s)." % self.project_root
            )
        if Path(interpreter).resolve() == Path(sys.executable).resolve():
            raise ProcessManagerError(
                "refusing to use the packaged executable as the Python "
                "interpreter"
            )
        return str(interpreter)

    def run_log_path(self):
        with self._lock:
            return self._run_log_path

    def _open_run_log(self, argv, cwd, started_at, presence):
        """Create logs/gui_runs/YYYYMMDD_HHMMSS.log for THIS run.

        Records the full command, cwd, start time and (later) the exit code.
        Credential VALUES are never written - only presence booleans.
        """
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        directory = self.project_root / "logs" / "gui_runs"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{stamp}.log"
            handle = open(path, "a", encoding="utf-8")
        except Exception as e:
            self.buffer.append(f"[GUI][stderr] could not open the run log: "
                               f"{type(e).__name__}: {e}")
            return None, None
        header = [
            "=" * 78,
            f"GUI child run           : {stamp}",
            f"started_at (UTC)        : {started_at}",
            f"command                 : {argv}",
            f"cwd                     : {cwd}",
            f"alpaca_key_present      : {presence['alpaca_key_present']}",
            f"alpaca_secret_present   : {presence['alpaca_secret_present']}",
            "(credential values are never written to this file)",
            "=" * 78,
        ]
        try:
            handle.write("\n".join(header) + "\n")
            handle.flush()
        except Exception:
            pass
        return path, handle

    def _write_run_log(self, text):
        handle = self._run_log_handle
        if handle is None:
            return
        try:
            handle.write(text + "\n")
            handle.flush()
        except Exception:
            pass

    def _close_run_log(self, exit_code, ended_at):
        handle = self._run_log_handle
        if handle is None:
            return
        try:
            handle.write("-" * 78 + "\n")
            handle.write(f"ended_at (UTC)          : {ended_at}\n")
            handle.write(f"exit_code               : {exit_code}\n")
            handle.flush()
            handle.close()
        except Exception:
            pass
        finally:
            self._run_log_handle = None

    def resolve_bot_path(self, script_name="stock_bot_1h.py"):
        """Resolve + validate the ONLY launchable bot script."""
        if script_name not in self.ALLOWED_SCRIPTS:
            raise ProcessManagerError(
                f"refusing to launch {script_name!r}; only "
                f"{', '.join(self.ALLOWED_SCRIPTS)} may be launched"
            )
        path = (self.project_root / script_name).resolve()
        if path.parent != self.project_root:
            raise ProcessManagerError("bot script must live in the project root")
        if not path.is_file():
            raise ProcessManagerError(f"bot script not found: {path.name}")
        return path

    def start(self, script_name="stock_bot_1h.py", label=None, argv_extra=None):
        """Launch the paper bot. Refuses if anything is already running."""
        with self._lock:
            if self.is_running():
                raise ProcessManagerError(
                    f"a GUI-managed process is already running "
                    f"(pid={self.current_pid()}, task={self._label}); "
                    f"only one run at a time is permitted"
                )
            bot_path = self.resolve_bot_path(script_name)
            argv = [self.python_executable(), str(bot_path)] + list(argv_extra or [])
            started_at = _utc_now_iso()
            # ONE environment source, shared with the pre-launch broker probe.
            child_env = self.child_environment()
            presence = credential_presence(child_env)
            # Each run opens a fresh parser window and its own log file, so the
            # summary can only ever reflect THIS child run.
            _prior, self._run_buffer_start = self.buffer.read_since(0)
            self._run_log_path, self._run_log_handle = self._open_run_log(
                argv, str(self.project_root), started_at, presence)
            try:
                proc = self._popen(
                    argv,
                    cwd=str(self.project_root),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                    env=child_env,
                    creationflags=creation_flags(),
                )
            except Exception as e:
                self._close_run_log(None, _utc_now_iso())
                raise ProcessManagerError(
                    f"could not start the bot: {type(e).__name__}: {e}"
                )
            self._proc = proc
            self._label = label or script_name
            self._start_time = started_at
            self._manually_stopped = False
            self._last_run = {
                "label": self._label, "pid": proc.pid,
                "started_at": started_at, "ended_at": None,
                "exit_code": None, "status": "running",
                "manually_stopped": False,
                "argv": list(argv), "cwd": str(self.project_root),
                "run_log": str(self._run_log_path) if self._run_log_path else None,
                "credentials": presence,
            }
            self.buffer.append(f"[GUI] started {self._label} pid={proc.pid}")
            # Presence booleans only - never a value, length, prefix or hash.
            self.buffer.append(
                f"[GUI] cwd={self.project_root} "
                f"alpaca_key_present={presence['alpaca_key_present']} "
                f"alpaca_secret_present={presence['alpaca_secret_present']}")
            if self._run_log_path:
                self.buffer.append(f"[GUI] run log: {self._run_log_path}")
            self._reader = threading.Thread(
                target=self._pump, args=(proc,), daemon=True,
                name="gui-output-pump")
            self._reader.start()
            return dict(self._last_run)

    def run_command(self, argv, label):
        """Launch an auxiliary command (pytest / a verifier) under the same lock.

        Uses the identical single-run guarantee, so a test suite or verifier can
        never overlap a bot run.
        """
        with self._lock:
            if self.is_running():
                raise ProcessManagerError(
                    f"a GUI-managed process is already running "
                    f"(pid={self.current_pid()}, task={self._label}); "
                    f"refusing to start {label}"
                )
            if not argv or argv[0] != sys.executable:
                raise ProcessManagerError(
                    "auxiliary commands must run through sys.executable")
            started_at = _utc_now_iso()
            proc = self._popen(
                list(argv),
                cwd=str(self.project_root),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=self.child_environment(),
                creationflags=creation_flags(),
            )
            self._proc = proc
            self._label = label
            self._start_time = started_at
            self._manually_stopped = False
            self._last_run = {
                "label": label, "pid": proc.pid, "started_at": started_at,
                "ended_at": None, "exit_code": None, "status": "running",
                "manually_stopped": False,
            }
            self.buffer.append(f"[GUI] started {label} pid={proc.pid}")
            self._reader = threading.Thread(
                target=self._pump, args=(proc,), daemon=True,
                name="gui-output-pump")
            self._reader.start()
            return dict(self._last_run)

    def _pump(self, proc):
        """Drain merged stdout+stderr into the bounded buffer, redacting."""
        try:
            if proc.stdout is not None:
                for raw in proc.stdout:
                    line = redact(raw.rstrip("\r\n"), self._environ)
                    self.buffer.append(line)
                    # Persist the EXACT text the GUI parser consumes.
                    self._write_run_log(line)
        except Exception as e:
            self.buffer.append(f"[GUI][stderr] output stream ended: "
                               f"{type(e).__name__}: {e}")
        finally:
            try:
                code = proc.wait()
            except Exception:
                code = None
            with self._lock:
                if self._proc is proc:
                    self._last_run.update({
                        "ended_at": _utc_now_iso(),
                        "exit_code": code,
                        "manually_stopped": self._manually_stopped,
                        "status": ("stopped" if self._manually_stopped
                                   else ("ok" if code == 0 else "failed")),
                    })
            self.buffer.append(f"[GUI] finished exit_code={code}")
            self._close_run_log(code, _utc_now_iso())

    # ---- stopping ----
    def stop(self, timeout=GRACEFUL_TIMEOUT_SECONDS):
        """Graceful terminate, then kill ONLY this manager's exact child PID."""
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None:
                return {"ok": False, "reason": "no managed process is running"}
            pid = proc.pid
            self._manually_stopped = True
            self.buffer.append(f"[GUI] stop requested for pid={pid}")
            try:
                proc.terminate()
            except Exception as e:
                self.buffer.append(f"[GUI][stderr] terminate failed: "
                                   f"{type(e).__name__}: {e}")

        deadline = time.monotonic() + float(timeout)
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return {"ok": True, "pid": pid, "escalated": False}
            time.sleep(0.1)

        with self._lock:
            if proc.poll() is None and self._proc is proc:
                # Kill the EXACT owned PID. No process scanning, ever.
                try:
                    proc.kill()
                    self.buffer.append(f"[GUI] escalated to kill for pid={pid}")
                except Exception as e:
                    return {"ok": False, "pid": pid,
                            "reason": f"kill failed: {type(e).__name__}: {e}"}
        return {"ok": True, "pid": pid, "escalated": True}

    def shutdown(self):
        """Called on GUI close. Cleans up ONLY the process this GUI owns."""
        if self.is_running():
            return self.stop(timeout=5.0)
        return {"ok": True, "pid": None, "escalated": False}

    # ---- console ----
    def current_run_lines(self):
        """Only the lines produced by the CURRENT managed child run.

        The Last Run Summary is built from these, never from the whole buffer
        and never from the historical scheduler log.
        """
        lines, _cursor = self.buffer.read_since(self._run_buffer_start)
        return lines

    def read_output(self, cursor=0):
        lines, new_cursor = self.buffer.read_since(cursor)
        return {"lines": lines, "cursor": new_cursor}

    def clear_output(self):
        self.buffer.clear()
        return {"ok": True}
