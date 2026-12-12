"""Keep the tenant tree in step with the legacy tenant vault (``data/tenants.db``).

The self-serve onboarding and paybot flows still write the encrypted vault (it
owns the member's Kalshi credentials). Every vault mutation calls into here so
the tree - which every fan-out consults - reflects it immediately:

* register / plan change -> node exists with the matching tier + expiry
* verified credentials   -> wallet auth OK, ``trading_enabled`` per tier
* wiped credentials      -> wallet auth failed, ``trading_enabled`` off
* removal                -> ``revoked`` (history kept, never selectable)

A sync failure is logged loudly and never breaks the vault write itself; the
member then simply stays ineligible for NEW entries (fail closed).
"""

from __future__ import annotations

import logging
import time
from typing import Any

from btc_edge.accounts.migration import vault_tier_for
from btc_edge.accounts.tenant_tree import (
    CRED_NONE,
    CRED_TENANT_VAULT,
    ROLE_PARTNER,
    STATUS_ACTIVE,
    STATUS_EXPIRED,
    STATUS_PENDING_SETUP,
    STATUS_REVOKED,
    TIER_1_SIGNALS,
    TenantNode,
    TenantTreeStore,
    get_tenant_tree,
)

logger = logging.getLogger(__name__)


def _key_for(profile: Any) -> str:
    key = str(getattr(profile, "account_key", "") or "").strip().upper()
    return key or f"USER_{int(profile.user_id)}"


def sync_profile(
    profile: Any, *, store: TenantTreeStore | None = None, paid_plan_write: bool = False
) -> TenantNode | None:
    """Create or update the tree node for one vault ``TenantProfile``.

    A ``revoked`` node is STICKY: re-registering, re-sending keys or any other
    vault edit never revives it. Only a paid plan write (``paid_plan_write``:
    the paybot/portal ``set_plan`` with a live expiry or lifetime) or an admin
    resume brings a revoked member back, and then only to ``pending_setup``.
    """
    if profile is None:
        return None
    tree = store or get_tenant_tree()
    try:
        key = _key_for(profile)
        plan = str(getattr(profile, "plan_tier", "") or "")
        tier = vault_tier_for(plan)
        raw_exp = int(getattr(profile, "membership_expires_at", 0) or 0)
        expires_at = float(raw_exp) if raw_exp > 0 else None
        verified = bool(getattr(getattr(profile, "kalshi", None), "verified", False))
        node = tree.get(key)
        if node is None:
            node, _ = tree.insert_if_absent(
                tenant_id=key,
                role=ROLE_PARTNER,
                tier=tier,
                status=STATUS_ACTIVE if tier == TIER_1_SIGNALS else STATUS_PENDING_SETUP,
                telegram_user_id=int(profile.user_id),
                handle=str(getattr(profile, "username", "") or ""),
                credential_source=CRED_NONE,
                expires_at=expires_at,
                status_reason="vault registration",
                event="vault_registered",
            )
        elif node.status == STATUS_REVOKED:
            paid_live = expires_at is None or expires_at > time.time()
            if not (paid_plan_write and plan and paid_live):
                # Keep the credential state honest (exits) but never revive.
                if not verified and node.wallet_auth_ok:
                    tree.record_wallet_auth(key, False, detail="vault credential state")
                return tree.get(key) or node
            node = tree.update(key, event="vault_reactivated", status=STATUS_PENDING_SETUP,
                               trading_enabled=False) or node
            if verified and node.wallet_auth_ok:
                node = tree.record_wallet_auth(key, True, detail="paid reactivation") or node
        changes: dict[str, Any] = {}
        if plan and node.tier != tier:
            changes["tier"] = tier
        # A vault row with NO plan data (blank tier AND no expiry, e.g. a row
        # just seeded by a credential sync) says nothing about billing: it must
        # never erase the tree's paid expiry and turn a 30-day plan into "never".
        has_plan_data = bool(plan) or raw_exp > 0
        if has_plan_data and node.expires_at != expires_at:
            changes["expires_at"] = expires_at
            renewed = expires_at is None or expires_at > time.time()
            if renewed and node.status == STATUS_EXPIRED:
                reactivate = node.wallet_auth_ok or tier == TIER_1_SIGNALS
                changes["status"] = STATUS_ACTIVE if reactivate else STATUS_PENDING_SETUP
        if changes:
            node = tree.update(key, event="vault_plan_sync", **changes) or node
        if verified != node.wallet_auth_ok:
            if verified:
                tree.update(key, event="vault_credential_source", credential_source=CRED_TENANT_VAULT)
            node = tree.record_wallet_auth(key, verified, detail="vault credential state") or node
        elif verified and node.capabilities.can_auto_trade and not node.trading_enabled \
                and node.status == STATUS_ACTIVE:
            # Tier upgraded (e.g. signals -> automation) with keys already verified.
            node = tree.record_wallet_auth(key, True, detail="tier upgrade") or node
        elif node.trading_enabled and not node.capabilities.can_auto_trade:
            node = tree.update(key, event="tier_downgrade", trading_enabled=False) or node
        return node
    except Exception as exc:  # noqa: BLE001 - vault write must still succeed
        logger.error("tenant tree sync failed for vault user %s: %s",
                     getattr(profile, "user_id", "?"), exc)
        return None


def revoke_user(user_id: Any, *, reason: str = "vault removal",
                store: TenantTreeStore | None = None) -> TenantNode | None:
    tree = store or get_tenant_tree()
    try:
        node = tree.get_by_telegram(user_id)
        if node is None or node.is_admin:
            return node
        return tree.update(node.tenant_id, event="revoked", status=STATUS_REVOKED,
                           trading_enabled=False, status_reason=reason)
    except Exception as exc:  # noqa: BLE001 - vault delete must still succeed
        logger.error("tenant tree revoke failed for %s: %s", user_id, exc)
        return None


__all__ = ["revoke_user", "sync_profile"]
