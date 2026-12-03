@echo off
REM ============================================================================
REM  BTC-Edge 1-CLICK AUTONOMOUS LAUNCHER
REM
REM  WHAT THIS DOES
REM    1. Probes GET /api/health on 127.0.0.1:8080.
REM    2. If the engine is DOWN, kills every orphan holding 8080 / 4555 / 54321
REM       (taskkill /F /T on the whole tree), so the replacement can bind.
REM    3. Launches the engine and the watchdog FULLY DETACHED and HIDDEN through
REM       wscript.exe + scripts\start_autonomous_hidden.vbs. The children are not
REM       attached to this console, so closing this window cannot kill the bot.
REM    4. Prints a status snapshot and tells you it is safe to close.
REM
REM  WHY IT IS IDEMPOTENT
REM    The same script runs on a 5-minute scheduled-task cycle. A healthy engine is
REM    never killed (step 1 gates step 2), and the watchdog enforces its own
REM    single-instance lock on 127.0.0.1:4557 (--checker-running), so repeated
REM    cycles never stack duplicate watchdogs or duplicate restart alerts.
REM
REM  USAGE
REM    Double-click, or:  scripts\start_autonomous_bot.bat
REM    Scheduled task:    scripts\start_autonomous_bot.bat --quiet
REM    --quiet skips the final "press any key" so a headless task never hangs.
REM ============================================================================
setlocal EnableExtensions
title BTC-Edge Autonomous Launcher

set "ROOT=%~dp0.."
for %%I in ("%ROOT%") do set "ROOT=%%~fI"
set "PY=%ROOT%\.venv\Scripts\python.exe"
set "PYW=%ROOT%\.venv\Scripts\pythonw.exe"
set "CHECKER=%ROOT%\scripts\health_checker.py"
set "VBS=%ROOT%\scripts\start_autonomous_hidden.vbs"
set "HEALTH_URL=http://127.0.0.1:8080/api/health"

set "QUIET=0"
if /i "%~1"=="--quiet" set "QUIET=1"

cd /d "%ROOT%" >nul 2>&1
if errorlevel 1 (
    echo [FAIL] cannot enter repo root: %ROOT%
    goto :end
)

echo ============================================================
echo   BTC-Edge  ^|  1-click autonomous launch
echo   repo: %ROOT%
echo ============================================================
echo.

if not exist "%PY%" (
    echo [FAIL] venv python not found: %PY%
    echo        Create it:  python -m venv .venv
    echo        Then:       .venv\Scripts\python.exe -m pip install -r requirements.txt
    goto :end
)

REM ---- 1. engine health -----------------------------------------------------
set "HEALTHY=0"
"%PY%" -c "import urllib.request;urllib.request.urlopen('%HEALTH_URL%',timeout=5).read()" >nul 2>&1
if not errorlevel 1 set "HEALTHY=1"

REM ---- 2. watchdog liveness (4557 single-instance lock) ---------------------
set "WATCHDOG=0"
if exist "%CHECKER%" (
    "%PY%" "%CHECKER%" --checker-running >nul 2>&1
    if not errorlevel 1 set "WATCHDOG=1"
)

REM ---- 3. orphan cleanup + engine launch decision --------------------------
set "LAUNCH_ENGINE=0"
if "%HEALTHY%"=="0" (
    echo [..] engine not healthy - cleaning orphan listeners on 8080/4555/54321
    if exist "%CHECKER%" (
        "%PY%" "%CHECKER%" --stop-orphans
    )
    set "LAUNCH_ENGINE=1"
) else (
    echo [OK] engine already healthy on %HEALTH_URL% - engine launch skipped
)

REM ---- 4. watchdog launch decision ----------------------------------------
set "LAUNCH_WATCHDOG=0"
if "%WATCHDOG%"=="0" (
    set "LAUNCH_WATCHDOG=1"
) else (
    echo [OK] watchdog already running - watchdog launch skipped
)

REM ---- 5. detached, hidden launch -----------------------------------------
if "%LAUNCH_ENGINE%"=="1" (
    echo [..] launching engine detached ^(hidden^)
    if exist "%VBS%" (
        wscript.exe //B //Nologo "%VBS%" engine
    ) else (
        REM Fallback: launch_engine.py itself spawns the engine with CREATE_NO_WINDOW.
        start "" /b "%PY%" "%ROOT%\scripts\launch_engine.py"
    )
)

if "%LAUNCH_WATCHDOG%"=="1" (
    echo [..] launching watchdog detached ^(hidden^)
    if exist "%VBS%" (
        wscript.exe //B //Nologo "%VBS%" watchdog
    ) else (
        if exist "%PYW%" (
            start "" /b "%PYW%" "%CHECKER%"
        ) else (
            start "" /b "%PY%" "%CHECKER%"
        )
    )
)

REM ---- 6. status snapshot -------------------------------------------------
if "%LAUNCH_ENGINE%"=="1" (
    echo [..] waiting 15s for the engine to answer ...
    timeout /t 15 /nobreak >nul 2>&1
    if errorlevel 1 ping -n 16 127.0.0.1 >nul 2>&1
)

set "NOW_HEALTHY=0"
"%PY%" -c "import urllib.request;urllib.request.urlopen('%HEALTH_URL%',timeout=5).read()" >nul 2>&1
if not errorlevel 1 set "NOW_HEALTHY=1"

set "NOW_WATCHDOG=0"
if exist "%CHECKER%" (
    "%PY%" "%CHECKER%" --checker-running >nul 2>&1
    if not errorlevel 1 set "NOW_WATCHDOG=1"
)

echo.
echo ============================================================
echo   Status
echo ============================================================
if "%NOW_HEALTHY%"=="1" (
    echo   Engine   : HEALTHY  ^(http://127.0.0.1:8080^)
) else (
    echo   Engine   : starting - a cold boot needs 3-4 minutes
)
if "%NOW_WATCHDOG%"=="1" (
    echo   Watchdog : RUNNING  ^(single-instance lock 4557^)
) else (
    echo   Watchdog : not running - check hc_out.txt
)
echo.
echo   Dashboard : http://localhost:8080
echo   Logs      : server_out.txt  server_err.txt  hc_out.txt
echo.
echo   SAFE TO CLOSE this window. The engine and the watchdog were launched
echo   detached and hidden, so they keep running after this window closes.
echo   The 5-minute scheduled task re-runs this script as a safety net.
echo ============================================================

:end
echo.
if "%QUIET%"=="0" (
    echo Press any key to close this window ...
    pause >nul
)
endlocal
exit /b 0
