"""Whale alpha audit logger: persist every incoming Discord signal + its execution
outcome to a local SQLite database (``kings_picks_audit.db``) for later study of the
whale's entry patterns."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

from btc_edge.kings_picks.signal_parser import KingsSignal

DEFAULT_DB_PATH = "data/kings_picks_audit.db"


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    """Add ``column`` to ``table`` if it does not already exist (safe migration)."""
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    if column in cols:
        return
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    conn.commit()


class WhaleAlphaLogger:
    """Append-only, thread-safe audit store (stdlib sqlite3)."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        # CALL-time default (test isolation can redirect ``DEFAULT_DB_PATH``).
        self.path = Path(db_path if db_path is not None else DEFAULT_DB_PATH)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS kings_signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                source TEXT NOT NULL,
                asset TEXT NOT NULL,
                contract_type TEXT NOT NULL,
                side TEXT NOT NULL,
                strike_price REAL,
                max_entry_price REAL,
                raw_text TEXT NOT NULL,
                outcome TEXT,
                order_id TEXT,
                filled INTEGER DEFAULT 0,
                error TEXT,
                call_tier TEXT NOT NULL DEFAULT 'STANDARD',
                discord_message_id TEXT
            )
            """
        )
        self._conn.commit()
        # Safe migration for pre-existing audit DBs (add the call_tier column).
        _add_column_if_missing(self._conn, "kings_signals", "call_tier", "TEXT NOT NULL DEFAULT 'STANDARD'")
        # ``discord_message_id`` is the PERSISTED dedupe authority for the passive
        # bridge: a signal that arrived while the engine was rebooting is accepted
        # once (180s window) and can never execute twice, even across restarts.
        _add_column_if_missing(self._conn, "kings_signals", "discord_message_id", "TEXT")
        # King's conviction tier (BRONZE/SILVER/GOLD/PLATINUM) — tracked so the
        # actual winrate & PnL per tier can be measured. NULL = legacy / no label.
        _add_column_if_missing(self._conn, "kings_signals", "conviction", "TEXT")
        # Execution-quality audit on executed rows: whale's stated price, VWAP fill
        # (dollars) and cents paid over the stated price. NULL when not executed.
        _add_column_if_missing(self._conn, "kings_signals", "signal_price", "REAL")
        _add_column_if_missing(self._conn, "kings_signals", "fill_price", "REAL")
        _add_column_if_missing(self._conn, "kings_signals", "slippage_paid_cents", "INTEGER")
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_kings_signals_discord_mid "
            "ON kings_signals(discord_message_id) WHERE discord_message_id IS NOT NULL"
        )
        self._conn.commit()

    def log_signal(self, signal: KingsSignal, outcome: str | None = None, **extra: Any) -> int:
        """Record one signal; returns its row id. ``extra`` may carry order_id/filled/error.

        CLAIM-THEN-FILL. The bridge claims a message id in ``kings_signals`` *before*
        the message is parsed (``record_discord_message_id``) so an unparseable or
        crashed message can never be replayed. When this call carries that same
        ``discord_message_id`` the claim row is UPDATED in place instead of a second
        row being inserted — the UNIQUE partial index on ``discord_message_id`` would
        reject a duplicate INSERT, which would silently throw away the real audit
        row (the order_id, fill count and error) for every bridged signal.
        """
        mid = str(extra.get("discord_message_id") or "").strip() or None
        values = (
            signal.timestamp,
            signal.source,
            signal.asset,
            signal.contract_type,
            signal.side,
            signal.strike_price,
            signal.max_entry_price,
            signal.raw_text,
            outcome,
            extra.get("order_id"),
            int(bool(extra.get("filled", 0))),
            extra.get("error"),
            extra.get("call_tier", getattr(signal, "call_tier", "STANDARD") or "STANDARD"),
            extra.get("conviction", getattr(signal, "conviction", None)),
            extra.get("signal_price"),
            extra.get("fill_price"),
            extra.get("slippage_paid_cents"),
            mid,
        )
        with self._lock:
            if mid:
                row = self._conn.execute(
                    "SELECT id FROM kings_signals WHERE discord_message_id = ? LIMIT 1",
                    (mid,),
                ).fetchone()
                if row is not None:
                    self._conn.execute(
                        """
                        UPDATE kings_signals SET
                            ts = ?, source = ?, asset = ?, contract_type = ?,
                            side = ?, strike_price = ?, max_entry_price = ?,
                            raw_text = ?, outcome = ?, order_id = ?, filled = ?,
                            error = ?, call_tier = ?, conviction = ?,
                            signal_price = ?, fill_price = ?, slippage_paid_cents = ?,
                            discord_message_id = ?
                        WHERE id = ?
                        """,
                        (*values, int(row[0])),
                    )
                    self._conn.commit()
                    return int(row[0])
            cur = self._conn.execute(
                """
                INSERT INTO kings_signals
                    (ts, source, asset, contract_type, side, strike_price,
                     max_entry_price, raw_text, outcome, order_id, filled, error,
                     call_tier, conviction, signal_price, fill_price,
                     slippage_paid_cents, discord_message_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                values,
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM kings_signals ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        cols = [d[0] for d in self._conn.execute("SELECT * FROM kings_signals LIMIT 1").description]
        return [dict(zip(cols, r, strict=False)) for r in rows]

    def is_discord_message_seen(self, message_id: str | None) -> bool:
        """True when ``message_id`` already has a ``kings_signals`` row.

        This is the PERSISTED dedupe authority for the passive Discord bridge: it
        survives an engine restart, so a signal that arrived while the engine was
        rebooting is executed exactly once — never dropped, never double-fired.
        """
        mid = str(message_id or "").strip()
        if not mid:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM kings_signals WHERE discord_message_id = ? LIMIT 1",
                (mid,),
            ).fetchone()
        return row is not None

    def record_discord_message_id(self, message_id: str | None) -> bool:
        """Claim ``message_id`` without writing a full signal row.

        Returns ``True`` when the claim is NEW, ``False`` when another process (or
        an earlier one) already claimed it. Used by the bridge so an id is held
        even when the message is later rejected as unparseable — a replay must
        never get a second attempt at parsing a message we already looked at.
        """
        mid = str(message_id or "").strip()
        if not mid:
            return True
        with self._lock:
            try:
                cur = self._conn.execute(
                    """
                    INSERT INTO kings_signals
                        (ts, source, asset, contract_type, side, raw_text, outcome,
                         discord_message_id)
                    VALUES (strftime('%s','now'), 'bridge', 'BTC', '15m', '', '', 'claimed', ?)
                    """,
                    (mid,),
                )
                self._conn.commit()
                return int(cur.rowcount or 0) > 0
            except sqlite3.IntegrityError:
                # The unique index on ``discord_message_id`` rejected the claim:
                # this message was already handled (possibly by a prior process).
                self._conn.rollback()
                return False
            except sqlite3.Error:
                self._conn.rollback()
                return True

    def close(self) -> None:
        with self._lock:
            self._conn.close()
