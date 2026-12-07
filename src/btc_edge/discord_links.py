"""Secure Telegram<->Discord account linking store.

Binds a Discord user to a Telegram user via a short-lived 6-digit one-time code
so the Discord bot's VIP wallet controls can be securely tied to the SAME wallet
row the Telegram bot already drives. Codes expire after 10 minutes and are
single-use. Pure SQLite (WAL) — no network I/O, never blocks the execution loop.
"""

from __future__ import annotations

import contextlib
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_DISCORD_LINK_DB = "data/discord_links.db"
LINK_CODE_TTL_SEC = 600.0  # 10 minutes

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS discord_links (
        discord_user_id TEXT PRIMARY KEY,
        telegram_user_id INTEGER,
        link_code TEXT NOT NULL,
        expires_at REAL NOT NULL,
        verified_at REAL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_discord_links_code ON discord_links(link_code)",
    "CREATE INDEX IF NOT EXISTS idx_discord_links_telegram ON discord_links(telegram_user_id)",
)


def _now() -> float:
    return time.time()


class DiscordLinkStore:
    """SQLite WAL store for the 6-digit one-time Telegram<->Discord link codes."""

    def __init__(self, path: str | Path = DEFAULT_DISCORD_LINK_DB, now_fn: Any = None) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._now_fn = now_fn if now_fn is not None else _now
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            for statement in _SCHEMA:
                self._conn.execute(statement)
            self._conn.commit()

    def create_link(self, discord_user_id: Any) -> str:
        """Issue a fresh 6-digit one-time code (overwrites any prior)."""
        did = str(discord_user_id).strip()
        code = f"{secrets.randbelow(1_000_000):06d}"
        expires_at = self._now_fn() + LINK_CODE_TTL_SEC
        with self._lock:
            self._conn.execute(
                "INSERT INTO discord_links (discord_user_id, link_code, expires_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(discord_user_id) DO UPDATE SET "
                "link_code=excluded.link_code, expires_at=excluded.expires_at, "
                "verified_at=NULL",
                (did, code, expires_at),
            )
            self._conn.commit()
        return code

    def verify(self, code: str, telegram_user_id: Any) -> str | None:
        """Bind ``code`` to ``telegram_user_id``; returns discord id or ``None``."""
        code = str(code or "").strip()
        try:
            uid = int(telegram_user_id)
        except (TypeError, ValueError):
            return None
        now = self._now_fn()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM discord_links WHERE link_code=?", (code,)
            ).fetchone()
            if row is None:
                return None
            if float(row["expires_at"]) < now:
                return None
            self._conn.execute(
                "UPDATE discord_links SET telegram_user_id=?, link_code='', "
                "verified_at=? WHERE discord_user_id=?",
                (uid, now, row["discord_user_id"]),
            )
            self._conn.commit()
            return str(row["discord_user_id"])

    def get_by_discord(self, discord_user_id: Any) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM discord_links WHERE discord_user_id=?",
                (str(discord_user_id).strip(),),
            ).fetchone()
        return dict(row) if row else None

    def get_by_telegram(self, telegram_user_id: Any) -> dict[str, Any] | None:
        try:
            uid = int(telegram_user_id)
        except (TypeError, ValueError):
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM discord_links WHERE telegram_user_id=?", (uid,)
            ).fetchone()
        return dict(row) if row else None

    def is_verified(self, discord_user_id: Any) -> bool:
        row = self.get_by_discord(discord_user_id)
        return bool(row and row.get("telegram_user_id") and row.get("verified_at"))

    def cleanup_expired(self) -> int:
        now = self._now_fn()
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM discord_links WHERE verified_at IS NULL AND expires_at < ?",
                (now,),
            )
            self._conn.commit()
            return cur.rowcount

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_store: DiscordLinkStore | None = None


def get_link_store(path: str | Path = DEFAULT_DISCORD_LINK_DB) -> DiscordLinkStore:
    global _store
    if _store is None:
        _store = DiscordLinkStore(path)
    return _store


def reset_link_store() -> None:
    global _store
    if _store is not None:
        with contextlib.suppress(Exception):
            _store.close()
    _store = None


__all__ = [
    "DEFAULT_DISCORD_LINK_DB",
    "DiscordLinkStore",
    "LINK_CODE_TTL_SEC",
    "get_link_store",
    "reset_link_store",
]
