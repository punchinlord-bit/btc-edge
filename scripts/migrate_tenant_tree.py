#!/usr/bin/env python
"""Build / refresh the unified Partner-status tenant tree (idempotent).

Imports the ADMIN root, the static ``.env`` member wallets and every tenant-vault
member into ``data/tenant_tree.db``. Existing nodes are NEVER overwritten, so a
re-run is always safe. Sources (``tenants.db`` / ``wallet_configs.db``) are
opened read-only.

``--retire-partner`` additionally deactivates the retired singular PARTNER slot
in live SQLite WITHOUT deleting history: its wallet_configs lane flags go to 0,
its Quartermaster config is disabled, and any stale PARTNER directional lease
(an expired test-pollution row) is removed.

Default is a DRY RUN; pass ``--apply`` to write. Output carries no secrets.

Usage:
    python scripts/migrate_tenant_tree.py                       # dry run
    python scripts/migrate_tenant_tree.py --apply --static-auth SHIPMATE --retire-partner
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

from btc_edge.accounts.migration import migrate_existing_members  # noqa: E402
from btc_edge.accounts.tenant_tree import TenantTreeStore  # noqa: E402

DATA = ROOT / "data"
PARTNER = "PARTNER"
_WALLET_FLAGS = (
    "bot_enabled", "shark_bot_enabled", "shark_hourly_enabled",
    "whale_hourly_enabled", "kraken_enabled",
)


def _retire_partner(apply: bool) -> list[str]:
    notes: list[str] = []
    wallet_db = DATA / "wallet_configs.db"
    if wallet_db.exists():
        with sqlite3.connect(wallet_db, timeout=30) as conn:
            conn.execute("PRAGMA busy_timeout=30000")
            row = conn.execute(
                f"SELECT {', '.join(_WALLET_FLAGS)} FROM wallet_configs WHERE account_key=?",
                (PARTNER,),
            ).fetchone()
            if row is None:
                notes.append("wallet_configs: no PARTNER row")
            elif any(row):
                flags = dict(zip(_WALLET_FLAGS, row, strict=True))
                notes.append(f"wallet_configs: PARTNER flags {flags} -> all 0")
                if apply:
                    conn.execute(
                        f"UPDATE wallet_configs SET {', '.join(f'{f}=0' for f in _WALLET_FLAGS)} "
                        "WHERE account_key=?",
                        (PARTNER,),
                    )
            else:
                notes.append("wallet_configs: PARTNER already fully disabled (row kept)")
    qm_db = DATA / "quartermaster.db"
    if qm_db.exists():
        with sqlite3.connect(qm_db, timeout=30) as conn:
            conn.execute("PRAGMA busy_timeout=30000")
            row = conn.execute(
                "SELECT config_json FROM qm_config WHERE wallet_id=?", (PARTNER,)
            ).fetchone()
            if row is None:
                notes.append("quartermaster: no PARTNER config")
            else:
                cfg = json.loads(row[0] or "{}")
                if cfg.get("enabled"):
                    notes.append("quartermaster: PARTNER enabled -> false (row kept)")
                    if apply:
                        cfg["enabled"] = False
                        conn.execute(
                            "UPDATE qm_config SET config_json=? WHERE wallet_id=?",
                            (json.dumps(cfg), PARTNER),
                        )
                else:
                    notes.append("quartermaster: PARTNER already disabled (row kept)")
    locks_db = DATA / "state_locks.db"
    if locks_db.exists():
        with sqlite3.connect(locks_db, timeout=30) as conn:
            conn.execute("PRAGMA busy_timeout=30000")
            stale = conn.execute(
                "SELECT COUNT(*) FROM directional_leases WHERE wallet_id=? AND expires < ?",
                (PARTNER, time.time()),
            ).fetchone()[0]
            notes.append(f"state_locks: {stale} expired PARTNER lease(s) to remove")
            if apply and stale:
                conn.execute(
                    "DELETE FROM directional_leases WHERE wallet_id=? AND expires < ?",
                    (PARTNER, time.time()),
                )
    return notes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    parser.add_argument(
        "--static-auth", action="append", default=[], metavar="ACCOUNT",
        help="static .env wallet whose credentials were verified (repeatable)",
    )
    parser.add_argument("--retire-partner", action="store_true")
    args = parser.parse_args()

    tree_path = DATA / "tenant_tree.db"
    if args.apply:
        store = TenantTreeStore(tree_path)
    else:
        # Dry run: migrate into a throwaway copy so nothing in data/ changes.
        import shutil
        import tempfile

        tmp = Path(tempfile.mkdtemp(prefix="tree_dry_"))
        if tree_path.exists():
            shutil.copy2(tree_path, tmp / "tenant_tree.db")
        store = TenantTreeStore(tmp / "tenant_tree.db")

    report = migrate_existing_members(
        store,
        tenants_db=DATA / "tenants.db",
        wallet_db=DATA / "wallet_configs.db",
        static_wallet_auth={k.upper(): True for k in args.static_auth},
    )
    mode = "APPLIED" if args.apply else "DRY RUN"
    print(f"[{mode}] tenant tree: {tree_path if args.apply else '(temp copy)'}")
    print(f"  created         : {report.created}")
    print(f"  already present : {report.already_present}")
    print(f"  skipped         : {report.skipped}")
    for node in store.list_all():
        d = node.public_dict()
        print(
            f"  - {d['tenant_id']:<18} role={d['role']:<7} tier={d['tier']:<18} "
            f"status={d['status']:<13} trading={d['trading_enabled']} tg={d['telegram']}"
        )
    if args.retire_partner:
        for note in _retire_partner(args.apply):
            print(f"  [retire-partner] {note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
