#!/usr/bin/env python
"""Idempotent migration: make market_ask_up/down NULLABLE in the brain eval stores.

Phase 2B CHECK 1. Rebuilds the table preserving the composite PRIMARY KEY and all
other constraints, with a timestamped .bak backup first. Recovers from a prior
failed run (a leftover ``_old`` table) automatically.
"""
from __future__ import annotations

import re
import shutil
import sqlite3
import time
from pathlib import Path

DBS = ["data/btc_15m_brain.db", "data/btc_edge.db"]
TABLE = "btc_15m_window_evaluations"
NULLABLE = {"market_ask_up", "market_ask_down"}


def _needs_migration(con: sqlite3.Connection) -> bool:
    for cid, name, typ, notnull, dflt, pk in con.execute(f"PRAGMA table_info({TABLE})"):
        if name in NULLABLE and notnull != 0:
            return True
    return False


def _backup(path: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    bak = path.with_name(f"{path.name}.bak-{stamp}")
    shutil.copy2(str(path), str(bak))
    for suffix in ("-wal", "-shm"):
        side = path.with_name(path.name + suffix)
        if side.exists():
            shutil.copy2(str(side), str(bak.with_name(bak.name + suffix)))
    return bak


def migrate(db: str) -> None:
    path = Path(db)
    if not path.exists():
        print(f"[skip] {db} (missing)")
        return
    con = sqlite3.connect(str(path))

    def tables():
        return [r[0] for r in con.execute("select name from sqlite_master where type='table'")]

    # Recover from a previous failed run: a leftover ``_old`` table without the main.
    if f"{TABLE}_old" in tables() and TABLE not in tables():
        con.execute(f"ALTER TABLE {TABLE}_old RENAME TO {TABLE}")
        con.commit()
        print(f"[recover] {db}: renamed {TABLE}_old back to {TABLE}")

    if TABLE not in tables():
        print(f"[skip] {db} (no {TABLE})")
        con.close()
        return
    if not _needs_migration(con):
        print(f"[ok] {db}: {NULLABLE} already nullable — no-op")
        con.close()
        return

    bak = _backup(path)
    print(f"[backup] {db} -> {bak.name}")

    ddl = con.execute(f"select sql from sqlite_master where name='{TABLE}'").fetchone()[0]
    m = re.match(
        r'\s*CREATE\s+TABLE\s+["\']?' + re.escape(TABLE) + r'["\']?\s*(.*)',
        ddl, flags=re.IGNORECASE | re.DOTALL,
    )
    body = m.group(1)  # "(...columns... PRIMARY KEY (...))"
    for col in sorted(NULLABLE):
        body = re.sub(
            rf'\b{col}\s+FLOAT\s+NOT\s+NULL', col + " FLOAT", body, flags=re.IGNORECASE
        )

    new_table = f"{TABLE}_new"
    n_before = con.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
    with con:
        con.execute(f"CREATE TABLE {new_table} {body}")
        con.execute(f"INSERT INTO {new_table} SELECT * FROM {TABLE}")
        con.execute(f"DROP TABLE {TABLE}")
        con.execute(f"ALTER TABLE {new_table} RENAME TO {TABLE}")
    n_after = con.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
    assert n_after == n_before, f"row-count mismatch {n_before} -> {n_after}"
    con.close()
    print(f"[migrated] {db}: {NULLABLE} now nullable (rows preserved: {n_after})")


if __name__ == "__main__":
    for d in DBS:
        migrate(d)
    print("done")

