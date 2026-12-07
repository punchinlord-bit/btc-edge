<#
.SYNOPSIS
    Register the BTC-Edge 1-click autonomous launcher as a Windows Scheduled Task
    and drop a Desktop shortcut that starts it.

.DESCRIPTION
    Creates ONE task that runs ``scripts\start_autonomous_bot.bat --quiet``:

        BTCEdge_Autonomous_Watchdog

    Trigger : AtLogOn  + repeat every 5 minutes
    Action  : cmd.exe /c scripts\start_autonomous_bot.bat --quiet
    Settings: ExecutionTimeLimit = 0 (no 72-hour kill), MultipleInstances = IgnoreNew,
              RestartCount = 3 / RestartInterval = 1m, AllowStartIfOnBatteries,
              DontStopIfGoingOnBatteries, StartWhenAvailable

    The launcher is idempotent: it probes ``/api/health`` first, only kills an
    unhealthy engine's process tree, and only starts the watchdog when its
    single-instance lock (127.0.0.1:4557) is free. So a 5-minute repeat is a
    safety net, never a restart loop.

    A Desktop shortcut ``Start BTC-Edge Autonomous.lnk`` points at the same .bat
    (without --quiet, so it leaves the status window open for you to read).

    LEGACY TASKS: by default the older ``BtcEdge-Watchdog`` / ``BtcEdge-Engine``
    tasks are stopped and unregistered AFTER the new task is registered — they
    duplicate exactly what this launcher does, and two watchdogs would race on
    the same restart. Pass -KeepLegacy to leave them in place.

    Run from anywhere:
        powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_autonomous_task.ps1
    Uninstall:
        powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_autonomous_task.ps1 -Uninstall
#>

[CmdletBinding()]
param(
    [string]$TaskName = 'BTCEdge_Autonomous_Watchdog',
    [switch]$Uninstall,
    [switch]$KeepLegacy,
    [switch]$SkipShortcut
)

$ErrorActionPreference = 'Stop'

$Repo   = Split-Path -Parent $PSScriptRoot
$Bat    = Join-Path $Repo 'scripts\start_autonomous_bot.bat'
$Vbs    = Join-Path $Repo 'scripts\start_autonomous_hidden.vbs'
$Python = Join-Path $Repo '.venv\Scripts\python.exe'
$Legacy = @('BtcEdge-Watchdog', 'BtcEdge-Engine')

$Desktop = [Environment]::GetFolderPath('Desktop')
$ShortcutPath = Join-Path $Desktop 'Start BTC-Edge Autonomous.lnk'

function Remove-BtcTask([string]$Name) {
    $t = Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
    if ($t) {
        Stop-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $Name -Confirm:$false
        Write-Host "  removed task $Name" -ForegroundColor Yellow
    }
}

if ($Uninstall) {
    Remove-BtcTask $TaskName
    if (Test-Path -LiteralPath $ShortcutPath) {
        Remove-Item -LiteralPath $ShortcutPath -Force
        Write-Host "  removed shortcut $ShortcutPath" -ForegroundColor Yellow
    }
    Write-Host 'Uninstalled.' -ForegroundColor Green
    return
}

if (-not (Test-Path -LiteralPath $Bat))    { throw "Launcher not found: $Bat" }
if (-not (Test-Path -LiteralPath $Vbs))    { throw "Hidden launcher not found: $Vbs" }
if (-not (Test-Path -LiteralPath $Python)) { throw "Virtualenv python not found: $Python" }

Write-Host "repo     : $Repo"
Write-Host "launcher : $Bat"
Write-Host "python   : $Python"
Write-Host ''

# -- trigger: at logon, then every 5 minutes ----------------------------------
# A ``-Once`` trigger supplies the Repetition object; ``-AtLogOn`` supplies the
# logon event. Copying ``.Repetition`` onto the logon trigger is the only way
# PowerShell 5.1 exposes "repeat indefinitely" without hand-writing task XML.
$Once = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 5) `
    -RepetitionDuration (New-TimeSpan -Days 9999)
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Trigger.Repetition = $Once.Repetition

# -- settings ----------------------------------------------------------------
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero)

# ``Interactive`` matches the watchdog task already proven on this desktop: the
# launcher needs the user's own environment (.env, network) and is gated by
# ``--quiet`` so it never blocks on a "press any key" prompt.
$Identity  = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$Principal = New-ScheduledTaskPrincipal -UserId $Identity -LogonType Interactive -RunLevel Limited

# -- action ------------------------------------------------------------------
# Headless: wscript.exe runs the VBS wrapper with window style 0 so Windows
# never allocates a visible console (the old ``cmd.exe /c`` flashed a window
# on every trigger). The VBS preserves the .bat's health-check + orphan-cleanup
# + idempotent launch logic.
$VbsWrapper = Join-Path $Repo 'scripts\start_autonomous_task.vbs'
if (-not (Test-Path -LiteralPath $VbsWrapper)) { throw "Headless wrapper not found: $VbsWrapper" }
$Action = New-ScheduledTaskAction `
    -Execute 'wscript.exe' `
    -Argument ('//B //Nologo "' + $VbsWrapper + '"') `
    -WorkingDirectory $Repo

# -- register ----------------------------------------------------------------
$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existing) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}
Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Principal $Principal `
    -Description 'BTC-Edge 1-click autonomous launcher: keeps the engine + watchdog running (probes /api/health, cleans orphans, launches detached).' `
    -Force | Out-Null
Write-Host "Registered task $TaskName" -ForegroundColor Green

# -- legacy cleanup (AFTER the new task exists, so protection never lapses) ---
if (-not $KeepLegacy) {
    foreach ($name in $Legacy) { Remove-BtcTask $name }
}

# -- desktop shortcut --------------------------------------------------------
if (-not $SkipShortcut) {
    if (-not (Test-Path -LiteralPath $Desktop)) {
        New-Item -ItemType Directory -Path $Desktop -Force | Out-Null
    }
    $shell = New-Object -ComObject WScript.Shell
    $sc = $shell.CreateShortcut($ShortcutPath)
    $sc.TargetPath       = $Bat
    $sc.Arguments        = ''
    $sc.WorkingDirectory = $Repo
    $sc.WindowStyle      = 1          # normal window: the status tail is worth reading
    $sc.IconLocation     = 'C:\Windows\System32\shell32.dll,137'
    $sc.Description      = 'Launch the BTC-Edge 3-wallet autonomous trading bot (engine + watchdog, detached)'
    $sc.Save()
    Write-Host "Created shortcut $ShortcutPath" -ForegroundColor Green
}

# -- verify ------------------------------------------------------------------
Write-Host ''
Write-Host 'Verification:' -ForegroundColor Cyan
$t = Get-ScheduledTask -TaskName $TaskName
$s = $t.Settings
Write-Host ("  {0,-32} state={1,-8} multiple={2,-10} limit={3} restart={4}x/{5}min" -f `
    $TaskName, $t.State, $s.MultipleInstances, $s.ExecutionTimeLimit, `
    $s.RestartCount, $s.RestartInterval)
Write-Host ("  repeat interval               : {0}" -f $t.Triggers[0].Repetition.Interval)
if (Test-Path -LiteralPath $ShortcutPath) {
    Write-Host ("  shortcut                      : {0}" -f $ShortcutPath)
}
Write-Host ''
Write-Host 'Start it now with:' -ForegroundColor Cyan
Write-Host "  Start-ScheduledTask -TaskName $TaskName"
