"""High-signal macro / news / X + article / YouTube digest ingestion.

Strictly deduplicates by ``source_id``, records source timestamps, and rejects
stale items (``max_age_s``). Real ingestion is ``ingest_digest`` — any upstream
fetcher (RSS, X, YouTube) produces a :class:`Digest` and hands it here; the store
does exactly-once persistence so a re-fetched feed never re-posts.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_DIGEST_DB = "data/anchor15_digests.db"


@dataclass
class Digest:
    source_id: str          # stable upstream id/url — the dedup key
    kind: str               # "macro" | "news" | "x" | "article" | "youtube"
    title: str
    url: str = ""
    source_ts: float = 0.0  # when the SOURCE published it (epoch seconds)
    summary: str = ""
    topics: tuple[str, ...] = ()   # MACRO | ETF | REGULATION | WHALE | EXCHANGE | MINING
    urgency: str = "NORMAL"         # NORMAL | HIGH (HIGH -> CANNONBALL BREAKING)
    source_name: str = ""           # display source (e.g. "CoinDesk")

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "kind": self.kind,
            "title": self.title,
            "url": self.url,
            "source_ts": self.source_ts,
            "summary": self.summary,
            "topics": list(self.topics),
            "urgency": self.urgency,
            "source_name": self.source_name,
        }


def is_stale(source_ts: Any, *, max_age_s: float, now: float | None = None) -> bool:
    """True when ``source_ts`` is missing or older than ``max_age_s``."""
    try:
        ts = float(source_ts)
    except (TypeError, ValueError):
        return True
    if ts <= 0:
        return True
    current = time.time() if now is None else float(now)
    return (current - ts) > float(max_age_s)


_DIGEST_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS anchor_digests (
        source_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        title TEXT NOT NULL,
        url TEXT NOT NULL DEFAULT '',
        source_ts REAL NOT NULL,
        summary TEXT NOT NULL DEFAULT '',
        topics TEXT NOT NULL DEFAULT '[]',
        urgency TEXT NOT NULL DEFAULT 'NORMAL',
        source_name TEXT NOT NULL DEFAULT '',
        first_seen_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_anchor_digests_kind ON anchor_digests(kind, source_ts)",
    "CREATE INDEX IF NOT EXISTS idx_anchor_digests_urgency ON anchor_digests(urgency, source_ts)",
)


class AnchorDigestStore:
    """SQLite store that makes digest ingestion exactly-once per ``source_id``."""

    def __init__(self, path: str | Path = DEFAULT_DIGEST_DB) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            for statement in _DIGEST_SCHEMA:
                self._conn.execute(statement)
            self._conn.commit()

    def seen(self, source_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM anchor_digests WHERE source_id=?", (str(source_id),)
            ).fetchone()
        return row is not None

    def record(self, digest: Digest) -> bool:
        """Persist a digest. Returns ``False`` when ``source_id`` already exists."""

        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO anchor_digests "
                "(source_id, kind, title, url, source_ts, summary, topics, urgency, source_name, first_seen_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    str(digest.source_id),
                    str(digest.kind),
                    str(digest.title),
                    str(digest.url or ""),
                    float(digest.source_ts or 0.0),
                    str(digest.summary or "")[:2000],
                    json.dumps(list(digest.topics or ())),
                    str(digest.urgency or "NORMAL"),
                    str(digest.source_name or "")[:80],
                    time.time(),
                ),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def prune_old_digests(self, max_retention_days: int = 14) -> int:
        """Delete digests older than ``max_retention_days`` so the table never bloats."""
        cutoff = time.time() - float(max_retention_days) * 86400.0
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM anchor_digests WHERE first_seen_at < ?", (cutoff,)
            )
            self._conn.commit()
            return cur.rowcount

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_store: AnchorDigestStore | None = None
_store_lock = threading.RLock()


def get_digest_store() -> AnchorDigestStore:
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = AnchorDigestStore()
    return _store


def reset_digest_store() -> None:
    """Drop the singleton (tests rebuild it against an isolated tmp path)."""
    global _store
    with _store_lock:
        _store = None


def ingest_digest(
    digest: Digest,
    *,
    max_age_s: float,
    store: AnchorDigestStore | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Run the full ingestion pipeline: staleness -> dedup -> persist.

    Returns ``{"accepted": bool, "reason": str, "digest": ...}``. A stale item is
    rejected with ``"stale"``; a duplicate with ``"duplicate"``; a fresh item is
    accepted with ``"new"``.
    """
    if is_stale(digest.source_ts, max_age_s=max_age_s, now=now):
        return {"accepted": False, "reason": "stale", "digest": digest.to_dict()}
    db = store or get_digest_store()
    if not db.record(digest):
        return {"accepted": False, "reason": "duplicate", "digest": digest.to_dict()}
    logger.info("anchor15 digest accepted: [%s] %s", digest.kind, digest.title)
    return {"accepted": True, "reason": "new", "digest": digest.to_dict()}


__all__ = [
    "AnchorDigestStore",
    "Digest",
    "get_digest_store",
    "ingest_digest",
    "is_stale",
]
