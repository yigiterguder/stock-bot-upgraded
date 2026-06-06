@echo off
setlocal

cd /d "%~dp0"

if not exist "logs" mkdir "logs"

echo ======================================== >> "logs\scheduled_runs.log"
echo RUN START %date% %time% >> "logs\scheduled_runs.log"
echo CURRENT DIR: %cd% >> "logs\scheduled_runs.log"

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" stock_bot_1h.py >> "logs\scheduled_runs.log" 2>&1
) else (
    echo ERROR: .venv\Scripts\python.exe not found >> "logs\scheduled_runs.log"
    python stock_bot_1h.py >> "logs\scheduled_runs.log" 2>&1
)

echo RUN END %date% %time% >> "logs\scheduled_runs.log"
echo. >> "logs\scheduled_runs.log"

endlocal