"""SQLite persistence for fee-aware per-(venue, regime) shadow rollups.

Writes into ``data/btc_15m_brain.db`` — the same file ``auto_tuner`` reads — with
``journal_mode=WAL`` + ``busy_timeout`` so a concurrent reader can never trip
``database is locked``. The rollup is the TRUE mean net PnL per contract after the
taker fee curve AND a slippage buffer; it is NOT the ``(wins-losses)/samples``
proxy, which only equals edge at a $0.50 entry.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_SHADOW_DB = "data/btc_15m_brain.db"
#: Per-contract slippage buffer charged on top of the taker fee curve.
#: 0 since Wave 3: the shadow entry IS the executable ask (the spread is already
#: paid), so an extra flat 1.5c double-counted execution cost on every contract.
SLIPPAGE_BUFFER = 0.0
#: Minimum decision-time net edge for a "candidate" (near-miss) signal: 1.5c.
CANDIDATE_MIN_EDGE = 0.015
#: Tradable band — only entries inside [0.10, 0.72] count as "tradable".
TRADABLE_LO = 0.10
TRADABLE_HI = 0.72

_SCHEMA = (
    "PRAGMA journal_mode=WAL;",
    "PRAGMA busy_timeout=5000;",
    """
    CREATE TABLE IF NOT EXISTS shadow_regime_rollups (
        venue TEXT NOT NULL,
        regime TEXT NOT NULL,
        samples INTEGER NOT NULL,
        wins INTEGER NOT NULL,
        losses INTEGER NOT NULL,
        avg_entry_price REAL NOT NULL,
        realized_net_edge REAL NOT NULL,
        tradable_samples INTEGER NOT NULL,
        tradable_avg_entry REAL NOT NULL,
        shadow_pnl_usd REAL NOT NULL,
        candidate_samples INTEGER NOT NULL DEFAULT 0,
        candidate_wins INTEGER NOT NULL DEFAULT 0,
        candidate_avg_entry REAL NOT NULL DEFAULT 0.0,
        candidate_net_edge REAL NOT NULL DEFAULT 0.0,
        updated_at REAL NOT NULL,
        PRIMARY KEY (venue, regime)
    );
    """,
)


def fee_per_contract(entry_price: float) -> float:
    """Kalshi quadratic taker fee per contract (``ceil(0.07*p*(1-p)*100)/100``)."""
    from btc_edge.backtest.fee_models import kalshi_taker_fee_per_contract

    p = min(0.99, max(0.01, float(entry_price)))
    return kalshi_taker_fee_per_contract(p)


def net_pnl_per_contract(won: bool, entry_price: float) -> float:
    """TRUE per-contract net PnL: payout - entry - taker fee - slippage buffer.

    The old ``(wins - losses) / samples`` proxy is wrong at any entry != 0.50: a
    $1.00 win on a 95c entry is only +5c gross, not +50c.
    """
    payout = 1.0 if won else 0.0
    return payout - float(entry_price) - fee_per_contract(entry_price) - SLIPPAGE_BUFFER


def is_tradable(entry_price: float) -> bool:
    return TRADABLE_LO <= float(entry_price) <= TRADABLE_HI


#: Candidate (near-miss) columns added on top of the original schema. Applied with
#: ``ALTER TABLE ADD COLUMN`` so an already-migrated ``shadow_regime_rollups`` table
#: keeps its data.
_CANDIDATE_COLUMNS = (
    ("candidate_samples", "INTEGER NOT NULL DEFAULT 0"),
    ("candidate_wins", "INTEGER NOT NULL DEFAULT 0"),
    ("candidate_avg_entry", "REAL NOT NULL DEFAULT 0.0"),
    ("candidate_net_edge", "REAL NOT NULL DEFAULT 0.0"),
)


def _ensure_candidate_columns(conn: sqlite3.Connection) -> None:
    existing = {row[1] for row in conn.execute("PRAGMA table_info(shadow_regime_rollups)")}
    for name, decl in _CANDIDATE_COLUMNS:
        if name not in existing:
            conn.execute(f"ALTER TABLE shadow_regime_rollups ADD COLUMN {name} {decl}")


class ShadowRegimeStore:
    """WAL-mode writer for ``shadow_regime_rollups`` (idempotent atomic upserts)."""

    def __init__(self, path: str | Path = DEFAULT_SHADOW_DB) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._path), timeout=5.0)
        with self._lock:
            for statement in _SCHEMA:
                self._conn.execute(statement)
            _ensure_candidate_columns(self._conn)
            self._conn.commit()

    def upsert(self, row: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO shadow_regime_rollups
                    (venue, regime, samples, wins, losses, avg_entry_price,
                     realized_net_edge, tradable_samples, tradable_avg_entry,
                     shadow_pnl_usd, candidate_samples, candidate_wins,
                     candidate_avg_entry, candidate_net_edge, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(venue, regime) DO UPDATE SET
                    samples=excluded.samples,
                    wins=excluded.wins,
                    losses=excluded.losses,
                    avg_entry_price=excluded.avg_entry_price,
                    realized_net_edge=excluded.realized_net_edge,
                    tradable_samples=excluded.tradable_samples,
                    tradable_avg_entry=excluded.tradable_avg_entry,
                    shadow_pnl_usd=excluded.shadow_pnl_usd,
                    candidate_samples=excluded.candidate_samples,
                    candidate_wins=excluded.candidate_wins,
                    candidate_avg_entry=excluded.candidate_avg_entry,
                    candidate_net_edge=excluded.candidate_net_edge,
                    updated_at=excluded.updated_at
                """,
                (
                    row["venue"],
                    row["regime"],
                    int(row["samples"]),
                    int(row["wins"]),
                    int(row["losses"]),
                    float(row["avg_entry_price"]),
                    float(row["realized_net_edge"]),
                    int(row["tradable_samples"]),
                    float(row["tradable_avg_entry"]),
                    float(row["shadow_pnl_usd"]),
                    int(row["candidate_samples"]),
                    int(row["candidate_wins"]),
                    float(row["candidate_avg_entry"]),
                    float(row["candidate_net_edge"]),
                    float(row["updated_at"]),
                ),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_store: ShadowRegimeStore | None = None


