"""Black Pearl cloud relay — decoupled Telegram Mini App display server.

A standalone FastAPI + Uvicorn service that receives engine-state pushes from the
LOCAL btc-edge engine (``POST /api/push``) and re-broadcasts them to authenticated
Telegram clients (``GET /ws``). It holds NO secrets about trading and makes NO
outbound order requests — it is a pure, headless display mirror.

Auth model
----------
* ``POST /api/push``   -> ``X-Pearl-Secret`` header (the local engine's secret).
* ``GET /api/snapshot`` -> Telegram ``initData`` HMAC, or ``DEV_BYPASS_TOKEN``.
* ``GET /ws``           -> Telegram ``initData`` HMAC, or ``DEV_BYPASS_TOKEN``.

Telegram ``initData`` is validated per the WebAppData spec: the ``hash`` field is
recomputed with ``HMAC_SHA256(HMAC_SHA256("WebAppData", bot_token), check_string)``
and compared in constant time.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import time
from collections import deque
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

PEARL_PUSH_SECRET = os.getenv("PEARL_PUSH_SECRET", "").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
DEV_BYPASS_TOKEN = os.getenv("DEV_BYPASS_TOKEN", "").strip()

#: How many recent ticks to retain in the ring buffer (for chart backfill).
CANDLE_BUFFER_SIZE = 180

app = FastAPI(title="Black Pearl Relay", docs_url=None, redoc_url=None)
# Serve the full Black Pearl dashboard's static assets (css/js/boat/rocket).
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

_latest: dict[str, Any] = {}
_candles: deque[dict[str, Any]] = deque(maxlen=CANDLE_BUFFER_SIZE)
_last_push_at: float = 0.0
_connected: set[WebSocket] = set()


def _hmac_sha256(key: bytes, message: bytes) -> bytes:
    return hmac.new(key, message, hashlib.sha256).digest()


def validate_init_data(init_data: str) -> bool:
    """Validate Telegram ``WebApp.initData`` per the WebAppData HMAC spec."""
    if not init_data or not TELEGRAM_BOT_TOKEN:
        return False
    params: dict[str, str] = {}
    for pair in init_data.split("&"):
        if "=" in pair:
            k, _, v = pair.partition("=")
            params[k] = v
    received_hash = params.pop("hash", None)
    if not received_hash:
        return False
    try:
        auth_date = int(params.get("auth_date", "0"))
    except ValueError:
        auth_date = 0
    # Reject data older than 48h so a stale/copied initData can't be replayed.
    if auth_date and abs(int(time.time()) - auth_date) > 48 * 3600:
        return False
    check_string = "\n".join(f"{k}={params[k]}" for k in sorted(params))
    secret_key = _hmac_sha256(b"WebAppData", TELEGRAM_BOT_TOKEN.encode())
    expected = _hmac_sha256(secret_key, check_string.encode()).hex()
    return hmac.compare_digest(expected, received_hash)


def _authorized(request: Request) -> bool:
    """True when the request carries valid Telegram initData or the dev bypass."""
    if DEV_BYPASS_TOKEN:
        token = request.query_params.get("token")
        if token and hmac.compare_digest(token, DEV_BYPASS_TOKEN):
            return True
        # initData may also arrive via the Authorization / X-Telegram-Init-Data header.
        header_init = request.headers.get("X-Telegram-Init-Data") or request.headers.get("Authorization")
        if header_init:
            return validate_init_data(header_init)
    init_data = request.query_params.get("initData") or request.query_params.get("init_data")
    return bool(init_data) and validate_init_data(init_data)


async def _broadcast(payload: dict[str, Any]) -> None:
    """Fan a tick out to every connected socket (best-effort, never raises)."""
    import json

    if not _connected:
        return
    text = json.dumps(payload, separators=(",", ":"), default=str)
    stale: list[WebSocket] = []
    for ws in list(_connected):
        try:
            await ws.send_text(text)
        except Exception:  # noqa: BLE001 - a dead socket is pruned, never fatal
            stale.append(ws)
    for ws in stale:
        _connected.discard(ws)



@app.post("/api/push")
async def api_push(request: Request, x_pearl_secret: str = Header(default="")) -> JSONResponse:
    """Ingest an engine-state push from the local btc-edge engine."""
    if not PEARL_PUSH_SECRET or not hmac.compare_digest(x_pearl_secret, PEARL_PUSH_SECRET):
        raise HTTPException(status_code=401, detail="unauthorized")
    try:
        payload = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="invalid json") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="invalid payload")

    global _latest, _last_push_at
    _latest = payload
    _last_push_at = time.time()

    for candle in payload.get("candles") or []:
        if not isinstance(candle, dict):
            continue
        t = candle.get("t")
        if t is None:
            continue
        if not _candles or _candles[-1].get("t") != t:
            _candles.append(candle)

    await _broadcast(payload)
    return JSONResponse({"ok": True})


@app.get("/api/snapshot")
async def api_snapshot(request: Request) -> JSONResponse:
    """Return the latest state snapshot (Telegram-auth gated)."""
    if not _authorized(request):
        raise HTTPException(status_code=401, detail="unauthorized")
    return JSONResponse(_latest.get("glance") or _latest)


def _reconstruct_telemetry(payload: dict[str, Any]) -> dict[str, Any]:
    """Reconstruct the ``/api/btc-15m/telemetry`` shape from the pushed snapshot.

    The dashboard (app.js + dataAdapter.js) and the rocket widget both read this
    shape, so the relay rebuilds it from the last push instead of reaching back to
    the local engine.
    """
    snap = payload.get("snapshot") or {}
    signal = payload.get("signal") or {}
    now = time.time()
    start = int(now) // 900 * 900

    model_prob = (snap.get("model_prob") or {}).get("kalshi")
    history = snap.get("price_history") or []
    kalshi = snap.get("kalshi_market") or {}
    strike = snap.get("open_strike") or kalshi.get("floor_strike")
    close_ts = kalshi.get("close_time")
    try:
        window_end = float(close_ts) if close_ts else (start + 900)
    except (TypeError, ValueError):
        window_end = start + 900
    spot = snap.get("btc_price")

    stats = (snap.get("venue_stats") or {}).get("kalshi", {}) or {}
    bets = [b for b in (snap.get("bot_bets") or []) if isinstance(b, dict) and b.get("venue") == "kalshi"]
    last_settled = snap.get("last_settled_bet")
    venue = {
        "price": spot,
        "strike": strike,
        "ts": now,
        "windowStart": start,
        "windowEnd": window_end,
        "modelProbUp": model_prob,
        "swarm": (snap.get("swarm") or {}).get("kalshi", {}),
        "stats": {
            "balanceUsd": (snap.get("wallet_balances") or {}).get("kalshi"),
            "wins": stats.get("wins", 0),
            "losses": stats.get("losses", 0),
            "netPnlUsd": stats.get("pnl_usd", 0.0),
            "equityUsd": stats.get("equity_usd"),
        },
        "armed": not snap.get("kill_switch"),
        "bets": bets,
        "lastSettledBet": last_settled if isinstance(last_settled, dict) and last_settled.get("venue") == "kalshi" else None,
    }
    return {
        "venues": {"kalshi": venue, "polymarket": {}},
        "priceHistory": [{"t": float(ts), "p": float(p)} for ts, p in history[-900:]],
        "serverTime": now,
        "serverTimeMs": int(now * 1000),
        "sellWinSeq": snap.get("sell_win_seq", 0),
        "strike_price": strike,
        "current_price": spot,
        "model_prob_up": model_prob,
        **signal,
    }


@app.get("/api/candles")
async def api_candles(request: Request) -> JSONResponse:
    return JSONResponse(_latest.get("candles") or {"candles": [], "forecast_fan": None})


@app.get("/api/market-summary")
async def api_market_summary(request: Request) -> JSONResponse:
    return JSONResponse(_latest.get("summary") or {})


@app.get("/api/btc-15m/telemetry")
async def api_telemetry(request: Request) -> JSONResponse:
    return JSONResponse(_reconstruct_telemetry(_latest))


@app.get("/api/shark/personalities")
async def api_personalities(request: Request) -> JSONResponse:
    return JSONResponse(_latest.get("personalities") or {"personalities": [], "scorecard": {}})


@app.get("/api/status")
async def api_status(request: Request) -> JSONResponse:
    if not _authorized(request):
        raise HTTPException(status_code=401, detail="unauthorized")
    return JSONResponse(_latest.get("snapshot") or {})


@app.get("/naval")
async def naval_radar() -> HTMLResponse:
    """Serve the Black Pearl vs Royal Navy tactical radar (full-screen view)."""
    html_path = BASE_DIR / "static" / "naval_battle_radar.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>Naval Radar</h1><p>Asset not deployed.</p>")


@app.websocket("/ws/telemetry")
async def ws_telemetry(websocket: WebSocket) -> None:
    """Compact 15m radar telemetry (strike/spot/yes/no) rebuilt from the last push.

    Auth matches ``/ws``: a Telegram ``initData`` HMAC or the ``DEV_BYPASS_TOKEN``.
    """
    import json

    init_data = websocket.query_params.get("initData") or websocket.query_params.get("init_data") or ""
    bypass = websocket.query_params.get("token") or ""
    authorized = False
    if DEV_BYPASS_TOKEN and bypass and hmac.compare_digest(bypass, DEV_BYPASS_TOKEN):
        authorized = True
    elif init_data and validate_init_data(init_data):
        authorized = True
    if not authorized:
        await websocket.close(code=4401)
        return
    await websocket.accept()
    try:
        while True:
            tele = _reconstruct_telemetry(_latest)
            kalshi = (tele.get("venues") or {}).get("kalshi") or {}
            prob_up = kalshi.get("modelProbUp")
            payload: dict[str, Any] = {
                "type": "telemetry",
                "strike": kalshi.get("strike"),
                "spot": kalshi.get("price"),
            }
            if prob_up is not None:
                payload["yes"] = prob_up
                payload["no"] = max(0.0, min(1.0, 1.0 - float(prob_up)))
            await websocket.send_text(json.dumps(payload, separators=(",", ":"), default=str))
            await asyncio.sleep(1.0)
    except WebSocketDisconnect:
        return
    except Exception:  # noqa: BLE001 - a dead socket is pruned, never fatal
        return


@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket) -> None:
    """Stream live ticks to an authenticated Telegram client."""
    import json

    init_data = websocket.query_params.get("initData") or websocket.query_params.get("init_data") or ""
    bypass = websocket.query_params.get("token") or ""
    authorized = False
    if DEV_BYPASS_TOKEN and bypass and hmac.compare_digest(bypass, DEV_BYPASS_TOKEN):
        authorized = True
    elif init_data and validate_init_data(init_data):
        authorized = True
    if not authorized:
        await websocket.close(code=4401)
        return

    await websocket.accept()
    _connected.add(websocket)
    if _latest:
        try:
            await websocket.send_text(json.dumps(_latest, separators=(",", ":"), default=str))
        except Exception:  # noqa: BLE001
            pass
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        pass
    finally:
        _connected.discard(websocket)


@app.get("/")
async def index() -> HTMLResponse:
    """Serve the Telegram Mini App dashboard."""
    html_path = BASE_DIR / "static" / "index.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>Black Pearl Relay</h1><p>Mini App not deployed.</p>")


@app.api_route("/healthz", methods=["GET", "HEAD"])
async def healthz(request: Request) -> JSONResponse:
    """Liveness probe (no auth) for Caddy / systemd. Supports HEAD for curl -I."""
    return JSONResponse({"ok": True, "last_push_at": _last_push_at})
