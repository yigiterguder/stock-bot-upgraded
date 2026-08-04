@echo off
REM Build StockBotControlPanel.exe (windowed, offline assets bundled).
REM No API credentials are bundled - the exe reads them from the environment
REM at runtime, exactly like the CLI bot does.
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo .venv\Scripts\python.exe not found. Create the venv first.
    pause
    exit /b 1
)

".venv\Scripts\python.exe" -m PyInstaller ^
    --noconfirm ^
    --clean ^
    --windowed ^
    --name StockBotControlPanel ^
    --add-data "gui;gui" ^
    --hidden-import webview.platforms.edgechromium ^
    --hidden-import clr_loader ^
    "desktop_app.py"

echo.
echo Build finished. Executable: dist\StockBotControlPanel\StockBotControlPanel.exe
echo Run it from the project root so it can resolve stock_bot_1h.py and config.
pause
