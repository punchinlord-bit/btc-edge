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
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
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


@app.middleware("http")
async def _harden_headers(request: Request, call_next):
    """Universal cache / sniff / referrer hygiene on every HTTP response.

    ``/api/*`` is always ``no-store`` so a member's browser, VPN, or webview can
    never serve a stale snapshot; the HTML entry points set no-store themselves.
    ``nosniff`` + ``no-referrer`` are cheap and safe across every browser.
    """
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    ctype = response.headers.get("content-type", "")
    if ctype and "charset" not in ctype.lower() and (
        ctype.startswith("text/") or "javascript" in ctype or "json" in ctype
    ):
        response.headers["content-type"] = ctype + "; charset=utf-8"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = NO_STORE
    return response

#: Telemetry older than this is flagged stale so a frozen strike can never be
#: mistaken for a live one (the engine pushes every 1s; 6s == ~6 missed pushes).
TELEM_STALE_MS = 6000
#: Cache-Control for the HTML entry points so a deploy is never trapped in a
#: browser/webview cache (the "Mini App still shows the old build" failure mode).
NO_STORE = "no-store, no-cache, must-revalidate, max-age=0"

_latest: dict[str, Any] = {}
_candles: deque[dict[str, Any]] = deque(maxlen=CANDLE_BUFFER_SIZE)
_last_push_at: float = 0.0
#: In-memory cache for the Kraken strike ladder (Coinbase spot + Kalshi strikes).
#: The feed is fetched fresh on window boundaries / TTL expiry, never served stale.
_kraken_cache: dict[str, Any] | None = None
_kraken_cache_ts: float = 0.0
KRAKEN_CACHE_TTL_S = 10.0
_connected: set[WebSocket] = set()
_telem_sockets: set[WebSocket] = set()
#: Monotonic push counter: telemetry sockets send the moment this changes, so a
#: new engine push reaches the radar with <150ms added latency (no shared-Event
#: race between multiple sockets).
_push_seq: int = 0


def _hmac_sha256(key: bytes, message: bytes) -> bytes:
    return hmac.new(key, message, hashlib.sha256).digest()


def validate_init_data(init_data: str) -> bool:
    """Validate Telegram ``WebApp.initData`` per the WebAppData HMAC spec."""
    if not init_data or not TELEGRAM_BOT_TOKEN:
        return False
    raw: dict[str, str] = {}
    for pair in init_data.split("&"):
        if "=" in pair:
            k, _, v = pair.partition("=")
            raw[k] = v
    received_hash = raw.pop("hash", None)
    if not received_hash:
        return False
    try:
        auth_date = int(raw.get("auth_date", "0"))
    except ValueError:
        auth_date = 0
    # Reject data older than 48h so a stale/copied initData can't be replayed.
    if auth_date and abs(int(time.time()) - auth_date) > 48 * 3600:
        return False
    secret_key = _hmac_sha256(b"WebAppData", TELEGRAM_BOT_TOKEN.encode())
    # Telegram's official data-check-string is built from the URL-DECODED values, but
    # some clients send the values still percent-encoded. Accept BOTH so a real
    # WebApp.initData (encoded values) and a hand-built one (raw values) both verify.
    for values in ({k: unquote(v) for k, v in raw.items()}, raw):
        check_string = "\n".join(f"{k}={values[k]}" for k in sorted(values))
        expected = _hmac_sha256(secret_key, check_string.encode()).hex()
        if hmac.compare_digest(expected, received_hash):
            return True
    return False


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


def _require_auth(request: Request) -> None:
    """FastAPI dependency: reject with 401 unless the caller is authorized.

    Applied to the read-only data endpoints (candles / summary / telemetry /
    personalities) exactly like ``/api/status`` and ``/api/snapshot`` so the relay
    exposes nothing to an unauthenticated caller. ``/healthz`` stays open on
    purpose — it is a liveness probe, not data.
    """
    if not _authorized(request):
        raise HTTPException(status_code=401, detail="unauthorized")


def _ws_authorized(websocket: WebSocket) -> bool:
    """True when a WebSocket handshake carries valid initData or the dev bypass.

    Browsers cannot set headers on a WS handshake, so the credential must ride the
    query string (``?token=`` / ``?initData=``); the access log is disabled on the
    unit so it is never written to disk.
    """
    bypass = websocket.query_params.get("token") or ""
    if DEV_BYPASS_TOKEN and bypass and hmac.compare_digest(bypass, DEV_BYPASS_TOKEN):
        return True
    init_data = websocket.query_params.get("initData") or websocket.query_params.get("init_data") or ""
    return bool(init_data) and validate_init_data(init_data)


