"""Stock Bot Control Panel - local Windows desktop entry point.

Launches a pywebview window whose frontend talks to Python ONLY through the
``js_api`` bridge. There is no HTTP server, nothing binds to a network
interface, and there is no live-trading control anywhere in the application.

Run:
    .venv\\Scripts\\pythonw.exe desktop_app.py      (no console window)
    python desktop_app.py                          (with console, for debugging)
"""

from __future__ import annotations

import sys
from pathlib import Path


def source_root():
    """Directory this file lives in (source layout only)."""
    return Path(__file__).resolve().parent


def project_root():
    """The OPERATIONAL project directory.

    Frozen: walk upward from the executable to the first ancestor holding
    stock_bot_1h.py + strategy_config.json + .venv. sys._MEIPASS is never used
    here - it holds bundled assets only, no config, no venv, no runtime state.
    """
    if getattr(sys, "frozen", False):
        sys.path.insert(0, str(Path(sys.executable).resolve().parent))
        from gui_backend.paths import find_operational_project_root
        return find_operational_project_root()
    return source_root()


def asset_root():
    """Directory holding index.html / styles.css / app.js.

    This is the ONE place sys._MEIPASS is legitimate.
    """
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", None)
        if base:
            return Path(base) / "gui"
    return source_root() / "gui"


def _fatal(message):
    """Surface a packaging failure instead of dying silently."""
    print(message)
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            None, message, "Stock Bot Control Panel", 0x10)
    except Exception:
        pass
    return 2


def main():
    # Frozen builds need the bundle dir importable before gui_backend loads.
    if getattr(sys, "frozen", False):
        bundle = str(Path(sys.executable).resolve().parent)
        if bundle not in sys.path:
            sys.path.insert(0, bundle)
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass and str(meipass) not in sys.path:
            sys.path.insert(0, str(meipass))

    root = project_root()
    if root is None:
        return _fatal("\n".join([
            "Stock Bot Control Panel could not find the project folder.",
            "",
            "It looks for the first folder above this executable that contains",
            "stock_bot_1h.py, strategy_config.json and",
            r".venv\Scripts\python.exe",
            "",
            "Keep the build inside the project, e.g.",
            r"  <project>\dist\StockBotControlPanel\StockBotControlPanel.exe",
            "",
            f"Executable: {Path(sys.executable).resolve()}",
        ]))
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    try:
        import webview
    except ImportError:
        print("pywebview is not installed. Install it with:\n"
              r"    .\.venv\Scripts\python.exe -m pip install pywebview pyinstaller")
        return 2

    from gui_backend.controller import DesktopApi

    index_html_path = asset_root() / "index.html"
    if not index_html_path.is_file():
        print(f"GUI assets missing: {index_html_path}")
        return 2

    api = DesktopApi(root)

    window = webview.create_window(
        title="Stock Bot Control Panel",
        url=str(index_html_path),
        js_api=api,
        width=1200,
        height=800,
        min_size=(950, 650),
    )

    def _on_closing():
        # Clean up ONLY the child this GUI owns.
        try:
            api.shutdown()
        except Exception as e:  # pragma: no cover - shutdown must never raise
            print(f"[GUI] shutdown cleanup failed: {type(e).__name__}: {e}")

    window.events.closing += _on_closing

    # http_server stays off: the window loads a local file and the only
    # Python<->JS channel is the js_api bridge. Nothing listens on a socket.
    webview.start()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
