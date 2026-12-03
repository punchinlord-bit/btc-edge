#!/usr/bin/env bash
# Install + provision the Black Pearl Telegram Mini App relay on the VPS.
# Idempotent â€” safe to re-run. Reads secrets from environment variables (passed
# by sync_to_vps.ps1) or from /opt/blackpearl_relay/.env if already present.
set -euo pipefail

DOMAIN="${DOMAIN:-blackpearl-live.duckdns.org}"
APP_DIR="/opt/blackpearl_relay"
SERVICE="blackpearl-ui"

echo "==> Provisioning Black Pearl relay for ${DOMAIN}"

# 1) Firewall: allow SSH + HTTP/HTTPS (Caddy needs 80/443 for ACME).
if command -v ufw >/dev/null 2>&1; then
  ufw allow 22/tcp   || true
  ufw allow 80/tcp   || true
  ufw allow 443/tcp  || true
  ufw --force enable || true
  echo "    ufw: 22/80/443 open"
fi

# 2) System deps + Caddy.
export DEBIAN_FRONTEND=noninteractive
apt-get update -y -qq
apt-get install -y -qq python3 python3-venv python3-pip curl gnupg

if ! command -v caddy >/dev/null 2>&1; then
  echo "    installing Caddyâ€¦"
  apt-get install -y -qq debian-keyring debian-archive-keyring apt-transport-https
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | tee /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -y -qq
  apt-get install -y -qq caddy
fi

# 3) App user + directory.
id -u blackpearl >/dev/null 2>&1 || useradd --system --home "${APP_DIR}" --shell /usr/sbin/nologin blackpearl
mkdir -p "${APP_DIR}"
mkdir -p "${APP_DIR}/static"

# 4) Python venv + deps.
if [ ! -d "${APP_DIR}/venv" ]; then
  python3 -m venv "${APP_DIR}/venv"
fi
"${APP_DIR}/venv/bin/pip" install --upgrade pip -q
"${APP_DIR}/venv/bin/pip" install -q -r "${APP_DIR}/requirements.txt"

# 5) .env â€” only write secrets if explicitly provided (never overwrite existing).
if [ ! -f "${APP_DIR}/.env" ]; then
  cat > "${APP_DIR}/.env" <<EOF
PEARL_PUSH_SECRET=${PEARL_PUSH_SECRET:-}
TELEGRAM_BOT_TOKEN=${TELEGRAM_BOT_TOKEN:-}
DEV_BYPASS_TOKEN=${DEV_BYPASS_TOKEN:-}
EOF
  echo "    wrote ${APP_DIR}/.env"
else
  echo "    ${APP_DIR}/.env already present â€” leaving it"
fi
chown -R blackpearl:blackpearl "${APP_DIR}"
# Static assets (css/js/html) must be world-readable so the ``blackpearl`` service
# user can serve them; scp can drop them as root-owned 0700 dirs, which 401s the
# whole dashboard.
chmod -R u+rwX,go+rX "${APP_DIR}"
chmod 600 "${APP_DIR}/.env" 2>/dev/null || true

# 6) systemd service (Restart=always).
cp -f "${APP_DIR}/blackpearl-ui.service" /etc/systemd/system/${SERVICE}.service
systemctl daemon-reload
systemctl enable "${SERVICE}"
systemctl restart "${SERVICE}"

# 7) Caddy reverse proxy -> 127.0.0.1:8080 (auto HTTPS via Let's Encrypt).
cat > /etc/caddy/Caddyfile <<EOF
${DOMAIN} {
    reverse_proxy 127.0.0.1:8080
}
EOF
systemctl enable caddy || true
systemctl restart caddy || true

echo "==> Done. Service: ${SERVICE} | Domain: ${DOMAIN}"
systemctl --no-pager status "${SERVICE}" --no-legend || true
