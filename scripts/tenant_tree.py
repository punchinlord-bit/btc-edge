"""Print the unified account tree (admin operator view, read-only, no secrets).

    python scripts/tenant_tree.py            # human table
    python scripts/tenant_tree.py --json     # machine-readable
    python scripts/tenant_tree.py --db PATH  # another tree file

Opens the SQLite file READ-ONLY (``mode=ro``): this script can never mutate the
tree. Telegram ids are masked; no credential material is stored in the tree.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from btc_edge.accounts.tenant_tree import _row_to_node  # noqa: E402

DEFAULT_DB = ROOT / "data" / "tenant_tree.db"


def load(db: Path) -> list:
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM tenant_nodes ORDER BY created_at, tenant_id").fetchall()
    finally:
        conn.close()
    return [_row_to_node(r) for r in rows]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if not args.db.exists():
        print(f"no tenant tree at {args.db}", file=sys.stderr)
        return 1
    nodes = load(args.db)
    if args.json:
        print(json.dumps([n.public_dict() for n in nodes], indent=2, default=str))
        return 0
    print(f"{'TENANT':<18} {'TIER':<18} {'STATUS':<14} {'TRADE':<6} {'AUTH':<5} "
          f"{'TG':<8} {'EXPIRES':<10} LANES")
    for n in nodes:
        d = n.public_dict()
        exp = time.strftime("%Y-%m-%d", time.gmtime(n.expires_at)) if n.expires_at else "never"
        lanes = ",".join(sorted(n.capabilities.allowed_lanes)) or "-"
        print(f"{d['tenant_id']:<18} {d['tier']:<18} {d['status']:<14} "
              f"{'ON' if d['trading_enabled'] else 'off':<6} "
              f"{'ok' if d['wallet_auth_ok'] else '-':<5} {d['telegram']:<8} {exp:<10} {lanes}")
    tiers: dict[str, int] = {}
    for n in nodes:
        tiers[n.tier] = tiers.get(n.tier, 0) + 1
    print("\n" + " · ".join(f"{k}: {v}" for k, v in sorted(tiers.items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
