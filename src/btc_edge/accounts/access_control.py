"""Zero-trust tenant authorization: admin global view vs. member sandbox.

Every Telegram / dashboard / API action resolves the caller's identity from an
AUTHENTICATED source only (``event.from_user.id`` / a verified session token),
then asks this module what that caller may touch.

* ``admin`` (Telegram ``8462870321`` and nobody else): global scope - may view
  every account, aggregate exposure/PnL, the account tree, and pause/manage any
  tenant.
* ``partner`` (every paying member): sandboxed to the OWN ``tenant_id`` bound to
  their authenticated Telegram id. A client-supplied ``wallet_id`` /
  ``user_id`` / callback payload id that names another tenant is refused with a
  generic denial and a security-warning log line (never a hint about whether
  the other tenant exists).

Lifecycle guarantee: ``expired`` / ``paused`` / ``revoked`` members are blocked
from NEW-entry controls (resume, allocation increase, arming lanes) but ALWAYS
keep view, pause, reduce-only exits and self-cashout, so nobody can ever be
trapped in an open position.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from btc_edge.accounts.tenant_tree import (
    ADMIN_TELEGRAM_ID,
    ADMIN_TENANT_ID,
    ROLE_ADMIN,
    STATUS_ACTIVE,
    STATUS_PENDING_SETUP,
    STATUS_REVOKED,
    TenantNode,
    TenantTreeStore,
    get_tenant_tree,
    normalize_tenant_id,
)

security_log = logging.getLogger("btc_edge.security")

GENERIC_DENIAL = "⛔ Access denied."
UPGRADE_PROMPT = (
    "🔒 Auto-trading is a Full Automation feature. Your plan includes signals "
    "only — upgrade at blackpearlbtc.com to connect a wallet."
)

ACTION_VIEW = "view"
ACTION_PAUSE = "pause"
ACTION_CASHOUT = "cashout"
ACTION_EXIT = "exit"
ACTION_RESUME = "resume"
ACTION_SET_ALLOCATION = "set_allocation"
ACTION_SET_PERSONALITY = "set_personality"
ACTION_BIND_KEYS = "bind_keys"
ACTION_TOGGLE_LANE = "toggle_lane"

#: Always allowed on one's OWN account, whatever the lifecycle state (never trap
#: a member in a position).
PROTECTIVE_ACTIONS: frozenset[str] = frozenset({ACTION_VIEW, ACTION_PAUSE, ACTION_CASHOUT, ACTION_EXIT})
#: Need an auto-trade tier AND an active (unexpired) membership.
TRADING_ACTIONS: frozenset[str] = frozenset({
    ACTION_RESUME, ACTION_SET_ALLOCATION, ACTION_SET_PERSONALITY, ACTION_TOGGLE_LANE,
})
#: Need an auto-trade tier; allowed while pending setup (that is how setup happens).
SETUP_ACTIONS: frozenset[str] = frozenset({ACTION_BIND_KEYS})
ALL_ACTIONS = PROTECTIVE_ACTIONS | TRADING_ACTIONS | SETUP_ACTIONS


class AccessDenied(PermissionError):
    """Fail-closed refusal. ``user_message`` is always safe to show the caller."""

    def __init__(self, reason: str, user_message: str = GENERIC_DENIAL) -> None:
        super().__init__(reason)
        self.reason = reason
        self.user_message = user_message


class UpgradeRequired(AccessDenied):
    """The caller is authenticated but their tier lacks the capability."""

    def __init__(self, reason: str = "tier_no_auto_trade") -> None:
        super().__init__(reason, UPGRADE_PROMPT)


@dataclass(frozen=True, slots=True)
class Caller:
    """An AUTHENTICATED caller. Build it only from a verified identity source."""

    telegram_user_id: int | None
    source: str = "telegram"

    @classmethod
    def from_telegram_update(cls, update: Any) -> Caller:
        """Identity from a raw Telegram ``message`` / ``callback_query`` dict.

        Only ``from.id`` is trusted - never chat ids, usernames or payload data.
        """
        frm = (update or {}).get("from") if isinstance(update, dict) else None
        raw = (frm or {}).get("id") if isinstance(frm, dict) else None
        try:
            uid = int(raw) if raw is not None else None
        except (TypeError, ValueError):
            uid = None
        return cls(telegram_user_id=uid, source="telegram")


def _deny(caller: Caller, reason: str, *, target: str | None = None,
          exc: type[AccessDenied] = AccessDenied) -> AccessDenied:
    security_log.warning(
        "SECURITY access denied: caller=%s source=%s target=%s reason=%s",
        _mask(caller.telegram_user_id), caller.source, target or "-", reason,
    )
    if exc is UpgradeRequired:
        return UpgradeRequired(reason)
    return AccessDenied(reason)


def _mask(uid: Any) -> str:
    return f"…{str(uid)[-3:]}" if uid else "anonymous"


def caller_node(caller: Caller, *, store: TenantTreeStore | None = None) -> TenantNode | None:
    """The tree node bound to the caller's authenticated id (None if unknown)."""
    if caller.telegram_user_id is None:
        return None
    return (store or get_tenant_tree()).get_by_telegram(caller.telegram_user_id)


