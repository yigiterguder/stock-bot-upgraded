@echo off
REM Nightly job for the 1h stock bot self-improvement loop.
REM
REM 1) export_closed_trades.py    pulls fresh fills from Alpaca (append-only)
REM 2) run_analysis.py            rebuilds the report and prints suggestions
REM
REM Read-only against Alpaca; writes only to closed_trades.csv and reports/.

setlocal

REM Resolve the directory this script lives in so Task Scheduler runs work
REM regardless of the current working directory it inherits.
cd /d "%~dp0"

REM Optional: point at a specific python.exe (e.g. a venv). Default = PATH.
if "%PYTHON%"=="" set "PYTHON=python"

if not exist "reports" mkdir "reports"

set "LOG=reports\daily.log"
set "STAMP=%DATE% %TIME%"

echo. >> "%LOG%"
echo ======================================================================== >> "%LOG%"
echo  nightly start  %STAMP% >> "%LOG%"
echo ======================================================================== >> "%LOG%"

echo [nightly] step 1/2 - export_closed_trades.py (timeout 120s) >> "%LOG%"
set "EXPORT_OUT=reports\export.tmp.out"
set "EXPORT_ERR=reports\export.tmp.err"
if exist "%EXPORT_OUT%" del "%EXPORT_OUT%"
if exist "%EXPORT_ERR%" del "%EXPORT_ERR%"
powershell -NoProfile -Command "$p = Start-Process -FilePath '%PYTHON%' -ArgumentList 'export_closed_trades.py','--days','14' -NoNewWindow -PassThru -RedirectStandardOutput '%EXPORT_OUT%' -RedirectStandardError '%EXPORT_ERR%'; if ($p.WaitForExit(120000)) { exit $p.ExitCode } else { try { Stop-Process -Id $p.Id -Force } catch {}; exit 124 }"
set "EXPORT_RC=%ERRORLEVEL%"
if exist "%EXPORT_OUT%" type "%EXPORT_OUT%" >> "%LOG%"
if exist "%EXPORT_ERR%" type "%EXPORT_ERR%" >> "%LOG%"
if exist "%EXPORT_OUT%" del "%EXPORT_OUT%"
if exist "%EXPORT_ERR%" del "%EXPORT_ERR%"
if "%EXPORT_RC%"=="124" (
    echo [nightly] ERROR: export timed out after 120s and was killed >> "%LOG%"
) else if not "%EXPORT_RC%"=="0" (
    echo [nightly] ERROR: export failed with exit_code=%EXPORT_RC% >> "%LOG%"
)
echo [nightly] export exit_code=%EXPORT_RC% >> "%LOG%"

REM Run analysis even if export failed - we still have whatever data is on disk.
echo [nightly] step 2/2 - run_analysis.py >> "%LOG%"
"%PYTHON%" run_analysis.py >> "%LOG%" 2>&1
set "ANALYZE_RC=%ERRORLEVEL%"
echo [nightly] analyze exit_code=%ANALYZE_RC% >> "%LOG%"

echo [nightly] done  %DATE% %TIME% >> "%LOG%"

set "PYTHON=C:\Users\eskiD\OneDrive\Masaüstü\stock-bot\.venv\Scripts\python.exe"

REM Surface a non-zero overall code if anything failed, so Task Scheduler's
REM "Last Run Result" reflects reality.
if not "%EXPORT_RC%"=="0" exit /b %EXPORT_RC%
exit /b %ANALYZE_RC%
