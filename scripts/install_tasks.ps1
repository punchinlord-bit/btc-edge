<#
.SYNOPSIS
    Register the BTC-Edge engine and its watchdog as Windows Scheduled Tasks so
    that closing the terminal (or this PowerShell session) can never kill them.

.DESCRIPTION
    Creates two tasks:

      BtcEdge-Engine    -> .venv\Scripts\python.exe scripts\run_engine.py
      BtcEdge-Watchdog  -> .venv\Scripts\python.exe scripts\health_checker.py

    Settings applied to BOTH tasks:

      ExecutionTimeLimit   = 0        (disables the default 72-hour task kill)
      RestartCount         = 3        (Task Scheduler restarts on failure)
      RestartInterval      = 1m
      MultipleInstances    = IgnoreNew (a second launch never duplicates the run)
      AllowStartIfOnBatteries / DontStopIfGoingOnBatteries / StartWhenAvailable

    Run this from the repo root (or anywhere) with:

        powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_tasks.ps1

    Uninstall with:

        powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_tasks.ps1 -Uninstall

.NOTES
    The tasks run as the invoking user and start at logon.  By default they use
    the ``S4U`` logon type: a separate non-interactive logon session with no
    console, so a Ctrl+C in any terminal on this desktop cannot reach the engine
    (an ``Interactive`` task shares the caller's console and dies with
    ``0xC000013A`` when that console is interrupted).  Pass -Interactive to opt
    back into a console-attached task.  Log redirection is ON by default: ``scripts/run_engine.py`` calls
    ``logging.basicConfig`` with no file handler, so its whole evidence trail is
    stdout/stderr.  Without redirection a task-managed engine writes nothing to
    disk and a silent death leaves no traceback.  The engine appends to
    ``server_out.txt`` / ``server_err.txt`` and the watchdog to ``hc_out.txt`` /
    ``hc_err.txt`` in the repo root (matching the existing logs), with
    ``PYTHONUNBUFFERED=1`` so a kill cannot swallow buffered lines.  Pass
    -NoRedirectLogs to execute python.exe directly with no wrapper.
#>

[CmdletBinding()]
param(
    [switch]$Uninstall,
    [switch]$NoRedirectLogs,
    # Default S4U: the task runs in its own non-interactive logon session with no
    # console attached.  An ``Interactive`` task shares the caller's console, so a
    # Ctrl+C in any terminal on this desktop (including an editor's "stop" button)
    # is delivered straight to the engine and kills it with 0xC000013A.
    [switch]$Interactive
)

$ErrorActionPreference = 'Stop'

$Repo   = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Repo '.venv\Scripts\python.exe'
$Pythonw = Join-Path $Repo '.venv\Scripts\pythonw.exe'

$EngineTask   = 'BtcEdge-Engine'
$WatchdogTask = 'BtcEdge-Watchdog'

if ($Uninstall) {
    foreach ($name in @($EngineTask, $WatchdogTask)) {
        $existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        if ($existing) {
            Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName $name -Confirm:$false
            Write-Host "Unregistered $name" -ForegroundColor Yellow
        } else {
            Write-Host "$name not registered" -ForegroundColor DarkGray
        }
    }
    return
}

if (-not (Test-Path $Python)) {
    throw "Virtualenv python not found at '$Python'. Create .venv first."
}

# -- settings shared by both tasks -------------------------------------------
# ExecutionTimeLimit 0 == disabled.  Without this, Windows kills any task that
# runs longer than 72 hours, which would stop a 24/7 engine mid-week.
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero)

$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME

$Identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$LogonType = if ($Interactive) { 'Interactive' } else { 'S4U' }
$Principal = New-ScheduledTaskPrincipal -UserId $Identity -LogonType $LogonType -RunLevel Limited

# -- actions ------------------------------------------------------------------
# Headless: the watchdog runs under pythonw.exe (it rebinds stdout to hc_out.txt
# when sys.stdout is None); the engine runs via launch_engine.py, which spawns
# run_engine.py with CREATE_NO_WINDOW + file redirection to server_out.txt. No
# cmd.exe -> no console flash.
$EngineLauncher = Join-Path $Repo 'scripts\launch_engine.py'
$EngineAction   = New-ScheduledTaskAction -Execute $Pythonw -Argument ('"' + $EngineLauncher + '"') -WorkingDirectory $Repo
$WatchdogAction = New-ScheduledTaskAction -Execute $Pythonw -Argument 'scripts\health_checker.py' -WorkingDirectory $Repo

# -- register -----------------------------------------------------------------
foreach ($spec in @(
    @{ Name = $EngineTask;   Action = $EngineAction;   Desc = 'BTC-Edge trading engine (Kalshi/Polymarket 15m lanes)' },
    @{ Name = $WatchdogTask; Action = $WatchdogAction; Desc = 'BTC-Edge health checker (restarts the engine if it dies)' }
)) {
    $existing = Get-ScheduledTask -TaskName $spec.Name -ErrorAction SilentlyContinue
    if ($existing) {
        Stop-ScheduledTask -TaskName $spec.Name -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $spec.Name -Confirm:$false
    }
    Register-ScheduledTask `
        -TaskName $spec.Name `
        -Action $spec.Action `
        -Trigger $Trigger `
        -Settings $Settings `
        -Principal $Principal `
        -Description $spec.Desc `
        -Force | Out-Null
    Write-Host "Registered $($spec.Name)" -ForegroundColor Green
}

# -- verify -------------------------------------------------------------------
Write-Host ''
Write-Host 'Verification:' -ForegroundColor Cyan
foreach ($name in @($EngineTask, $WatchdogTask)) {
    $t = Get-ScheduledTask -TaskName $name
    $s = $t.Settings
    Write-Host ("  {0,-16} state={1,-8} multiple={2,-10} limit={3} restart={4}x/{5}min logon={6}" -f `
        $name, $t.State, $s.MultipleInstances, $s.ExecutionTimeLimit, `
        $s.RestartCount, $s.RestartInterval, $LogonType)
}
Write-Host ''
Write-Host 'The engine no longer depends on this terminal. Start both now with:' -ForegroundColor Cyan
Write-Host "  Start-ScheduledTask -TaskName $EngineTask"
Write-Host "  Start-ScheduledTask -TaskName $WatchdogTask"