def is_admin(caller: Caller, *, store: TenantTreeStore | None = None) -> bool:
    """Admin = the fixed admin Telegram id AND the tree's admin root agrees."""
    if caller.telegram_user_id != ADMIN_TELEGRAM_ID:
        return False
    try:
        node = caller_node(caller, store=store)
    except Exception as exc:  # noqa: BLE001 - the id alone is the root of trust
        security_log.error("tenant tree unreadable during admin check: %s", exc)
        return True
    return node is None or node.role == ROLE_ADMIN


def require_admin(caller: Caller, *, store: TenantTreeStore | None = None) -> None:
    """Raise :class:`AccessDenied` unless the caller is the admin."""
    if not is_admin(caller, store=store):
        raise _deny(caller, "admin_only")


def resolve_tenant_scope(
    caller: Caller,
    requested_tenant_id: Any = None,
    *,
    store: TenantTreeStore | None = None,
) -> str:
    """The ONE tenant id this caller's request may act on.

    Admin: the requested tenant (or ``ADMIN`` when none is named) - it must exist.
    Member: ALWAYS their own tenant; naming any other tenant is refused.
    Unknown / revoked caller: refused.
    """
    tree = store or get_tenant_tree()
    requested = normalize_tenant_id(requested_tenant_id) or None
    if is_admin(caller, store=tree):
        target = requested or ADMIN_TENANT_ID
        if target != ADMIN_TENANT_ID and tree.get(target) is None:
            raise _deny(caller, "unknown_tenant", target=target)
        return target
    node = caller_node(caller, store=tree)
    if node is None:
        raise _deny(caller, "unregistered_caller", target=requested)
    if node.status == STATUS_REVOKED:
        raise _deny(caller, "revoked_caller", target=requested)
    if requested is not None and requested != node.tenant_id:
        raise _deny(caller, "cross_tenant_request", target=requested)
    return node.tenant_id


def authorize_wallet_action(
    caller: Caller,
    action: str,
    requested_tenant_id: Any = None,
    *,
    store: TenantTreeStore | None = None,
    now: float | None = None,
) -> str:
    """Authorize ``action`` on a wallet; returns the scoped tenant id or raises.

    Admin may perform every action on every tenant (the admin is the operator of
    record). A member may perform protective actions on their own account in
    ANY lifecycle state, setup actions while their tier can auto-trade, and
    trading actions only while active + unexpired on an auto-trade tier.
    """
    if action not in ALL_ACTIONS:
        raise _deny(caller, f"unknown_action:{action}", target=str(requested_tenant_id or "-"))
    tree = store or get_tenant_tree()
    tenant_id = resolve_tenant_scope(caller, requested_tenant_id, store=tree)
    if is_admin(caller, store=tree):
        return tenant_id
    node = tree.get(tenant_id)
    if node is None:  # pragma: no cover - resolve_tenant_scope guarantees it
        raise _deny(caller, "unregistered_caller", target=tenant_id)
    if action in PROTECTIVE_ACTIONS:
        return tenant_id
    if not node.capabilities.can_auto_trade:
        raise _deny(caller, "tier_no_auto_trade", target=tenant_id, exc=UpgradeRequired)
    if action in SETUP_ACTIONS:
        return tenant_id
    status = node.effective_status(now)
    if status != STATUS_ACTIVE:
        raise _deny(caller, f"tenant_{status}", target=tenant_id)
    return tenant_id


def clamp_allocation(caller: Caller, tenant_id: str, requested_pct: float, *,
                     store: TenantTreeStore | None = None) -> float:
    """Clamp a requested allocation to the tenant tier's ``max_allocation_pct``."""
    tree = store or get_tenant_tree()
    if is_admin(caller, store=tree) and normalize_tenant_id(tenant_id) == ADMIN_TENANT_ID:
        return max(0.0, min(1.0, float(requested_pct)))
    node = tree.get(tenant_id)
    cap = node.capabilities.max_allocation_pct if node is not None else 0.0
    return max(0.0, min(cap, float(requested_pct)))


