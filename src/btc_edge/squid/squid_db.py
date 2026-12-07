"""Squid async SQLite persistence (WAL): manual trades + reconnect dedup.

Stores every mirrored manual Kalshi trade (entry/scale-in/exit), its theoretical
Sparrow-tier wager, and the seen-fill dedup set used to survive WebSocket
reconnects without double-posting.
"""

from __future__ import annotations

import time
from typing import Any

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS squid_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    action TEXT NOT NULL DEFAULT 'buy',
    real_qty INTEGER NOT NULL DEFAULT 0,
    entry_cents INTEGER NOT NULL DEFAULT 0,
    theo_tier TEXT NOT NULL DEFAULT '1U',
    theo_wager REAL NOT NULL DEFAULT 0,
    theo_contracts INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'OPEN',
    exit_cents INTEGER,
    theo_pnl REAL,
    tg_chat_id TEXT NOT NULL DEFAULT '',
    tg_thread_id TEXT NOT NULL DEFAULT '',
    tg_message_id TEXT NOT NULL DEFAULT '',
    opened_at REAL NOT NULL,
    closed_at REAL,
    flip_group_id TEXT NOT NULL DEFAULT '',
    parent_trade_id INTEGER
);
CREATE TABLE IF NOT EXISTS squid_seen_fills (
    fill_id TEXT PRIMARY KEY,
    seen_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS squid_broadcasts (
    trade_key TEXT PRIMARY KEY,
    broadcast_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_squid_trades_open ON squid_trades(status, ticker, side);
"""


class SquidDB:
    """Async SQLite store for Squid trades + fill dedup."""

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
        await self._migrate()
        await self._conn.commit()

    async def _migrate(self) -> None:
        """Add columns introduced after the first deploy (idempotent).

        ``CREATE TABLE IF NOT EXISTS`` never alters an existing table, so a
        production ``squid_trades`` created before the flip columns existed would
        otherwise raise ``no such column: flip_group_id`` on every insert — which
        is exactly what silently dropped every mirrored manual pick.
        """
        cur = await self._conn.execute("PRAGMA table_info(squid_trades)")
        rows = await cur.fetchall()
        existing = {str(r["name"]) for r in rows}
        for name, ddl in (
            ("flip_group_id", "TEXT NOT NULL DEFAULT ''"),
            ("parent_trade_id", "INTEGER"),
        ):
            if name in existing:
                continue
            await self._conn.execute(
                f"ALTER TABLE squid_trades ADD COLUMN {name} {ddl}"  # noqa: S608 - fixed name/ddl
            )

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def _c(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("SquidDB is not initialized")
        return self._conn

    # -- dedup -----------------------------------------------------------------
    async def mark_seen(self, fill_id: str) -> bool:
        """Return True if this fill is NEW (just inserted); False if already seen."""
        conn = await self._c()
        cur = await conn.execute(
            "INSERT OR IGNORE INTO squid_seen_fills (fill_id, seen_at) VALUES (?,?)",
            (fill_id, time.time()),
        )
        await conn.commit()
        return cur.rowcount > 0

    async def is_seen(self, fill_id: str) -> bool:
        conn = await self._c()
        cur = await conn.execute("SELECT 1 FROM squid_seen_fills WHERE fill_id=?", (fill_id,))
        return (await cur.fetchone()) is not None

    async def mark_broadcast(self, trade_key: str) -> bool:
        """Return True if this pick was NOT yet broadcast (atomic claim).

        Persistent idempotency guard keyed on ``trade_key`` (pick id + ticker +
        side). ``INSERT OR IGNORE`` makes the claim atomic, so concurrent ticks,
        reconnects, or process restarts can never broadcast the same pick twice.
        """
        conn = await self._c()
        cur = await conn.execute(
            "INSERT OR IGNORE INTO squid_broadcasts (trade_key, broadcast_at) VALUES (?,?)",
            (str(trade_key), time.time()),
        )
        await conn.commit()
        return cur.rowcount > 0

    # -- trades ----------------------------------------------------------------
    async def insert_trade(self, **kw: Any) -> int:
        conn = await self._c()
        cur = await conn.execute(
            "INSERT INTO squid_trades (ticker, side, action, real_qty, entry_cents, "
            "theo_tier, theo_wager, theo_contracts, status, exit_cents, theo_pnl, "
            "tg_chat_id, tg_thread_id, tg_message_id, opened_at, closed_at, "
            "flip_group_id, parent_trade_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                kw.get("ticker", ""), kw.get("side", ""), kw.get("action", "buy"),
                int(kw.get("real_qty", 0)), int(kw.get("entry_cents", 0)),
                kw.get("theo_tier", "1U"), float(kw.get("theo_wager", 0)),
                int(kw.get("theo_contracts", 0)), kw.get("status", "OPEN"),
                kw.get("exit_cents"), kw.get("theo_pnl"),
                kw.get("tg_chat_id", ""), kw.get("tg_thread_id", ""),
                kw.get("tg_message_id", ""), kw.get("opened_at", time.time()),
                kw.get("closed_at"),
                kw.get("flip_group_id", ""), kw.get("parent_trade_id"),
            ),
        )
        await conn.commit()
        return cur.lastrowid

    async def get_open_trade(self, ticker: str, side: str) -> dict[str, Any] | None:
        conn = await self._c()
        cur = await conn.execute(
            "SELECT * FROM squid_trades WHERE status='OPEN' AND ticker=? AND side=? "
            "ORDER BY id DESC LIMIT 1",
            (ticker, side),
        )
        r = await cur.fetchone()
        return dict(r) if r else None

    async def list_open_trades(self) -> list[dict[str, Any]]:
        conn = await self._c()
        cur = await conn.execute("SELECT * FROM squid_trades WHERE status='OPEN'")
        return [dict(r) for r in await cur.fetchall()]

    async def update_trade(self, trade_id: int, **kw: Any) -> None:
        conn = await self._c()
        sets, vals = [], []
        for col in ("action", "real_qty", "entry_cents", "theo_tier", "theo_wager",
                    "theo_contracts", "status", "exit_cents", "theo_pnl",
                    "tg_message_id", "closed_at", "flip_group_id", "parent_trade_id"):
            if col in kw:
                sets.append(f"{col}=?")
                vals.append(kw[col])
        if not sets:
            return
        vals.append(trade_id)
        await conn.execute(f"UPDATE squid_trades SET {', '.join(sets)} WHERE id=?", vals)
        await conn.commit()

    async def stats(self) -> dict[str, Any]:
        conn = await self._c()
        open_n = (await conn.execute("SELECT COUNT(*) FROM squid_trades WHERE status='OPEN'")).fetchone()[0]
        closed = (await conn.execute(
            "SELECT COUNT(*), SUM(theo_pnl) FROM squid_trades WHERE status IN ('CLOSED','SETTLED')"
        )).fetchone()
        return {
            "open": open_n,
            "closed": closed[0] or 0,
            "theo_pnl": float(closed[1] or 0.0),
        }

    async def session_record(self) -> dict[str, Any]:
        """Running session record (wins/losses/net PnL) across closed+settled trades.

        A trade is a WIN when its theoretical PnL is >= 0, else a LOSS. Used by the
        premium "Private Trading Desk" settlement card's running session line.
        """
        conn = await self._c()
        rows = await (await conn.execute(
            "SELECT theo_pnl FROM squid_trades "
            "WHERE status IN ('CLOSED','SETTLED') AND theo_pnl IS NOT NULL"
        )).fetchall()
        wins = losses = 0
        net = 0.0
        for r in rows:
            pnl = float(r["theo_pnl"])
            net += pnl
            if pnl >= 0:
                wins += 1
            else:
                losses += 1
        return {"wins": wins, "losses": losses, "net_pnl": round(net, 2)}


__all__ = ["SquidDB"]
