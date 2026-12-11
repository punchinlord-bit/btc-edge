"""SQLite-backed dedupe store for Discord bridge message ids.

Why this exists
---------------
The passive bridge must accept a signal that is only a few seconds old even if it
was created *before* the listener process started (a quick engine restart during a
15-minute contract must not swallow a live call).  Removing the
``listener_start_epoch`` floor from the age gate achieves that, but it opens the
door to a Firefox tab refresh replaying the same DOM message.

Deduplication therefore has to be **persisted**, not in-memory: the process that
saw the message first may have exited before the refresh.  A tiny SQLite table
keyed on the Discord ``message_id`` gives an idempotent claim that survives
restarts, so a refresh can never double-execute a trade.

The store is deliberately append-only and cheap: one row per claimed id, pruned
by count rather than by time so an id is never resurrected while the table is
still bounded.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

DEFAULT_DB_PATH = "data/kings_picks_audit.db"
DEFAULT_MAX_ROWS = 20_000

TABLE = "bridge_seen_ids"


class SeenIdStore:
    """Persistent, thread-safe claim table for already-handled message ids."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        max_rows: int = DEFAULT_MAX_ROWS,
    ) -> None:
        # CALL-time default (test isolation can redirect ``DEFAULT_DB_PATH``).
        self.path = Path(db_path if db_path is not None else DEFAULT_DB_PATH)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._max_rows = int(max_rows)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {TABLE} (
                message_id TEXT PRIMARY KEY,
                seen_at    REAL NOT NULL
            )
            """
        )
        self._conn.commit()

    # -- read path ------------------------------------------------------------

    def load_all(self) -> set[str]:
        """Return every claimed id so a restart can seed its in-memory set."""
        with self._lock:
            # ``TABLE`` is a module constant, never user input — B608 is a false
            # positive here and every value below is a bound parameter.
            rows = self._conn.execute(
                f"SELECT message_id FROM {TABLE}"  # nosec B608
            ).fetchall()
        return {str(r[0]) for r in rows}

    def __contains__(self, message_id: object) -> bool:
        mid = str(message_id or "")
        if not mid:
            return False
        with self._lock:
            row = self._conn.execute(
                f"SELECT 1 FROM {TABLE} WHERE message_id = ? LIMIT 1",  # nosec B608
                (mid,),
            ).fetchone()
        return row is not None

    # -- write path -----------------------------------------------------------

    def mark(self, message_id: str | None) -> bool:
        """Claim ``message_id``.  True if newly claimed, False if already present."""
        mid = str(message_id or "").strip()
        if not mid:
            return False
        with self._lock:
            try:
                cur = self._conn.execute(
                    f"INSERT INTO {TABLE} (message_id, seen_at) VALUES (?, ?)",  # nosec B608
                    (mid, time.time()),
                )
                self._conn.commit()
                return bool(cur.rowcount)
            except sqlite3.IntegrityError:
                # PRIMARY KEY collision -> this message was already claimed.
                return False
            except sqlite3.Error:
                # A broken store must never block signal delivery; the in-memory
                # set still guards within this process lifetime.
                return True
        # unreachable

    def prune(self) -> int:
        """Trim the oldest rows once the table exceeds ``max_rows``."""
        with self._lock:
            count = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM {TABLE}"  # nosec B608
                ).fetchone()[0]
            )
            if count <= self._max_rows:
                return 0
            excess = count - self._max_rows
            self._conn.execute(
                f"""
                DELETE FROM {TABLE} WHERE message_id IN (
                    SELECT message_id FROM {TABLE} ORDER BY seen_at ASC LIMIT ?
                )
                """,  # nosec B608
                (excess,),
            )
            self._conn.commit()
        return excess

    def close(self) -> None:
        with self._lock:
            self._conn.close()
