"""SQLite (WAL-mode) persistence for the Whale Watch intelligence engine.

Manages the ``whale_watch.db`` store with the following tables:

* ``whales``           — discovered high-PnL trader profiles.
* ``comments``         — comment-thread content scraped from KXBTC15M markets.
* ``signals_feed``     — normalized YES/NO signals attributable to whales.
* ``whale_settlements``  — settlement history used by the arbiter kill-switch.
* ``whale_quarantine``   — per-whale quarantine state (weight forced to zero).
* ``shadow_settlements`` — theoretical PnL logged in SHADOW arbiter mode.

WAL journal mode is enabled on every connection for concurrent read/write
safety; timestamps are stored as unix epoch seconds (float) for timezone-free
arithmetic, matching the parent ``btc_edge`` codebase conventions.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = "whale_watch.db"

# Reputation score saturation points (used for log-scaling).
_REPUTATION_PNL_SATURATION = 100_000.0
_REPUTATION_VOLUME_SATURATION = 1_000_000.0


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _log_component(value: float, saturation: float) -> float:
    """Log-scaled component in [0, 1] that saturates at ``saturation``."""
    if value <= 0.0:
        return 0.0
    return _clamp(math.log1p(value) / math.log1p(saturation), 0.0, 1.0)


def normalize_win_rate(value: float) -> float:
    """Normalize a win rate to a fraction in [0, 1].

    Accepts either a fraction (``0.72``) or a percentage (``72.0``): any value
    greater than 1.0 is assumed to be expressed in percent and divided by 100.
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    if v > 1.0:
        v /= 100.0
    return _clamp(v, 0.0, 1.0)


def compute_reputation_score(
    net_pnl: float,
    win_rate: float,
    volume: float,
    is_membership_seller: bool,
) -> float:
    """Composite 0..100 reputation score for a whale.

    Weighting: 50% PnL, 30% win rate, 20% volume (each log-scaled and saturating),
    with a 30% haircut applied to profiles flagged as membership sellers (their
    displayed PnL is a marketing asset, not necessarily a trading edge).
    """
    pnl_term = _log_component(max(float(net_pnl), 0.0), _REPUTATION_PNL_SATURATION)
    wr_term = normalize_win_rate(float(win_rate))
    vol_term = _log_component(max(float(volume), 0.0), _REPUTATION_VOLUME_SATURATION)
    base = 0.5 * pnl_term + 0.3 * wr_term + 0.2 * vol_term
    if is_membership_seller:
        base *= 0.7
    return round(_clamp(base, 0.0, 1.0) * 100.0, 2)


def _now() -> float:
    return time.time()


@dataclass(slots=True)
class WhaleRecord:
    """A discovered high-PnL trader profile."""

    user_id: str
    username: str = ""
    display_name: str = ""
    net_pnl: float = 0.0
    win_rate: float = 0.0
    volume: float = 0.0
    bio: str = ""
    external_links: dict[str, Any] = field(default_factory=dict)
    signal_channels: dict[str, Any] = field(default_factory=dict)
    is_membership_seller: bool = False
    reputation_score: float = 0.0
    first_seen: float = field(default_factory=_now)
    last_updated: float = field(default_factory=_now)

    def __post_init__(self) -> None:
        self.user_id = str(self.user_id)


@dataclass(slots=True)
class CommentRecord:
    """A scraped comment from a KXBTC15M market thread."""

    market_ticker: str
    user_id: str
    comment_text: str
    comment_id: str = ""
    contract_direction: str = "NONE"  # YES | NO | NONE
    timestamp: float = field(default_factory=_now)
    scraped_at: float = field(default_factory=_now)

    def __post_init__(self) -> None:
        self.market_ticker = str(self.market_ticker or "")
        self.user_id = str(self.user_id or "")
        self.contract_direction = (self.contract_direction or "NONE").upper()
        if not self.comment_id:
            self.comment_id = make_comment_id(
                self.market_ticker, self.user_id, self.comment_text, self.timestamp
            )


