"""Frozen (PyInstaller) path-resolution regression tests.

Observed defect: the packaged StockBotControlPanel.exe did nothing after
confirming "Run Paper Bot Once", while the source-launched GUI worked.

Root cause: under PyInstaller ``sys.executable`` is the control-panel
executable, so ``[sys.executable, "stock_bot_1h.py"]`` re-invoked the panel
instead of the bot, and ``sys._MEIPASS`` (assets only - no config, no venv) was
being treated as the project root.

The frozen app must reproduce the known-good source launch exactly:

    executable : <project>\\.venv\\Scripts\\python.exe
    script     : <project>\\stock_bot_1h.py
    cwd        : <project>

for the shipped layout

    <project>\\dist\\StockBotControlPanel\\StockBotControlPanel.exe

These tests drive the REAL gui_backend.paths and ProcessManager code.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gui_backend import paths as gp                       # noqa: E402
from gui_backend.controller import DesktopApi             # noqa: E402
from gui_backend.process_manager import (                 # noqa: E402
    ProcessManager, ProcessManagerError,
)
from gui_backend.status_reader import StatusReader        # noqa: E402

try:
    import pytest
except ImportError:                                       # pragma: no cover
    pytest = None


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


def make_frozen_layout(tmp_path, with_venv=True, with_config=True,
                       with_bot=True):
    """Build <project>/dist/StockBotControlPanel/StockBotControlPanel.exe."""
    project = Path(tmp_path) / "stock-bot"
    project.mkdir(parents=True, exist_ok=True)
    if with_bot:
        (project / "stock_bot_1h.py").write_text("# bot\n", encoding="utf-8")
    if with_config:
        (project / "strategy_config.json").write_text("{}", encoding="utf-8")
    if with_venv:
        scripts = project / ".venv" / "Scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        (scripts / "python.exe").write_text("", encoding="utf-8")

    exe_dir = project / "dist" / "StockBotControlPanel"
    exe_dir.mkdir(parents=True, exist_ok=True)
    exe = exe_dir / "StockBotControlPanel.exe"
    exe.write_text("", encoding="utf-8")

    # PyInstaller's asset-unpack dir: assets ONLY, deliberately no markers.
    meipass = Path(tmp_path) / "_MEI123456"
    (meipass / "gui").mkdir(parents=True, exist_ok=True)
    (meipass / "gui" / "index.html").write_text("<div></div>", encoding="utf-8")
    return project, exe, meipass


# ===== 1-4. operational root resolution =================================
def test_frozen_layout_resolves_the_project_root(tmp_path):
    project, exe, meipass = make_frozen_layout(tmp_path)
    root = gp.find_operational_project_root(
        start=exe.parent, frozen=True, meipass=meipass)
    assert_true(root == project.resolve(),
                "expected %s, got %s" % (project.resolve(), root))


def test_resolution_walks_upward_through_every_parent(tmp_path):
    """dist/StockBotControlPanel -> dist -> <project>: the first match wins."""
    project, exe, meipass = make_frozen_layout(tmp_path)
    assert_true(not gp.is_operational_root(exe.parent),
                "the exe folder is not the project")
    assert_true(not gp.is_operational_root(exe.parent.parent),
                "dist/ is not the project")
    assert_true(gp.is_operational_root(project),
                "the project folder must qualify")
    root = gp.find_operational_project_root(
        start=exe.parent, frozen=True, meipass=meipass)
    assert_true(root == project.resolve(), "unexpected root: %s" % root)


def test_meipass_is_never_the_operational_root(tmp_path):
    project, exe, meipass = make_frozen_layout(tmp_path)
    # Even if _MEIPASS were made to look complete, it must be skipped.
    (meipass / "stock_bot_1h.py").write_text("# decoy\n", encoding="utf-8")
    (meipass / "strategy_config.json").write_text("{}", encoding="utf-8")
    scripts = meipass / ".venv" / "Scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "python.exe").write_text("", encoding="utf-8")

    root = gp.find_operational_project_root(
        start=meipass, frozen=True, meipass=meipass)
    assert_true(root != meipass.resolve(),
                "_MEIPASS must NEVER be the operational root: %s" % root)


def test_meipass_is_still_used_for_assets(tmp_path):
    _project, _exe, meipass = make_frozen_layout(tmp_path)
    assets = gp.asset_directory(frozen=True, meipass=meipass)
    assert_true(assets == meipass / "gui",
                "assets must come from _MEIPASS: %s" % assets)
    assert_true((assets / "index.html").is_file(),
                "the bundled index.html must be found")


def test_incomplete_folders_never_qualify(tmp_path):
    for kwargs, label in (({"with_venv": False}, "no venv"),
                          ({"with_config": False}, "no strategy_config.json"),
                          ({"with_bot": False}, "no stock_bot_1h.py")):
        sub = Path(tmp_path) / label.replace(" ", "_")
        sub.mkdir(parents=True, exist_ok=True)
        project, exe, meipass = make_frozen_layout(sub, **kwargs)
        assert_true(not gp.is_operational_root(project),
                    "%s must not qualify as the project root" % label)
        root = gp.find_operational_project_root(
            start=exe.parent, frozen=True, meipass=meipass)
        assert_true(root is None,
                    "%s must resolve to None, got %s" % (label, root))


# ===== 5-7. exact frozen child command ==================================
def test_frozen_child_command_and_cwd_are_exact(tmp_path, monkeypatch):
    project, exe, meipass = make_frozen_layout(tmp_path)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)

    calls = []

    def popen(argv, **kwargs):
        calls.append({"argv": list(argv), "kwargs": dict(kwargs)})
        return _FakeProc()

    manager = ProcessManager(project, popen=popen,
                             environ={"PATH": "x", "ALPACA_API_KEY": "k",
                                      "ALPACA_API_SECRET": "s"})
    manager.start()

    expected_python = str(project / ".venv" / "Scripts" / "python.exe")
    expected_script = str((project / "stock_bot_1h.py").resolve())
    argv = calls[0]["argv"]
    assert_true(argv == [expected_python, expected_script],
                "frozen argv must be [venv python, bot script], got %r" % (argv,))
    assert_true(calls[0]["kwargs"]["cwd"] == str(project.resolve()),
                "cwd must be the project root, got %r"
                % calls[0]["kwargs"]["cwd"])


def test_frozen_exe_is_never_selected_as_the_interpreter(tmp_path, monkeypatch):
    project, exe, meipass = make_frozen_layout(tmp_path)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))

    manager = ProcessManager(project, popen=lambda *a, **k: _FakeProc())
    interpreter = manager.python_executable()

    assert_true(Path(interpreter).name.lower() != "stockbotcontrolpanel.exe",
                "the packaged exe must NEVER be the interpreter: %s" % interpreter)
    assert_true(Path(interpreter).resolve() != Path(exe).resolve(),
                "the interpreter must not be sys.executable when frozen")
    assert_true(interpreter.endswith(os.path.join(".venv", "Scripts", "python.exe")),
                "expected the project venv interpreter, got %s" % interpreter)


def test_frozen_without_a_venv_refuses_to_launch(tmp_path, monkeypatch):
    project, exe, _meipass = make_frozen_layout(tmp_path, with_venv=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))

    manager = ProcessManager(project, popen=lambda *a, **k: _FakeProc())
    raised = False
    try:
        manager.python_executable()
    except ProcessManagerError as e:
        raised = "no Python interpreter" in str(e)
    assert_true(raised, "a missing venv must refuse the launch, not fall back")


def test_source_layout_still_uses_sys_executable(tmp_path, monkeypatch):
    """Control: unfrozen behaviour is unchanged."""
    project, _exe, _meipass = make_frozen_layout(tmp_path)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    manager = ProcessManager(project, popen=lambda *a, **k: _FakeProc())
    assert_true(manager.python_executable() == sys.executable,
                "from source the interpreter must be sys.executable")


# ===== 8-9. refusal + safe diagnostics ==================================
def test_unresolvable_paths_refuse_the_launch_with_reasons(tmp_path, monkeypatch):
    """An exe outside any project must refuse, not silently do nothing."""
    orphan = Path(tmp_path) / "somewhere" / "StockBotControlPanel.exe"
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(orphan))

    info = gp.resolve_runtime(start=orphan.parent, frozen=True,
                              environ={"ALPACA_API_KEY": "k"})
    assert_true(info["ok"] is False, "resolution must fail: %r" % (info,))
    assert_true(info["project_root"] is None, repr(info))
    assert_true(info["problems"], "a visible reason must be given")
    assert_true("could not locate the project folder" in info["problems"][0],
                "the reason must be actionable: %r" % (info["problems"],))


def test_launch_is_refused_when_paths_are_unresolved(tmp_path):
    """DesktopApi must return a structured refusal, never launch blindly."""
    orphan = Path(tmp_path) / "nothing_here"
    orphan.mkdir(parents=True, exist_ok=True)
    calls = []
    manager = ProcessManager(orphan, popen=lambda *a, **k: calls.append(a))
    api = DesktopApi(orphan, process_manager=manager,
                     status_reader=StatusReader(orphan))
    result = api.start_paper_run(client_factory=_VerifiedClient)
    assert_true(result["ok"] is False, "the launch must be refused: %r" % (result,))
    assert_true(result["error_type"] == "PATHS_UNRESOLVED",
                "unexpected error type: %r" % (result,))
    assert_true(result["reasons"], "reasons must be surfaced to the UI")
    assert_true(calls == [], "nothing may be launched: %r" % (calls,))


def test_diagnostics_are_paths_and_booleans_only(tmp_path):
    project, exe, meipass = make_frozen_layout(tmp_path)
    info = gp.resolve_runtime(
        start=exe.parent, frozen=True, meipass=meipass,
        environ={"ALPACA_API_KEY": "SUPERSECRETKEY", "ALPACA_API_SECRET": "s3cr3t"})

    for field in ("frozen", "executable_path", "project_root",
                  "python_interpreter", "bot_script", "cwd",
                  "alpaca_key_present", "alpaca_secret_present"):
        assert_true(field in info, "diagnostics missing %s: %r" % (field, info))
    assert_true(info["alpaca_key_present"] is True
                and info["alpaca_secret_present"] is True,
                "presence booleans must be reported: %r" % (info,))

    blob = repr(info)
    assert_true("SUPERSECRETKEY" not in blob and "s3cr3t" not in blob,
                "a credential VALUE leaked into the diagnostics")
    assert_true("14" not in str(info.get("alpaca_key_present")),
                "no length may be reported")
    assert_true(info["cwd"] == str(project.resolve()),
                "cwd must be the project root: %r" % (info["cwd"],))
    assert_true(info["python_interpreter"].endswith(
                    os.path.join(".venv", "Scripts", "python.exe")),
                "interpreter must be the venv python: %r" % (info,))


def test_diagnostics_expose_the_exact_child_command(tmp_path, monkeypatch):
    project, exe, meipass = make_frozen_layout(tmp_path)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)

    manager = ProcessManager(project, popen=lambda *a, **k: _FakeProc(),
                             environ={"PATH": "x"})
    api = DesktopApi(project, process_manager=manager,
                     status_reader=StatusReader(project))
    info = api.get_launch_diagnostics()
    assert_true(info["child_command"] == [
        str(project / ".venv" / "Scripts" / "python.exe"),
        str(project / "stock_bot_1h.py")],
        "unexpected child command: %r" % (info["child_command"],))


# ===== helpers ===========================================================
class _FakeProc:
    pid = 4242

    def __init__(self):
        self.stdout = iter([])

    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        pass

    def kill(self):
        pass


class _VerifiedClient:
    def get_account(self):
        return type("A", (), {"status": "ACTIVE", "equity": "1.00"})()

    def get_all_positions(self):
        return []

    def get_orders(self, *a, **k):
        return []
