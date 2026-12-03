"""Unified append-only brain data store (SQLite WAL) for the Shark Bot.

Three linked tables keyed by ``(window_id, asset, venue)``:

* ``window_snapshots`` — versioned feature vector + model/market probabilities,
  book imbalance, and ``btc_velocity_15s_bps`` (logged even while excluded from
  the live 11-feature vector).
* ``execution_ledger``   — maker/taker fills with post-only price, queue time,
  fee, and markout prices (+15s / +60s / settlement) to measure adverse selection.
* ``window_outcomes``    — final settlement, realized net-EV per contract, Brier,
  and oracle basis (for GLD).

Writes are fire-and-forget via a single background thread (batched) so the hot
trading loop never blocks on SQLite I/O.
"""

from __future__ import annotations

import json
import queue
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path("data/brain_dataset.db")
FEATURE_SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS window_snapshots (
    window_id   INTEGER NOT NULL,
    asset       TEXT    NOT NULL,
    venue       TEXT    NOT NULL,
    feature_schema_version INTEGER NOT NULL DEFAULT 1,
    features_json        TEXT NOT NULL,
    raw_prob     REAL,
    calibrated_prob REAL,
    market_mid   REAL,
    bid_ask_spread REAL,
    book_imbalance REAL,
    btc_velocity_15s_bps REAL,
    ts           REAL NOT NULL,
    sleeve       TEXT NOT NULL DEFAULT 'shark_core',
    PRIMARY KEY (window_id, asset, venue)
);
CREATE TABLE IF NOT EXISTS execution_ledger (
    order_id     TEXT PRIMARY KEY,
    window_id    INTEGER,
    asset        TEXT NOT NULL,
    venue        TEXT NOT NULL,
    side         TEXT NOT NULL,
    post_only_maker_price REAL,
    size         REAL,
    fill_status  TEXT NOT NULL,
    fill_ts      REAL,
    queue_time_ms REAL,
    fee_paid     REAL,
    markout_15s  REAL,
    markout_60s  REAL,
    markout_settlement REAL,
    sleeve       TEXT NOT NULL DEFAULT 'shark_core'
);
CREATE TABLE IF NOT EXISTS window_outcomes (
    window_id    INTEGER NOT NULL,
    asset        TEXT NOT NULL,
    venue        TEXT NOT NULL,
    outcome      INTEGER NOT NULL,
    net_ev_per_contract REAL,
    brier_score  REAL,
    oracle_basis REAL,
    PRIMARY KEY (window_id, asset, venue)
);
CREATE TABLE IF NOT EXISTS knights_ledger_signals (
    window_id    INTEGER NOT NULL,
    asset        TEXT NOT NULL,
    signal_ts    REAL NOT NULL,
    side         TEXT,
    ticker       TEXT,
    entry_cents  REAL,
    strike_price REAL,
    contract_type TEXT,
    source       TEXT,
    raw_text     TEXT,
    features_json TEXT,
    result       TEXT,
    reconciliation_status TEXT,
    PRIMARY KEY (window_id, asset, signal_ts)
);
CREATE TABLE IF NOT EXISTS king_strike_setups (
    setup_id     TEXT PRIMARY KEY,
    window_id    INTEGER NOT NULL,
    asset        TEXT NOT NULL,
    venue        TEXT NOT NULL,
    side         TEXT NOT NULL,
    entry_price  REAL,
    strike       REAL,
    distance_pct REAL,
    stretch_bps  REAL,
    reversal_bps REAL,
    realized_vol_15m REAL,
    realized_vol_60m REAL,
    time_remaining REAL,
    spread       REAL,
    status       TEXT NOT NULL DEFAULT 'setup',
    markout_15s  REAL,
    markout_60s  REAL,
    markout_settlement REAL,
    outcome      INTEGER,
    net_ev       REAL,
    created_ts   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snapshots_asset ON window_snapshots(asset, ts);
CREATE INDEX IF NOT EXISTS idx_ledger_asset ON execution_ledger(asset, fill_ts);
CREATE INDEX IF NOT EXISTS idx_knights_window ON knights_ledger_signals(window_id, asset);
CREATE INDEX IF NOT EXISTS idx_king_setups_window ON king_strike_setups(window_id, asset);
"""

#: Columns that must exist on ``window_snapshots`` / ``execution_ledger`` for the
#: backfill + the King-Strike sleeve (``sleeve`` tags rows to a strategy so Sleeve B
#: can never pollute Sleeve A's Brier/throttle metrics). ``CREATE TABLE IF NOT EXISTS``
#: does NOT add columns to a pre-existing table, so an explicit ALTER is required.
_SLEEVE_COLUMN_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("window_snapshots", "sleeve TEXT NOT NULL DEFAULT 'shark_core'"),
    ("execution_ledger", "sleeve TEXT NOT NULL DEFAULT 'shark_core'"),
    ("knights_ledger_signals", "result TEXT"),
    ("knights_ledger_signals", "reconciliation_status TEXT"),
    ("knights_ledger_signals", "features_json TEXT"),
)


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """Add any missing columns to pre-existing tables (idempotent).

    ``CREATE TABLE IF NOT EXISTS`` never adds columns to a table that already
    exists, so a DB created before the ``sleeve`` / King-Strike columns landed
    needs an explicit ``ALTER TABLE``. Each ALTER is guarded by a ``PRAGMA
    table_info`` check so it runs exactly once and never fails on a fresh DB.
    """
    for table, column_ddl in _SLEEVE_COLUMN_MIGRATIONS:
        col_name = column_ddl.split()[0]
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if col_name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column_ddl}")


class BrainDataset:
    """Thread-safe, append-only training dataset with batched background writes."""

    def __init__(self, path: Path | str = DEFAULT_DB_PATH) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._queue: queue.Queue[tuple[str, tuple[Any, ...]] | None] = queue.Queue()
        self._worker = threading.Thread(target=self._run, name="brain-dataset-writer", daemon=True)
        self._started = False

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_SCHEMA)
        _migrate_schema(conn)
        conn.commit()
        return conn

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._connect().close()  # initialize schema before the writer thread
        self._worker.start()

    def _run(self) -> None:
        conn = self._connect()
        pending: list[tuple[str, tuple[Any, ...]]] = []
        while True:
            item = self._queue.get()
            if item is None:
                break
            pending.append(item)
            stopping = False
            while True:
                try:
                    nxt = self._queue.get_nowait()
                except queue.Empty:
                    break
                if nxt is None:
                    stopping = True
                    break
                pending.append(nxt)
            try:
                for sql, args in pending:
                    conn.execute(sql, args)
                conn.commit()
            except Exception:  # noqa: BLE001 - a bad write must never kill the writer
                conn.rollback()
            pending.clear()
            if stopping:
                break
        conn.close()

    def record_execution_markout(self, order_id: str, field: str, value: float) -> None:
        """Targeted UPDATE of a single markout column (never clobbers the fill row)."""
        allowed = {"markout_15s", "markout_60s", "markout_settlement"}
        if field not in allowed:
            return
        self._enqueue(f"UPDATE execution_ledger SET {field}=? WHERE order_id=?", (value, str(order_id)))

    def _enqueue(self, sql: str, args: tuple[Any, ...]) -> None:
        self._queue.put((sql, args))

    def flush_and_close(self) -> None:
        """Drain queued writes and stop the writer (for tests / shutdown)."""
        self._queue.put(None)
        self._worker.join(timeout=5.0)

    def read_only(self) -> sqlite3.Connection:
        uri = f"file:{self.path.resolve().as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def record_snapshot(self, row: dict[str, Any]) -> None:
        self._enqueue(
            "INSERT OR REPLACE INTO window_snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                int(row["window_id"]),
                str(row["asset"]),
                str(row["venue"]),
                int(row.get("feature_schema_version", FEATURE_SCHEMA_VERSION)),
                json.dumps(row.get("features") or {}),
                row.get("raw_prob"),
                row.get("calibrated_prob"),
                row.get("market_mid"),
                row.get("bid_ask_spread"),
                row.get("book_imbalance"),
                row.get("btc_velocity_15s_bps"),
                float(row.get("ts", 0.0)),
                str(row.get("sleeve", "shark_core")),
            ),
        )

    def record_execution(self, row: dict[str, Any]) -> None:
        self._enqueue(
            "INSERT OR REPLACE INTO execution_ledger VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                str(row["order_id"]),
                row.get("window_id"),
                str(row["asset"]),
                str(row["venue"]),
                str(row["side"]),
                row.get("post_only_maker_price"),
                row.get("size"),
                str(row.get("fill_status", "open")),
                row.get("fill_ts"),
                row.get("queue_time_ms"),
                row.get("fee_paid"),
                row.get("markout_15s"),
                row.get("markout_60s"),
                row.get("markout_settlement"),
                str(row.get("sleeve", "shark_core")),
            ),
        )

    def record_knights_signal(self, row: dict[str, Any]) -> None:
        """Persist one parsed Knights Ledger pick (idempotent by PK)."""
        self._enqueue(
            "INSERT OR REPLACE INTO knights_ledger_signals VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                int(row["window_id"]),
                str(row["asset"]),
                float(row["signal_ts"]),
                row.get("side"),
                row.get("ticker"),
                row.get("entry_cents"),
                row.get("strike_price"),
                row.get("contract_type"),
                row.get("source"),
                row.get("raw_text"),
            ),
        )

    def record_king_strike_setup(self, row: dict[str, Any]) -> None:
        """Persist one King-Strike triggered setup (shadow + live, idempotent)."""
        self._enqueue(
            "INSERT OR REPLACE INTO king_strike_setups "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                str(row["setup_id"]),
                int(row["window_id"]),
                str(row["asset"]),
                str(row["venue"]),
                str(row["side"]),
                row.get("entry_price"),
                row.get("strike"),
                row.get("distance_pct"),
                row.get("stretch_bps"),
                row.get("reversal_bps"),
                row.get("realized_vol_15m"),
                row.get("realized_vol_60m"),
                row.get("time_remaining"),
                row.get("spread"),
                str(row.get("status", "setup")),
                row.get("markout_15s"),
                row.get("markout_60s"),
                row.get("markout_settlement"),
                row.get("outcome"),
                row.get("net_ev"),
                float(row.get("created_ts", time.time())),
            ),
        )

    def record_king_strike_markout(self, setup_id: str, field: str, value: float) -> None:
        """Targeted UPDATE of one King-Strike markout column (never clobbers the row)."""
        allowed = {"markout_15s", "markout_60s", "markout_settlement", "outcome", "net_ev", "status"}
        if field not in allowed:
            return
        self._enqueue(
            f"UPDATE king_strike_setups SET {field}=? WHERE setup_id=?",
            (value, str(setup_id)),
        )

    def record_outcome(self, row: dict[str, Any]) -> None:
        self._enqueue(
            "INSERT OR REPLACE INTO window_outcomes VALUES (?,?,?,?,?,?,?)",
            (
                int(row["window_id"]),
                str(row["asset"]),
                str(row["venue"]),
                int(row["outcome"]),
                row.get("net_ev_per_contract"),
                row.get("brier_score"),
                row.get("oracle_basis"),
            ),
        )

