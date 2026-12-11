#!/bin/bash
# ============================================================================
# harden_discord_rdp_safe.sh Ã¢â‚¬â€ ZERO-DISRUPTION RAM/OOM stabilization for discord-rdp
#
# Runs on rdpuser@216.128.145.39 as root. Idempotent; NEVER touches Firefox,
# Tampermonkey, Xorg, XRDP (live session), sshd, or the 127.0.0.1:4555 tunnel.
# Uses NEEDRESTART_MODE=l so apt can never auto-restart sshd/xrdp.
#
#   Usage (run manually, do NOT paste a sudo password to any agent):
#     scp harden_discord_rdp_safe.sh rdpuser@216.128.145.39:/tmp/
#     ssh -t rdpuser@216.128.145.39 'sudo bash /tmp/harden_discord_rdp_safe.sh'
# ============================================================================
set -uo pipefail
export NEEDRESTART_SUSPEND=1
export NEEDRESTART_MODE=l
export DEBIAN_FRONTEND=noninteractive
TS=$(date +%Y%m%d%H%M%S)
echo "[safe] timestamp=$TS"

# ---------------------------------------------------------------------------
# 1. Cleanup any leftover aborted-run artifacts (idempotent, firefox untouched)
# ---------------------------------------------------------------------------
for f in /usr/local/sbin/firefox-watchdog.sh /usr/local/sbin/xrdp-healthcheck.sh \
         /etc/systemd/system/firefox-watchdog.service /etc/systemd/system/firefox-watchdog.timer \
         /etc/systemd/system/xrdp-healthcheck.service /etc/systemd/system/xrdp-healthcheck.timer; do
    if [ -e "$f" ]; then
        systemctl disable --now "$(basename "$f")" >/dev/null 2>&1 || true
        rm -f "$f"
        echo "[safe] removed leftover $f"
    fi
done
systemctl daemon-reload 2>/dev/null || true
echo "[safe] cleanup done"

# ---------------------------------------------------------------------------
# 2. zram compressed swap (absorbs 1.9GB RAM spikes; never touches Firefox/XRDP)
# ---------------------------------------------------------------------------
if [ -f /sys/module/zswap/parameters/enabled ] && [ "$(cat /sys/module/zswap/parameters/enabled)" = "Y" ]; then
    echo N > /sys/module/zswap/parameters/enabled
    echo "[safe] disabled zswap (conflicts with zram)"
fi

if ! dpkg -s systemd-zram-generator >/dev/null 2>&1; then
    apt-get install -y systemd-zram-generator >/dev/null 2>&1 || {
        echo "[safe] WARN: systemd-zram-generator install failed"; }
fi

cat > /etc/systemd/zram-generator.conf <<'EOF'
[zram0]
zram-size = ram / 2
compression-algorithm = lz4
swap-priority = 100
EOF

cat > /etc/sysctl.d/90-zram-vm.conf <<'EOF'
vm.swappiness = 80
vm.page-cluster = 0
EOF

systemctl daemon-reload
systemctl start systemd-zram-setup@zram0.service 2>/dev/null || true
systemctl start dev-zram0.swap 2>/dev/null || true
sysctl --system >/dev/null 2>&1
echo "[safe] zram0 configured + started"

# ---------------------------------------------------------------------------
# 3. OOM protection for live sshd/xrdp WITHOUT restarting them
# ---------------------------------------------------------------------------
mkdir -p /etc/systemd/system/ssh.service.d \
         /etc/systemd/system/xrdp.service.d \
         /etc/systemd/system/xrdp-sesman.service.d

cat > /etc/systemd/system/ssh.service.d/oom.conf <<'EOF'
[Service]
OOMScoreAdjust=-900
EOF
cat > /etc/systemd/system/xrdp.service.d/oom.conf <<'EOF'
[Service]
OOMScoreAdjust=-500
EOF
cat > /etc/systemd/system/xrdp-sesman.service.d/oom.conf <<'EOF'
[Service]
OOMScoreAdjust=-500
EOF
systemctl daemon-reload   # DO NOT restart sshd/xrdp/xrdp-sesman

for pid in $(pgrep -x sshd 2>/dev/null || true); do
    choom -p "$pid" -n -900 2>/dev/null || true
done
for pid in $(pgrep -x xrdp 2>/dev/null || true) $(pgrep -x xrdp-sesman 2>/dev/null || true); do
    choom -p "$pid" -n -500 2>/dev/null || true
done
echo "[safe] applied OOM scores to live sshd (-900) / xrdp+xrdp-sesman (-500)"

# ---------------------------------------------------------------------------
# 4. Prevent ~/.xsession-errors bloat (never kills Xorg / live session)
# ---------------------------------------------------------------------------
XSERR=/home/rdpuser/.xsession-errors
if [ -f "$XSERR" ] && [ "$(stat -c%s "$XSERR" 2>/dev/null || echo 0)" -gt 10485760 ]; then
    truncate -s 0 "$XSERR"
    echo "[safe] truncated oversized ~/.xsession-errors"
fi

cat > /etc/logrotate.d/xsession-errors <<'EOF'
/home/rdpuser/.xsession-errors {
    copytruncate
    maxsize 10M
    rotate 2
    missingok
    notifempty
}
EOF
echo "[safe] wrote /etc/logrotate.d/xsession-errors"

# startwm.sh: add the D-Bus/XDG unset (takes effect on FUTURE logins only)
if ! grep -q 'DBUS_SESSION_BUS_ADDRESS' /etc/xrdp/startwm.sh 2>/dev/null; then
    cp -a /etc/xrdp/startwm.sh "/etc/xrdp/startwm.sh.bak.$TS"
    sed -i '/^test -x \/etc\/X11\/Xsession/i\# --- hardening: prevent duplicate D-Bus session collisions on reconnect ---\nunset DBUS_SESSION_BUS_ADDRESS\nunset XDG_RUNTIME_DIR' /etc/xrdp/startwm.sh
    echo "[safe] hardened /etc/xrdp/startwm.sh (backup: startwm.sh.bak.$TS)"
else
    echo "[safe] startwm.sh already hardened (skip)"
fi

echo "[safe] DONE Ã¢â‚¬â€ zero services restarted, Firefox/tunnel/XRDP untouched"
