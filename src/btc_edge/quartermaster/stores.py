"""SQLite persistence for the Quartermaster: per-wallet config + order/position state.

State survives restarts, so an in-flight dip-stalk or open position is never lost
and a duplicate ``signal_id`` / ``client_order_id`` can never double-buy.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional

from btc_edge.quartermaster.models import (
    OrderRecord,
    PositionRecord,
    QuartermasterState,
    WalletQuartermasterConfig,
)

DEFAULT_DB_PATH = "data/quartermaster.db"

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS qm_config (
        wallet_id TEXT PRIMARY KEY,
        config_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS qm_positions (
        signal_id TEXT NOT NULL,
        wallet_id TEXT NOT NULL,
        ticker TEXT NOT NULL,
        side TEXT NOT NULL,
        state TEXT NOT NULL,
        requested_qty INTEGER NOT NULL DEFAULT 0,
        filled_qty INTEGER NOT NULL DEFAULT 0,
        avg_entry_cents INTEGER NOT NULL DEFAULT 0,
        entry_client_order_id TEXT NOT NULL DEFAULT '',
        entry_order_id TEXT NOT NULL DEFAULT '',
        filled_at_ms INTEGER NOT NULL DEFAULT 0,
        last_updated_ms INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (signal_id, wallet_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS qm_orders (
        client_order_id TEXT PRIMARY KEY,
        order_id TEXT NOT NULL DEFAULT '',
        signal_id TEXT NOT NULL,
        wallet_id TEXT NOT NULL,
        ticker TEXT NOT NULL,
        side TEXT NOT NULL,
        action TEXT NOT NULL DEFAULT 'buy',
        requested_qty INTEGER NOT NULL DEFAULT 0,
        filled_qty INTEGER NOT NULL DEFAULT 0,
        price_cents INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT '',
        reason_code TEXT NOT NULL DEFAULT '',
        entry_price_cents INTEGER NOT NULL DEFAULT 0,
        created_at_ms INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_qm_positions_wallet ON qm_positions(wallet_id, state)",
)

#: Columns added after the initial release; each is added idempotently to any
#: pre-existing ``quartermaster.db`` so the Executive Pulse can classify exits.
_MIGRATIONS = (
    "ALTER TABLE qm_orders ADD COLUMN reason_code TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE qm_orders ADD COLUMN entry_price_cents INTEGER NOT NULL DEFAULT 0",
)


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    """Add ``column`` to ``table`` if it does not already exist (idempotent)."""
    cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(ddl)


def _connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    for stmt in _SCHEMA:
        conn.execute(stmt)
    # Idempotent additive migrations for DBs created before the exit-classification
    # columns existed (a fresh CREATE already includes them, so this is a no-op).
    _ensure_column(conn, "qm_orders", "reason_code", _MIGRATIONS[0])
    _ensure_column(conn, "qm_orders", "entry_price_cents", _MIGRATIONS[1])
    conn.commit()
    return conn


class QuartermasterConfigStore:
    """Persistent per-wallet Quartermaster config (toggleable independently)."""

    def __init__(self, path: str | Path = DEFAULT_DB_PATH) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = _connect(self._path)

    def get(self, wallet_id: str) -> WalletQuartermasterConfig:
        wid = str(wallet_id or "").strip()
        with self._lock:
            row = self._conn.execute(
                "SELECT config_json FROM qm_config WHERE wallet_id=?", (wid,)
            ).fetchone()
        if row is None:
            return WalletQuartermasterConfig(wallet_id=wid)
        try:
            data = json.loads(row["config_json"])
        except (TypeError, ValueError):
            return WalletQuartermasterConfig(wallet_id=wid)
        return WalletQuartermasterConfig.from_dict(data)

    def upsert(self, config: WalletQuartermasterConfig) -> WalletQuartermasterConfig:
        with self._lock:
            self._conn.execute(
                "INSERT INTO qm_config (wallet_id, config_json) VALUES (?, ?) "
                "ON CONFLICT(wallet_id) DO UPDATE SET config_json=excluded.config_json",
                (config.wallet_id, json.dumps(config.to_dict())),
            )
            self._conn.commit()
        return config

    def list_all(self) -> list[WalletQuartermasterConfig]:
        """Every persisted per-wallet config (for enumerating armed wallets)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT config_json FROM qm_config"
            ).fetchall()
        out: list[WalletQuartermasterConfig] = []
        for row in rows:
            try:
                data = json.loads(row["config_json"])
            except (TypeError, ValueError):
                continue
            out.append(WalletQuartermasterConfig.from_dict(data))
        return out

    def set_enabled(self, wallet_id: str, enabled: bool) -> WalletQuartermasterConfig:
        cfg = self.get(wallet_id)
        cfg.enabled = bool(enabled)
        return self.upsert(cfg)

    def set_toggle(self, wallet_id: str, field: str, value: Any) -> WalletQuartermasterConfig:
        cfg = self.get(wallet_id)
        if not hasattr(cfg, field):
            raise ValueError(f"unknown Quartermaster toggle: {field!r}")
        setattr(cfg, field, value)
        return self.upsert(cfg)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class QuartermasterStateStore:
    """Persistent order + position lifecycle state (idempotent, restart-safe)."""

    def __init__(self, path: str | Path = DEFAULT_DB_PATH) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = _connect(self._path)

    def has_signal(self, wallet_id: str, signal_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM qm_positions WHERE wallet_id=? AND signal_id=?",
                (str(wallet_id), str(signal_id)),
            ).fetchone()
        return row is not None

    def upsert_position(self, pos: PositionRecord) -> PositionRecord:
        pos.last_updated_ms = int(time.time() * 1000)
        with self._lock:
            self._conn.execute(
                "INSERT INTO qm_positions "
                "(signal_id, wallet_id, ticker, side, state, requested_qty, filled_qty, "
                " avg_entry_cents, entry_client_order_id, entry_order_id, filled_at_ms, "
                " last_updated_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(signal_id, wallet_id) DO UPDATE SET "
                "state=excluded.state, requested_qty=excluded.requested_qty, "
                "filled_qty=excluded.filled_qty, avg_entry_cents=excluded.avg_entry_cents, "
                "entry_client_order_id=excluded.entry_client_order_id, "
                "entry_order_id=excluded.entry_order_id, filled_at_ms=excluded.filled_at_ms, "
                "last_updated_ms=excluded.last_updated_ms",
                (
                    pos.signal_id, pos.wallet_id, pos.ticker, pos.side, pos.state.value,
                    pos.requested_qty, pos.filled_qty, pos.avg_entry_cents,
                    pos.entry_client_order_id, pos.entry_order_id, pos.filled_at_ms,
                    pos.last_updated_ms,
                ),
            )
            self._conn.commit()
        return pos

    def get_position(self, wallet_id: str, signal_id: str) -> Optional[PositionRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM qm_positions WHERE wallet_id=? AND signal_id=?",
                (str(wallet_id), str(signal_id)),
            ).fetchone()
        if row is None:
            return None
        return self._pos_from_row(row)

    def list_open_positions(self, wallet_id: str) -> list[PositionRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM qm_positions WHERE wallet_id=? AND filled_qty > 0",
                (str(wallet_id),),
            ).fetchall()
        return [self._pos_from_row(r) for r in rows]

    def record_order(self, order: OrderRecord) -> OrderRecord:
        with self._lock:
            self._conn.execute(
                "INSERT INTO qm_orders "
                "(client_order_id, order_id, signal_id, wallet_id, ticker, side, action, "
                " requested_qty, filled_qty, price_cents, status, reason_code, "
                " entry_price_cents, created_at_ms) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(client_order_id) DO UPDATE SET "
                "order_id=excluded.order_id, filled_qty=excluded.filled_qty, "
                "status=excluded.status, reason_code=excluded.reason_code, "
                "entry_price_cents=excluded.entry_price_cents",
                (
                    order.client_order_id, order.order_id, order.signal_id, order.wallet_id,
                    order.ticker, order.side, order.action, order.requested_qty,
                    order.filled_qty, order.price_cents, order.status, order.reason_code,
                    order.entry_price_cents, order.created_at_ms,
                ),
            )
            self._conn.commit()
        return order

    def get_order_by_client_id(self, client_order_id: str) -> Optional[OrderRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM qm_orders WHERE client_order_id=?",
                (str(client_order_id),),
            ).fetchone()
        if row is None:
            return None
        return OrderRecord(
            order_id=row["order_id"],
            client_order_id=row["client_order_id"],
            signal_id=row["signal_id"],
            wallet_id=row["wallet_id"],
            ticker=row["ticker"],
            side=row["side"],
            action=row["action"],
            requested_qty=row["requested_qty"],
            filled_qty=row["filled_qty"],
            price_cents=row["price_cents"],
            status=row["status"],
            created_at_ms=row["created_at_ms"],
            reason_code=row["reason_code"],
            entry_price_cents=row["entry_price_cents"],
        )

    @staticmethod
    def _pos_from_row(row: sqlite3.Row) -> PositionRecord:
        return PositionRecord(
            signal_id=row["signal_id"],
            wallet_id=row["wallet_id"],
            ticker=row["ticker"],
            side=row["side"],
            state=QuartermasterState(row["state"]),
            requested_qty=row["requested_qty"],
            filled_qty=row["filled_qty"],
            avg_entry_cents=row["avg_entry_cents"],
            entry_client_order_id=row["entry_client_order_id"],
            entry_order_id=row["entry_order_id"],
            filled_at_ms=row["filled_at_ms"],
            last_updated_ms=row["last_updated_ms"],
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()


__all__ = [
    "DEFAULT_DB_PATH",
    "QuartermasterConfigStore",
    "QuartermasterStateStore",
]