@dataclass(slots=True)
class SignalRecord:
    """A normalized YES/NO signal attributable to a whale."""

    user_id: str
    market_ticker: str
    side: str  # YES | NO
    confidence: float = 0.0
    timestamp: float = field(default_factory=_now)
    channel_source: str = "scraper"
    signal_id: int = 0  # assigned by the DB on insert

    def __post_init__(self) -> None:
        self.market_ticker = str(self.market_ticker or "")
        self.side = (self.side or "NONE").upper()
        self.confidence = _clamp(float(self.confidence or 0.0), 0.0, 1.0)


@dataclass(slots=True)
class SettlementRecord:
    """One settled outcome for a tracked whale (kill-switch input)."""

    user_id: str
    ticker: str
    won: bool
    pnl: float = 0.0
    settled_at: float = field(default_factory=_now)


def make_comment_id(market_ticker: str, user_id: str, text: str, timestamp: float) -> str:
    """Deterministic comment id so re-scraping is idempotent."""
    raw = f"{market_ticker}|{user_id}|{timestamp}|{text}".encode()
    return hashlib.sha1(raw).hexdigest()[:24]

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS whales (
    user_id              TEXT PRIMARY KEY,
    username             TEXT NOT NULL DEFAULT '',
    display_name         TEXT NOT NULL DEFAULT '',
    net_pnl              REAL NOT NULL DEFAULT 0.0,
    win_rate             REAL NOT NULL DEFAULT 0.0,
    volume               REAL NOT NULL DEFAULT 0.0,
    bio                  TEXT NOT NULL DEFAULT '',
    external_links       TEXT NOT NULL DEFAULT '{}',
    signal_channels      TEXT NOT NULL DEFAULT '{}',
    is_membership_seller INTEGER NOT NULL DEFAULT 0,
    reputation_score     REAL NOT NULL DEFAULT 0.0,
    first_seen           REAL NOT NULL DEFAULT 0.0,
    last_updated         REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS comments (
    comment_id         TEXT PRIMARY KEY,
    market_ticker      TEXT NOT NULL,
    user_id            TEXT NOT NULL,
    contract_direction TEXT NOT NULL DEFAULT 'NONE',
    comment_text       TEXT NOT NULL DEFAULT '',
    timestamp          REAL NOT NULL DEFAULT 0.0,
    scraped_at         REAL NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS ix_comments_ticker ON comments (market_ticker);
CREATE INDEX IF NOT EXISTS ix_comments_user ON comments (user_id);

CREATE TABLE IF NOT EXISTS signals_feed (
    signal_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        TEXT NOT NULL,
    market_ticker  TEXT NOT NULL,
    side           TEXT NOT NULL DEFAULT 'NONE',
    confidence     REAL NOT NULL DEFAULT 0.0,
    timestamp      REAL NOT NULL DEFAULT 0.0,
    channel_source TEXT NOT NULL DEFAULT 'scraper'
);
CREATE INDEX IF NOT EXISTS ix_signals_ticker ON signals_feed (market_ticker);
CREATE INDEX IF NOT EXISTS ix_signals_user ON signals_feed (user_id);

CREATE TABLE IF NOT EXISTS whale_settlements (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    TEXT NOT NULL,
    ticker     TEXT NOT NULL,
    won        INTEGER NOT NULL DEFAULT 0,
    pnl        REAL NOT NULL DEFAULT 0.0,
    settled_at REAL NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS ix_settlements_user ON whale_settlements (user_id);

CREATE TABLE IF NOT EXISTS whale_quarantine (
    user_id             TEXT PRIMARY KEY,
    quarantined         INTEGER NOT NULL DEFAULT 0,
    reason              TEXT NOT NULL DEFAULT '',
    consecutive_losses  INTEGER NOT NULL DEFAULT 0,
    recent_pnl          REAL NOT NULL DEFAULT 0.0,
    updated_at          REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS shadow_settlements (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker       TEXT NOT NULL,
    side         TEXT NOT NULL,
    entry_price  REAL NOT NULL DEFAULT 0.0,
    contracts    REAL NOT NULL DEFAULT 0.0,
    settled_side TEXT NOT NULL DEFAULT 'NONE',
    pnl          REAL NOT NULL DEFAULT 0.0,
    logged_at    REAL NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS ix_shadow_ticker ON shadow_settlements (ticker);

CREATE TABLE IF NOT EXISTS executions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker         TEXT NOT NULL,
    timeframe      TEXT NOT NULL DEFAULT '',
    side           TEXT NOT NULL DEFAULT 'NONE',
    count          INTEGER NOT NULL DEFAULT 0,
    fill_price     REAL NOT NULL DEFAULT 0.0,
    order_id       TEXT,
    whale_username TEXT NOT NULL DEFAULT '',
    channel        TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT '',
    notional_usd   REAL NOT NULL DEFAULT 0.0,
    wager_usd      REAL NOT NULL DEFAULT 0.0,
    created_at     REAL NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS ix_executions_ticker ON executions (ticker);
"""


class WhaleWatchDatabase:
    """Thread-safe SQLite (WAL) database manager for the Whale Watch engine."""

    def __init__(self, path: str | Path | None = None) -> None:
        if path is None:
            path = os.getenv("WHALE_WATCH_DB_PATH") or DEFAULT_DB_PATH
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = self._connect()
        self._enable_wal()
        self._create_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.path.resolve()),
            check_same_thread=False,
            timeout=30.0,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _enable_wal(self) -> None:
        with self._lock:
            mode = self._conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            self._conn.execute("PRAGMA synchronous = NORMAL")
            self._conn.commit()
        if str(mode).upper() != "WAL":
            raise RuntimeError(f"Failed to enable WAL mode (got {mode!r})")

    def _create_schema(self) -> None:
        with self._lock:
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.commit()

    @property
    def journal_mode(self) -> str:
        """Current journal mode (``wal`` when healthy)."""
        with self._lock:
            return str(self._conn.execute("PRAGMA journal_mode").fetchone()[0])

    def table_names(self) -> list[str]:
        """All user table names present in the store."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
        return [r["name"] for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> WhaleWatchDatabase:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- whales --------------------------------------------------------------

    def upsert_whale(self, record: WhaleRecord) -> None:
        """Insert or update a whale profile (idempotent by ``user_id``)."""
        record.last_updated = _now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO whales (
                    user_id, username, display_name, net_pnl, win_rate, volume,
                    bio, external_links, signal_channels, is_membership_seller,
                    reputation_score, first_seen, last_updated
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    display_name = excluded.display_name,
                    net_pnl = excluded.net_pnl,
                    win_rate = excluded.win_rate,
                    volume = excluded.volume,
                    bio = excluded.bio,
                    external_links = excluded.external_links,
                    signal_channels = excluded.signal_channels,
                    is_membership_seller = excluded.is_membership_seller,
                    reputation_score = excluded.reputation_score,
                    last_updated = excluded.last_updated
                """,
                (
                    record.user_id,
                    record.username,
                    record.display_name,
                    float(record.net_pnl),
                    float(record.win_rate),
                    float(record.volume),
                    record.bio,
                    json.dumps(record.external_links or {}),
                    json.dumps(record.signal_channels or {}),
                    1 if record.is_membership_seller else 0,
                    float(record.reputation_score),
                    float(record.first_seen),
                    float(record.last_updated),
                ),
            )
            self._conn.commit()

    @staticmethod
    def _whale_from_row(row: sqlite3.Row) -> WhaleRecord:
        def _loads(raw: str | None) -> dict[str, Any]:
            try:
                data = json.loads(raw or "{}")
            except json.JSONDecodeError:
                return {}
            return data if isinstance(data, dict) else {}

        return WhaleRecord(
            user_id=row["user_id"],
            username=row["username"],
            display_name=row["display_name"],
            net_pnl=float(row["net_pnl"]),
            win_rate=float(row["win_rate"]),
            volume=float(row["volume"]),
            bio=row["bio"],
            external_links=_loads(row["external_links"]),
            signal_channels=_loads(row["signal_channels"]),
            is_membership_seller=bool(row["is_membership_seller"]),
            reputation_score=float(row["reputation_score"]),
            first_seen=float(row["first_seen"]),
            last_updated=float(row["last_updated"]),
        )

    def get_whale(self, user_id: str) -> WhaleRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM whales WHERE user_id = ?", (str(user_id),)
            ).fetchone()
        return self._whale_from_row(row) if row else None

    def list_whales(self) -> list[WhaleRecord]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM whales ORDER BY net_pnl DESC").fetchall()
        return [self._whale_from_row(r) for r in rows]

    def top_whales(self, limit: int = 25, min_pnl: float = 0.0) -> list[WhaleRecord]:
        """Top whales by PnL, optionally filtering out small accounts."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM whales WHERE net_pnl >= ? ORDER BY net_pnl DESC LIMIT ?",
                (float(min_pnl), int(limit)),
            ).fetchall()
        return [self._whale_from_row(r) for r in rows]

    # -- comments ------------------------------------------------------------

    def insert_comment(self, record: CommentRecord) -> bool:
        """Insert a comment (idempotent). Returns True if a new row was written."""
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO comments (
                    comment_id, market_ticker, user_id, contract_direction,
                    comment_text, timestamp, scraped_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.comment_id,
                    record.market_ticker,
                    record.user_id,
                    record.contract_direction,
                    record.comment_text,
                    float(record.timestamp),
                    float(record.scraped_at),
                ),
            )
            self._conn.commit()
            return cur.rowcount > 0

    @staticmethod
    def _comment_from_row(row: sqlite3.Row) -> CommentRecord:
        return CommentRecord(
            comment_id=row["comment_id"],
            market_ticker=row["market_ticker"],
            user_id=row["user_id"],
            contract_direction=row["contract_direction"],
            comment_text=row["comment_text"],
            timestamp=float(row["timestamp"]),
            scraped_at=float(row["scraped_at"]),
        )

    def list_comments(self, ticker: str | None = None) -> list[CommentRecord]:
        with self._lock:
            if ticker:
                rows = self._conn.execute(
                    "SELECT * FROM comments WHERE market_ticker = ? ORDER BY timestamp DESC",
                    (str(ticker),),
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM comments ORDER BY timestamp DESC").fetchall()
        return [self._comment_from_row(r) for r in rows]

    def count_comments(self, ticker: str | None = None) -> int:
        with self._lock:
            if ticker:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM comments WHERE market_ticker = ?", (str(ticker),)
                ).fetchone()
            else:
                row = self._conn.execute("SELECT COUNT(*) AS n FROM comments").fetchone()
        return int(row["n"])

    # -- signals feed --------------------------------------------------------

    def insert_signal(self, record: SignalRecord) -> int:
        """Insert a signal and return its assigned ``signal_id``."""
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO signals_feed (
                    user_id, market_ticker, side, confidence, timestamp, channel_source
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    record.user_id,
                    record.market_ticker,
                    record.side,
                    float(record.confidence),
                    float(record.timestamp),
                    record.channel_source,
                ),
            )
            self._conn.commit()
            row_id = cur.lastrowid
            if row_id is None:
                raise RuntimeError("insert returned no row id")
            return int(row_id)

    @staticmethod
    def _signal_from_row(row: sqlite3.Row) -> SignalRecord:
        return SignalRecord(
            signal_id=int(row["signal_id"]),
            user_id=row["user_id"],
            market_ticker=row["market_ticker"],
            side=row["side"],
            confidence=float(row["confidence"]),
            timestamp=float(row["timestamp"]),
            channel_source=row["channel_source"],
        )

    def list_signals(self, ticker: str | None = None) -> list[SignalRecord]:
        with self._lock:
            if ticker:
                rows = self._conn.execute(
                    "SELECT * FROM signals_feed WHERE market_ticker = ? ORDER BY timestamp DESC",
                    (str(ticker),),
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM signals_feed ORDER BY timestamp DESC").fetchall()
        return [self._signal_from_row(r) for r in rows]

    # -- settlements / quarantine (arbiter kill-switch) ----------------------

    def record_whale_settlement(self, user_id: str, ticker: str, won: bool, pnl: float) -> None:
        """Append a settled outcome for a tracked whale."""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO whale_settlements (user_id, ticker, won, pnl, settled_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (str(user_id), str(ticker), 1 if won else 0, float(pnl), _now()),
            )
            self._conn.commit()

    @staticmethod
    def _settlement_from_row(row: sqlite3.Row) -> SettlementRecord:
        return SettlementRecord(
            user_id=row["user_id"],
            ticker=row["ticker"],
            won=bool(row["won"]),
            pnl=float(row["pnl"]),
            settled_at=float(row["settled_at"]),
        )

    def recent_settlements(self, user_id: str, limit: int = 10) -> list[SettlementRecord]:
        """Most recent settlements (newest-first) for a whale."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM whale_settlements
                WHERE user_id = ? ORDER BY id DESC LIMIT ?
                """,
                (str(user_id), int(limit)),
            ).fetchall()
        return [self._settlement_from_row(r) for r in rows]

    def set_quarantine(
        self,
        user_id: str,
        quarantined: bool,
        reason: str = "",
        consecutive_losses: int = 0,
        recent_pnl: float = 0.0,
    ) -> None:
        """Persist (or clear) a whale's quarantine state."""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO whale_quarantine (
                    user_id, quarantined, reason, consecutive_losses, recent_pnl, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    quarantined = excluded.quarantined,
                    reason = excluded.reason,
                    consecutive_losses = excluded.consecutive_losses,
                    recent_pnl = excluded.recent_pnl,
                    updated_at = excluded.updated_at
                """,
                (
                    str(user_id),
                    1 if quarantined else 0,
                    reason,
                    int(consecutive_losses),
                    float(recent_pnl),
                    _now(),
                ),
            )
            self._conn.commit()

    def get_quarantine(self, user_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM whale_quarantine WHERE user_id = ?", (str(user_id),)
            ).fetchone()
        if not row:
            return None
        return {
            "user_id": row["user_id"],
            "quarantined": bool(row["quarantined"]),
            "reason": row["reason"],
            "consecutive_losses": int(row["consecutive_losses"]),
            "recent_pnl": float(row["recent_pnl"]),
            "updated_at": float(row["updated_at"]),
        }

    def quarantined_user_ids(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT user_id FROM whale_quarantine WHERE quarantined = 1"
            ).fetchall()
        return {r["user_id"] for r in rows}

    # -- shadow settlement log -------------------------------------------------

    def insert_shadow_settlement(
        self,
        ticker: str,
        side: str,
        entry_price: float,
        contracts: float,
        settled_side: str,
        pnl: float,
    ) -> int:
        """Persist a theoretical SHADOW-mode PnL entry."""
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO shadow_settlements (
                    ticker, side, entry_price, contracts, settled_side, pnl, logged_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(ticker),
                    (side or "NONE").upper(),
                    float(entry_price),
                    float(contracts),
                    (settled_side or "NONE").upper(),
                    float(pnl),
                    _now(),
                ),
            )
            self._conn.commit()
            row_id = cur.lastrowid
            if row_id is None:
                raise RuntimeError("insert returned no row id")
            return int(row_id)

    def list_shadow_settlements(self, ticker: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if ticker:
                rows = self._conn.execute(
                    "SELECT * FROM shadow_settlements WHERE ticker = ? ORDER BY id DESC",
                    (str(ticker),),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM shadow_settlements ORDER BY id DESC"
                ).fetchall()
        return [dict(r) for r in rows]

    def total_shadow_pnl(self, ticker: str | None = None) -> float:
        with self._lock:
            if ticker:
                row = self._conn.execute(
                    "SELECT COALESCE(SUM(pnl), 0.0) AS s FROM shadow_settlements WHERE ticker = ?",
                    (str(ticker),),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COALESCE(SUM(pnl), 0.0) AS s FROM shadow_settlements"
                ).fetchone()
        return float(row["s"])

    # -- execution fill ledger --------------------------------------------------

    def record_execution(self, receipt: dict[str, Any]) -> int:
        """Persist one autonomous execution attempt (fill or rejection)."""
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO executions (
                    ticker, timeframe, side, count, fill_price, order_id,
                    whale_username, channel, status, notional_usd, wager_usd, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(receipt.get("ticker") or ""),
                    str(receipt.get("timeframe") or ""),
                    (receipt.get("side") or "NONE").upper(),
                    int(receipt.get("count") or 0),
                    float(receipt.get("price") or 0.0),
                    receipt.get("order_id"),
                    str(receipt.get("whale_username") or ""),
                    str(receipt.get("channel") or ""),
                    str(receipt.get("status") or ""),
                    float(receipt.get("notional_usd") or 0.0),
                    float(receipt.get("wager_usd") or 0.0),
                    _now(),
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def list_executions(self, ticker: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if ticker:
                rows = self._conn.execute(
                    "SELECT * FROM executions WHERE ticker = ? ORDER BY id DESC",
                    (str(ticker),),
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM executions ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]




