"""Arm every execution wallet for live trading and print the DB truth.

The engine refuses to transmit on an account whose ``wallet_configs.bot_enabled``
is 0. This script flips ADMIN / PARTNER / SHIPMATE to ``bot_enabled=1`` through
the *production* ``WalletConfigStore`` API (never raw SQL), then re-reads the
SQLite table so the operator sees exactly what the engine sees.

Idempotent: running it twice changes nothing after the first pass.

Usage::

    .venv\\Scripts\\python.exe scripts/ops_arm_wallets.py
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from btc_edge.kings_picks.wallet_store import (  # noqa: E402
    ADMIN_ACCOUNT_KEY,
    PARTNER_ACCOUNT_KEY,
    SHIPMATE_ACCOUNT_KEY,
    DEFAULT_WALLET_DB_PATH,
    WalletConfigStore,
)

ACCOUNTS = (ADMIN_ACCOUNT_KEY, PARTNER_ACCOUNT_KEY, SHIPMATE_ACCOUNT_KEY)


def main() -> int:
    store = WalletConfigStore()
    for account in ACCOUNTS:
        cfg = store.set_bot_enabled(account, True)
        print(f"ARMED {cfg.account_key}: bot_enabled={int(cfg.bot_enabled)}")

    db_path = ROOT / DEFAULT_WALLET_DB_PATH
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT account_key, bot_enabled, locked_reserve_pct, "
            "standard_alloc_pct, base_unit_pct FROM wallet_configs "
            "ORDER BY account_key"
        ).fetchall()
    finally:
        conn.close()

    print("\n--- live DB truth (data/wallet_configs.db) ---")
    print(f"{'ACCOUNT':<10}{'BOT':<5}{'LOCK%':<8}{'STD%':<8}{'UNIT%':<8}")
    ok = True
    for account_key, bot_enabled, lock, std, unit in rows:
        print(
            f"{account_key:<10}{int(bot_enabled):<5}"
            f"{float(lock) * 100:<8.0f}{float(std) * 100:<8.0f}"
            f"{float(unit) * 100:<8.0f}"
        )
        if account_key in ACCOUNTS and int(bot_enabled) != 1:
            ok = False

    seen = {r[0] for r in rows}
    missing = [a for a in ACCOUNTS if a not in seen]
    if missing:
        print(f"\nMISSING wallet rows: {missing}")
        ok = False

    print("\nALL_WALLETS_ARMED" if ok else "\nNOT_ARMED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
