#!/usr/bin/env bash
# Idempotent Ubuntu 24.04 setup for the @anchor15 collector daemon (Black Pearl VPS).
set -euo pipefail

APP_DIR="/opt/btc-edge"
SERVICE="anchor15-collector"

echo "==> Verifying system resources"
MEM_MB=$(grep MemTotal /proc/meminfo | awk '{print int($2/1024)}')
CPUS=$(nproc)
echo "    RAM: ${MEM_MB} MB | CPUs: ${CPUS}"
if [ "$MEM_MB" -lt 2048 ]; then
  echo "!! WARNING: <2GB RAM detected; the collector + Mini App may thrash under load."
fi

echo "==> Installing system deps"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y -qq
apt-get install -y -qq python3 python3-venv python3-pip

echo "==> Creating app dir + venv"
mkdir -p "${APP_DIR}"
if [ ! -d "${APP_DIR}/.venv" ]; then
  python3 -m venv "${APP_DIR}/.venv"
fi
"${APP_DIR}/.venv/bin/pip" install --upgrade pip -q
"${APP_DIR}/.venv/bin/pip" install -q "httpx[http2]" python-dotenv

echo "==> Ensuring service user + writable data dir"
id -u blackpearl >/dev/null 2>&1 || useradd --system --home "${APP_DIR}" --shell /usr/sbin/nologin blackpearl
mkdir -p "${APP_DIR}/data"
chown -R blackpearl:blackpearl "${APP_DIR}"

echo "==> Validating .env keys"
if [ ! -f "${APP_DIR}/.env" ]; then
  echo "!! ${APP_DIR}/.env missing — create it with ANCHOR15_BOT_TOKEN + ANCHOR15_ALERT_CHAT_ID + ANCHOR15_DIGEST_CHAT_ID."
  exit 1
fi
for key in ANCHOR15_BOT_TOKEN ANCHOR15_ALERT_CHAT_ID ANCHOR15_DIGEST_CHAT_ID; do
  if ! grep -q "^${key}=" "${APP_DIR}/.env"; then
    echo "!! Missing ${key} in .env — the daemon will skip that stream."
  fi
done

echo "==> Installing systemd unit"
cp -f "${APP_DIR}/deploy/blackpearl_vps/${SERVICE}.service" "/etc/systemd/system/${SERVICE}.service"
systemctl daemon-reload
systemctl enable "${SERVICE}"

echo "==> Dry-run smoke test"
set +e
cd "${APP_DIR}"
PYTHONPATH="${APP_DIR}/src" "${APP_DIR}/.venv/bin/python" -m btc_edge.anchor15.collector_daemon --once --dry-run
SMOKE=$?
set -e
if [ "$SMOKE" -ne 0 ]; then
  echo "!! Dry-run smoke test exited ${SMOKE}; fix before starting the service."
  exit 1
fi

echo "==> Starting service"
systemctl restart "${SERVICE}"
sleep 3
systemctl --no-pager status "${SERVICE}" --no-legend || true
echo "==> Live verification (last 30 log lines)"
journalctl -u "${SERVICE}" -n 30 --no-pager || true
echo "==> Done."
