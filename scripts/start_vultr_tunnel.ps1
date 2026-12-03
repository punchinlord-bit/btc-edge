# ============================================================================
#  start_vultr_tunnel.ps1 — self-healing reverse SSH tunnel to the Vultr relay
#
#  DEPRECATED — RETIRED. The reverse-SSH tunnel is now run INSIDE the btc-edge
#  engine as a supervised background task (see
#  ``src/btc_edge/execution/tunnel_supervisor.py``). It sends Telegram alerts on
#  outage/recovery, uses exponential backoff with jitter, and is cleanly torn
#  down on engine shutdown. DO NOT run this console launcher in parallel — a
#  second ssh on remote port 4555 will fight the engine's tunnel for the bind.
#  This file is kept only as a manual fallback for a bare-metal RDP/VPS rescue.
#
#  Maps the Vultr Firefox relay's 127.0.0.1:4555 back to our local BTC-Edge
#  Discord bridge (127.0.0.1:4555), so Tampermonkey on Vultr POSTs straight into
#  the local KingsPicks listener. Auto-reconnects forever with a 5s backoff so a
#  network blip can never silently kill the relay.
#
#  Usage:  powershell -ExecutionPolicy Bypass -File scripts\start_vultr_tunnel.ps1
# ============================================================================
Write-Host "WARNING: start_vultr_tunnel.ps1 is DEPRECATED. The engine now runs the"
Write-Host "reverse-SSH tunnel internally (tunnel_supervisor.py). Only run this as a"
Write-Host "manual fallback when the engine is STOPPED, otherwise the two tunnels"
Write-Host "collide on remote port 4555."
param()

$ErrorActionPreference = 'Continue'

$VultrHost   = '216.128.145.39'
$VultrUser   = 'rdpuser'
$RemotePort  = 4555
$LocalPort   = 4555
$RetrySecs   = 5

function Log([string]$Msg) {
    Write-Host ("[{0}] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Msg)
}

# --- detect an SSH private key (id_ed25519 preferred, id_rsa fallback) --------
$KeyPath = $null
foreach ($k in @("$env:USERPROFILE\.ssh\id_ed25519", "$env:USERPROFILE\.ssh\id_rsa")) {
    if (Test-Path -LiteralPath $k) { $KeyPath = $k; break }
}

# --- build the SSH argument vector -------------------------------------------
$SshArgs = @(
    '-N',
    '-o', 'ServerAliveInterval=30',
    '-o', 'ServerAliveCountMax=3',
    '-o', 'ExitOnForwardFailure=yes',
    '-o', 'StrictHostKeyChecking=accept-new',
    '-R', "127.0.0.1:${RemotePort}:127.0.0.1:${LocalPort}"
)

if ($KeyPath) {
    $SshArgs += @('-i', $KeyPath, '-o', 'BatchMode=yes')
    Log "Using SSH key: $KeyPath (100% passwordless reconnect)"
} else {
    Log "WARNING: no SSH private key found at ~/.ssh/id_ed25519 or ~/.ssh/id_rsa."
    Log "Run these ONCE to make reconnects passwordless, then restart this script:"
    Write-Host ""
    Write-Host '    # 1) generate a key (empty passphrase)'
    Write-Host '    ssh-keygen -t ed25519 -f "$env:USERPROFILE\.ssh\id_ed25519" -N ""'
    Write-Host ""
    Write-Host '    # 2) install it on Vultr'
    Write-Host '    type "$env:USERPROFILE\.ssh\id_ed25519.pub" | ssh rdpuser@216.128.145.39 "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 700 ~/.ssh && chmod 600 ~/.ssh/authorized_keys"'
    Write-Host ""
    Log "Continuing with interactive auth (the first connection will prompt for the password)."
}

$Target = "$VultrUser@$VultrHost"

Log "Reverse tunnel target: $Target`:$RemotePort  ->  127.0.0.1:$LocalPort"
Log "Entering auto-reconnect loop (Ctrl+C to stop)."

while ($true) {
    Log "Establishing tunnel ..."
    # Foreground ssh: holds the tunnel open; returns the moment it drops.
    & ssh @SshArgs $Target
    Log "ssh exited (exit code $LASTEXITCODE). Reconnecting in $RetrySecs seconds ..."
    Start-Sleep -Seconds $RetrySecs
}
