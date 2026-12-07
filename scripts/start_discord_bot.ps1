# Start the Black Pearl Discord bot as its OWN process (isolated from btc_edge).
# Usage:  powershell -ExecutionPolicy Bypass -File scripts\start_discord_bot.ps1
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Venv = Join-Path $Root '.venv\Scripts\python.exe'
if (-not (Test-Path $Venv)) {
    Write-Error "Project venv not found at $Venv"
    exit 1
}
& $Venv -m btc_edge.discord_bot
