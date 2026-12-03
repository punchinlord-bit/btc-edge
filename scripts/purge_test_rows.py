"""Purge leaked synthetic test rows from the live SQLite databases.

A test run leaked synthetic settlements (``KXBTC15M-FRESH``,
``KXBTCD-26NOV3008-T59699.99``) into the production stores. This script:

1. Backs up every targeted ``.db`` file (``*.db.bak-<ts>``).
2. Scans every table for rows whose ``ticker``/``market_ticker``/``call_id``
   matches a synthetic-test suffix (``-FRESH`` / ``-TEST`` / ``-MOCK`` / ``-FAKE``
   / ``-DEMO``) or the two exact leaked tickers.
3. Deletes the matching rows (and any OPEN/UNSETTLED rows for those tickers).

Dry-run by default; pass ``--apply`` to actually delete.
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import time
from pathlib import Path

DATA_DIR = Path("data")

#: Suffixes that mark a synthetic test fixture (never a real Kalshi ticker).
SYNTHETIC_SUFFIXES = ("-FRESH", "-TEST", "-MOCK", "-FAKE", "-DEMO", "-FIXTURE", "-STALE")

#: Exact tickers known to have leaked.
LEAKED_TICKERS = ("KXBTC15M-FRESH", "KXBTCD-26NOV3008-T59699.99")

#: Table -> ticker-like columns to scan.
TICKER_COLUMNS = {
    "wager_grade_announcements": ("ticker",),
    "whale_score_ledger": ("ticker", "call_id"),
    "whale_grader_ledger": ("ticker", "call_id"),
}


def _is_synthetic(value: str) -> bool:
    text = (value or "").strip().upper()
    if not text:
        return False
    if text in {t.upper() for t in LEAKED_TICKERS}:
        return True
    return any(text.endswith(s) for s in SYNTHETIC_SUFFIXES)


def _tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return [r[0] for r in rows]


def _ticker_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    known = TICKER_COLUMNS.get(table)
    if known:
        return list(known)
    cols = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return [c[1] for c in cols if c[1] in ("ticker", "market_ticker", "call_id", "ticker_id")]


def scan_db(path: Path, *, apply: bool) -> dict[str, int]:
    """Scan one DB; return {table: deleted_or_would_delete_count}."""
    conn = sqlite3.connect(str(path))
    result: dict[str, int] = {}
    for table in _tables(conn):
        cols = _ticker_columns(conn, table)
        if not cols:
            continue
        for col in cols:
            try:
                rows = conn.execute(f"SELECT {col} FROM {table}").fetchall()
            except sqlite3.OperationalError:
                continue
            hits = [r[0] for r in rows if _is_synthetic(r[0])]
            if not hits:
                continue
            result[table] = result.get(table, 0) + len(hits)
            if apply:
                for value in hits:
                    conn.execute(f"DELETE FROM {table} WHERE {col}=?", (value,))
    if apply:
        conn.commit()
    conn.close()
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="actually delete (default dry-run)")
    parser.add_argument("--db", nargs="*", help="specific DB files to scan (default: all)")
    args = parser.parse_args()

    dbs = [Path(p) for p in args.db] if args.db else sorted(DATA_DIR.glob("*.db"))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    total = 0
    for db in dbs:
        if not db.exists():
            continue
        if args.apply:
            shutil.copy2(db, f"{db}.bak-{stamp}")
        hits = scan_db(db, apply=args.apply)
        if hits:
            total += sum(hits.values())
            for table, count in hits.items():
                print(f"{'DELETED' if args.apply else 'WOULD-DELETE'} {db.name} :: {table} :: {count} row(s)")
    print(f"\n{'Purged' if args.apply else 'Would purge'} {total} synthetic row(s) across {len(dbs)} DB(s).")
    if not args.apply:
        print("Dry-run — re-run with --apply to delete (a backup is taken first).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
