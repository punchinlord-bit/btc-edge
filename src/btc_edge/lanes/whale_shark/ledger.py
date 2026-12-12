"""Whale Shark isolated SQLite ledger (``data/whale_shark_ledger.db``).

Records EVERY fill — paper or live — tagged with ``is_paper``. This DB is owned
entirely by the lane; it is never read or written by shark_bot, whale_bot, the
tenant vault, or the shared wallet stores. Paper rows (``is_paper=1``) must never
be mixed into any OTHER bot's live performance stats: :meth:`live_stats` here
exposes only Whale Shark's OWN live rows, and nothing outside this lane reads it.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from btc_edge.lanes.whale_shark.config import LEDGER_DB_PATH

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS whale_shark_fills (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        ticker TEXT NOT NULL,
        asset TEXT NOT NULL,
        venue TEXT NOT NULL DEFAULT 'kalshi',
        side TEXT NOT NULL,
        contracts INTEGER NOT NULL,
        entry_price_cents INTEGER NOT NULL,
        fee_cents INTEGER NOT NULL DEFAULT 0,
        is_paper INTEGER NOT NULL DEFAULT 1,
        edge_name TEXT NOT NULL DEFAULT '',
        order_id TEXT NOT NULL DEFAULT '',
        pnl_cents INTEGER,
        settlement_status TEXT NOT NULL DEFAULT 'OPEN'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ws_fills_paper ON whale_shark_fills(is_paper)",
    "CREATE INDEX IF NOT EXISTS idx_ws_fills_ticker ON whale_shark_fills(ticker)",
    # Forward live-market tick log (Coinbase/Kraken spot, Deribit DVOL,
    # Polymarket odds, Kalshi order-book snapshots). Read-only market data,
    # never an order — purely for paper-mode telemetry/backfill.
    """
    CREATE TABLE IF NOT EXISTS whale_shark_ticks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        source TEXT NOT NULL,
        payload_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ws_ticks_source ON whale_shark_ticks(source)",
    # Funnel telemetry: one bounded counter row per (hour, reason, asset, tier).
    """
    CREATE TABLE IF NOT EXISTS whale_shark_reasons (
        hour_ts INTEGER NOT NULL,
        reason TEXT NOT NULL,
        asset TEXT NOT NULL DEFAULT '',
        tier TEXT NOT NULL DEFAULT '',
        n INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (hour_ts, reason, asset, tier)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ws_ticks_ts ON whale_shark_ticks(ts)",
)


class WhaleSharkLedger:
    """Thread-safe, lane-private fill ledger."""

    def __init__(self, path: str | Path = LEDGER_DB_PATH) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            for statement in _SCHEMA:
                self._conn.execute(statement)
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(whale_shark_fills)")}
            if "tier" not in cols:  # additive migration; old rows stay '' (untagged)
                self._conn.execute(
                    "ALTER TABLE whale_shark_fills ADD COLUMN tier TEXT NOT NULL DEFAULT ''"
                )
            self._conn.commit()

    def record_reason(
        self, reason: str, *, asset: str = "", tier: str = "", ts: float | None = None,
    ) -> None:
        """Count one funnel outcome (abstain / skip / block / fill) for the hour."""
        hour = int(float(ts if ts is not None else time.time()) // 3600 * 3600)
        with self._lock:
            self._conn.execute(
                "INSERT INTO whale_shark_reasons (hour_ts, reason, asset, tier, n) "
                "VALUES (?,?,?,?,1) ON CONFLICT(hour_ts, reason, asset, tier) "
                "DO UPDATE SET n = n + 1",
                (hour, str(reason or "unknown")[:80], str(asset or "").upper(), str(tier or "")),
            )
            self._conn.commit()

    def reason_counts(self, since_ts: float = 0.0) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT reason, SUM(n) FROM whale_shark_reasons WHERE hour_ts >= ? GROUP BY reason",
                (int(since_ts // 3600 * 3600),),
            ).fetchall()
        return {str(r[0]): int(r[1]) for r in rows}

    def tier_stats(self, *, is_paper: bool = True) -> dict[str, dict[str, Any]]:
        """Per-tier settled counts / win rate / net P&L (``''`` = untagged legacy)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT tier, COUNT(*), SUM(CASE WHEN pnl_cents > 0 THEN 1 ELSE 0 END), "
                "COALESCE(SUM(pnl_cents), 0) FROM whale_shark_fills "
                "WHERE is_paper=? AND pnl_cents IS NOT NULL GROUP BY tier",
                (1 if is_paper else 0,),
            ).fetchall()
        return {
            str(r[0]): {"n": int(r[1]), "win_rate": (int(r[2]) / int(r[1])) if r[1] else 0.0,
                        "net_pnl_cents": int(r[3])}
            for r in rows
        }

    def record_fill(
        self,
        *,
        ticker: str,
        asset: str,
        side: str,
        contracts: int,
        entry_price_cents: int,
        fee_cents: int,
        is_paper: bool,
        edge_name: str = "",
        order_id: str = "",
        venue: str = "kalshi",
        ts: float | None = None,
        tier: str = "",
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO whale_shark_fills "
                "(ts, ticker, asset, venue, side, contracts, entry_price_cents, "
                " fee_cents, is_paper, edge_name, order_id, tier) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    float(ts if ts is not None else time.time()),
                    str(ticker).upper(),
                    str(asset).upper(),
                    str(venue),
                    str(side).lower(),
                    int(contracts),
                    int(entry_price_cents),
                    int(fee_cents),
                    1 if is_paper else 0,
                    str(edge_name),
                    str(order_id),
                    str(tier or ""),
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def settle_fill(self, fill_id: int, *, pnl_cents: int, won: bool) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE whale_shark_fills SET pnl_cents=?, settlement_status=? WHERE id=?",
                (int(pnl_cents), "WON" if won else "LOST", int(fill_id)),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def settle_open_fills(self, market_ticker: str, side_won: str) -> int:
        """Settle every OPEN fill for ONE market/window against the winning side.

        A fill on ``side`` wins when ``side == side_won``: a win pays $1/contract
        (100 cents) minus the entry cost; a loss returns ``-entry_cost``. Returns
        the number of fills settled.

        ``market_ticker`` scopes the settlement to a SINGLE window (the Kalshi
        ticker is the window identity), so a Window A fill is never settled when
        Window B closes. This is the missing settlement hook that left the
        ``cleansebtcbot`` scorecard stuck at ``0-0``.
        """
        ticker = str(market_ticker or "").strip().upper()
        side = str(side_won or "").strip().lower()
        if not ticker or side not in ("yes", "no"):
            return 0
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, side, contracts, entry_price_cents FROM whale_shark_fills "
                "WHERE ticker=? AND settlement_status='OPEN'",
                (ticker,),
            ).fetchall()
        settled = 0
        for r in rows:
            won = str(r["side"]).lower() == side
            contracts = int(r["contracts"] or 0)
            entry = int(r["entry_price_cents"] or 0)
            payout = contracts * 100 if won else 0
            pnl = payout - contracts * entry
            if self.settle_fill(int(r["id"]), pnl_cents=pnl, won=won):
                settled += 1
        return settled

    def open_tickers(self) -> list[str]:
        """Distinct tickers that still have OPEN fills (for orphan reconciliation)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT ticker FROM whale_shark_fills WHERE settlement_status='OPEN'"
            ).fetchall()
        return sorted(str(r["ticker"]) for r in rows if r["ticker"])

    def expire_open_fills(self, market_ticker: str) -> int:
        """Mark OPEN fills for ``market_ticker`` as EXPIRED (outcome unavailable).

        Used by the startup/loop reconciliation to quarantine orphaned OPEN rows
        from a prior window whose outcome can no longer be resolved — they are
        excluded from W/L counts (``paper_stats`` sums WON/LOST only) so they can
        never leak into the next window's settlement.
        """
        ticker = str(market_ticker or "").strip().upper()
        if not ticker:
            return 0
        with self._lock:
            cur = self._conn.execute(
                "UPDATE whale_shark_fills SET settlement_status='EXPIRED' "
                "WHERE ticker=? AND settlement_status='OPEN'",
                (ticker,),
            )
            self._conn.commit()
            return cur.rowcount

    def log_tick(
        self, *, source: str, payload: dict[str, Any], ts: float | None = None,
        max_rows_per_source: int = 20000,
    ) -> int:
        """Append one forward market tick (Coinbase/Kraken/Deribit/Polymarket/Kalshi).

        Read-only market-data telemetry only — never an order. Prunes the oldest
        rows for ``source`` beyond ``max_rows_per_source`` so the log stays bounded
        under a continuously-running paper loop.
        """
        import json

        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO whale_shark_ticks (ts, source, payload_json) VALUES (?,?,?)",
                (float(ts if ts is not None else time.time()), str(source), json.dumps(payload)[:4000]),
            )
            self._conn.execute(
                "DELETE FROM whale_shark_ticks WHERE source=? AND id NOT IN ("
                " SELECT id FROM whale_shark_ticks WHERE source=? "
                " ORDER BY id DESC LIMIT ?)",
                (str(source), str(source), int(max_rows_per_source)),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def tick_counts(self) -> dict[str, int]:
        """Row count per tick source (for telemetry/status display)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT source, COUNT(*) AS n FROM whale_shark_ticks GROUP BY source"
            ).fetchall()
        return {str(r["source"]): int(r["n"]) for r in rows}

    def latest_tick(self, source: str) -> dict[str, Any] | None:
        """Most recent tick payload for ``source`` (for health display)."""
        import json

        with self._lock:
            row = self._conn.execute(
                "SELECT ts, payload_json FROM whale_shark_ticks WHERE source=? "
                "ORDER BY id DESC LIMIT 1",
                (str(source),),
            ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            payload = {}
        return {"ts": float(row["ts"]), "payload": payload}

    def _stats(self, is_paper: int) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n, "
                "COALESCE(SUM(CASE WHEN settlement_status='WON' THEN 1 ELSE 0 END),0) AS wins, "
                "COALESCE(SUM(CASE WHEN settlement_status='LOST' THEN 1 ELSE 0 END),0) AS losses, "
                "COALESCE(SUM(COALESCE(pnl_cents,0)),0) AS pnl_cents "
                "FROM whale_shark_fills WHERE is_paper=?",
                (int(is_paper),),
            ).fetchone()
        return {
            "n": int(row["n"] or 0),
            "wins": int(row["wins"] or 0),
            "losses": int(row["losses"] or 0),
            "pnl_cents": int(row["pnl_cents"] or 0),
            "is_paper": bool(is_paper),
        }

    def reconciliation_totals(self, is_paper: bool = True) -> dict[str, int]:
        """Fee-inclusive settled PnL + open cost basis, for wallet/ledger reconciliation.

        ``pnl_cents`` stored per fill excludes the fee, so the NET figure here
        subtracts ``fee_cents`` of every SETTLED (WON/LOST) fill.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT "
                "COALESCE(SUM(CASE WHEN settlement_status IN ('WON','LOST') "
                "  THEN COALESCE(pnl_cents,0) - fee_cents ELSE 0 END),0) AS net_pnl, "
                "COALESCE(SUM(CASE WHEN settlement_status='OPEN' "
                "  THEN contracts*entry_price_cents + fee_cents ELSE 0 END),0) AS open_cost, "
                "COALESCE(SUM(CASE WHEN settlement_status='OPEN' THEN 1 ELSE 0 END),0) AS open_n, "
                "COALESCE(SUM(CASE WHEN settlement_status IN ('WON','LOST') THEN 1 ELSE 0 END),0) "
                "  AS settled_n "
                "FROM whale_shark_fills WHERE is_paper=?",
                (1 if is_paper else 0,),
            ).fetchone()
        return {
            "net_pnl_cents": int(row["net_pnl"]), "open_cost_cents": int(row["open_cost"]),
            "open_n": int(row["open_n"]), "settled_n": int(row["settled_n"]),
        }

    def paper_stats(self) -> dict[str, Any]:
        """Whale Shark PAPER performance (NEVER mixed into live bot ads)."""
        return self._stats(1)

    def live_stats(self) -> dict[str, Any]:
        """Whale Shark OWN live performance (only ever read by this lane)."""
        return self._stats(0)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


__all__ = ["WhaleSharkLedger"]
