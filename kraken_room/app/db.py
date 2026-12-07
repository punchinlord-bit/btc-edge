"""Async SQLite persistence for Kraken (WAL mode).

Uses ``aiosqlite`` with ``journal_mode=WAL`` + ``synchronous=NORMAL`` for
concurrent read/write safety under the FastAPI event loop. Every method is
async and best-effort-idempotent; no placeholder or mock paths.
"""

from __future__ import annotations

import time
from typing import Any

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    is_admin INTEGER NOT NULL DEFAULT 0,
    body TEXT NOT NULL,
    created_at REAL NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS predictions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    asset TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN',
    winning_side TEXT,
    created_at REAL NOT NULL,
    closed_at REAL
);
CREATE TABLE IF NOT EXISTS prediction_votes (
    prediction_id INTEGER NOT NULL,
    user_id TEXT NOT NULL,
    side TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (prediction_id, user_id)
);
CREATE TABLE IF NOT EXISTS muted_users (
    user_id TEXT PRIMARY KEY,
    muted_until REAL NOT NULL
);
"""


class KrakenDB:
    """Async SQLite store for chat, prediction rounds, votes, and mutes."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None

    async def init(self) -> None:
        import os

        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA synchronous=NORMAL")
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def _c(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("KrakenDB is not initialized")
        return self._conn

    # -- messages -------------------------------------------------------------
    async def add_message(self, user_id: str, username: str, is_admin: bool, body: str) -> dict[str, Any]:
        conn = await self._c()
        created_at = time.time()
        cur = await conn.execute(
            "INSERT INTO messages (user_id, username, is_admin, body, created_at) "
            "VALUES (?,?,?,?,?)",
            (user_id, username, 1 if is_admin else 0, body, created_at),
        )
        await conn.commit()
        return {
            "id": cur.lastrowid, "user_id": user_id, "username": username,
            "is_admin": bool(is_admin), "body": body, "created_at": created_at,
        }

    async def get_recent_messages(self, limit: int = 50) -> list[dict[str, Any]]:
        conn = await self._c()
        cur = await conn.execute(
            "SELECT id, user_id, username, is_admin, body, created_at, deleted "
            "FROM messages WHERE deleted = 0 ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        rows = await cur.fetchall()
        return [
            {"id": r["id"], "user_id": r["user_id"], "username": r["username"],
             "is_admin": bool(r["is_admin"]), "body": r["body"], "created_at": r["created_at"]}
            for r in reversed(rows)
        ]

    async def soft_delete_message(self, message_id: int) -> bool:
        conn = await self._c()
        cur = await conn.execute("UPDATE messages SET deleted = 1 WHERE id = ?", (message_id,))
        await conn.commit()
        return cur.rowcount > 0

    # -- predictions ----------------------------------------------------------
    async def create_prediction(self, title: str, asset: str) -> dict[str, Any]:
        conn = await self._c()
        created_at = time.time()
        cur = await conn.execute(
            "INSERT INTO predictions (title, asset, status, created_at) VALUES (?,?,?,?)",
            (title, asset, "OPEN", created_at),
        )
        await conn.commit()
        return {"id": cur.lastrowid, "title": title, "asset": asset, "status": "OPEN",
                "winning_side": None, "created_at": created_at, "closed_at": None}

    async def get_prediction(self, prediction_id: int) -> dict[str, Any] | None:
        conn = await self._c()
        cur = await conn.execute(
            "SELECT id, title, asset, status, winning_side, created_at, closed_at "
            "FROM predictions WHERE id = ?",
            (prediction_id,),
        )
        r = await cur.fetchone()
        if r is None:
            return None
        return {"id": r["id"], "title": r["title"], "asset": r["asset"], "status": r["status"],
                "winning_side": r["winning_side"], "created_at": r["created_at"],
                "closed_at": r["closed_at"]}

    async def get_active_prediction(self) -> dict[str, Any] | None:
        conn = await self._c()
        cur = await conn.execute(
            "SELECT id, title, asset, status, winning_side, created_at, closed_at "
            "FROM predictions WHERE status IN ('OPEN','LOCKED') ORDER BY id DESC LIMIT 1",
        )
        r = await cur.fetchone()
        if r is None:
            return None
        return {"id": r["id"], "title": r["title"], "asset": r["asset"], "status": r["status"],
                "winning_side": r["winning_side"], "created_at": r["created_at"],
                "closed_at": r["closed_at"]}

    async def set_prediction_status(self, prediction_id: int, status: str, winning_side: str | None = None) -> bool:
        conn = await self._c()
        if status == "SETTLED":
            cur = await conn.execute(
                "UPDATE predictions SET status=?, winning_side=?, closed_at=? WHERE id=?",
                (status, winning_side, time.time(), prediction_id),
            )
        else:
            cur = await conn.execute(
                "UPDATE predictions SET status=?, winning_side=? WHERE id=?",
                (status, winning_side, prediction_id),
            )
        await conn.commit()
        return cur.rowcount > 0

    async def close_active_predictions(self) -> int:
        """Lock any OPEN rounds (used when a new round is created)."""
        conn = await self._c()
        cur = await conn.execute("UPDATE predictions SET status='LOCKED' WHERE status='OPEN'")
        await conn.commit()
        return cur.rowcount

    # -- votes ----------------------------------------------------------------
    async def upsert_vote(self, prediction_id: int, user_id: str, side: str) -> None:
        conn = await self._c()
        await conn.execute(
            "INSERT INTO prediction_votes (prediction_id, user_id, side, created_at) "
            "VALUES (?,?,?,?) ON CONFLICT(prediction_id, user_id) "
            "DO UPDATE SET side=excluded.side, created_at=excluded.created_at",
            (prediction_id, user_id, side, time.time()),
        )
        await conn.commit()

    async def get_vote(self, prediction_id: int, user_id: str) -> str | None:
        conn = await self._c()
        cur = await conn.execute(
            "SELECT side FROM prediction_votes WHERE prediction_id=? AND user_id=?",
            (prediction_id, user_id),
        )
        r = await cur.fetchone()
        return r["side"] if r else None

    async def get_vote_counts(self, prediction_id: int) -> dict[str, int]:
        conn = await self._c()
        cur = await conn.execute(
            "SELECT side, COUNT(*) AS n FROM prediction_votes WHERE prediction_id=? GROUP BY side",
            (prediction_id,),
        )
        rows = await cur.fetchall()
        counts = {"UP": 0, "DOWN": 0}
        for r in rows:
            counts[r["side"]] = r["n"]
        return counts

    # -- mutes ----------------------------------------------------------------
    async def mute_user(self, user_id: str, muted_until: float) -> None:
        conn = await self._c()
        await conn.execute(
            "INSERT INTO muted_users (user_id, muted_until) VALUES (?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET muted_until=excluded.muted_until",
            (user_id, muted_until),
        )
        await conn.commit()

    async def is_muted(self, user_id: str, now: float) -> bool:
        conn = await self._c()
        cur = await conn.execute("SELECT muted_until FROM muted_users WHERE user_id=?", (user_id,))
        r = await cur.fetchone()
        if r is None:
            return False
        return float(r["muted_until"]) > now


__all__ = ["KrakenDB"]

