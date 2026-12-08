<#
.SYNOPSIS
  Launch the Black Pearl dashboard in Discord-Stream Kiosk mode (Windows).

.DESCRIPTION
  Opens https://blackpearl-live.duckdns.org/?kiosk=1 in an Edge/Chrome --app window
  with the flags that stop Chromium from throttling or freezing the renderer when the
  window is covered, unfocused, or captured by a Discord screen share. Kiosk mode is
  anonymous (never sends token/initData) so private balances never reach the stream.

.PARAMETER Url
  Kiosk URL. Default: the live dashboard with ?kiosk=1 (+ a 6h reload guard).

.PARAMETER Browser
  edge | chrome | full path to msedge.exe/chrome.exe. Auto-detected when omitted.

.EXAMPLE
  .\scripts\launch_discord_kiosk.ps1
  .\scripts\launch_discord_kiosk.ps1 -Browser chrome
  .\scripts\launch_discord_kiosk.ps1 -Url "https://blackpearl-live.duckdns.org/?kiosk=1&reload_min=0"
#>
param(
  [string]$Url = "https://blackpearl-live.duckdns.org/?kiosk=1",
  [string]$Browser = ""
)
$ErrorActionPreference = "Stop"

function Join-Root([string]$root, [string]$rel) {
  if ($root) { return (Join-Path $root $rel) }
  return $null
}
function Find-Exe([string[]]$candidates) {
  foreach ($c in $candidates) { if ($c -and (Test-Path -LiteralPath $c)) { return $c } }
  return $null
}

$edge = Find-Exe @(
  (Join-Root ${env:ProgramFiles} "Microsoft\Edge\Application\msedge.exe"),
  (Join-Root ${env:ProgramFiles(x86)} "Microsoft\Edge\Application\msedge.exe")
)
$chrome = Find-Exe @(
  (Join-Root ${env:ProgramFiles} "Google\Chrome\Application\chrome.exe"),
  (Join-Root ${env:ProgramFiles(x86)} "Google\Chrome\Application\chrome.exe"),
  (Join-Root $env:LOCALAPPDATA "Google\Chrome\Application\chrome.exe")
)

$exe = $null
if ($Browser -match '^(?i)edge$') { $exe = $edge }
elseif ($Browser -match '^(?i)chrome$') { $exe = $chrome }
elseif ($Browser -and (Test-Path -LiteralPath $Browser)) { $exe = $Browser }
else { $exe = $edge; if (-not $exe) { $exe = $chrome } }
if (-not $exe) { throw "Edge/Chrome not found. Pass -Browser '<path to msedge.exe or chrome.exe>'." }

$flags = @(
  "--app=$Url",
  "--disable-background-timer-throttling",
  "--disable-backgrounding-occluded-windows",
  "--disable-renderer-backgrounding",
  "--disable-features=CalculateNativeWinOcclusion",
  "--autoplay-policy=no-user-gesture-required",
  "--start-maximized",
  "--window-size=1920,1080",
  "--no-first-run",
  "--no-default-browser-check",
  "--user-data-dir=$env:LOCALAPPDATA\BlackPearlKiosk"
)

Write-Host "Launching Discord kiosk via $exe" -ForegroundColor Cyan
Write-Host "  URL: $Url"
Start-Process -FilePath $exe -ArgumentList $flags
