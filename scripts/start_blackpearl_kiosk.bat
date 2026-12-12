@echo off
REM ============================================================================
REM  Black Pearl terminal - Discord-stream kiosk launcher (anti-occlusion).
REM  Idempotent: kills any existing kiosk window, then relaunches Edge with the
REM  full anti-throttle / anti-occlusion flags so the canvas NEVER freezes when
REM  the window is covered by Discord (or any other window) during a screenshare.
REM ============================================================================
set "EDGE=C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
set "URL=https://blackpearl-live.duckdns.org/"
set "PROFILE=C:\Users\Admin\AppData\Local\BlackPearlGraph"

echo Killing any existing Black Pearl kiosk window...
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'msedge.exe' -and $_.CommandLine -match 'BlackPearlGraph' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
timeout /t 2 /nobreak >nul

echo Launching Black Pearl kiosk...
start "" "%EDGE%" --app="%URL%" --user-data-dir="%PROFILE%" --start-maximized --disable-background-timer-throttling --disable-backgrounding-occluded-windows --disable-renderer-backgrounding --disable-features=CalculateNativeWinOcclusion --autoplay-policy=no-user-gesture-required --window-size=1920,1080 --no-first-run --no-default-browser-check
