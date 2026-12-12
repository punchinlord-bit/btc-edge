"""Persisted pre-edge entry-filter drop counters.

The post-burn-in audit found ``edge-diag ... ticks=0`` on all 20,585 lines and
the calibrated gate logging 0 rejects in 24h: BUY candidates were dying earlier,
inside ``TradingLoop._filter_entries`` (swarm quorum, stale book, BTC lead-lag,
unified entry guard, time-decay, warmup, chase / longshot guards), and only some
of those drops were visible (in-memory ``_gate_rejects`` or free-text INFO lines).

This module keeps an in-memory ``(venue, side, reason) -> n`` counter and flushes
it once a minute into ``entry_filter_drops(hour_ts, venue, side, reason, n)`` so
the funnel can be rebuilt from disk. Writes are best-effort (never raise) and are
DISABLED under ``TESTING=1`` for the default production path.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = "data/entry_filter_drops.db"
FLUSH_EVERY_S = 60.0

_NUM_RE = re.compile(r"[-+]?\d+(?:\.\d+)?%?")


def normalize_reason(reason: Any) -> str:
    """Collapse numbers so ``conviction 52% < 55%`` and ``53% < 55%`` share a key."""
    return _NUM_RE.sub("#", str(reason or "unknown")).strip()[:80] or "unknown"


class FilterDropLedger:
    def __init__(self, path: str | Path | None = None, *, flush_every_s: float = FLUSH_EVERY_S) -> None:
        env_path = os.getenv("BTC_EDGE_FILTER_DROPS_DB")
        self._explicit = path is not None or bool(env_path)
        self.path = Path(path or env_path or DEFAULT_DB_PATH)
        self.flush_every_s = float(flush_every_s)
        self._pending: Counter[tuple[str, str, str]] = Counter()
        self._recent: Counter[tuple[str, str]] = Counter()  # (venue, reason) since last diag
        self._lock = threading.Lock()
        self._last_flush = time.time()

    @property
    def enabled(self) -> bool:
        return self._explicit or os.getenv("TESTING") != "1"

    def add(self, venue: Any, side: Any, reason: Any) -> None:
        key = (str(venue or ""), str(side or ""), normalize_reason(reason))
        with self._lock:
            self._pending[key] += 1
            self._recent[(key[0], key[2])] += 1

    def take_recent(self, venue: str, top: int = 4) -> str:
        """``reason:n,...`` drops for ``venue`` since the last call (for edge-diag)."""
        with self._lock:
            items = [(r, n) for (v, r), n in self._recent.items() if v == venue]
            for r, _ in items:
                self._recent.pop((venue, r), None)
        items.sort(key=lambda x: -x[1])
        return ",".join(f"{r}:{n}" for r, n in items[:top]) or "none"

    def maybe_flush(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        if now - self._last_flush < self.flush_every_s:
            return
        self.flush(now)

    def flush(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        self._last_flush = now
        with self._lock:
            batch, self._pending = self._pending, Counter()
        if not batch or not self.enabled:
            return 0
        hour = int(now // 3600 * 3600)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(str(self.path), timeout=5)
            try:
                con.execute(
                    "CREATE TABLE IF NOT EXISTS entry_filter_drops (hour_ts INTEGER NOT NULL, "
                    "venue TEXT NOT NULL, side TEXT NOT NULL, reason TEXT NOT NULL, "
                    "n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (hour_ts, venue, side, reason))"
                )
                con.executemany(
                    "INSERT INTO entry_filter_drops (hour_ts, venue, side, reason, n) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(hour_ts, venue, side, reason) DO UPDATE SET n = n + excluded.n",
                    [(hour, v, s, r, n) for (v, s, r), n in batch.items()],
                )
                con.commit()
            finally:
                con.close()
        except Exception as exc:  # noqa: BLE001 - telemetry must never break trading
            logger.debug("filter-drop flush failed: %s", exc)
            return 0
        return sum(batch.values())


__all__ = ["FilterDropLedger", "normalize_reason"]