async def _broadcast(payload: dict[str, Any]) -> None:
    """Fan a tick out to every connected ``/ws`` socket (best-effort, never raises).

    Each send is bounded by a hard timeout so one back-pressured client can never
    stall the push handler (and therefore the engine's 1.5s publish budget) for
    everyone else; a slow/dead socket is dropped instead.
    """
    import json

    if not _connected:
        return
    text = json.dumps(payload, separators=(",", ":"), default=str)
    await _fanout(_connected, text)


async def _fanout(sockets: set[WebSocket], text: str) -> None:
    """Best-effort send to ``sockets`` with a per-socket timeout; prune the dead."""
    if not sockets:
        return
    targets = list(sockets)

    async def _one(ws: WebSocket) -> WebSocket | None:
        try:
            await asyncio.wait_for(ws.send_text(text), timeout=1.0)
        except Exception:  # noqa: BLE001 - dead or back-pressured socket -> prune
            return ws
        return None

    for dead in await asyncio.gather(*(_one(ws) for ws in targets)):
        if dead is not None:
            sockets.discard(dead)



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

    global _latest, _last_push_at, _push_seq
    _latest = payload
    _last_push_at = time.time()
    _push_seq += 1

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


def _reconstruct_telemetry(payload: dict[str, Any], *, include_account: bool = False) -> dict[str, Any]:
    """Reconstruct the ``/api/btc-15m/telemetry`` shape from the pushed snapshot.

    The dashboard (app.js + dataAdapter.js) and the rocket widget both read this
    shape, so the relay rebuilds it from the last push instead of reaching back to
    the local engine.
    """
    snap = payload.get("snapshot") or {}
    glance = payload.get("glance") or {}
    signal = payload.get("signal") or {}
    now = time.time()
    age_ms = int(max(0.0, now - _last_push_at) * 1000) if _last_push_at else -1
    stale = (age_ms < 0) or (age_ms > TELEM_STALE_MS)
    start = int(now) // 900 * 900

    model_prob = (snap.get("model_prob") or {}).get("kalshi")
    history = snap.get("price_history") or []
    kalshi = snap.get("kalshi_market") or {}
    # Authoritative window: the publisher already resolved Kalshi's own
    # [open_time, close_time); fall back to the raw contract metadata, then the
    # local :00/:15 boundary. ``window_status`` is ``pending`` whenever the window
    # is not open or the strike is absent, so a handed-over window can never be
    # reported as the live strike.
    strike = glance.get("strike") or snap.get("open_strike") or kalshi.get("floor_strike")
    market_ticker = glance.get("market_ticker") or kalshi.get("ticker")
    strike_source = glance.get("strike_source") or (
        "kalshi_floor" if kalshi.get("floor_strike") else "engine_twap"
    )
    try:
        window_start = float(glance.get("window_start") or kalshi.get("open_time") or start)
    except (TypeError, ValueError):
        window_start = float(start)
    try:
        window_end = float(glance.get("window_end") or kalshi.get("close_time") or (window_start + 900))
    except (TypeError, ValueError):
        window_end = window_start + 900
    if window_end <= window_start:
        window_end = window_start + 900
    in_window = window_start <= now < window_end
    strike_ok = strike is not None and float(strike) > 0
    window_status = glance.get("window_status") or ("active" if (in_window and strike_ok) else "pending")
    spot = snap.get("btc_price")

    stats = (snap.get("venue_stats") or {}).get("kalshi", {}) or {}
    bets = [b for b in (snap.get("bot_bets") or []) if isinstance(b, dict) and b.get("venue") == "kalshi"]
    last_settled = snap.get("last_settled_bet")
    venue = {
        "price": spot,
        "strike": strike,
        "ts": now,
        "windowStart": window_start,
        "windowEnd": window_end,
        "marketTicker": market_ticker,
        "windowStatus": window_status,
        "strikeSource": strike_source,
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
    if not include_account:
        # The live MARKET feed (price / strike / window / P(up) / swarm) is public so
        # the dashboard's candles + radar work without a login, but the ACCOUNT data
        # (balance, wins/losses, PnL, equity, open bets) is redacted for an
        # unauthenticated caller — it is served only to initData/token holders.
        venue["stats"] = {}
        venue["bets"] = []
        venue["lastSettledBet"] = None
    return {
        "venues": {"kalshi": venue, "polymarket": {}},
        "priceHistory": [{"t": float(ts), "p": float(p)} for ts, p in history[-900:]],
        "serverTime": now,
        "serverTimeMs": int(now * 1000),
        "sellWinSeq": snap.get("sell_win_seq", 0),
        "strike_price": strike,
        "current_price": spot,
        "model_prob_up": model_prob,
        "window_start": window_start,
        "window_end": window_end,
        "close_time_ms": int(window_end * 1000),
        "market_ticker": market_ticker,
        "window_status": window_status,
        "strike_source": strike_source,
        "age_ms": age_ms,
        "stale": stale,
        **_signal_strength(snap, signal),
    }


def _signal_strength(snap: dict[str, Any], signal: dict[str, Any]) -> dict[str, Any]:
    """Recompute the BOUNDED signal strength on the relay (parity with the engine).

    ``quorum`` is the count of agents AGREEING with the consensus side, so
    ``quorum/total`` is 1.0 whenever the swarm is unanimous — an agreement fraction,
    not a calibrated confidence. Recomputing here means a stale engine build can
    never peg the gauge at 100%; it blends model conviction with momentum +
    sentiment agreement, weights by agreement, penalises high vol, and reports
    NO EDGE / WEAK when the evidence is thin.
    """
    import math

    sig = dict(signal) if isinstance(signal, dict) else {}
    swarm = (snap.get("swarm") or {}).get("kalshi") or {}
    p_up = swarm.get("consensus_prob")
    if p_up is None:
        p_up = (snap.get("model_prob") or {}).get("kalshi")
    quorum = int(swarm.get("quorum", 0) or 0)
    quorum_total = int(swarm.get("quorum_total", 20) or 20)
    closes = [float(p) for _, p in (snap.get("price_history") or [])[-60:]]
    momentum = volatility = None
    if len(closes) >= 2:
        momentum = (closes[-1] / closes[0] - 1.0) * 100.0
        rets = [
            math.log(closes[i] / closes[i - 1])
            for i in range(1, len(closes))
            if closes[i] > 0 and closes[i - 1] > 0
        ]
        if len(rets) >= 2:
            mean = sum(rets) / len(rets)
            var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
            volatility = math.sqrt(var * 525600.0)
    if p_up is None:
        sig.update({"verdict": "NO EDGE", "confidence": None, "confidenceBasis": "no model probability"})
        return sig
    direction = 1 if p_up >= 0.5 else -1
    sentiment = p_up * 100.0
    conviction = abs(p_up - 0.5) * 200.0
    agreement = (quorum / quorum_total) if quorum_total > 0 else 0.5
    mom_ok = 1.0 if (momentum is not None and (momentum > 0) == (direction > 0)) else 0.0
    sent_ok = 1.0 if ((sentiment >= 50) == (direction > 0)) else 0.0
    score = (0.55 * conviction + 0.25 * mom_ok * 100.0 + 0.20 * sent_ok * 100.0) * (0.65 + 0.35 * agreement)
    if volatility is not None and volatility > 1.2:
        score *= 0.85
    confidence = int(round(max(0.0, min(100.0, score))))
    if conviction < 8.0:
        verdict, basis = "NO EDGE", "near coin-flip"
    elif confidence < 20:
        verdict, basis = "WEAK", "thin evidence"
    else:
        verdict, basis = ("UP" if direction > 0 else "DOWN"), "model + swarm + momentum"
    sig.update({
        "verdict": verdict, "confidence": confidence, "confidenceBasis": basis,
        "momentum": round(momentum, 4) if momentum is not None else None,
        "volatility": round(volatility, 4) if volatility is not None else None,
        "sentiment": round(sentiment, 1),
    })
    return sig


@app.get("/api/candles")
async def api_candles() -> JSONResponse:
    """Public OHLC + forecast cone — the dashboard's candlestick feed (no account data)."""
    return JSONResponse(_latest.get("candles") or {"candles": [], "forecast_fan": None})


@app.get("/api/market-summary")
async def api_market_summary() -> JSONResponse:
    """Public rolling market summary (price/high/low/volume) — no account data."""
    return JSONResponse(_latest.get("summary") or {})


@app.get("/api/kraken-strikes")
async def api_kraken_strikes(series: str = "KXBTC15M", force: bool = False) -> JSONResponse:
    """Live Coinbase spot + active Kalshi strike ladder (public, no account data).

    ``force=1`` bypasses the short cache for the manual "Sync Strikes Now" action.
    The payload always carries ``stale`` / ``stale_reason`` so the frontend can never
    mistake a failed fetch or a previous-window strike for the live one.
    """
    global _kraken_cache, _kraken_cache_ts
    now = time.time()
    if (
        not force
        and _kraken_cache is not None
        and (now - _kraken_cache_ts) < KRAKEN_CACHE_TTL_S
        and _kraken_cache.get("series_ticker") == series
    ):
        return JSONResponse(_kraken_cache)
    from kraken_strikes import fetch_kraken_strikes_async

    payload = await fetch_kraken_strikes_async(series)
    _kraken_cache = payload
    _kraken_cache_ts = now
    return JSONResponse(payload)


#: Official-settlement lookups for the battle panel, cached briefly per ticker
#: (a final result is cached for the life of the process — it can't change).
_settle_cache: dict[str, tuple[float, dict[str, Any]]] = {}
SETTLE_CACHE_TTL_S = 3.0


@app.get("/api/kalshi-settlement")
async def api_kalshi_settlement(ticker: str = "") -> JSONResponse:
    """Official Kalshi result for one KXBTC15M market (public, read-only, no account data).

    Used by the bottom-left "Battle for the Caribbean" panel so victory animations play
    only after Kalshi has resolved the contract — never from a Coinbase spot guess.
    """
    from battle_settlement import fetch_settlement, valid_ticker

    t = (ticker or "").strip().upper()
    if not valid_ticker(t):
        raise HTTPException(status_code=400, detail="invalid ticker")
    now = time.time()
    hit = _settle_cache.get(t)
    if hit and (hit[1].get("official") or (now - hit[0]) < SETTLE_CACHE_TTL_S):
        return JSONResponse(hit[1])
    try:
        payload = await asyncio.to_thread(fetch_settlement, t)
    except Exception as exc:  # noqa: BLE001 - an upstream failure is reported, never raised
        payload = {"ticker": t, "official": False, "result": None, "status": "unavailable", "error": type(exc).__name__}
    _settle_cache[t] = (now, payload)
    if len(_settle_cache) > 256:
        for old in sorted(_settle_cache, key=lambda k: _settle_cache[k][0])[:64]:
            _settle_cache.pop(old, None)
    return JSONResponse(payload)


# --- Read-only Dead Reckoning data (public market data, no account info) ------
# The relay holds no Kalshi credentials, so BRTI is UNAVAILABLE and Coinbase is a
# labelled PROXY. Feeds are fetched live from Kalshi + Coinbase on the relay,
# never from a remote browser's 127.0.0.1:8080.
_dr_snapshot_cache: dict[str, Any] | None = None
_dr_snapshot_ts: float = 0.0
_DR_SNAPSHOT_TTL_S = 4.0


@app.get("/api/dead-reckoning/snapshot")
async def api_dead_reckoning_snapshot(force: bool = False) -> JSONResponse:
    global _dr_snapshot_cache, _dr_snapshot_ts
    now = time.time()
    if not force and _dr_snapshot_cache is not None and (now - _dr_snapshot_ts) < _DR_SNAPSHOT_TTL_S:
        return JSONResponse(_dr_snapshot_cache)
    from dead_reckoning_feed import fetch_snapshot

    payload = await asyncio.to_thread(fetch_snapshot)
    _dr_snapshot_cache = payload
    _dr_snapshot_ts = now
    return JSONResponse(payload)


@app.get("/api/dead-reckoning/candles")
async def api_dead_reckoning_candles(
    source: str = "BRTI", interval: int = 60, since: int | None = None
) -> JSONResponse:
    from dead_reckoning_feed import fetch_candles

    payload = await asyncio.to_thread(fetch_candles, source, interval, since)
    return JSONResponse(payload)



@app.get("/api/btc-15m/telemetry")
async def api_telemetry(request: Request) -> JSONResponse:
    """Public market telemetry; account fields (balance/PnL/bets) redacted unless authenticated."""
    return JSONResponse(_reconstruct_telemetry(_latest, include_account=_authorized(request)))


@app.get("/api/shark/personalities", dependencies=[Depends(_require_auth)])
@app.get("/terminal/chart")
async def terminal_chart() -> HTMLResponse:
    """Serve the Dead Reckoning standard candle chart (embeddable quadrant view)."""
    html_path = BASE_DIR / "static" / "terminal_chart.html"
    headers = {"Cache-Control": NO_STORE, "Referrer-Policy": "no-referrer"}
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"), headers=headers)
    return HTMLResponse("<h1>Dead Reckoning</h1><p>Chart not deployed.</p>", headers=headers)



async def api_personalities() -> JSONResponse:
    return JSONResponse(_latest.get("personalities") or {"personalities": [], "scorecard": {}})


@app.get("/api/status", dependencies=[Depends(_require_auth)])
async def api_status() -> JSONResponse:
    return JSONResponse(_latest.get("snapshot") or {})


@app.get("/naval")
async def naval_radar() -> HTMLResponse:
    """Serve the Black Pearl vs Royal Navy tactical radar (full-screen view).

    ``no-store`` so a redeploy is never trapped in a browser/webview cache, and
    ``no-referrer`` so the ``?token=``/``?initData=`` in the URL never leaks via
    a Referer header on any outbound navigation.
    """
    html_path = BASE_DIR / "static" / "naval_battle_radar.html"
    headers = {"Cache-Control": NO_STORE, "Referrer-Policy": "no-referrer"}
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"), headers=headers)
    return HTMLResponse("<h1>Naval Radar</h1><p>Asset not deployed.</p>", headers=headers)


@app.get("/kraken")
async def kraken() -> HTMLResponse:
    """Serve the Black Pearl vs. the Kraken strike ladder (full-screen view)."""
    html_path = BASE_DIR / "static" / "kraken.html"
    headers = {"Cache-Control": NO_STORE, "Referrer-Policy": "no-referrer"}
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"), headers=headers)
    return HTMLResponse("<h1>Black Pearl vs. the Kraken</h1><p>Asset not deployed.</p>", headers=headers)


def _telemetry_frame() -> dict[str, Any]:
    """Build the compact radar frame with the AUTHORITATIVE Kalshi 15m window.

    ``window_start`` / ``window_end`` / ``market_ticker`` / ``window_status`` come
    from the publisher's resolved Kalshi ``[open_time, close_time)``. ``strike`` is
    emitted only when the window is ``active`` — a pending/handed-over/stale window
    sends ``strike: null`` so a prior-window strike can never bleed into a new one.
    ``server_time_ms`` lets the radar align its countdown to the engine clock.
    """
    tele = _reconstruct_telemetry(_latest, include_account=True)
    kalshi = (tele.get("venues") or {}).get("kalshi") or {}
    now = time.time()
    age_ms = int(max(0.0, now - _last_push_at) * 1000) if _last_push_at else -1
    stale = (age_ms < 0) or (age_ms > TELEM_STALE_MS)
    window_start = tele.get("window_start")
    window_end = tele.get("window_end")
    window_status = tele.get("window_status") or "pending"
    if stale:
        window_status = "stale"
    frame: dict[str, Any] = {
        "type": "telemetry",
        "server_time_ms": int(now * 1000),
        "age_ms": age_ms,
        "stale": stale,
        "window_start": window_start,
        "window_end": window_end,
        "close_time_ms": int(window_end * 1000) if window_end else None,
        "market_ticker": tele.get("market_ticker"),
        "window_status": window_status,
        "strike_source": tele.get("strike_source") or ("ENGINE" if kalshi.get("strike") else "NONE"),
        "strike": kalshi.get("strike") if window_status == "active" else None,
        "spot": kalshi.get("price"),
    }
    # The engine's model P(up) is a PROBABILITY, not a Kalshi contract price.
    # Expose it honestly as ``p_up`` (the radar renders "MODEL P↑", never a ¢).
    p_up = kalshi.get("modelProbUp")
    if p_up is not None:
        with suppress(TypeError, ValueError):
            frame["p_up"] = max(0.0, min(1.0, float(p_up)))
    return frame


@app.websocket("/ws/telemetry")
async def ws_telemetry(websocket: WebSocket) -> None:
    """Event-driven 15m radar telemetry: strike/spot/p_up + freshness + window id.

    Sends a frame immediately on connect, then one *the moment* a new engine push
    lands (woken by the ``_push_seq`` counter, ~<150ms added latency) with a 1s
    heartbeat fallback so a stalled engine is still reported as ``stale`` rather
    than silently frozen. Public: the frame only carries market data (strike/spot/
    p_up/window), never account info, so it mirrors the public
    ``/api/btc-15m/telemetry`` endpoint and needs no auth.
    """
    import json

    await websocket.accept()
    _telem_sockets.add(websocket)
    last_seq = -1
    last_sent = 0.0
    try:
        while True:
            now = time.monotonic()
            if _push_seq != last_seq or (now - last_sent) >= 1.0:
                last_seq = _push_seq
                last_sent = now
                await websocket.send_text(
                    json.dumps(_telemetry_frame(), separators=(",", ":"), default=str)
                )
            await asyncio.sleep(0.1)
    except WebSocketDisconnect:
        return
    except Exception:  # noqa: BLE001 - a dead socket is pruned, never fatal
        return
    finally:
        _telem_sockets.discard(websocket)


@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket) -> None:
    """Stream live ticks to an authenticated Telegram client."""
    import json

    if not _ws_authorized(websocket):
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


