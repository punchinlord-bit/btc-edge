"""READ-ONLY access to the leak-free Whale Shark research datasets.

Opens ``data/whale_shark_clean_dataset.db`` (12,220 leak-free rows) and the
``knights_ledger_signals`` table (4,815 rows) with SQLite ``mode=ro`` so the
research harness can NEVER mutate them. The quarantined leaked artifacts
(``tuned_params.LEAKED.bak.json`` / ``brain_state.LEAKED.bak.json``) are never
touched here.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from btc_edge.lanes.whale_shark.config import CLEAN_DATASET_DB, KNIGHTS_SIGNALS_DB


def _connect_ro(path: str | Path) -> sqlite3.Connection:
    """Open a database strictly read-only (URI ``mode=ro``)."""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def load_clean_rows(limit: int | None = None) -> list[dict[str, Any]]:
    """Leak-free settled rows (features + whale signal columns)."""
    conn = _connect_ro(CLEAN_DATASET_DB)
    try:
        sql = "SELECT * FROM clean_rows ORDER BY ts ASC"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return [dict(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def load_knights_signals(limit: int | None = None) -> list[dict[str, Any]]:
    """Whale signal rows (strictly closed_before(ts); read-only)."""
    conn = _connect_ro(KNIGHTS_SIGNALS_DB)
    try:
        sql = "SELECT * FROM knights_ledger_signals"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return [dict(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def load_snapshots(limit: int | None = None) -> list[dict[str, Any]]:
    """Read-only ``window_snapshots`` rows (carries bid_ask_spread + book_imbalance).

    This is the ONLY source of order-book microstructure in the historical set.
    Live spot/IV/cross-venue feeds are NOT present here (see research/README notes);
    edges needing them must SKIP rather than fabricate.
    """
    conn = _connect_ro(KNIGHTS_SIGNALS_DB)
    try:
        sql = (
            "SELECT window_id, asset, venue, market_mid, bid_ask_spread, "
            "book_imbalance, btc_velocity_15s_bps, ts FROM window_snapshots "
            "ORDER BY ts ASC"
        )
        if limit:
            sql += f" LIMIT {int(limit)}"
        return [dict(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def load_outcomes_by_window() -> dict[tuple[int, str], int]:
    """``(window_id, asset) -> outcome`` from the read-only outcomes table."""
    conn = _connect_ro(KNIGHTS_SIGNALS_DB)
    try:
        out: dict[tuple[int, str], int] = {}
        for r in conn.execute(
            "SELECT window_id, asset, outcome FROM window_outcomes WHERE outcome IS NOT NULL"
        ).fetchall():
            out[(int(r["window_id"]), str(r["asset"]).upper())] = int(r["outcome"])
        return out
    finally:
        conn.close()


def knights_signals_by_window() -> dict[tuple[int, str], list[dict[str, Any]]]:
    """``(window_id, asset) -> [signals]`` keyed for leak-free confluence joins.

    Only the whale ``side`` + ``signal_ts`` are returned (never the leaked
    ``distance_from_strike_pct`` from the old features_json).
    """
    conn = _connect_ro(KNIGHTS_SIGNALS_DB)
    try:
        by: dict[tuple[int, str], list[dict[str, Any]]] = {}
        for r in conn.execute(
            "SELECT window_id, asset, signal_ts, side FROM knights_ledger_signals"
        ).fetchall():
            key = (int(r["window_id"]), str(r["asset"]).upper())
            side = str(r["side"] or "").strip().lower()
            if side not in ("yes", "no", "up", "down"):
                continue
            by.setdefault(key, []).append(
                {"signal_ts": float(r["signal_ts"] or 0.0), "side": side}
            )
        return by
    finally:
        conn.close()


__all__ = [
    "knights_signals_by_window",
    "load_clean_rows",
    "load_knights_signals",
    "load_outcomes_by_window",
    "load_snapshots",
]

