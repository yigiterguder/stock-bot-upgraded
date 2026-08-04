"""Desktop GUI service layer for the stock bot (P0 GUI).

An ISOLATED layer added on top of the existing trading engine. Nothing here
changes strategy, risk, sizing, symbols, B-tier, trading mode, GO_LIVE, or any
safety mechanism - it only *reads* configuration and *supervises* a paper run of
``stock_bot_1h.py`` as a child process.

  status_reader    read-only configuration + safety/runtime status
  process_manager  single-run child-process supervision with a bounded buffer
  controller       the pywebview js_api surface the frontend talks to

Hard rules enforced across this package:
  * the only launchable bot is ``stock_bot_1h.py``; the daily-timeframe
    variant is never referenced, imported, or executed,
  * every subprocess uses ``sys.executable`` and a list argv - never
    ``shell=True``,
  * credentials are never returned to the frontend, and any credential value
    that appears in child output is redacted before it leaves this layer,
  * a launch is refused unless mode is paper, GO_LIVE is False, and B-tier is
    disabled,
  * unknown broker/auth state is reported as UNKNOWN/FAILED, never as safe.
"""

from gui_backend.process_manager import ProcessManager, ProcessManagerError
from gui_backend.status_reader import StatusReader
from gui_backend.controller import DesktopApi

__all__ = ["ProcessManager", "ProcessManagerError", "StatusReader", "DesktopApi"]
