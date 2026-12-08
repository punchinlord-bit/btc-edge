<#
.SYNOPSIS
  Continuous 15m naval-radar EDGE AUDIT runner (record + evaluate).

.DESCRIPTION
  Records the radar's microstructure score at each Kalshi 15m close into
  data/naval_edge.jsonl (deduplicated by window+ticker, so restarts never
  double-count), then prints the Wilson-CI / two-sided-binomial-p report.
  Reads DEV_BYPASS_TOKEN from the environment or .env so the relay
  /ws/telemetry handshake is accepted.

.EXAMPLE
  .\scripts\naval_edge_audit.ps1                 # record forever (Ctrl-C) then report
  .\scripts\naval_edge_audit.ps1 -Windows 8      # record 8 windows then report
  .\scripts\naval_edge_audit.ps1 -Report         # just evaluate data/naval_edge.jsonl
  .\scripts\naval_edge_audit.ps1 -Report -JsonOut data/naval_edge_summary.json
#>
param(
  [int]$Windows = 0,
  [string]$Out = "data/naval_edge.jsonl",
  [string]$Telemetry = "",
  [string]$JsonOut = "",
  [switch]$Report
)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

$py = ".\.venv\Scripts\python.exe"
if (-not (Test-Path $py)) { $py = "python" }

# Load DEV_BYPASS_TOKEN from .env if it isn't already in the environment.
if (-not $env:DEV_BYPASS_TOKEN -and (Test-Path ".env")) {
  foreach ($line in Get-Content ".env") {
    if ($line -match '^\s*DEV_BYPASS_TOKEN\s*=\s*(.+?)\s*$') {
      $env:DEV_BYPASS_TOKEN = $Matches[1].Trim('"').Trim("'")
    }
  }
}

if ($Report) {
  $cliArgs = @("scripts/naval_edge_audit.py", "--log", $Out)
  if ($JsonOut) { $cliArgs += @("--json-out", $JsonOut) }
  & $py @cliArgs
  exit $LASTEXITCODE
}

if (-not $env:DEV_BYPASS_TOKEN -and -not $Telemetry) {
  Write-Warning "DEV_BYPASS_TOKEN is not set; set it or pass -Telemetry '<ws url>?token=...'."
}

$cliArgs = @("scripts/naval_edge_audit.py", "--live", "--out", $Out)
if ($env:DEV_BYPASS_TOKEN) { $cliArgs += @("--token", $env:DEV_BYPASS_TOKEN) }
if ($Windows -gt 0) { $cliArgs += @("--windows", "$Windows") }
if ($Telemetry) { $cliArgs += @("--telemetry", $Telemetry) }
if ($JsonOut) { $cliArgs += @("--json-out", $JsonOut) }
& $py @cliArgs
exit $LASTEXITCODE
