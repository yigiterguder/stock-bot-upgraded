"""Operational project-root and interpreter resolution for the desktop GUI.

A PyInstaller build breaks two assumptions the source layout makes for free:

  * ``sys.executable`` is the frozen GUI executable, NOT a Python interpreter.
    Launching ``[sys.executable, "stock_bot_1h.py"]`` re-invokes the control
    panel instead of running the bot - the process starts and immediately does
    nothing useful, which is exactly the "EXE does nothing" symptom.
  * ``sys._MEIPASS`` is the temporary directory PyInstaller unpacks bundled
    assets into. It holds gui/index.html, but it is NEVER the operational
    project: it has no strategy_config.json, no .venv, no runtime state.

So the frozen app must locate the REAL project on disk and borrow its
interpreter. For the shipped layout

    <project>\\dist\\StockBotControlPanel\\StockBotControlPanel.exe

walking upward from the executable's directory finds ``<project>`` - the first
ancestor that carries every operational marker.

This module resolves paths only. It launches nothing and reads no credentials.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


# A directory is the operational project root only if it has ALL of these.
REQUIRED_FILES = ("stock_bot_1h.py", "strategy_config.json")

# Interpreter locations inside the project virtualenv, Windows first.
VENV_INTERPRETERS = (
    Path(".venv") / "Scripts" / "python.exe",
    Path(".venv") / "bin" / "python",
)


def venv_interpreter(root):
    """The project venv interpreter under ``root``, or None."""
    if root is None:
        return None
    base = Path(root)
    for relative in VENV_INTERPRETERS:
        candidate = base / relative
        if candidate.is_file():
            return candidate
    return None


def is_operational_root(path):
    """True when ``path`` carries every operational marker.

    Requires the bot script, the strategy config AND a usable venv
    interpreter, so a partially-copied folder can never be mistaken for the
    real project.
    """
    if path is None:
        return False
    base = Path(path)
    if not base.is_dir():
        return False
    for name in REQUIRED_FILES:
        if not (base / name).is_file():
            return False
    return venv_interpreter(base) is not None


def _meipass():
    """PyInstaller's asset-unpack directory, or None. NEVER an operational root."""
    value = getattr(sys, "_MEIPASS", None)
    return Path(value).resolve() if value else None


def find_operational_project_root(start=None, frozen=None, meipass=None):
    """Locate the real project directory on disk.

    Frozen: start at ``Path(sys.executable).resolve().parent`` and walk upward
    through every parent, returning the FIRST directory that satisfies
    ``is_operational_root``. For
    ``<project>/dist/StockBotControlPanel/StockBotControlPanel.exe`` that is
    ``<project>``.

    From source: start at this file's parent package directory and walk up the
    same way.

    ``sys._MEIPASS`` is explicitly skipped - it is only ever an asset directory.
    Returns None when nothing qualifies; callers must refuse to launch.
    """
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    meipass = _meipass() if meipass is None else (
        Path(meipass).resolve() if meipass else None)

    if start is not None:
        origin = Path(start).resolve()
    elif frozen:
        origin = Path(sys.executable).resolve().parent
    else:
        origin = Path(__file__).resolve().parent.parent

    for candidate in (origin, *origin.parents):
        if meipass is not None and candidate == meipass:
            continue                     # asset dir is never the project
        if is_operational_root(candidate):
            return candidate
    return None


def asset_directory(frozen=None, meipass=None, source_root=None):
    """Directory holding index.html / styles.css / app.js.

    This is the ONE place _MEIPASS is legitimate.
    """
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    if frozen:
        base = _meipass() if meipass is None else Path(meipass)
        if base is not None:
            return Path(base) / "gui"
    root = source_root or Path(__file__).resolve().parent.parent
    return Path(root) / "gui"


def resolve_runtime(start=None, frozen=None, meipass=None, environ=None):
    """Full launch-path resolution plus SAFE diagnostics.

    Returns a dict the GUI can display verbatim. It contains paths and presence
    booleans only - never a credential value, length, prefix or hash.
    """
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    env = os.environ if environ is None else environ

    problems = []

    if frozen:
        # The packaged app owns no interpreter, so it must FIND the project and
        # borrow its venv. All three markers are required to identify it.
        root = find_operational_project_root(start=start, frozen=True,
                                             meipass=meipass)
        interpreter = venv_interpreter(root) if root else None
        if root is None:
            problems.append(
                "could not locate the project folder (needs stock_bot_1h.py, "
                "strategy_config.json and .venv/Scripts/python.exe). Keep the "
                "executable inside the project, e.g. "
                "<project>/dist/StockBotControlPanel/.")
        elif interpreter is None:
            problems.append("no .venv interpreter found under %s" % root)
    else:
        # From source the GUI already runs under a real interpreter, and the
        # project is simply where it was started. No venv is required.
        root = Path(start).resolve() if start else (
            Path(__file__).resolve().parent.parent)
        interpreter = Path(sys.executable)

    bot_script = (root / "stock_bot_1h.py") if root else None
    config = (root / "strategy_config.json") if root else None

    if root is not None:
        if bot_script is None or not bot_script.is_file():
            problems.append("stock_bot_1h.py not found in %s" % root)
        if frozen and (config is None or not config.is_file()):
            problems.append("strategy_config.json not found in %s" % root)

    # The frozen executable must NEVER be used as the child interpreter.
    if frozen and interpreter is not None:
        if Path(interpreter).resolve() == Path(sys.executable).resolve():
            problems.append(
                "refusing to use the packaged executable as the Python "
                "interpreter")
            interpreter = None

    return {
        "ok": not problems,
        "frozen": bool(frozen),
        "executable_path": str(Path(sys.executable).resolve()),
        "project_root": str(root) if root else None,
        "python_interpreter": str(interpreter) if interpreter else None,
        "bot_script": str(bot_script) if bot_script else None,
        "config_file": str(config) if config else None,
        "cwd": str(root) if root else None,
        "asset_directory": str(asset_directory(frozen=frozen, meipass=meipass,
                                               source_root=root)),
        "alpaca_key_present": bool(env.get("ALPACA_API_KEY")),
        "alpaca_secret_present": bool(env.get("ALPACA_API_SECRET")),
        "problems": problems,
    }
