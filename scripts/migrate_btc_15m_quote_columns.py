#!/usr/bin/env python
"""Idempotent migration: add live-quote columns to btc_15m_window_evaluations.

Phase 3 TASK 2. Adds ``yes_bid``, ``no_bid``, ``spread_cents``, ``floor_strike``
(FLOAT, nullable) so the resolved-window ledger can persist real Kalshi
top-of-book. Safe + idempotent: timestamped .bak backup, skips columns that
already exist.
"""
from __future__ import annotations

import shutil
import sqlite3
import time
from pathlib import Path

DBS = ["data/btc_15m_brain.db", "data/btc_edge.db"]
TABLE = "btc_15m_window_evaluations"
COLS = ["yes_bid", "no_bid", "spread_cents", "floor_strike"]


def migrate(db: str) -> None:
    path = Path(db)
    if not path.exists():
        print(f"[skip] {db} (missing)")
        return
    con = sqlite3.connect(str(path))
    tables = [r[0] for r in con.execute("select name from sqlite_master where type='table'")]
    if TABLE not in tables:
        print(f"[skip] {db} (no {TABLE})")
        con.close()
        return
    existing = {r[1] for r in con.execute(f"PRAGMA table_info({TABLE})")}
    todo = [c for c in COLS if c not in existing]
    if not todo:
        print(f"[ok] {db}: {COLS} already present — no-op")
        con.close()
        return
    bak = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    con.close()
    shutil.copy2(str(path), str(bak))
    print(f"[backup] {db} -> {bak.name}")
    con = sqlite3.connect(str(path))
    with con:
        for c in todo:
            con.execute(f"ALTER TABLE {TABLE} ADD COLUMN {c} FLOAT")
    con.close()
    print(f"[migrated] {db}: added {todo}")


if __name__ == "__main__":
    for d in DBS:
        migrate(d)
    print("done")
