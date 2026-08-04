@echo off
REM Stock Bot Control Panel - double-click launcher.
REM Uses pythonw.exe so no console window stays open.
cd /d "%~dp0"

if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" "desktop_app.py"
) else (
    echo .venv\Scripts\pythonw.exe not found.
    echo Create the venv and install the GUI dependencies:
    echo     .\.venv\Scripts\python.exe -m pip install pywebview pyinstaller
    pause
)
exit
