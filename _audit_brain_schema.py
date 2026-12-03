"""Inspect the brain dataset schema + feature pipeline for the leakage audit."""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

conn = sqlite3.connect("data/brain_dataset.db")
conn.row_factory = sqlite3.Row
tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
print("TABLES:", tables)
for t in tables:
    cols = [d[1] for d in conn.execute(f"PRAGMA table_info({t})").fetchall()]
    n = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    print(f"\n[{t}] rows={n} cols={cols}")

# Dump a few sample rows from the main table(s)
for t in tables:
    try:
        rows = conn.execute(f"SELECT * FROM {t} LIMIT 2").fetchall()
        for r in rows:
            print(f"\n--- {t} sample ---")
            print(dict(r))
    except Exception as e:
        print(f"{t} sample error: {e}")
