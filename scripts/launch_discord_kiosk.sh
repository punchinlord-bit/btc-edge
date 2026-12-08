#!/usr/bin/env bash
# Launch the Black Pearl dashboard in Discord-Stream Kiosk mode (Ubuntu VPS).
#
# Opens https://blackpearl-live.duckdns.org/?kiosk=1 in a Chromium --app window with
# the flags that stop Chromium from throttling/freezing the renderer when the window
# is covered, unfocused, or captured by a Discord screen share. Kiosk mode is
# anonymous (never sends token/initData) so private balances never reach the stream.
#
# Usage:
#   ./scripts/launch_discord_kiosk.sh
#   KIOSK_URL="https://blackpearl-live.duckdns.org/?kiosk=1&reload_min=0" ./scripts/launch_discord_kiosk.sh
#   ./scripts/launch_discord_kiosk.sh "https://blackpearl-live.duckdns.org/?kiosk=1"
set -euo pipefail

URL="${KIOSK_URL:-${1:-https://blackpearl-live.duckdns.org/?kiosk=1}}"

BROWSER="$(command -v chromium || command -v chromium-browser || command -v google-chrome || command -v google-chrome-stable || true)"
if [ -z "$BROWSER" ]; then
  echo "Chromium/Chrome not found (apt-get install chromium-browser)." >&2
  exit 1
fi

# DISPLAY: an active xRDP/XFCE session, or a headless Xvfb (auto-started on :99).
if [ -z "${DISPLAY:-}" ]; then
  if command -v Xvfb >/dev/null 2>&1; then
    echo "No DISPLAY set - starting headless Xvfb :99"
    Xvfb :99 -screen 0 1920x1080x24 -nolisten tcp >/tmp/blackpearl-xvfb.log 2>&1 &
    export DISPLAY=:99
    sleep 1
  else
    echo "No DISPLAY and Xvfb not installed (apt-get install xvfb x11vnc)." >&2
    exit 1
  fi
else
  echo "Using existing DISPLAY=${DISPLAY}"
fi

FLAGS=(
  "--app=${URL}"
  "--disable-background-timer-throttling"
  "--disable-backgrounding-occluded-windows"
  "--disable-renderer-backgrounding"
  "--disable-features=CalculateNativeWinOcclusion"
  "--autoplay-policy=no-user-gesture-required"
  "--start-maximized"
  "--window-size=1920,1080"
  "--no-first-run"
  "--no-default-browser-check"
  "--user-data-dir=${HOME}/.blackpearl-kiosk"
)

echo "Launching Discord kiosk via ${BROWSER}"
echo "  URL: ${URL}"
exec "$BROWSER" "${FLAGS[@]}"