def admin_overview(caller: Caller, *, store: TenantTreeStore | None = None) -> list[dict[str, Any]]:
    """Global zero-secret account list. Admin only."""
    require_admin(caller, store=store)
    return [node.public_dict() for node in (store or get_tenant_tree()).list_all()]


def set_tenant_status(
    caller: Caller,
    tenant_id: Any,
    status: str,
    *,
    reason: str = "",
    store: TenantTreeStore | None = None,
) -> TenantNode:
    """Admin pause / resume / revoke of any member (admin only)."""
    require_admin(caller, store=store)
    tree = store or get_tenant_tree()
    node = tree.get(tenant_id)
    if node is None or node.role == ROLE_ADMIN:
        raise _deny(caller, "unknown_or_admin_tenant", target=str(tenant_id))
    fields: dict[str, Any] = {"status": status, "status_reason": reason or f"admin set {status}"}
    if status != STATUS_ACTIVE:
        fields["trading_enabled"] = False
    elif node.wallet_auth_ok and node.capabilities.can_auto_trade:
        fields["trading_enabled"] = True
    updated = tree.update(node.tenant_id, event=f"admin_{status}", **fields)
    if updated is None:  # deleted concurrently - fail closed, never pretend success
        raise _deny(caller, "tenant_vanished", target=str(tenant_id))
    return updated


#: Wallet-control classes used by the Telegram wallet panels, keyed by ACCOUNT
#: (the panels already bind the caller to an account from the authenticated id).
CLASS_PROTECTIVE = "protective"   # view / pause / disarm / cash out: never blocked
CLASS_CONFIGURE = "configure"     # sizing, personality, scales: auto-trade tier
CLASS_ACTIVATE = "activate"       # bot ON, arm a lane, 100% rebuild: ACTIVE only
_CONFIGURABLE_STATUSES = frozenset({STATUS_ACTIVE, STATUS_PENDING_SETUP})


def lifecycle_message(status: str) -> str:
    """Owner-facing text for a lifecycle block on THEIR OWN account."""
    return (
        f"⛔ Your membership is {status.replace('_', ' ')}. New entries are paused — "
        "you can still view, pause and cash out. Renew at blackpearlbtc.com."
    )


def authorize_account_action(
    account_key: Any,
    action_class: str,
    *,
    store: TenantTreeStore | None = None,
    now: float | None = None,
) -> None:
    """Tier + lifecycle gate for a wallet control on ``account_key`` (non-admin).

    Raises :class:`UpgradeRequired` for a signals-only tier and
    :class:`AccessDenied` for an account missing from the tree or a lifecycle
    state that forbids the action. Protective controls always pass.
    """
    key = normalize_tenant_id(account_key)
    if action_class == CLASS_PROTECTIVE:
        return
    try:
        node = (store or get_tenant_tree()).get(key)
    except Exception as exc:  # noqa: BLE001 - fail closed
        security_log.error("tenant tree unreadable for %s: %s", key, exc)
        raise AccessDenied("tenant_tree_unavailable") from exc
    if node is None:
        raise AccessDenied("tenant_not_in_tree")
    if not node.capabilities.can_auto_trade:
        raise UpgradeRequired()
    status = node.effective_status(now)
    allowed = _CONFIGURABLE_STATUSES if action_class == CLASS_CONFIGURE else {STATUS_ACTIVE}
    if status not in allowed:
        raise AccessDenied(f"tenant_{status}", lifecycle_message(status))


def account_key_for_caller(caller: Caller, *, store: TenantTreeStore | None = None) -> str | None:
    """The caller's own wallet key, or ``None`` for unknown callers (no raise)."""
    try:
        return resolve_tenant_scope(caller, None, store=store)
    except AccessDenied:
        return None


__all__ = [
    "ACTION_BIND_KEYS", "ACTION_CASHOUT", "ACTION_EXIT", "ACTION_PAUSE", "ACTION_RESUME",
    "ACTION_SET_ALLOCATION", "ACTION_SET_PERSONALITY", "ACTION_TOGGLE_LANE", "ACTION_VIEW",
    "AccessDenied", "CLASS_ACTIVATE", "CLASS_CONFIGURE", "CLASS_PROTECTIVE", "Caller",
    "GENERIC_DENIAL", "PROTECTIVE_ACTIONS", "TRADING_ACTIONS",
    "UPGRADE_PROMPT", "UpgradeRequired", "account_key_for_caller", "admin_overview",
    "authorize_account_action", "authorize_wallet_action", "caller_node",
    "clamp_allocation", "is_admin", "lifecycle_message",
    "require_admin", "resolve_tenant_scope", "set_tenant_status",
]
