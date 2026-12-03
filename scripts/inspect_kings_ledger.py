"""Read-only inspector for the KingsPicks ledger tables.

Prints table names, row counts, and the most recent rows of the signal /
trade tables so we can see whether a Discord call was ever ingested.
"""

from __future__ import annotations

import sqlite3

DBS = ["data/kings_picks_audit.db", "data/kings_picks_grader.db"]


def show(db: str) -> None:
    print("=" * 78)
    print("DB:", db)
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except Exception as exc:  # noqa: BLE001 - read-only inspection
        print("  OPEN FAIL", type(exc).__name__, exc)
        return
    cur = con.cursor()
    tables = [
        r[0]
        for r in cur.execute(
            "select name from sqlite_master where type='table' order by name"
        )
    ]
    for t in tables:
        try:
            n = cur.execute(f"select count(*) from {t}").fetchone()[0]  # noqa: S608
        except Exception as exc:  # noqa: BLE001
            print(f"  {t:<28} COUNT FAIL {exc}")
            continue
        print(f"  {t:<28} {n} rows")
        if any(k in t.lower() for k in ("signal", "call", "trade")):
            cols = [d[1] for d in cur.execute(f"select * from {t} limit 1").description]  # noqa: S608
            order = "rowid"
            if "created_at" in cols:
                order = "created_at"
            elif "ts" in cols:
                order = "ts"
            try:
                rows = cur.execute(
                    f"select * from {t} order by {order} desc limit 3"  # noqa: S608
                ).fetchall()
            except Exception as exc:  # noqa: BLE001
                print(f"      SELECT FAIL {exc}")
                continue
            print(f"      cols: {cols[:12]}")
            for r in rows:
                print(f"      -> {str(r)[:300]}")
    con.close()


def main() -> None:
    for db in DBS:
        show(db)


if __name__ == "__main__":
    main()
