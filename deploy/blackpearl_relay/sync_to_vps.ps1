# Sync the Black Pearl relay to the VPS and restart it — one command.
#
# Usage:
#   .\sync_to_vps.ps1 -VpsIp 216.128.149.150 -VpsUser root -Password "..." [-SkipInstall]
#
# Reads PEARL_PUSH_SECRET + TELEGRAM_BOT_TOKEN from the LOCAL .env, generates a
# DEV_BYPASS_TOKEN (or reads it from $env:DEV_BYPASS_TOKEN), SCPs the relay code
# to /opt/blackpearl_relay, then runs install_vps.sh over SSH.
#
# Uses PuTTY (plink/pscp) with -pw when available, otherwise OpenSSH scp/ssh
# (which will prompt for the password interactively).
param(
    [string]$VpsIp = "216.128.149.150",
    [string]$VpsUser = "root",
    [string]$Password = "",
    [string]$Domain = "blackpearl-live.duckdns.org",
    [switch]$SkipInstall
)

$ErrorActionPreference = "Stop"
$RelayDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$LocalEnv = Join-Path (Split-Path -Parent $RelayDir | Split-Path -Parent | Split-Path -Parent) ".env"
if (-not (Test-Path $LocalEnv)) { $LocalEnv = Join-Path (Get-Location) ".env" }

function Read-EnvValue([string]$Key) {
    $line = Get-Content $LocalEnv -ErrorAction SilentlyContinue | Where-Object { $_ -match "^$Key=" } | Select-Object -First 1
    if ($line) { return ($line -replace "^$Key=", "").Trim() }
    return ""
}

$Secret = Read-EnvValue "PEARL_PUSH_SECRET"
$BotToken = Read-EnvValue "TELEGRAM_BOT_TOKEN"
$DevToken = if ($env:DEV_BYPASS_TOKEN) { $env:DEV_BYPASS_TOKEN } else {
    -join ((1..32) | ForEach-Object { '{0:x}' -f (Get-Random -Maximum 16) })
}

if (-not $Secret) { Write-Host "!! PEARL_PUSH_SECRET missing from local .env" -ForegroundColor Red; exit 1 }
if (-not $BotToken) { Write-Host "!! TELEGRAM_BOT_TOKEN missing from local .env" -ForegroundColor Red; exit 1 }

# Build the remote .env content (LF line endings, no BOM — required for dotenv).
$RemoteEnv = "PEARL_PUSH_SECRET=$Secret`nTELEGRAM_BOT_TOKEN=$BotToken`nDEV_BYPASS_TOKEN=$DevToken`n"
$EnvFile = Join-Path $RelayDir ".env.remote"
[System.IO.File]::WriteAllText($EnvFile, $RemoteEnv, (New-Object System.Text.UTF8Encoding($false)))

$RemoteDir = "/opt/blackpearl_relay"
# Key-based auth (default): uses ~/.ssh/id_ed25519 when present. Password is only
# used as a fallback (via PuTTY plink/pscp) when no key exists.
$KeyPath = Join-Path $HOME ".ssh\id_ed25519"
$useKey = Test-Path $KeyPath
$plink = Get-Command plink.exe -ErrorAction SilentlyContinue
$pscp = Get-Command pscp.exe -ErrorAction SilentlyContinue
$usePutty = $null -ne $plink -and $null -ne $pscp
$HostKey = "SHA256:LuFrhAaPeGGK1aAuMfp2mHjIMdWdFmu0Nu9DWhxpyUY"

function Invoke-Remote([string]$Cmd) {
    if ($useKey) {
        & ssh -i $KeyPath -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR "$VpsUser@$VpsIp" $Cmd
    } elseif ($usePutty) {
        & $plink.Source -ssh -batch -hostkey $HostKey -pw $Password "$VpsUser@$VpsIp" $Cmd
    } else {
        & ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "$VpsUser@$VpsIp" $Cmd
    }
    if ($LASTEXITCODE -ne 0) { throw "remote command failed: $Cmd" }
}

# Normalize install_vps.sh to LF (a Windows edit can reintroduce CRLF, which breaks bash).
$ShPath = Join-Path $RelayDir "install_vps.sh"
$Sh = [System.IO.File]::ReadAllText($ShPath) -replace "`r`n", "`n"
[System.IO.File]::WriteAllText($ShPath, $Sh, (New-Object System.Text.UTF8Encoding($false)))

Write-Host "==> Syncing relay files to $VpsIp (auth: $(if ($useKey) {'key'} else {'password'}))" -ForegroundColor Cyan
if ($useKey) {
    & scp -i $KeyPath -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -r `
        (Join-Path $RelayDir "server.py") `
        (Join-Path $RelayDir "kraken_strikes.py") `
        (Join-Path $RelayDir "battle_settlement.py") `
        (Join-Path $RelayDir "dead_reckoning_feed.py") `
        (Join-Path $RelayDir "requirements.txt") `
        (Join-Path $RelayDir "blackpearl-ui.service") `
        (Join-Path $RelayDir "install_vps.sh") `
        (Join-Path $RelayDir "static") `
        $EnvFile `
        "$VpsUser@$VpsIp`:$RemoteDir/"
} elseif ($usePutty) {
    & $pscp.Source -batch -hostkey $HostKey -pw $Password -r `
        (Join-Path $RelayDir "server.py") `
        (Join-Path $RelayDir "kraken_strikes.py") `
        (Join-Path $RelayDir "battle_settlement.py") `
        (Join-Path $RelayDir "dead_reckoning_feed.py") `
        (Join-Path $RelayDir "requirements.txt") `
        (Join-Path $RelayDir "blackpearl-ui.service") `
        (Join-Path $RelayDir "install_vps.sh") `
        (Join-Path $RelayDir "static") `
        $EnvFile `
        "$VpsUser@$VpsIp`:$RemoteDir/"
} else {
    & scp -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -r `
        (Join-Path $RelayDir "server.py") `
        (Join-Path $RelayDir "kraken_strikes.py") `
        (Join-Path $RelayDir "battle_settlement.py") `
        (Join-Path $RelayDir "dead_reckoning_feed.py") `
        (Join-Path $RelayDir "requirements.txt") `
        (Join-Path $RelayDir "blackpearl-ui.service") `
        (Join-Path $RelayDir "install_vps.sh") `
        (Join-Path $RelayDir "static") `
        $EnvFile `
        "$VpsUser@$VpsIp`:$RemoteDir/"
}
if ($LASTEXITCODE -ne 0) { throw "scp failed" }

Write-Host "==> Moving .env into place + running install" -ForegroundColor Cyan
Invoke-Remote "cp -f $RemoteDir/.env.remote $RemoteDir/.env && chmod 600 $RemoteDir/.env"
Invoke-Remote "chmod +x $RemoteDir/install_vps.sh"

if (-not $SkipInstall) {
    Invoke-Remote "DOMAIN=$Domain PEARL_PUSH_SECRET='$Secret' TELEGRAM_BOT_TOKEN='$BotToken' DEV_BYPASS_TOKEN='$DevToken' bash $RemoteDir/install_vps.sh"
}

Remove-Item $EnvFile -ErrorAction SilentlyContinue
Write-Host "==> Sync complete. DEV_BYPASS_TOKEN=$DevToken" -ForegroundColor Green
Write-Host "    Inspect from a browser: https://$Domain/?token=$DevToken" -ForegroundColor Green
