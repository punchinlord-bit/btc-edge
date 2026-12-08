<#
.SYNOPSIS
  Remove stale PLACEHOLDER environment variables so a reboot can never break live
  Telegram / relay pushes again.

.DESCRIPTION
  Deletes known secret keys from the User and Machine scopes (and the current Process)
  ONLY when their value looks like a placeholder (length < 20 or a known bogus literal
  such as "x"/"y"). The real values live in .env and are never touched.

.PARAMETER Force
  Remove the keys from User/Machine regardless of length (use only if you know the
  scopes hold stale values and .env has the real ones).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts/purge_stale_env.ps1
#>
param([switch]$Force)
$ErrorActionPreference = "SilentlyContinue"
$keys = @(
  'TELEGRAM_BOT_TOKEN', 'TELEGRAM_TELEMETRY_BOT_TOKEN', 'PIRATEBTCBOT_TOKEN',
  'ANCHOR15_BOT_TOKEN', 'PEARL_PUSH_SECRET', 'PEARL_REMOTE_PUSH_URL',
  'DISCORD_BOT_TOKEN', 'TG_API_HASH', 'TG_API_ID'
)
$bogus = @('x', 'y', 'test', 'changeme', 'placeholder', '')
foreach ($scope in 'User', 'Machine') {
  foreach ($k in $keys) {
    $v = [Environment]::GetEnvironmentVariable($k, $scope)
    if ($null -ne $v -and $v -ne '') {
      if ($Force -or $v.Length -lt 20 -or ($bogus -contains $v.Trim().ToLower())) {
        [Environment]::SetEnvironmentVariable($k, $null, $scope)
        Write-Host ("removed {0} from {1} (len={2})" -f $k, $scope, $v.Length)
      } else {
        Write-Host ("kept {0} in {1} (looks real, len={2})" -f $k, $scope, $v.Length)
      }
    }
  }
}
# Clear from the CURRENT process too, so any engine we launch inherits a clean env and
# load_dotenv(override=True) repopulates the real values from .env.
foreach ($k in $keys) { Remove-Item -Path ("Env:\" + $k) -ErrorAction SilentlyContinue }
Write-Host "stale env purge complete"