def get_shadow_regime_store() -> ShadowRegimeStore:
    global _store
    if _store is None:
        _store = ShadowRegimeStore()
    return _store


def aggregate_regime_rollups(ledger: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compute per-(venue, regime) fee-aware rollups from the JSON ledger.

    * ``approved`` metrics count APPROVED, SETTLED trades with a real entry price in
      ``(0.0, 1.0)`` only. ``SHADOW_FILTERED`` (``approved=False``) and any synthetic
      ``no_ask=1.0`` entry never pollute these.
    * ``candidate`` metrics count EVERY non-synthetic signal inside the tradable band
      whose decision-time ``net_edge >= CANDIDATE_MIN_EDGE`` (0.015) — approved or
      not — so a near-miss 2-4.4% signal is still measured per regime without risking
      live capital.
    """
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for trade in ledger:
        if trade.get("status") != "SETTLED":
            continue
        try:
            entry = float(trade.get("entry_price"))
        except (TypeError, ValueError):
            continue
        if not (0.0 < entry < 1.0):
            continue
        won = bool(trade.get("won"))
        venue = str(trade.get("venue") or "unknown")
        regime = str(trade.get("regime") or "unknown")
        bucket = buckets.setdefault(
            (venue, regime),
            {
                "venue": venue,
                "regime": regime,
                "samples": 0,
                "wins": 0,
                "losses": 0,
                "entry_sum": 0.0,
                "edge_sum": 0.0,
                "tradable_samples": 0,
                "tradable_entry_sum": 0.0,
                "pnl_sum": 0.0,
                "cand_samples": 0,
                "cand_wins": 0,
                "cand_entry_sum": 0.0,
                "cand_edge_sum": 0.0,
            },
        )
        if trade.get("approved"):
            bucket["samples"] += 1
            bucket["wins"] += 1 if won else 0
            bucket["losses"] += 0 if won else 1
            bucket["entry_sum"] += entry
            edge = net_pnl_per_contract(won, entry)
            bucket["edge_sum"] += edge
            bucket["pnl_sum"] += edge
            if is_tradable(entry):
                bucket["tradable_samples"] += 1
                bucket["tradable_entry_sum"] += entry
        try:
            gate_edge = float(trade.get("net_edge") or 0.0)
        except (TypeError, ValueError):
            gate_edge = 0.0
        if is_tradable(entry) and gate_edge >= CANDIDATE_MIN_EDGE:
            bucket["cand_samples"] += 1
            bucket["cand_wins"] += 1 if won else 0
            bucket["cand_entry_sum"] += entry
            bucket["cand_edge_sum"] += net_pnl_per_contract(won, entry)

    rows: list[dict[str, Any]] = []
    for bucket in buckets.values():
        n = max(1, bucket["samples"])
        tn = max(1, bucket["tradable_samples"])
        cn = max(1, bucket["cand_samples"])
        rows.append(
            {
                "venue": bucket["venue"],
                "regime": bucket["regime"],
                "samples": bucket["samples"],
                "wins": bucket["wins"],
                "losses": bucket["losses"],
                "avg_entry_price": round(bucket["entry_sum"] / n, 4),
                "realized_net_edge": round(bucket["edge_sum"] / n, 4),
                "tradable_samples": bucket["tradable_samples"],
                "tradable_avg_entry": round(bucket["tradable_entry_sum"] / tn, 4),
                "shadow_pnl_usd": round(bucket["pnl_sum"], 4),
                "candidate_samples": bucket["cand_samples"],
                "candidate_wins": bucket["cand_wins"],
                "candidate_avg_entry": round(bucket["cand_entry_sum"] / cn, 4),
                "candidate_net_edge": round(bucket["cand_edge_sum"] / cn, 4),
                "updated_at": time.time(),
            }
        )
    return rows

