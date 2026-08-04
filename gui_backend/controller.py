"""The pywebview ``js_api`` surface.

Every method here returns a JSON-serializable dict. No method returns a
credential, an environment-variable value, or a raw exception object.

The controller never touches strategy, risk, sizing, symbols, B-tier, trading
mode, or GO_LIVE - it reads them and refuses to launch when the safety gate is
not satisfied. There is deliberately NO live-trading entry point on this API.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from gui_backend.analytics_reader import AnalyticsReader
from gui_backend.process_manager import (
    ProcessManager, ProcessManagerError, redact,
)
from gui_backend.paths import resolve_runtime
from gui_backend.status_reader import (
    StatusReader, UNKNOWN, FAILURE_STATUSES,
)


BOT_SCRIPT = "stock_bot_1h.py"
VERIFIER_GLOB = "verify_*.py"


class DesktopApi:
    """Bridge object handed to ``webview.create_window(js_api=...)``."""

    def __init__(self, project_root, process_manager=None, status_reader=None,
                 startfile=None, analytics_reader=None):
        self.project_root = Path(project_root).resolve()
        self.processes = process_manager or ProcessManager(self.project_root)
        self.status = status_reader or StatusReader(self.project_root)
        # Read-only report reader. Opens report files and nothing else: it never
        # imports the engine, contacts the broker, or runs run_analysis.py.
        self.analytics = analytics_reader or AnalyticsReader(self.project_root)
        self._startfile = startfile
        self._last_task_result = {}
        # None == never verified this session. The Run button stays disabled
        # until a fresh probe proves the broker is fully readable.
        self._launch_ready = None

    # ---- status -----------------------------------------------------------
    def get_status(self):
        """Header + config + safety posture. Safe to poll."""
        cfg = self.status.read_config()
        safety = self.status.safety_state()
        proc = self.processes.status()
        gate = self.status.safety_gate()
        ready = self._launch_ready
        # The Run button requires BOTH the config gate and a verified broker.
        # An unverified broker (ready is None) keeps the button disabled.
        launch_allowed = bool(gate["allowed"] and ready and ready.get("ok"))
        launch_reasons = list(gate["reasons"])
        if ready is None:
            launch_reasons.append(
                "broker readiness not verified yet - use Refresh Status or "
                "Test Alpaca Authentication")
        elif not ready.get("ok"):
            launch_reasons.extend(ready.get("failures")
                                  or ["broker state could not be verified"])
        return {
            "config": cfg,
            "safety": safety,
            "process": proc,
            "gate": {"allowed": gate["allowed"], "reasons": gate["reasons"]},
            "launch": {"allowed": launch_allowed, "reasons": launch_reasons,
                       "broker_verified": bool(ready and ready.get("ok"))},
            "broker": self._broker_summary(ready),
            "credentials": self.processes.credential_presence(),
            "paths": self.get_launch_diagnostics(),
            "paper_mode": cfg.get("trading_mode") == "paper",
            "server_time": self.status.now_iso(),
        }

    @staticmethod
    def _broker_summary(ready):
        """Header-safe broker view. Never invents a readable state."""
        if not ready:
            return {"state": UNKNOWN, "auth_ok": None, "account_ok": None,
                    "positions_ok": None, "orders_ok": None,
                    "error_type": None, "account_status": None}
        return {
            "state": ready.get("broker_state", UNKNOWN),
            "auth_ok": ready.get("auth_ok"),
            "account_ok": ready.get("account_ok"),
            "positions_ok": ready.get("positions_ok"),
            "orders_ok": ready.get("orders_ok"),
            "error_type": ready.get("error_type"),
            "account_status": ready.get("account_status"),
        }

    def check_launch_readiness(self, client_factory=None):
        """Fresh auth + positions + orders probe. Caches the verdict."""
        ready = self.status.broker_readiness(
            client_factory=client_factory,
            environ=self.processes.child_environment())
        self._launch_ready = ready
        gate = self.status.safety_gate()
        reasons = list(gate["reasons"])
        if not ready.get("ok"):
            reasons.extend(ready.get("failures")
                           or ["broker state could not be verified"])
        return {
            "allowed": bool(gate["allowed"] and ready.get("ok")),
            "reasons": reasons,
            "config_gate_ok": gate["allowed"],
            "broker": self._broker_summary(ready),
        }

    def get_launch_diagnostics(self):
        """Safe pre-launch diagnostics. Paths and booleans ONLY.

        Shown before every run so a packaging problem is visible instead of the
        run silently doing nothing.
        """
        info = resolve_runtime(start=self.project_root,
                               environ=self.processes.child_environment())
        # The child command the GUI will actually issue.
        info["child_command"] = (
            [info["python_interpreter"], info["bot_script"]]
            if info["python_interpreter"] and info["bot_script"] else None)
        return info

    def get_credential_presence(self):
        """Presence booleans ONLY. No value, length, prefix, or hash."""
        return self.processes.credential_presence()

    def get_config(self):
        """Read-only configuration panel payload."""
        return self.status.read_config()

    def get_analytics_status(self):
        """Analytics + live-readiness report status. LOCAL FILE READS ONLY.

        Never runs run_analysis.py, never contacts the broker, never writes or
        repairs a report, and never touches a runtime artifact. Safe to poll.
        """
        return self.analytics.get_analytics_status()

    def test_authentication(self, client_factory=None):
        """Paper-only probe: auth + account + positions + orders.

        A readable balance alone is deliberately not enough - the same probe
        that gates a launch is the one reported here, so the header can never
        show a healthier broker state than the launch gate actually requires.
        """
        ready = self.status.broker_readiness(
            client_factory=client_factory,
            environ=self.processes.child_environment())
        self._launch_ready = ready
        result = {
            "ok": bool(ready.get("ok")),
            "account_status": ready.get("account_status"),
            "equity": ready.get("equity"),
            "error_type": ready.get("error_type"),
            "broker_state": ready.get("broker_state", UNKNOWN),
            "auth_ok": ready.get("auth_ok"),
            "account_ok": ready.get("account_ok"),
            "positions_ok": ready.get("positions_ok"),
            "orders_ok": ready.get("orders_ok"),
            "failures": list(ready.get("failures") or []),
        }
        if not result["ok"]:
            result["broker_state"] = UNKNOWN
        self._last_task_result["auth"] = result
        return result

    # ---- console ----------------------------------------------------------
    def read_output(self, cursor=0):
        try:
            cursor = int(cursor or 0)
        except (TypeError, ValueError):
            cursor = 0
        return self.processes.read_output(cursor)

    def clear_output(self):
        return self.processes.clear_output()

    def get_last_run(self):
        record = self.processes.last_run()
        # ONLY the current managed child run - never the whole buffer, and
        # never the historical scheduler log.
        lines = self.processes.current_run_lines()
        record = dict(record)
        record["preflight_ok"] = bool(self._launch_ready
                                      and self._launch_ready.get("ok"))
        summary = self.status.summarize_run(lines, record)
        summary["run_log"] = record.get("run_log")
        summary["credentials"] = record.get("credentials")
        summary["cwd"] = record.get("cwd")
        summary["command"] = record.get("argv")
        return summary

    # ---- bot run ----------------------------------------------------------
    def start_paper_run(self, client_factory=None):
        """Launch ONE paper run of stock_bot_1h.py, gated fail-closed.

        A FRESH broker probe (auth + account + positions + orders) runs
        immediately before the launch. A cached verdict is never sufficient,
        and a readable account balance alone is never sufficient.
        """
        if self.processes.is_running():
            return {"ok": False, "error_type": "ALREADY_RUNNING",
                    "message": (f"a task is already running "
                                f"({self.processes.current_label()}, pid="
                                f"{self.processes.current_pid()})")}

        diagnostics = self.get_launch_diagnostics()
        if not diagnostics["ok"]:
            for line in ["[GUI] launch REFUSED - path resolution failed:"] + [
                    "    " + p for p in diagnostics["problems"]]:
                self.processes.buffer.append(line)
            return {"ok": False, "error_type": "PATHS_UNRESOLVED",
                    "message": ("refusing to launch; the project folder, "
                                "interpreter, config or bot script could not "
                                "be resolved"),
                    "reasons": diagnostics["problems"],
                    "diagnostics": diagnostics}

        gate = self.status.safety_gate()
        if not gate["allowed"]:
            return {"ok": False, "error_type": "SAFETY_GATE_BLOCKED",
                    "message": "refusing to launch; safety gate not satisfied",
                    "reasons": gate["reasons"]}

        ready = self.status.broker_readiness(
            client_factory=client_factory,
            environ=self.processes.child_environment())
        self._launch_ready = ready
        if not ready.get("ok"):
            reasons = list(ready.get("failures")
                           or ["broker state could not be verified"])
            self.processes.buffer.append(
                f"[GUI] launch REFUSED - broker not verifiable: "
                f"{'; '.join(reasons)}")
            return {"ok": False, "error_type": "BROKER_NOT_VERIFIED",
                    "message": ("refusing to launch; the broker could not be "
                                "fully verified (auth + account + positions + "
                                "orders are all required)"),
                    "reasons": reasons,
                    "broker": self._broker_summary(ready)}

        try:
            self.processes.resolve_bot_path(BOT_SCRIPT)
        except ProcessManagerError as e:
            return {"ok": False, "error_type": "BOT_PATH_INVALID",
                    "message": str(e)}

        for key in ("frozen", "executable_path", "project_root",
                    "python_interpreter", "bot_script", "cwd",
                    "alpaca_key_present", "alpaca_secret_present"):
            self.processes.buffer.append(f"[GUI] {key} = {diagnostics[key]}")

        try:
            record = self.processes.start(BOT_SCRIPT, label="paper-bot-run")
        except ProcessManagerError as e:
            return {"ok": False, "error_type": "LAUNCH_REFUSED",
                    "message": str(e)}
        return {"ok": True, "pid": record["pid"],
                "started_at": record["started_at"], "label": record["label"]}

    def stop_run(self):
        """Stop ONLY the GUI-owned child."""
        result = self.processes.stop()
        if not result.get("ok"):
            return {"ok": False, "error_type": "STOP_FAILED",
                    "message": result.get("reason", "stop failed")}
        return {"ok": True, "pid": result.get("pid"),
                "escalated": bool(result.get("escalated"))}

    # ---- pytest / verifiers ----------------------------------------------
    def run_pytest(self):
        """`python -m pytest tests -q` via sys.executable. Never concurrent."""
        if self.processes.is_running():
            return {"ok": False, "error_type": "BUSY",
                    "message": (f"cannot run pytest while "
                                f"{self.processes.current_label()} is running")}
        argv = [sys.executable, "-m", "pytest", "tests", "-q"]
        try:
            record = self.processes.run_command(argv, label="pytest")
        except ProcessManagerError as e:
            return {"ok": False, "error_type": "LAUNCH_REFUSED",
                    "message": str(e)}
        return {"ok": True, "pid": record["pid"], "label": "pytest",
                "started_at": record["started_at"]}

    def list_verifiers(self):
        """Project-root verify_*.py only. Sorted, names only."""
        return sorted(p.name for p in self.project_root.glob(VERIFIER_GLOB)
                      if p.is_file() and p.parent == self.project_root)

    def run_verifiers(self):
        """Run each verifier one by one. Never concurrent with a bot run."""
        if self.processes.is_running():
            return {"ok": False, "error_type": "BUSY",
                    "message": (f"cannot run verifiers while "
                                f"{self.processes.current_label()} is running")}

        names = self.list_verifiers()
        if not names:
            return {"ok": False, "error_type": "NO_VERIFIERS",
                    "message": "no verify_*.py found in the project root"}

        results, passed, failed = [], 0, 0
        started = time.monotonic()
        self.processes.buffer.append(f"[GUI] running {len(names)} verifiers")
        for name in names:
            argv = [sys.executable, str(self.project_root / name)]
            try:
                completed = subprocess.run(
                    argv, cwd=str(self.project_root), capture_output=True,
                    text=True, timeout=300,
                )
                code = completed.returncode
                output = (completed.stdout or "") + (completed.stderr or "")
            except Exception as e:
                code = None
                output = f"{type(e).__name__}: {e}"
            ok = code == 0
            passed += 1 if ok else 0
            failed += 0 if ok else 1
            results.append({"name": name, "ok": ok, "exit_code": code})
            self.processes.buffer.append(
                f"[GUI] verifier {'PASS' if ok else 'FAIL'} "
                f"exit={code} {name}")
            for line in redact(output).splitlines()[-40:]:
                self.processes.buffer.append(f"    {line}")
        duration = round(time.monotonic() - started, 2)
        summary = {"ok": failed == 0, "total": len(names), "passed": passed,
                   "failed": failed, "duration_seconds": duration,
                   "results": results}
        self.processes.buffer.append(
            f"[GUI] verifiers complete: {passed} passed, {failed} failed "
            f"in {duration}s")
        self._last_task_result["verifiers"] = summary
        return summary

    def get_verifier_summary(self):
        return self._last_task_result.get("verifiers", {})

    # ---- logs -------------------------------------------------------------
    def open_logs_folder(self):
        """Open the logs dir, after proving it is inside the project root."""
        try:
            logs = self.status.logs_directory()
        except ValueError as e:
            return {"ok": False, "error_type": "PATH_ESCAPE", "message": str(e)}
        try:
            logs.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            return {"ok": False, "error_type": "MKDIR_FAILED",
                    "message": f"{type(e).__name__}: {e}"}
        opener = self._startfile or getattr(os, "startfile", None)
        if opener is None:
            return {"ok": False, "error_type": "UNSUPPORTED_PLATFORM",
                    "message": "opening a folder is only supported on Windows",
                    "path": str(logs)}
        try:
            opener(str(logs))
        except Exception as e:
            return {"ok": False, "error_type": "OPEN_FAILED",
                    "message": f"{type(e).__name__}: {e}", "path": str(logs)}
        return {"ok": True, "path": str(logs)}

    # ---- lifecycle --------------------------------------------------------
    def shutdown(self):
        """Called when the window closes. Cleans up ONLY the owned child."""
        return self.processes.shutdown()