@app.websocket("/ws/dead-reckoning")
async def ws_dead_reckoning(websocket: WebSocket) -> None:
    """Live Dead Reckoning stream (snapshot + candles) — public market data.

    The embedded Dead Reckoning chart (``terminal_chart.html`` →
    ``js/dead-reckoning/api.js``) connects here (optionally with ``?key=<dashboard
    API key>``) and sends ``{"op":"subscribe","source":...,"interval":...}``. We
    push a ``snapshot`` frame on (re)subscribe and ``candles`` frames every 2s so
    the chart updates in real time. No account data is ever sent — this mirrors the
    public ``/api/dead-reckoning/*`` endpoints, not the authenticated ``/ws`` feed.
    """
    import json

    from dead_reckoning_feed import fetch_candles, fetch_snapshot

    await websocket.accept()
    state = {"source": "COINBASE", "interval": 60}

    async def _send_snapshot() -> None:
        snap = await asyncio.to_thread(fetch_snapshot)
        await websocket.send_text(json.dumps({"type": "snapshot", "data": snap}, default=str))

    async def _send_candles() -> None:
        candles = await asyncio.to_thread(fetch_candles, state["source"], state["interval"], None)
        await websocket.send_text(json.dumps({"type": "candles", **candles}, default=str))

    async def _streamer() -> None:
        while True:
            await asyncio.sleep(2.0)
            try:
                await _send_candles()
            except Exception:  # noqa: BLE001 - a dead socket ends the stream
                return

    try:
        await _send_snapshot()
    except Exception:  # noqa: BLE001 - client already gone
        return
    task = asyncio.create_task(_streamer())
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:  # noqa: BLE001 - not JSON, ignore
                msg = {}
            if msg.get("op") == "subscribe":
                src = str(msg.get("source") or "COINBASE").upper()
                state["source"] = "COINBASE" if src == "COINBASE" else "BRTI"
                try:
                    state["interval"] = int(msg.get("interval") or 60)
                except (TypeError, ValueError):
                    state["interval"] = 60
                try:
                    await _send_snapshot()
                except Exception:  # noqa: BLE001
                    return
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        pass
    finally:
        task.cancel()


@app.get("/")
async def index() -> HTMLResponse:
    """Serve the Telegram Mini App dashboard (no-store so redeploys always land)."""
    html_path = BASE_DIR / "static" / "index.html"
    headers = {"Cache-Control": NO_STORE, "Referrer-Policy": "no-referrer"}
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"), headers=headers)
    return HTMLResponse("<h1>Black Pearl Relay</h1><p>Mini App not deployed.</p>", headers=headers)


@app.api_route("/healthz", methods=["GET", "HEAD"])
async def healthz(request: Request) -> JSONResponse:
    """Liveness + freshness probe (no auth) for Caddy / systemd / the runbook.

    ``age_sec`` is how long since the last engine push (``-1`` if none yet);
    ``stale`` mirrors the telemetry rule so a watchdog can alert on a dead feed.
    """
    age = (time.time() - _last_push_at) if _last_push_at else -1.0
    return JSONResponse({
        "ok": True,
        "last_push_at": _last_push_at,
        "age_sec": round(age, 1),
        "stale": (age < 0) or (age * 1000 > TELEM_STALE_MS),
        "ws_clients": len(_connected),
        "telem_clients": len(_telem_sockets),
    })
