"""Kraken FastAPI app — REST endpoints, WebSocket room, and Mini App static hosting."""

from __future__ import annotations

import asyncio
import contextlib
import html
import re
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles

from .auth import build_mock_user, verify_init_data
from .config import KrakenSettings, get_settings
from .db import KrakenDB
from .ws_manager import Connection, ConnectionManager, MAX_CHAT_LEN

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"

_TAG_RE = re.compile(r"<[^>]*>")


def sanitize(body: str) -> str:
    """Strip HTML tags and escape entities to prevent XSS, then truncate."""
    body = _TAG_RE.sub("", body)
    body = html.escape(body)
    return body.strip()[:MAX_CHAT_LEN]


async def _prediction_payload(db: KrakenDB, prediction_id: int, user_id: str | None = None) -> dict[str, Any] | None:
    pred = await db.get_prediction(prediction_id)
    if pred is None:
        return None
    counts = await db.get_vote_counts(prediction_id)
    total = counts["UP"] + counts["DOWN"]
    my_vote = await db.get_vote(prediction_id, user_id) if user_id else None
    return {
        **pred,
        "up_count": counts["UP"],
        "down_count": counts["DOWN"],
        "up_pct": round(counts["UP"] / total * 100, 1) if total else 0.0,
        "down_pct": round(counts["DOWN"] / total * 100, 1) if total else 0.0,
        "my_vote": my_vote,
    }


async def broadcast_prediction(db: KrakenDB, manager: ConnectionManager, prediction_id: int) -> None:
    payload = await _prediction_payload(db, prediction_id)
    if payload is not None:
        await manager.broadcast({"type": "prediction_update", "prediction": payload})


def create_app(db_path: str | None = None, settings: KrakenSettings | None = None) -> FastAPI:
    cfg = settings or get_settings()
    db = KrakenDB(db_path or cfg.kraken_db_path)
    manager = ConnectionManager()
    heartbeat_task: asyncio.Task | None = None

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal heartbeat_task
        await db.init()
        heartbeat_task = asyncio.create_task(manager.heartbeat())
        try:
            yield
        finally:
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat_task
            await db.close()

    app = FastAPI(title="Kraken", lifespan=lifespan)
    app.state.db = db
    app.state.manager = manager
    app.state.settings = cfg

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "service": "kraken", "viewers": manager.viewer_count}

    @app.get("/api/config")
    async def public_config() -> dict[str, Any]:
        # Public viewer config only — NEVER expose WHIP_PUBLISH_TOKEN or the bot token.
        return {"whep_url": cfg.whep_public_url}

    @app.websocket("/ws/room")
    async def ws_room(ws: WebSocket, init_data: str = "") -> None:
        user = verify_init_data(init_data, cfg.telegram_bot_token, cfg.admin_ids)
        if user is None:
            if cfg.dev_bypass_auth:
                user = build_mock_user(is_admin=False)
            else:
                await ws.close(code=4001)
                return

        await ws.accept()
        conn = Connection(ws, user.id, user.username, user.is_admin)
        await manager.connect(conn)

        try:
            messages = await db.get_recent_messages(50)
            active = await db.get_active_prediction()
            prediction = None
            if active is not None:
                prediction = await _prediction_payload(db, active["id"], user.id)
            await ws.send_json({
                "type": "init_state",
                "messages": messages,
                "prediction": prediction,
                "viewer_count": manager.viewer_count,
                "is_admin": conn.is_admin,
                "user_id": user.id,
            })
        except Exception:  # noqa: BLE001 - never crash the handshake on init_state
            await ws.send_json({"type": "init_state", "messages": [],
                                "prediction": None, "viewer_count": manager.viewer_count,
                                "is_admin": conn.is_admin, "user_id": user.id})

        await manager.broadcast({"type": "viewer_count", "viewers": manager.viewer_count})

        try:
            while True:
                try:
                    msg = await ws.receive_json()
                except (ValueError, TypeError):
                    continue
                await _handle_event(conn, msg, db, manager)
        except WebSocketDisconnect:
            pass
        finally:
            manager.disconnect(conn)
            await manager.broadcast({"type": "viewer_count", "viewers": manager.viewer_count})

    async def _handle_event(conn: Connection, msg: dict[str, Any], db: KrakenDB, mgr: ConnectionManager) -> None:
        etype = msg.get("type")
        now = time.time()

        if etype == "chat":
            body = sanitize(str(msg.get("body", "")))
            if not body:
                return
            if await db.is_muted(conn.user_id, now):
                return
            if not mgr.rate_limit_ok(conn, now):
                return
            record = await db.add_message(conn.user_id, conn.username, conn.is_admin, body)
            await mgr.broadcast({"type": "chat_message", **record})

        elif etype == "vote":
            pid = msg.get("prediction_id")
            side = msg.get("side")
            if not isinstance(pid, int) or side not in ("UP", "DOWN"):
                return
            pred = await db.get_prediction(pid)
            if pred is None or pred["status"] != "OPEN":
                return
            await db.upsert_vote(pid, conn.user_id, side)
            await broadcast_prediction(db, mgr, pid)

        elif etype == "admin_create_prediction":
            if not conn.is_admin:
                return
            await db.close_active_predictions()
            title = str(msg.get("title") or "Prediction")[:80]
            asset = str(msg.get("asset") or "BTC")[:16]
            pred = await db.create_prediction(title, asset)
            await broadcast_prediction(db, mgr, pred["id"])

        elif etype == "admin_lock_prediction":
            if not conn.is_admin:
                return
            pid = msg.get("prediction_id")
            if isinstance(pid, int):
                await db.set_prediction_status(pid, "LOCKED")
                await broadcast_prediction(db, mgr, pid)

        elif etype == "admin_settle_prediction":
            if not conn.is_admin:
                return
            pid = msg.get("prediction_id")
            side = msg.get("winning_side")
            if isinstance(pid, int) and side in ("UP", "DOWN"):
                await db.set_prediction_status(pid, "SETTLED", side)
                await mgr.broadcast({"type": "prediction_settled", "prediction_id": pid, "winning_side": side})

        elif etype == "admin_delete_msg":
            if not conn.is_admin:
                return
            mid = msg.get("message_id")
            if isinstance(mid, int) and await db.soft_delete_message(mid):
                await mgr.broadcast({"type": "message_deleted", "id": mid})

        elif etype == "admin_mute_user":
            if not conn.is_admin:
                return
            uid = str(msg.get("user_id") or "")
            minutes = int(msg.get("minutes") or 10)
            if uid and minutes > 0:
                await db.mute_user(uid, now + minutes * 60)

        elif etype == "pong":
            pass  # heartbeat keep-alive

    # Static Mini App hosting (registered last so API/WS routes win).
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")

    return app


app = create_app()

__all__ = ["app", "create_app", "sanitize"]

