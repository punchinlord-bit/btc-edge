"""Standalone performance grader for KingsPicks whale calls.

Tracks every parsed ``#knigts-calls`` signal (executed AND shadow) in its own
SQLite store — separate from ``WhaleAlphaLogger``'s audit trail — then grades each
one against Kalshi's settled 15m market result. Exposes rolling win-rate + realized
PnL so the operator can see exactly how KingsPicks is doing, independent of the
baseline engine's own W/L ledger.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from btc_edge.kings_picks.signal_parser import KingsSignal

DEFAULT_GRADER_DB = "data/kings_picks_grader.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kings_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    strike REAL,
    entry_price REAL NOT NULL DEFAULT 0,
    contracts INTEGER NOT NULL DEFAULT 0,
    notional REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'shadow',
    order_id TEXT,
    raw_text TEXT,
    graded INTEGER NOT NULL DEFAULT 0,
    won INTEGER,
    pnl REAL
);
CREATE INDEX IF NOT EXISTS idx_kings_ungraded ON kings_trades (graded, ticker);
"""


def _market_result(m: dict[str, Any]) -> bool | None:
    """Return True if the settled market resolved YES, False if NO, else None."""
    r = m.get("result")
    if isinstance(r, str) and r.strip():
        return r.strip().lower() == "yes"
    r_yes = m.get("result_yes")
    if isinstance(r_yes, bool):
        return r_yes
    r_no = m.get("result_no")
    if isinstance(r_no, bool):
        return not r_no
    return None


class KingsPicksGrader:
    """Thread-safe SQLite ledger of KingsPicks signals + their settlement grade."""

    def __init__(self, db_path: str | Path = DEFAULT_GRADER_DB) -> None:
        self.path = Path(db_path)
        self._lock = threading.RLock()
        self._conn = self._open()

    def _open(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.executescript(_SCHEMA)
        conn.commit()
        return conn

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def record(
        self,
        signal: KingsSignal,
        ticker: str,
        *,
        outcome: str = "shadow",
        entry_price: float = 0.0,
        contracts: int = 0,
        notional: float = 0.0,
        order_id: str | None = None,
    ) -> int:
        """Persist one signal (executed or shadow) and return its row id."""
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO kings_trades "
                "(ts, ticker, side, strike, entry_price, contracts, notional, status, order_id, raw_text) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    time.time(),
                    ticker,
                    signal.side,
                    signal.strike_price,
                    float(entry_price),
                    int(contracts),
                    float(notional),
                    outcome,
                    order_id,
                    (signal.raw_text or "")[:400],
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def settle(self, ticker: str, market_won_yes: bool) -> int:
        """Grade every ungraded trade on ``ticker`` against the settled result."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, side, entry_price, contracts FROM kings_trades "
                "WHERE ticker=? AND graded=0",
                (ticker,),
            ).fetchall()
            n = 0
            for rid, side, entry, cnt in rows:
                won = (side == "yes") == market_won_yes
                pnl = (1.0 - float(entry)) * float(cnt) if won else -float(entry) * float(cnt)
                self._conn.execute(
                    "UPDATE kings_trades SET graded=1, won=?, pnl=? WHERE id=?",
                    (1 if won else 0, pnl, rid),
                )
                n += 1
            if n:
                self._conn.commit()
            return n

    def grade_from_settled_markets(self, markets: list[dict[str, Any]]) -> int:
        """Grade pending trades using Kalshi settled 15m markets (defensive parse)."""
        graded = 0
        for m in markets or []:
            ticker = m.get("ticker")
            won_yes = _market_result(m)
            if not ticker or won_yes is None:
                continue
            graded += self.settle(str(ticker), won_yes)
        return graded

    def stats(self) -> dict[str, Any]:
        """Aggregate KingsPicks performance (prediction W/L + realized PnL)."""
        with self._lock:
            total = self._conn.execute("SELECT COUNT(*) FROM kings_trades").fetchone()[0]
            graded = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(won), 0), "
                "COALESCE(SUM(CASE WHEN won=0 THEN 1 ELSE 0 END), 0), "
                "COALESCE(SUM(pnl), 0) FROM kings_trades WHERE graded=1"
            ).fetchone()
            executed = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(contracts), 0), COALESCE(SUM(notional), 0) "
                "FROM kings_trades WHERE status IN ('executed', 'placed')"
            ).fetchone()
        g_count, g_wins, g_losses, g_pnl = graded
        wins, losses = int(g_wins), int(g_losses)
        settled = wins + losses
        return {
            "total_calls": int(total),
            "executed_trades": int(executed[0]),
            "executed_contracts": int(executed[1]),
            "executed_notional_usd": round(float(executed[2]), 2),
            "graded": int(g_count),
            "wins": wins,
            "losses": losses,
            "win_rate": round(wins / settled, 4) if settled else None,
            "realized_pnl_usd": round(float(g_pnl), 2),
            "open_trades": int(total) - int(g_count),
        }

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        """Most recent graded calls (for the dashboard / Telegram)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT ticker, side, strike, entry_price, contracts, status, won, pnl, raw_text "
                "FROM kings_trades ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "ticker": r[0], "side": r[1], "strike": r[2], "entry_price": r[3],
                "contracts": r[4], "status": r[5], "won": r[6],
                "pnl": round(r[7], 2) if r[7] is not None else None,
                "raw_text": r[8],
            }
            for r in rows
        ]

