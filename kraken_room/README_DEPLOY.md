# Kraken — Live Trading Room (Telegram Mini App)

Sub-second WebRTC live trading room: host screen-share (WHIP → WHEP), real-time
chat, and 1-click prediction voting. Runs 100% isolated from the trading bots on
its own ports.

## Ports

| Port | Service |
|------|---------|
| `8895` | FastAPI + WebSocket + Mini App UI |
| `8889` | MediaMTX WHIP/WHEP HTTP signaling |
| `8189/udp` | WebRTC media (SRTP) |

## 1. Install & run locally (dev)

```bash
cd kraken_room
python -m venv .venv
source .venv/bin/activate        # or .venv\Scripts\activate on Windows
pip install -r requirements.txt
cp .env.example .env              # fill TELEGRAM_BOT_TOKEN, KRAKEN_ADMIN_IDS, WHIP_PUBLISH_TOKEN

# local test run (DEV_BYPASS_AUTH=true only for local dev)
DEV_BYPASS_AUTH=true uvicorn app.main:app --host 127.0.0.1 --port 8895
```

Verify: `curl http://127.0.0.1:8895/api/health` → `{"status":"ok","service":"kraken","viewers":0}`.

## 2. Run MediaMTX (WebRTC WHIP/WHEP)

```bash
mediamtx kraken_room/infra/mediamtx.yml
```

## 3. OBS Studio WHIP publish settings

- **Service**: `WHIP`
- **Server**: `http://127.0.0.1:8889/live/whip` (or `https://blackpearl-live.duckdns.org/kraken-rtc/live/whip` over the public path)
- **Bearer Token**: the value of `WHIP_PUBLISH_TOKEN` from `.env`

Encoding (x264 or NVENC):
- **Keyframe Interval**: `1s` (critical for fast viewer join)
- **B-frames**: `0`
- **Tune**: `zerolatency`
- **Rate Control**: CBR, ~2500–4000 kbps

## 4. Firewall (WebRTC media is UDP)

```bash
sudo ufw allow 8189/udp
sudo ufw allow 8889/tcp
```

## 5. Nginx (non-destructive cutover)

Paste the contents of `infra/nginx_kraken.conf` into your existing `server{}`
block, then:

```bash
sudo nginx -t && sudo systemctl reload nginx
```

This mounts:
- `/kraken/` → the Mini App (REST + WebSocket, with `Upgrade`/`Connection` headers)
- `/kraken-rtc/` → WHIP/WHEP signaling

## 6. Telegram Mini App wiring

In @BotFather set the bot's **Menu Button** / **Web App URL** to
`https://blackpearl-live.duckdns.org/kraken/`. The Mini App loads
`telegram-web-app.js`, reads `Telegram.WebApp.initData`, and sends it to
`/ws/room` for HMAC validation. Admin user IDs come from `KRAKEN_ADMIN_IDS`.

## 7. Zero-downtime cutover checklist

1. Build + test locally (`pytest kraken_room/tests/ -v`).
2. Start MediaMTX, confirm `whep`/`whip` ports listening.
3. Start uvicorn on `127.0.0.1:8895`.
4. Paste + reload the Nginx block (existing routes unaffected).
5. Point OBS at the public WHIP URL with the bearer token.
6. Open the Mini App and confirm `LIVE` status pill + chat + a test poll.

Kraken never touches `run_engine.py`, `trading_loop.py`, `whale_shark/`, or any
production database — it reads/writes only `kraken_room/data/kraken_room.db`.
