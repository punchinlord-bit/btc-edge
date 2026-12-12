# Watchdog for the Black Pearl Discord-stream kiosk.
# Crash recovery ONLY: relaunches the Edge --app kiosk window if it has crashed or
# been closed. It does NOT restart a running kiosk (a restart would drop the live
# Discord screenshare, forcing a manual re-share).
# Run via Task Scheduler (repeat every 5 min) so it self-heals across reboots and
# crashes without any manual intervention.

$ErrorActionPreference = "SilentlyContinue"
$EDGE    = "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
$URL     = "https://blackpearl-live.duckdns.org/"
$PROFILE = "C:\Users\Admin\AppData\Local\BlackPearlGraph"
$FLAGS   = @(
    "--app=$URL",
    "--user-data-dir=$PROFILE",
    "--start-maximized",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=CalculateNativeWinOcclusion",
    "--autoplay-policy=no-user-gesture-required",
    "--window-size=1920,1080",
    "--no-first-run",
    "--no-default-browser-check"
)

function Get-KioskMain {
    Get-CimInstance Win32_Process | Where-Object {
        $_.Name -eq "msedge.exe" -and
        $_.CommandLine -match "--app=https://blackpearl-live" -and
        $_.CommandLine -notmatch "--type="
    } | Select-Object -First 1
}

$main = Get-KioskMain
if ($null -eq $main) {
    Write-Output "$(Get-Date -Format s) kiosk not running - relaunching"
    Get-CimInstance Win32_Process | Where-Object { $_.Name -eq "msedge.exe" -and $_.CommandLine -match "BlackPearlGraph" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 2
    Start-Process -FilePath $EDGE -ArgumentList $FLAGS
}
else {
    Write-Output "$(Get-Date -Format s) kiosk healthy (PID $($main.ProcessId))"
}

