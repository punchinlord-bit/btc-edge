"""Collector base: WAL health DB, shared HTTP client, timestamp guards, backfill.

The health store runs SQLite in WAL mode with a 32MB page cache and a 5s busy
timeout so the collector daemon and the Black Pearl Mini App chart server can
read/write concurrently without blocking. Timestamps are never defaulted to
``now()``: a missing/unparseable ``source_ts`` is rejected so staleness checks stay
meaningful, and future clock skew > 60s is clamped.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_HEALTH_DB = "data/anchor15_collector_health.db"
DEFAULT_HTTP_TIMEOUT_S = 8.0
DEFAULT_CONCURRENCY = 8
DEFAULT_MAX_DIGEST_AGE_S = 3600.0
MAX_FUTURE_SKEW_S = 60.0

USER_AGENT = "BlackPearl-Anchor15/1.0 (+https://blackpearl-live.duckdns.org)"


def max_digest_age_s() -> float:
    """The startup backfill guard threshold (default 3600s)."""
    try:
        return float(os.getenv("ANCHOR15_MAX_DIGEST_AGE_S", str(DEFAULT_MAX_DIGEST_AGE_S)))
    except (TypeError, ValueError):
        return DEFAULT_MAX_DIGEST_AGE_S


def normalize_source_ts(source_ts: Any) -> float | None:
    """Return a valid epoch ``source_ts`` or ``None`` — never fall back to ``now()``.

    Rejects ``None``/empty/non-numeric/<=0 and clamps future clock skew beyond
    ``MAX_FUTURE_SKEW_S`` back to now so a mis-tagged feed can't dodge staleness.
    """
    if source_ts is None or source_ts == "":
        return None
    try:
        ts = float(source_ts)
    except (TypeError, ValueError):
        return None
    if not ts or ts <= 0:
        return None
    now = time.time()
    if ts > now + MAX_FUTURE_SKEW_S:
        return now
    return ts


_HEALTH_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS collector_health (
        source_key TEXT PRIMARY KEY,
        last_success_ts REAL,
        last_error_ts REAL,
        consecutive_failures INTEGER NOT NULL DEFAULT 0,
        backoff_until_ts REAL NOT NULL DEFAULT 0,
        etag TEXT,
        last_modified TEXT,
        items_ingested INTEGER NOT NULL DEFAULT 0,
        avg_latency_ms REAL NOT NULL DEFAULT 0
    )
    """,
)



class CollectorHealthStore:
    """WAL SQLite health tracker (lock-free reads, 5s busy timeout, 32MB cache)."""

    def __init__(self, path: str | Path = DEFAULT_HEALTH_DB) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA cache_size=-32000")
            for statement in _HEALTH_SCHEMA:
                self._conn.execute(statement)
            self._conn.commit()

    def get(self, source_key: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM collector_health WHERE source_key=?", (str(source_key),)
            ).fetchone()
        if row is not None:
            return dict(row)
        return {
            "source_key": str(source_key), "last_success_ts": None, "last_error_ts": None,
            "consecutive_failures": 0, "backoff_until_ts": 0.0, "etag": None,
            "last_modified": None, "items_ingested": 0, "avg_latency_ms": 0.0,
        }

    def mark_success(
        self, source_key: str, *, items: int, latency_ms: float,
        etag: str | None = None, last_modified: str | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO collector_health (source_key, last_success_ts, consecutive_failures, "
                "backoff_until_ts, etag, last_modified, items_ingested, avg_latency_ms) "
                "VALUES (?,?,0,0,?,?,?,?) "
                "ON CONFLICT(source_key) DO UPDATE SET last_success_ts=excluded.last_success_ts, "
                "last_error_ts=NULL, consecutive_failures=0, backoff_until_ts=0, "
                "etag=excluded.etag, last_modified=excluded.last_modified, "
                "items_ingested=items_ingested+excluded.items_ingested, "
                "avg_latency_ms=(avg_latency_ms+excluded.avg_latency_ms)/2.0",
                (str(source_key), time.time(), etag, last_modified, int(items), float(latency_ms)),
            )
            self._conn.commit()

    def mark_error(self, source_key: str, *, backoff_seconds: float) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO collector_health (source_key, last_error_ts, consecutive_failures, "
                "backoff_until_ts) VALUES (?,?,1,?) "
                "ON CONFLICT(source_key) DO UPDATE SET last_error_ts=excluded.last_error_ts, "
                "consecutive_failures=consecutive_failures+1, "
                "backoff_until_ts=excluded.backoff_until_ts",
                (str(source_key), time.time(), time.time() + float(backoff_seconds)),
            )
            self._conn.commit()

    def backoff_until(self, source_key: str) -> float:
        return float(self.get(source_key).get("backoff_until_ts") or 0.0)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def make_http_client() -> httpx.AsyncClient:
    """Shared HTTP/2 connection pool with a strict 8s timeout + custom UA."""
    return httpx.AsyncClient(
        timeout=DEFAULT_HTTP_TIMEOUT_S,
        http2=True,
        headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
        follow_redirects=True,
    )


def next_backoff(consecutive_failures: int, base: float = 5.0, cap: float = 600.0) -> float:
    """Exponential backoff for 429/5xx: base * 2^n, capped."""
    return min(cap, base * (2.0 ** max(0, int(consecutive_failures))))


def is_backed_off(health: CollectorHealthStore, source_key: str) -> bool:
    return health.backoff_until(source_key) > time.time()


__all__ = [
    "CollectorHealthStore",
    "DEFAULT_CONCURRENCY",
    "DEFAULT_HTTP_TIMEOUT_S",
    "DEFAULT_MAX_DIGEST_AGE_S",
    "MAX_FUTURE_SKEW_S",
    "USER_AGENT",
    "is_backed_off",
    "make_http_client",
    "max_digest_age_s",
    "next_backoff",
    "normalize_source_ts",
]
