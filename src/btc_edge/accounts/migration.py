"""Idempotent import of every existing member into the unified tenant tree.

Reads the legacy stores READ-ONLY (``data/tenants.db`` vault rows and the static
``.env`` wallets in ``data/wallet_configs.db``) and creates one tree node per
member. Credentials, open positions, personality and allocation settings stay
exactly where they are; the tree only records role / tier / lifecycle.

Re-running is a no-op for every node that already exists
(:meth:`TenantTreeStore.insert_if_absent` never overwrites), so a later admin
change can never be clobbered by a second migration run.

Tier mapping preserves each member's CURRENT behaviour:

* vault ``plan_tier='picks'``            -> ``tier_1_signals`` (signals only)
* vault ``plan_tier='full'``             -> ``tier_2_automation``
* vault ``plan_tier='lifetime'``         -> ``tier_3_lifetime``
* vault full-access row with no plan tag -> ``tier_2_automation`` (grandfathered;
  ``membership_expires_at=0`` maps to a perpetual ``expires_at=None``)
* static ``.env`` wallets (SHIPMATE/KAIDONNO) -> ``tier_2_automation``

The retired ``PARTNER`` slot is never imported.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from btc_edge.accounts.tenant_tree import (
    ADMIN_TELEGRAM_ID,
    ADMIN_TENANT_ID,
    CRED_ENV_STATIC,
    CRED_NONE,
    CRED_TENANT_VAULT,
    ROLE_ADMIN,
    ROLE_PARTNER,
    STATUS_ACTIVE,
    STATUS_EXPIRED,
    STATUS_PENDING_SETUP,
    TIER_1_SIGNALS,
    TIER_2_AUTOMATION,
    TIER_3_LIFETIME,
    TIER_ADMIN_ROOT,
    TenantTreeStore,
)

logger = logging.getLogger(__name__)

#: Account keys that are NEVER imported (retired slots / placeholders).
RETIRED_ACCOUNT_KEYS: frozenset[str] = frozenset({"PARTNER", "NOBODY"})
#: Static ``.env``-credential wallets that are real members.
STATIC_MEMBER_KEYS: tuple[str, ...] = ("SHIPMATE", "KAIDONNO")
#: Known numeric ids for static wallets whose wallet_configs row carries none.
STATIC_KNOWN_TELEGRAM_IDS: dict[str, int] = {"KAIDONNO": 8276577597}


@dataclass
class MigrationReport:
    created: list[str] = field(default_factory=list)
    already_present: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "created": list(self.created),
            "already_present": list(self.already_present),
            "skipped": list(self.skipped),
        }


def _ro(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def vault_tier_for(plan_tier: Any) -> str:
    plan = str(plan_tier or "").strip().lower()
    if plan == "picks":
        return TIER_1_SIGNALS
    if plan == "lifetime":
        return TIER_3_LIFETIME
    return TIER_2_AUTOMATION


def migrate_existing_members(
    store: TenantTreeStore,
    *,
    tenants_db: str | Path = "data/tenants.db",
    wallet_db: str | Path = "data/wallet_configs.db",
    static_wallet_auth: dict[str, bool] | None = None,
    now: float | None = None,
) -> MigrationReport:
    """Import ADMIN root + every live member. Safe to call repeatedly."""
    import time

    now = time.time() if now is None else now
    static_wallet_auth = {k.upper(): bool(v) for k, v in (static_wallet_auth or {}).items()}
    report = MigrationReport()

    def _record(node_created: tuple[Any, bool]) -> None:
        node, created = node_created
        (report.created if created else report.already_present).append(node.tenant_id)

    _record(store.insert_if_absent(
        tenant_id=ADMIN_TENANT_ID,
        role=ROLE_ADMIN,
        tier=TIER_ADMIN_ROOT,
        status=STATUS_ACTIVE,
        telegram_user_id=ADMIN_TELEGRAM_ID,
        handle="admin",
        parent_account_id=None,
        trading_enabled=True,
        wallet_auth_ok=True,
        credential_source=CRED_ENV_STATIC,
        event="migrated",
    ))

    # --- static .env wallets ------------------------------------------------
    wconn = _ro(Path(wallet_db))
    wallet_rows: dict[str, sqlite3.Row] = {}
    if wconn is not None:
        try:
            for row in wconn.execute(
                "SELECT account_key, telegram_user_id, telegram_username FROM wallet_configs"
            ):
                wallet_rows[str(row["account_key"]).upper()] = row
        finally:
            wconn.close()
    for key in sorted(wallet_rows):
        if key in RETIRED_ACCOUNT_KEYS:
            report.skipped.append(key)
    for key in STATIC_MEMBER_KEYS:
        row = wallet_rows.get(key)
        tid = None
        handle = ""
        if row is not None:
            tid = int(row["telegram_user_id"]) if row["telegram_user_id"] is not None else None
            handle = str(row["telegram_username"] or "")
        tid = tid if tid is not None else STATIC_KNOWN_TELEGRAM_IDS.get(key)
        if row is None and tid is None:
            report.skipped.append(key)
            continue
        auth_ok = static_wallet_auth.get(key, False)
        _record(store.insert_if_absent(
            tenant_id=key,
            role=ROLE_PARTNER,
            tier=TIER_2_AUTOMATION,
            status=STATUS_ACTIVE if auth_ok else STATUS_PENDING_SETUP,
            telegram_user_id=tid,
            handle=handle or key.lower(),
            trading_enabled=auth_ok,
            wallet_auth_ok=auth_ok,
            credential_source=CRED_ENV_STATIC if auth_ok else CRED_NONE,
            status_reason="migrated static .env wallet",
            event="migrated",
        ))

    # --- tenant-vault members ----------------------------------------------
    tconn = _ro(Path(tenants_db))
    if tconn is not None:
        try:
            rows = tconn.execute(
                "SELECT telegram_id, username, account_key, keys_verified, "
                "membership_expires_at, plan_tier FROM tenants ORDER BY created_at"
            ).fetchall()
        finally:
            tconn.close()
        for row in rows:
            key = str(row["account_key"] or f"USER_{row['telegram_id']}").upper()
            if key in RETIRED_ACCOUNT_KEYS:
                report.skipped.append(key)
                continue
            tier = vault_tier_for(row["plan_tier"])
            raw_exp = int(row["membership_expires_at"] or 0)
            expires_at = float(raw_exp) if raw_exp > 0 else None
            verified = bool(row["keys_verified"])
            if expires_at is not None and expires_at <= now:
                status = STATUS_EXPIRED
            elif tier == TIER_1_SIGNALS or verified:
                status = STATUS_ACTIVE
            else:
                status = STATUS_PENDING_SETUP
            can_trade = tier != TIER_1_SIGNALS
            _record(store.insert_if_absent(
                tenant_id=key,
                role=ROLE_PARTNER,
                tier=tier,
                status=status,
                telegram_user_id=int(row["telegram_id"]),
                handle=str(row["username"] or ""),
                trading_enabled=bool(verified and can_trade),
                wallet_auth_ok=verified,
                credential_source=CRED_TENANT_VAULT if verified else CRED_NONE,
                expires_at=expires_at,
                status_reason="migrated tenant vault member",
                event="migrated",
            ))
    logger.info("tenant tree migration: %s", report.as_dict())
    return report


__all__ = [
    "MigrationReport", "RETIRED_ACCOUNT_KEYS", "STATIC_MEMBER_KEYS",
    "migrate_existing_members", "vault_tier_for",
]
