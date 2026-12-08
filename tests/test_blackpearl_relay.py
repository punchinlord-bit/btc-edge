"""Tests for the decoupled Black Pearl relay (Telegram initData HMAC + push auth)."""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import time
from pathlib import Path

import pytest

RELAY = Path(__file__).resolve().parents[1] / "deploy" / "blackpearl_relay" / "server.py"


def _load_server(monkeypatch, **env):
    monkeypatch.setenv("PEARL_PUSH_SECRET", env.get("PEARL_PUSH_SECRET", "push-secret"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", env.get("TELEGRAM_BOT_TOKEN", "12345:TESTTOKEN"))
    monkeypatch.setenv("DEV_BYPASS_TOKEN", env.get("DEV_BYPASS_TOKEN", "dev-token"))
    spec = importlib.util.spec_from_file_location("blackpearl_relay_server", RELAY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_init_data(bot_token: str, user_id: int = 4242, auth_date: int | None = None) -> str:
    auth_date = auth_date if auth_date is not None else int(time.time())
    params = {
        "query_id": "AAHBB",
        "user": json.dumps({"id": user_id, "first_name": "Test", "username": "tester"}),
        "auth_date": str(auth_date),
    }
    check = "\n".join(f"{k}={params[k]}" for k in sorted(params))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    params["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return "&".join(f"{k}={params[k]}" for k in params)


def test_validate_init_data_accepts_valid(monkeypatch):
    mod = _load_server(monkeypatch)
    init = _make_init_data("12345:TESTTOKEN")
    assert mod.validate_init_data(init) is True


def test_validate_init_data_rejects_bad_hash(monkeypatch):
    mod = _load_server(monkeypatch)
    init = _make_init_data("12345:TESTTOKEN")
    # flip the hash to a wrong value (everything else unchanged)
    tampered = init.rsplit("hash=", 1)[0] + "hash=" + "0" * 64
    assert mod.validate_init_data(tampered) is False


def test_validate_init_data_rejects_stale(monkeypatch):
    mod = _load_server(monkeypatch)
    init = _make_init_data("12345:TESTTOKEN", auth_date=int(time.time()) - 3 * 86400)
    assert mod.validate_init_data(init) is False


def test_validate_init_data_rejects_empty(monkeypatch):
    mod = _load_server(monkeypatch)
    assert mod.validate_init_data("") is False
    assert mod.validate_init_data(None) is False


def test_push_requires_secret(monkeypatch):
    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    payload = {"ts": time.time(), "btc_price": 97000.0}
    # no secret -> 401
    assert client.post("/api/push", json=payload).status_code == 401
    # wrong secret -> 401
    assert client.post("/api/push", json=payload, headers={"X-Pearl-Secret": "nope"}).status_code == 401
    # correct secret -> 200
    assert client.post("/api/push", json=payload, headers={"X-Pearl-Secret": "push-secret"}).status_code == 200


def test_snapshot_auth(monkeypatch):
    from urllib.parse import quote

    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    # push first
    client.post("/api/push", json={"btc_price": 97000.0}, headers={"X-Pearl-Secret": "push-secret"})
    # no auth -> 401
    assert client.get("/api/snapshot").status_code == 401
    # dev bypass token -> 200
    assert client.get("/api/snapshot?token=dev-token").status_code == 200
    # valid initData (URL-encoded) -> 200
    init = _make_init_data("12345:TESTTOKEN")
    assert client.get(f"/api/snapshot?initData={quote(init, safe='')}").status_code == 200
    # tampered initData -> 401
    bad = init.rsplit("hash=", 1)[0] + "hash=" + "0" * 64
    assert client.get(f"/api/snapshot?initData={quote(bad, safe='')}").status_code == 401


def test_naval_route_serves_radar(monkeypatch):
    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    r = client.get("/naval")
    assert r.status_code == 200
    assert "ROYAL NAVY" in r.text
    # The dashboard now embeds the naval radar (rocket section removed).
    home = client.get("/")
    assert "/naval?v=2" in home.text
    assert "/rocket" not in home.text


def _push(mod, client, snapshot=None, **extra):
    body = {"snapshot": snapshot or {}, **extra}
    return client.post("/api/push", json=body, headers={"X-Pearl-Secret": "push-secret"})


def test_telemetry_frame_has_freshness_and_window(monkeypatch):
    """A fresh push yields a frame carrying age, freshness, window and P(up)."""
    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    close_ts = (int(time.time()) // 900 + 1) * 900
    _push(mod, client, snapshot={
        "open_strike": 97000.0, "btc_price": 97050.0,
        "model_prob": {"kalshi": 0.62}, "kalshi_market": {"close_time": close_ts},
    })
    with client.websocket_connect("/ws/telemetry?token=dev-token") as ws:
        frame = json.loads(ws.receive_text())
    assert frame["type"] == "telemetry"
    assert frame["strike"] == 97000.0
    assert frame["p_up"] == 0.62
    assert frame["strike_source"] in ("engine_twap", "engine_anchor", "kalshi_floor")
    assert frame["stale"] is False
    assert frame["age_ms"] >= 0
    assert frame["window_end"] == close_ts
    assert frame["window_start"] == close_ts - 900
    assert frame["server_time_ms"] > 0


def test_telemetry_frame_stale_when_push_is_old(monkeypatch):
    """A frozen engine (old push) is reported stale so the strike can't masquerade."""
    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    _push(mod, client, snapshot={"open_strike": 97000.0})
    mod._last_push_at = time.time() - 30
    frame = mod._telemetry_frame()
    assert frame["stale"] is True
    assert frame["age_ms"] >= 29000


def test_entry_points_are_no_store(monkeypatch):
    """``/`` and ``/naval`` must defeat browser/webview caching (stale-Mini-App trap)."""
    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    for path in ("/", "/naval"):
        r = client.get(path)
        assert r.status_code == 200
        assert "no-store" in r.headers.get("cache-control", "")
        assert r.headers.get("referrer-policy") == "no-referrer"


def test_healthz_reports_freshness(monkeypatch):
    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    d = client.get("/healthz").json()
    assert d["ok"] is True and d["stale"] is True and d["age_sec"] == -1.0
    _push(mod, client, snapshot={"open_strike": 97000.0})
    d2 = client.get("/healthz").json()
    assert d2["stale"] is False and d2["age_sec"] >= 0
    assert "telem_clients" in d2 and "ws_clients" in d2


@pytest.mark.asyncio
async def test_fanout_prunes_dead_and_delivers_to_live(monkeypatch):
    """Backpressure isolation: a broken socket is pruned, the live one still gets it."""
    mod = _load_server(monkeypatch)

    class _Good:
        def __init__(self):
            self.sent = None

        async def send_text(self, text):
            self.sent = text

    class _Bad:
        async def send_text(self, text):
            raise RuntimeError("half-open")

    good, bad = _Good(), _Bad()
    sockets = {good, bad}
    await mod._fanout(sockets, "{}")
    assert bad not in sockets
    assert good in sockets and good.sent == "{}"


def test_ws_telemetry_requires_auth(monkeypatch):
    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    with pytest.raises(Exception), client.websocket_connect("/ws/telemetry") as ws:  # noqa: B017
        ws.receive_text()


def test_ws_telemetry_streams_with_token(monkeypatch):
    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    with client.websocket_connect("/ws/telemetry?token=dev-token") as ws:
        frame = json.loads(ws.receive_text())
    assert frame.get("type") == "telemetry"
    assert "strike" in frame and "spot" in frame


def test_universal_cache_and_sniff_headers(monkeypatch):
    """Every HTTP response is nosniff; /api/* and the HTML entry points are no-store."""
    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    api = client.get("/api/btc-15m/telemetry?token=dev-token")
    assert api.headers.get("x-content-type-options") == "nosniff"
    assert "no-store" in api.headers.get("cache-control", "")
    home = client.get("/naval")
    assert home.headers.get("x-content-type-options") == "nosniff"
    assert "no-store" in home.headers.get("cache-control", "")
    assert home.headers.get("referrer-policy") == "no-referrer"


def test_radar_asset_is_self_contained_and_compatible(monkeypatch):
    """The radar must keep its compat guards, perf governor, and no foreign buttons."""
    import re

    html = (RELAY.parent / "static" / "naval_battle_radar.html").read_text(encoding="utf-8")
    for needle in (
        "msRequestFullscreen",          # cross-browser fullscreen
        "fs-fallback",                  # CSS full-container fallback
        "ResizeObserver",               # embedded/iframe resize
        "prefers-reduced-motion",       # accessibility
        "function perfGuard",           # 24/7 framerate governor
        "?sim=1",
    ):
        assert needle in html, needle
    # Fullscreen/inset must not rely on `inset` alone (old iOS Safari).
    assert "top:0;right:0;bottom:0;left:0" in html
    # No non-ASCII button labels remain (English-only controls).
    buttons = re.findall(r"<button[^>]*>(.*?)</button>", html, re.S)
    assert buttons and all(all(ord(c) < 128 for c in b) for b in buttons), buttons


def _snap(p_up=None, quorum=20, quorum_total=20, n=30, down=False):
    hist = [[i, 100000.0 - (i * 20.0 if down else -i * 20.0)] for i in range(n)]
    snap = {"price_history": hist}
    if p_up is not None:
        snap["model_prob"] = {"kalshi": p_up}
        snap["swarm"] = {"kalshi": {"consensus_prob": p_up, "quorum": quorum, "quorum_total": quorum_total}}
    return snap


def test_signal_strength_is_bounded_not_pegged(monkeypatch):
    """Unanimous swarm + 29.5% P(up) must NOT peg the gauge at 100%."""
    mod = _load_server(monkeypatch)
    sig = mod._signal_strength(_snap(p_up=0.295, down=True), {})
    assert sig["verdict"] == "DOWN"
    assert 0 < sig["confidence"] < 100, sig["confidence"]
    assert sig["confidenceBasis"] == "model + swarm + momentum"


def test_signal_strength_no_edge_near_coinflip(monkeypatch):
    mod = _load_server(monkeypatch)
    sig = mod._signal_strength(_snap(p_up=0.505), {})
    assert sig["verdict"] == "NO EDGE"
    assert sig["confidenceBasis"] == "near coin-flip"


def test_signal_strength_without_model_is_no_edge(monkeypatch):
    mod = _load_server(monkeypatch)
    sig = mod._signal_strength({}, {})
    assert sig["verdict"] == "NO EDGE" and sig["confidence"] is None


def test_text_responses_are_utf8(monkeypatch):
    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    ct = client.get("/api/btc-15m/telemetry?token=dev-token").headers.get("content-type", "")
    assert "charset=utf-8" in ct.lower()


def test_dashboard_has_no_shark_personalities(monkeypatch):
    home = (RELAY.parent / "static" / "index.html").read_text(encoding="utf-8")
    assert "SHARK PERSONALITIES" not in home
    assert "personalityCards" not in home


def test_web_assets_have_no_mojibake():
    """No double-encoded UTF-8 (cp1252 mojibake) and no BOM in the shipped assets."""
    markers = ("\u00e2\u20ac", "\u00ef\u00bc", "\u00f0\u0178", "\u00c3\u00a2")
    for rel in ("index.html", "js/app.js", "js/dataAdapter.js", "css/black-pearl.css"):
        text = (RELAY.parent / "static" / rel).read_text(encoding="utf-8")
        for marker in markers:
            assert marker not in text, (rel, repr(marker))
        assert not text.startswith("\ufeff"), rel


def _push_full(mod, client, glance, snapshot=None):
    body = {"glance": glance, "snapshot": snapshot or {}}
    return client.post("/api/push", json=body, headers={"X-Pearl-Secret": "push-secret"})


def _win(now):
    ws = int(now // 900) * 900
    return ws, ws + 900


def test_telemetry_frame_uses_authoritative_kalshi_window(monkeypatch):
    """The frame carries Kalshi's own [open_time, close_time) + ticker + status."""
    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    ws, we = _win(time.time())
    glance = {
        "strike": 97000.0, "strike_source": "kalshi_floor",
        "market_ticker": "KXBTC15M-26DEC061330-30",
        "window_start": ws, "window_end": we, "window_status": "active",
    }
    snap = {"btc_price": 97050.0, "kalshi_market": {
        "ticker": "KXBTC15M-26DEC061330-30", "open_time": ws, "close_time": we, "floor_strike": 97000.0}}
    _push_full(mod, client, glance, snap)
    frame = mod._telemetry_frame()
    assert frame["window_start"] == ws and frame["window_end"] == we
    assert frame["close_time_ms"] == we * 1000
    assert frame["market_ticker"] == "KXBTC15M-26DEC061330-30"
    assert frame["window_status"] == "active"
    assert frame["strike"] == 97000.0
    assert frame["strike_source"] == "kalshi_floor"


def test_telemetry_frame_pending_window_carries_no_strike(monkeypatch):
    """A handed-over/pending window must NOT report the prior strike as live."""
    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    ws, we = _win(time.time())
    glance = {"strike": 97000.0, "window_start": ws, "window_end": we, "window_status": "pending",
              "market_ticker": "KXBTC15M-26DEC061330-30"}
    _push_full(mod, client, glance, {"btc_price": 97050.0})
    frame = mod._telemetry_frame()
    assert frame["window_status"] == "pending"
    assert frame["strike"] is None


def test_telemetry_frame_stale_engine_marks_stale_and_drops_strike(monkeypatch):
    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    ws, we = _win(time.time())
    _push_full(mod, client,
               {"strike": 97000.0, "window_start": ws, "window_end": we, "window_status": "active"},
               {"btc_price": 97050.0})
    mod._last_push_at = time.time() - 30
    frame = mod._telemetry_frame()
    assert frame["stale"] is True and frame["window_status"] == "stale"
    assert frame["strike"] is None


def test_ws_telemetry_frame_has_window_fields(monkeypatch):
    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    ws, we = _win(time.time())
    _push_full(mod, client, {"strike": 97000.0, "window_start": ws, "window_end": we,
                             "window_status": "active", "market_ticker": "KXBTC15M-X"},
               {"btc_price": 97050.0})
    with client.websocket_connect("/ws/telemetry?token=dev-token") as sock:
        frame = json.loads(sock.receive_text())
    for key in ("window_start", "window_end", "close_time_ms", "market_ticker",
                "window_status", "server_time_ms", "age_ms", "stale", "strike", "spot"):
        assert key in frame, key
    assert frame["window_start"] == ws and frame["window_end"] == we


def test_publisher_resolves_kalshi_window_and_strike():
    """state_publisher prefers Kalshi's [open_time, close_time) + floor_strike."""
    from types import SimpleNamespace

    from btc_edge.dashboard.state_publisher import build_payload

    now = time.time()
    ws, we = _win(now)
    st = SimpleNamespace(
        open_strike=96000.0,
        kalshi_market={"ticker": "KXBTC15M-X", "open_time": ws, "close_time": we, "floor_strike": 97000.0},
        price_history=[], model_prob={}, swarm={}, btc_price=97000.0, feed_updated_at=0.0, mode="live",
    )
    p = build_payload(st)
    assert p["window_start"] == float(ws) and p["window_end"] == float(we)
    assert p["strike"] == 97000.0 and p["strike_source"] == "kalshi_floor"
    assert p["window_status"] == "active" and p["market_ticker"] == "KXBTC15M-X"


def test_publisher_marks_pending_when_market_missing():
    from types import SimpleNamespace

    from btc_edge.dashboard.state_publisher import build_payload

    st = SimpleNamespace(
        open_strike=97000.0, kalshi_market={}, price_history=[], model_prob={}, swarm={},
        btc_price=97000.0, feed_updated_at=0.0, mode="live",
    )
    p = build_payload(st)
    assert p["window_status"] == "pending"
    assert p["market_ticker"] is None


#: Public market-data feeds the dashboard needs without a login (no account data).
_PUBLIC_ENDPOINTS = ("/api/candles", "/api/market-summary", "/api/btc-15m/telemetry")
#: Endpoints that expose ACCOUNT data and must reject an unauthenticated caller.
_GATED_ENDPOINTS = ("/api/shark/personalities", "/api/status")


def test_public_market_endpoints_answer_without_auth(monkeypatch):
    """Candles/summary/telemetry are public market data (the dashboard's candlestick feed)."""
    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    for path in _PUBLIC_ENDPOINTS:
        assert client.get(path).status_code == 200, path


def test_gated_endpoints_reject_unauthorized(monkeypatch):
    """Account-bearing endpoints 401 with no credential / a bad credential."""
    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    for path in _GATED_ENDPOINTS:
        assert client.get(path).status_code == 401, path
        assert client.get(f"{path}?initData=bad").status_code == 401, path
        assert client.get(f"{path}?token=wrong").status_code == 401, path


def test_gated_endpoints_allow_authorized(monkeypatch):
    """The gated endpoints return 200 for the dev bypass token or a valid initData."""
    from urllib.parse import quote

    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    init = _make_init_data("12345:TESTTOKEN")
    for path in _GATED_ENDPOINTS:
        assert client.get(f"{path}?token=dev-token").status_code == 200, path
        assert client.get(f"{path}?initData={quote(init, safe='')}").status_code == 200, path


def test_public_telemetry_redacts_account(monkeypatch):
    """Public telemetry keeps market fields but zeroes balance/PnL/bets for an anon caller."""
    from urllib.parse import quote

    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    _push(mod, client, snapshot={
        "open_strike": 97000.0, "btc_price": 97050.0,
        "wallet_balances": {"kalshi": 1234.56},
        "venue_stats": {"kalshi": {"wins": 5, "losses": 2, "pnl_usd": 77.0, "equity_usd": 1300.0}},
    })
    anon = client.get("/api/btc-15m/telemetry").json()["venues"]["kalshi"]
    assert anon["price"] == 97050.0 and anon["stats"] == {} and anon["bets"] == []
    init = _make_init_data("12345:TESTTOKEN")
    auth = client.get(f"/api/btc-15m/telemetry?initData={quote(init, safe='')}").json()["venues"]["kalshi"]
    assert auth["stats"]["balanceUsd"] == 1234.56 and auth["stats"]["wins"] == 5


def test_validate_init_data_accepts_urlencoded(monkeypatch):
    """A real WebApp.initData (percent-encoded values) must verify, not only a raw one."""
    from urllib.parse import quote

    mod = _load_server(monkeypatch)
    params = {"query_id": "AAH", "user": '{"id":1,"first_name":"A B"}', "auth_date": str(int(time.time()))}
    check = "\n".join(f"{k}={params[k]}" for k in sorted(params))
    secret = hmac.new(b"WebAppData", "12345:TESTTOKEN".encode(), hashlib.sha256).digest()
    params["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    encoded = "&".join(f"{k}={quote(v, safe='')}" for k, v in params.items())
    assert mod.validate_init_data(encoded) is True


def test_healthz_stays_open(monkeypatch):
    """``/healthz`` is a liveness probe — it must answer WITHOUT auth."""
    from fastapi.testclient import TestClient

    mod = _load_server(monkeypatch)
    client = TestClient(mod.app)
    assert client.get("/healthz").status_code == 200


def test_dashboard_fullscreen_links_carry_auth(monkeypatch):
    """The relay dashboard rewrites full-screen links to forward initData/token."""
    html = (RELAY.parent / "static" / "index.html").read_text(encoding="utf-8")
    assert "/static/boat.html" in html          # full-screen link points at the served asset
    assert 'a[href*="boat.html"]' in html       # inject() targets the boat full-screen link
    assert 'a[href$="/naval"]' in html          # and the naval full-screen link
    assert "withAuth" in html


# --------------------------------------------------------------------------- #
# Discord Stream / Kiosk Mode
# --------------------------------------------------------------------------- #
_STATIC = RELAY.parent / "static"
_ROOT = RELAY.parents[2]
_KIOSK_FLAGS = (
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=CalculateNativeWinOcclusion",
    "--autoplay-policy=no-user-gesture-required",
)


def test_kiosk_dashboard_is_hard_anonymous():
    """?kiosk=1 must never send auth and must hide/remove any account/stats block."""
    index = (_STATIC / "index.html").read_text(encoding="utf-8")
    app = (_STATIC / "js" / "app.js").read_text(encoding="utf-8")
    adapter = (_STATIC / "js" / "dataAdapter.js").read_text(encoding="utf-8")
    # kiosk flag parsed + early privacy class + heartbeat element present
    assert 'get("kiosk")' in index and "data-kiosk" in index and "kioskHeartbeat" in index
    # hard-anonymous: the adapter refuses to attach token/initData in kiosk
    assert "KIOSK" in adapter and "delete params.token" in adapter and "delete params.initData" in adapter
    # app.js strips auth from the URL + removes any balance element on stream
    assert "history.replaceState" in app and ".account-block" in app and "data-private" in app
    # the dashboard itself must never render a private balance
    assert "balanceUsd" not in index and "balanceUsd" not in app


def test_antithrottle_worker_engine_present():
    """A Blob Worker tick + rAF-stall detection + snap-on-resume + reload guard."""
    anti = (_STATIC / "js" / "antiThrottle.js").read_text(encoding="utf-8")
    app = (_STATIC / "js" / "app.js").read_text(encoding="utf-8")
    radar = (_STATIC / "naval_battle_radar.html").read_text(encoding="utf-8")
    chart = (_STATIC / "js" / "blackPearlChart.js").read_text(encoding="utf-8")
    # shared worker engine: blob worker, 250-500ms tick, hidden/stall logic
    assert "new Worker" in anti and "createObjectURL" in anti and "Blob" in anti
    assert "Math.max(250,Math.min(500" in anti and "STALL_MS = 600" in anti
    assert "visibilitychange" in anti
    # app.js wires it: subscribe, forced redraw, background polling, heartbeat, reload
    assert "new AntiThrottle" in app and "LIVE" in app and "location.reload" in app
    # chart repaints from the worker tick; radar drives safe frames + watchdog + kiosk poll
    assert "antiThrottle.subscribe" in chart
    assert "startAntiThrottle" in radar and "safeFrame" in radar and "kioskPoll" in radar
    assert "lastRafAt" in radar


def test_kiosk_launcher_scripts_have_required_flags():
    """Both launchers use --app + the exact anti-throttle/anti-occlusion flags."""
    ps1 = (_ROOT / "scripts" / "launch_discord_kiosk.ps1").read_text(encoding="utf-8")
    sh = (_ROOT / "scripts" / "launch_discord_kiosk.sh").read_text(encoding="utf-8")
    for flag in _KIOSK_FLAGS:
        assert flag in ps1 and flag in sh, flag
    for text in (ps1, sh):
        assert "kiosk=1" in text and "--app=" in text
        assert "--start-maximized" in text and "--window-size=1920,1080" in text
    # Ubuntu script supports an active DISPLAY and a headless Xvfb fallback
    assert "DISPLAY" in sh and "Xvfb" in sh
    # Windows script auto-detects Edge or Chrome
    assert "msedge.exe" in ps1 and "chrome.exe" in ps1


def test_kiosk_split_layout_css():
    """?kiosk=1 must lock the viewport to the exact 2-column, zero-scroll split grid."""
    css = (_STATIC / "css" / "black-pearl.css").read_text(encoding="utf-8")
    index = (_STATIC / "index.html").read_text(encoding="utf-8")
    # transparent wrappers keep normal (non-kiosk) flow byte-for-byte identical
    assert ".kcol,.kcol-bottom{display:contents}" in css
    # viewport lock: 100vw x 100vh, no scroll
    assert 'html[data-kiosk="1"] body{width:100vw;height:100vh;margin:0;padding:0;overflow:hidden}' in css
    # exact 2-column split: 48fr | 52fr, 8px gap + 8px padding, border-box
    assert "grid-template-columns:minmax(0,48fr) minmax(0,52fr)" in css
    assert "gap:8px;padding:8px;box-sizing:border-box" in css
    # left = 2 rows (44/56), right = 3 rows (46/28/26)
    assert "grid-template-rows:minmax(0,44fr) minmax(0,56fr)" in css
    assert "grid-template-rows:minmax(0,46fr) minmax(0,28fr) minmax(0,26fr)" in css
    # min-*:0 on every grid child so nothing can force a scrollbar / clip
    assert ".kcol>*{min-width:0;min-height:0}" in css
    assert ".kcol-bottom>*{min-width:0;min-height:0}" in css
    # markup carries the split wrappers in order (left before right)
    assert 'class="kcol kcol-left"' in index and 'class="kcol kcol-right"' in index and 'class="kcol-bottom"' in index
    assert index.index("kcol kcol-left") < index.index("kcol kcol-right")


def test_resize_observers_on_all_canvases():
    """Candlestick + radar + boat/ship charts all recalculate on resize/fullscreen."""
    chart = (_STATIC / "js" / "blackPearlChart.js").read_text(encoding="utf-8")
    radar = (_STATIC / "naval_battle_radar.html").read_text(encoding="utf-8")
    boat = (_STATIC / "boat.html").read_text(encoding="utf-8")
    assert "new ResizeObserver" in chart
    assert "ResizeObserver" in radar
    assert "new ResizeObserver" in boat


