@echo off
REM Build StockBotControlPanel.exe (windowed, offline assets bundled).
REM No API credentials are bundled - the exe reads them from the environment
REM at runtime, exactly like the CLI bot does.
REM
REM This builds from the TRACKED StockBotControlPanel.spec. It used to pass the
REM equivalent options on the command line (--windowed --name --add-data
REM --hidden-import "desktop_app.py"), which makes PyInstaller REGENERATE the
REM spec and overwrite the checked-in file on every build. The spec already
REM encodes exactly those options, so building from it produces the same
REM executable while leaving the tracked file untouched - and any future change
REM to packaging is then a reviewable edit to the spec rather than a silent
REM side effect of running this script.
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo .venv\Scripts\python.exe not found. Create the venv first.
    pause
    exit /b 1
)

if not exist "StockBotControlPanel.spec" (
    echo StockBotControlPanel.spec not found. It is tracked in git; restore it
    echo before building rather than regenerating it from command-line options.
    pause
    exit /b 1
)

".venv\Scripts\python.exe" -m PyInstaller ^
    --noconfirm ^
    --clean ^
    "StockBotControlPanel.spec"

if errorlevel 1 (
    echo.
    echo Build FAILED. See the PyInstaller output above.
    pause
    exit /b 1
)

echo.
echo Build finished. Executable: dist\StockBotControlPanel\StockBotControlPanel.exe
echo Run it from the project root so it can resolve stock_bot_1h.py and config.
pause
