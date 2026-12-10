"""HTTP surface of the Dead Reckoning Terminal: auth, read-only, no secrets in assets."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi import FastAPI, Header, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from fixture_builder import build  # noqa: E402

from btc_edge.dead_reckoning import service as svc_mod  # noqa: E402
from btc_edge.dead_reckoning.routes import create_dead_reckoning_router  # noqa: E402

KEY = "test-dashboard-key"
WEB = Path(__file__).resolve().parents[2] / "src" / "btc_edge" / "web"


@pytest.fixture()
def client(tmp_path):
    import time

    fx = tmp_path / "fx.json"
    fx.write_text(json.dumps(build(int(time.time() * 1000))), encoding="utf-8")
    s = svc_mod.TerminalService()
    s.load_fixture(fx)  # DEMO mode: no network tasks are started
    svc_mod.set_service(s)

    def require_auth(x_api_key: str | None = Header(default=None)) -> None:
        if x_api_key != KEY:
            raise HTTPException(401, "Unauthorized")

    app = FastAPI()
    app.include_router(create_dead_reckoning_router(require_auth, lambda: KEY))
    yield TestClient(app)
    svc_mod.set_service(None)


def test_auth_required(client):
    assert client.get("/api/dead-reckoning/snapshot").status_code == 401
    r = client.get("/api/dead-reckoning/snapshot", headers={"X-API-Key": KEY})
    assert r.status_code == 200 and r.json()["mode"] == "DEMO"


def test_endpoints_and_validation(client):
    h = {"X-API-Key": KEY}
    assert (
        client.get("/api/dead-reckoning/candles?source=BRTI&interval=15", headers=h).json()["source"]
        == "BRTI"
    )
    assert client.get("/api/dead-reckoning/candles?interval=7", headers=h).status_code == 400
    assert client.get("/api/dead-reckoning/candles?source=FTX&interval=15", headers=h).status_code == 400
    assert client.get("/api/dead-reckoning/contract-prices?ticker=OTHER-1", headers=h).status_code == 400
    assert len(client.get("/api/dead-reckoning/ledger", headers=h).json()["contracts"]) == 3
    assert client.get("/api/dead-reckoning/lead-lag?basis=receipt", headers=h).status_code == 200


def test_router_is_read_only(client):
    methods = {m for r in client.app.routes for m in getattr(r, "methods", set()) or set()}
    assert methods <= {"GET", "HEAD"}


def test_websocket_requires_key_and_streams_snapshot(client):
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/ws/dead-reckoning?key=wrong") as ws:
        ws.receive_json()
    with client.websocket_connect(f"/ws/dead-reckoning?key={KEY}") as ws:
        ws.send_json({"op": "subscribe", "source": "BRTI", "interval": 15})
        msg = ws.receive_json()
        assert msg["type"] in ("snapshot", "candles", "quotes")


def test_page_served_and_assets_contain_no_credentials(client):
    page = client.get("/terminal")
    assert page.status_code == 200 and "DEAD RECKONING TERMINAL" in page.text
    chart = client.get("/terminal/chart")
    assert chart.status_code == 200 and "ACTIVE KALSHI BTC 15M CONTRACT" in chart.text
    blobs = [page.text] + [
        p.read_text(encoding="utf-8") for p in (WEB / "static" / "js" / "dead-reckoning").glob("*.js")
    ]
    for b in blobs:
        for needle in ("KALSHI_PRIVATE_KEY", "BEGIN PRIVATE KEY", "KALSHI-ACCESS-SIGNATURE", "btcmoney"):
            assert needle not in b
