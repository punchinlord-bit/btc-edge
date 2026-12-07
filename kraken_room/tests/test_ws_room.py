"""WebSocket room integration tests (chat, polls, rate-limit, admin controls)."""

from __future__ import annotations

import urllib.parse

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from conftest import TEST_BOT_TOKEN, sign_init_data


def make_app(tmp_path, *, dev_bypass=True, admin_ids="8462870321"):
    from app.config import KrakenSettings
    from app.main import create_app

    db_path = str(tmp_path / "kraken.db")
    settings = KrakenSettings(
        kraken_db_path=db_path,
        telegram_bot_token=TEST_BOT_TOKEN,
        kraken_admin_ids=admin_ids,
        dev_bypass_auth=dev_bypass,
        whep_public_url="https://example.com/kraken-rtc/live/whep",
        whip_publish_token="super-secret-publish-token",
    )
    return create_app(db_path=db_path, settings=settings)


def ws_url(init_data: str = "") -> str:
    if not init_data:
        return "/ws/room"
    return f"/ws/room?init_data={urllib.parse.quote(init_data)}"


def recv_until(ws, expected_type: str, max_iters: int = 50):
    for _ in range(max_iters):
        msg = ws.receive_json()
        if msg.get("type") == expected_type:
            return msg
    raise AssertionError(f"never received {expected_type}")


def test_health_and_config(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        h = client.get("/api/health")
        assert h.status_code == 200
        body = h.json()
        assert body["status"] == "ok"
        assert body["service"] == "kraken"
        assert "viewers" in body

        c = client.get("/api/config")
        assert c.status_code == 200
        cfg = c.json()
        assert cfg["whep_url"] == "https://example.com/kraken-rtc/live/whep"
        # Secrets must never leak.
        assert "super-secret-publish-token" not in c.text
        assert TEST_BOT_TOKEN not in c.text


def test_invalid_auth_closes_4001(tmp_path):
    app = make_app(tmp_path, dev_bypass=False)
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect(ws_url("bad=init")) as ws:
                ws.receive_json()
        assert exc.value.code == 4001


def test_chat_flow(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        with client.websocket_connect(ws_url()) as ws:
            init = recv_until(ws, "init_state")
            assert init["is_admin"] is False
            assert init["messages"] == []

            ws.send_json({"type": "chat", "body": "<b>hello</b> <script>x</script>"})
            msg = recv_until(ws, "chat_message")
            # XSS sanitized: tags stripped + escaped.
            assert msg["body"] == "hello x"
            assert msg["is_admin"] is False


def test_admin_prediction_lifecycle(tmp_path):
    app = make_app(tmp_path)
    admin_init = sign_init_data(TEST_BOT_TOKEN, user_id=8462870321, username="host", first_name="Host")
    with TestClient(app) as client:
        with client.websocket_connect(ws_url(admin_init)) as ws:
            init = recv_until(ws, "init_state")
            assert init["is_admin"] is True

            # Create a round.
            ws.send_json({"type": "admin_create_prediction", "title": "BTC 15m", "asset": "BTC"})
            upd = recv_until(ws, "prediction_update")
            pid = upd["prediction"]["id"]
            assert upd["prediction"]["status"] == "OPEN"
            assert upd["prediction"]["up_count"] == 0
            assert upd["prediction"]["down_count"] == 0

            # Vote on it (admin can also vote).
            ws.send_json({"type": "vote", "prediction_id": pid, "side": "UP"})
            upd2 = recv_until(ws, "prediction_update")
            assert upd2["prediction"]["up_count"] == 1
            assert upd2["prediction"]["down_count"] == 0

            # Lock.
            ws.send_json({"type": "admin_lock_prediction", "prediction_id": pid})
            upd3 = recv_until(ws, "prediction_update")
            assert upd3["prediction"]["status"] == "LOCKED"

            # Settle.
            ws.send_json({"type": "admin_settle_prediction", "prediction_id": pid, "winning_side": "UP"})
            settled = recv_until(ws, "prediction_settled")
            assert settled["prediction_id"] == pid
            assert settled["winning_side"] == "UP"


def test_non_admin_cannot_create_prediction(tmp_path):
    app = make_app(tmp_path)
    admin_init = sign_init_data(TEST_BOT_TOKEN, user_id=8462870321, username="host", first_name="Host")
    with TestClient(app) as client:
        # Non-admin (dev bypass) tries an admin event — silently ignored.
        with client.websocket_connect(ws_url()) as non_admin:
            recv_until(non_admin, "init_state")
            non_admin.send_json({"type": "admin_create_prediction", "title": "HACK", "asset": "BTC"})
        # A fresh admin sees NO active prediction (the attempt was rejected).
        with client.websocket_connect(ws_url(admin_init)) as admin:
            init = recv_until(admin, "init_state")
            assert init["prediction"] is None


def test_rate_limit_unit():
    from app.ws_manager import Connection, ConnectionManager

    mgr = ConnectionManager()
    conn = Connection(ws=None, user_id="u1", username="a", is_admin=False)
    now = 1000.0
    assert mgr.rate_limit_ok(conn, now) is True
    assert mgr.rate_limit_ok(conn, now + 0.5) is False  # within 1.5s
    assert mgr.rate_limit_ok(conn, now + 2.0) is True  # after 1.5s
