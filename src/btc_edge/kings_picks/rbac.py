"""Role-based access control + channel firewall for the shared Telegram bot.

ONE bot process serves TWO completely separate audiences:

* **Standard System** — the 15m/1h quantitative sniper engine, diagnostics,
  bankroll bands, kill switches. This is ADMIN-ONLY and lives in the Admin DM
  (``8462870321``).
* **Whale Channel** — ``-1004487238478``. Only official ``THE BLACK PEARL`` whale signals,
  live settlement scorecards and wallet personalization menus may ever be emitted
  there. Standard sniper diagnostics are never allowed to leak into the group.

Roles
-----
``admin``
    ``8462870321``. Full access to the Standard System AND whale calls / wallet
    personalization for BOTH accounts (``ADMIN`` + ``PARTNER``).
``partner``
    ``@knowthyself777``. Whale calls + wallet personalization for the ``PARTNER``
    account ONLY. Any Standard System command is rejected.
``stranger``
    Everyone else. No access at all.

The module is deliberately dependency-light: it only imports the routing
constants, so both the Telegram agent and the execution layer can use it without
creating an import cycle.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from btc_edge.telegram_routing import (
    DEFAULT_ADMIN_USER_ID,
    DEFAULT_GROUP_CHAT_ID,
    guard_outbound_chat,
    whale_scope_allowed,
)

# --- canonical identities ---------------------------------------------------
ADMIN_USER_ID = DEFAULT_ADMIN_USER_ID  # 8462870321
PARTNER_USERNAME = "knowthyself777"
#: Third execution wallet. Stored WITHOUT the leading ``@`` so both ``l1lmanss``
#: and ``@l1lmanss`` match (Telegram strips the ``@`` from update payloads).
SHIPMATE_USERNAME = "l1lmanss"
#: Fourth execution wallet. Stored WITHOUT the leading ``@`` so both ``kaidonno``
#: and ``@kaidonno`` match (Telegram strips the ``@`` from update payloads).
KAIDONNO_USERNAME = "kaidonno"
#: Pre-bound numeric Telegram id for @kaidonno (Kai). Auth matches on the
#: immutable id (int-normalized) so onboarding works immediately, before any
#: dynamic username capture, and a str/int mismatch can never block him.
KAIDONNO_USER_ID: int = 8276577597
#: New full-access tenant. Auth is on the immutable numeric id; the username is
#: recorded for display/audit only and may change without breaking access.
SHIPMATE_FULL_USERNAME = "skubycx"
SHIPMATE_FULL_USER_IDS: frozenset[int] = frozenset({6141174343})
WHALE_GROUP_CHAT_ID = DEFAULT_GROUP_CHAT_ID  # -1004487238478

# --- roles ------------------------------------------------------------------
ROLE_ADMIN = "admin"
ROLE_PARTNER = "partner"
ROLE_SHIPMATE = "shipmate"
ROLE_KAIDONNO = "kaidonno"
ROLE_SHIPMATE_FULL = "shipmate_full"
ROLE_STRANGER = "stranger"

# --- account keys (mirror ``wallet_store.ACCOUNT_KEYS``) ---------------------
ADMIN_ACCOUNT = "ADMIN"
PARTNER_ACCOUNT = "PARTNER"
SHIPMATE_ACCOUNT = "SHIPMATE"
KAIDONNO_ACCOUNT = "KAIDONNO"

# Standard System commands: engine overrides, diagnostics, bankroll bands and
# the 15m/1h crypto sniper controls. ADMIN ONLY — never reachable by the partner
# and never emitted into the whale group.
STANDARD_SYSTEM_COMMANDS: frozenset[str] = frozenset({
    "/mode",
    "/floor",
    "/status",
    "/set_bankroll_band",
    "/brain_stats",
    "/force_digest",
    "/ledger_digest",
    "/kings_on",
    "/kings_off",
    "/kings_status",
    "/kings_set_channel",
    "/kings_set_token",
    "/kings_test_ping",
    "/kings_alloc",
    "/kings_simulate_call",
    "/kings_grader",
    "/kings_sound",
    "/kings_backfill",
    "/kings_exp_mode",
    "/sniper",
    "/hourly",
    "/diag",
    "/kill",
    "/kill_switch",
    "/resume",
    # Forensic audit of the whale provider's published tape. Admin-only: it
    # exposes per-regime economics and guard-rejection reasons.
    "/angel_audit",
})

# Whale-channel commands: THE BLACK PEARL signals, live scorecards and per-account
# wallet personalization. Reachable by the admin, the partner AND the shipmate —
# each non-admin role is scoped to its own account by
# :func:`can_personalize_wallet`.
WHALE_COMMANDS: frozenset[str] = frozenset({
    "/panel",
    "/partner",
    "/shipmate",
    "/settings",
    "/start",
    "/on",
    "/off",
    "/set_normal",
    "/set_exp",
    "/wallet",
    "/wallet_help",
    "/wallet_admin",
    "/wallet_partner",
    "/wallet_lock",
    "/wallet_unit",
    "/wallet_std",
    "/wallet_exp",
    "/wallet_reset",
    "/scorecard",
    "/scores",
    "/dunecalls",
})


def _to_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class Identity:
    """Resolved Telegram identity (role + bound wallet account)."""

    role: str = ROLE_STRANGER
    user_id: int | None = None
    username: str | None = None
    chat_id: int | None = None
    account_key: str | None = None

    @property
    def is_admin(self) -> bool:
        return self.role == ROLE_ADMIN

    @property
    def is_partner(self) -> bool:
        return self.role == ROLE_PARTNER

    @property
    def is_stranger(self) -> bool:
        return self.role == ROLE_STRANGER

    @property
    def is_shipmate(self) -> bool:
        return self.role == ROLE_SHIPMATE

    @property
    def is_kaidonno(self) -> bool:
        return self.role == ROLE_KAIDONNO

    @property
    def is_shipmate_full(self) -> bool:
        return self.role == ROLE_SHIPMATE_FULL

    @property
    def is_whale_owner(self) -> bool:
        """True for anyone allowed to touch whale calls (admin + partner + shipmate + kaidonno)."""
        return self.role in (
            ROLE_ADMIN,
            ROLE_PARTNER,
            ROLE_SHIPMATE,
            ROLE_KAIDONNO,
            ROLE_SHIPMATE_FULL,
        )


def _username_matches(username: Any, target: str = PARTNER_USERNAME) -> bool:
    """Case-insensitive username match against a canonical handle.

    Telegram usernames arrive WITHOUT the leading ``@`` while the constants are
    declared without it too — but operators may type either form. Both are
    stripped and case-folded so ``l1lmanss`` and ``@l1lmanss`` both match.
    """
    if not username:
        return False
    return str(username).lstrip("@").casefold() == str(target).lstrip("@").casefold()


def is_shipmate_user(user_id: Any, username: Any = None) -> bool:
    """True when the sender is the third-wallet operator (@l1lmanss).

    A username match requires a real user id — an anonymous update claiming the
    shipmate handle must never authenticate. The ADMIN is never classified as a
    shipmate (the admin has its own role).
    """
    uid = _to_int(user_id)
    if uid is None:
        return False
    if uid == ADMIN_USER_ID:
        return False  # admin is handled by :func:`is_admin_user`
    return _username_matches(username, SHIPMATE_USERNAME)


def is_kaidonno_user(user_id: Any, username: Any = None) -> bool:
    """True when the sender is the fourth-wallet operator (@kaidonno).

    Matches the PRE-BOUND numeric id OR the username; both are int-normalized so
    a string vs. integer id mismatch never blocks an authorized user. The ADMIN
    is never classified as a kaidonno (the admin has its own role).
    """
    uid = _to_int(user_id)
    if uid is None:
        return False
    if uid == ADMIN_USER_ID:
        return False  # admin is handled by :func:`is_admin_user`
    if uid == KAIDONNO_USER_ID:
        return True
    return _username_matches(username, KAIDONNO_USERNAME)


def is_shipmate_full_user(user_id: Any, username: Any = None) -> bool:
    """True when the sender is a full-access tenant (numeric id only).

    Auth is strictly on the immutable numeric Telegram id; ``username`` is
    ignored so a rename or a squatted ``@skubycx`` handle can never authenticate
    or spoof a full-tier tenant. The static ``SHIPMATE_FULL_USER_IDS`` set is the
    pre-bound fast path; any registered full-tier tenant in the tenant vault is
    ALSO recognised (dynamic), so onboarding a new paid user needs no rbac edit.
    """
    del username  # display-only; never trusted for auth
    uid = _to_int(user_id)
    if uid is None or uid == ADMIN_USER_ID:
        return False
    if uid in SHIPMATE_FULL_USER_IDS:
        return True
    try:
        from btc_edge.kings_picks.tenants import is_shipmate_full_user as _tenant_check

        return _tenant_check(uid)
    except Exception:  # noqa: BLE001 - a broken tenant vault fails closed
        return False


def is_admin_user(user_id: Any, username: Any = None) -> bool:
    """True when the sender is the authorized operator."""
    del username  # admin is identified strictly by immutable user id
    return _to_int(user_id) == ADMIN_USER_ID


def is_partner_user(user_id: Any, username: Any = None) -> bool:
    """True when the sender is the whale partner (@knowthyself777).

    A username match requires a real user id — an anonymous update claiming the
    partner handle must never authenticate.
    """
    uid = _to_int(user_id)
    if uid is None:
        return False
    if uid == ADMIN_USER_ID:
        return False  # admin is handled by :func:`is_admin_user`
    return _username_matches(username)


def is_whale_group(chat_id: Any) -> bool:
    """True when ``chat_id`` is the protected whale channel."""
    return _to_int(chat_id) == WHALE_GROUP_CHAT_ID


def classify_identity(
    user_id: Any = None, username: Any = None, chat_id: Any = None
) -> Identity:
    """Resolve the role + wallet account for one Telegram update."""
    uid = _to_int(user_id)
    cid = _to_int(chat_id)
    if is_admin_user(uid):
        return Identity(
            role=ROLE_ADMIN,
            user_id=uid,
            username=username,
            chat_id=cid,
            account_key=ADMIN_ACCOUNT,
        )
    if is_partner_user(uid, username):
        return Identity(
            role=ROLE_PARTNER,
            user_id=uid,
            username=username,
            chat_id=cid,
            account_key=PARTNER_ACCOUNT,
        )
    if is_shipmate_user(uid, username):
        return Identity(
            role=ROLE_SHIPMATE,
            user_id=uid,
            username=username,
            chat_id=cid,
            account_key=SHIPMATE_ACCOUNT,
        )
    if is_kaidonno_user(uid, username):
        return Identity(
            role=ROLE_KAIDONNO,
            user_id=uid,
            username=username,
            chat_id=cid,
            account_key=KAIDONNO_ACCOUNT,
        )
    if is_shipmate_full_user(uid, username):
        return Identity(
            role=ROLE_SHIPMATE_FULL,
            user_id=uid,
            username=username,
            chat_id=cid,
            account_key=f"USER_{uid}",
        )
    return Identity(role=ROLE_STRANGER, user_id=uid, username=username, chat_id=cid)


def account_key_for(identity: Identity) -> str | None:
    """Wallet account key bound to ``identity`` (None for strangers)."""
    if identity.role == ROLE_ADMIN:
        return ADMIN_ACCOUNT
    if identity.role == ROLE_PARTNER:
        return PARTNER_ACCOUNT
    if identity.role == ROLE_SHIPMATE:
        return SHIPMATE_ACCOUNT
    if identity.role == ROLE_KAIDONNO:
        return KAIDONNO_ACCOUNT
    if identity.role == ROLE_SHIPMATE_FULL:
        return f"USER_{identity.user_id}" if identity.user_id is not None else None
    return None


def can_manage_standard_system(identity: Identity) -> bool:
    """Only the admin may touch the 15m/1h sniper engine and diagnostics."""
    return identity.role == ROLE_ADMIN


def can_use_whale(identity: Identity) -> bool:
    """Whale calls / THE BLACK PEARL are open to admin, partner and shipmate."""
    return identity.is_whale_owner


def can_personalize_wallet(identity: Identity, account_key: Any) -> bool:
    """Whether ``identity`` may edit the personalization of ``account_key``.

    * admin -> ``ADMIN``, ``PARTNER``, ``SHIPMATE`` and ``KAIDONNO``
    * partner -> ``PARTNER`` only
    * shipmate -> ``SHIPMATE`` only
    * kaidonno -> ``KAIDONNO`` only
    * stranger -> nothing
    """
    key = str(account_key or "").strip().upper()
    is_user_key = key.startswith("USER_")
    if key not in (ADMIN_ACCOUNT, PARTNER_ACCOUNT, SHIPMATE_ACCOUNT, KAIDONNO_ACCOUNT) and not is_user_key:
        return False
    if identity.role == ROLE_ADMIN:
        return True
    if identity.role == ROLE_PARTNER:
        return key == PARTNER_ACCOUNT
    if identity.role == ROLE_SHIPMATE:
        return key == SHIPMATE_ACCOUNT
    if identity.role == ROLE_KAIDONNO:
        return key == KAIDONNO_ACCOUNT
    if identity.role == ROLE_SHIPMATE_FULL:
        own = f"USER_{identity.user_id}" if identity.user_id is not None else ""
        return key == own.upper()
    return False


def command_scope(command: Any) -> str:
    """Classify a bot command as ``standard``, ``whale`` or ``unknown``.

    ``command`` may be the raw first token (``/wallet_lock@mybot``) — the
    ``@botname`` suffix is stripped before matching.
    """
    token = str(command or "").strip().lower().split(" ", 1)[0]
    token = token.split("@", 1)[0]
    if not token:
        return "unknown"
    if token in STANDARD_SYSTEM_COMMANDS:
        return "standard"
    if token in WHALE_COMMANDS:
        return "whale"
    return "unknown"


def allows_command(identity: Identity, command: Any) -> bool:
    """True when ``identity`` may run ``command`` at all."""
    scope = command_scope(command)
    if scope == "standard":
        return can_manage_standard_system(identity)
    if scope == "whale":
        return can_use_whale(identity)
    # Unknown commands default to the Standard System (fail closed).
    return can_manage_standard_system(identity)


def standard_denial_text() -> str:
    """Ephemeral alert shown when a non-admin pokes the Standard System."""
    return "⛔ Standard System is Admin-only. Partner access: /wallet"


def wallet_denial_text(account_key: Any) -> str:
    """Ephemeral alert shown when the partner targets the ADMIN wallet."""
    return f"⛔ You cannot personalize the {str(account_key or '').upper()} wallet."


def whale_scope_denial_text() -> str:
    """Ephemeral alert shown when non-whale text is aimed at the group."""
    return "⛔ This channel is for THE BLACK PEARL whale calls only."


def guard_group_text(chat_id: Any, text: str, *, admin_id: Any = ADMIN_USER_ID) -> str:
    """Route ``text`` to the whale group only when it is in whale scope.

    Thin wrapper over :func:`btc_edge.telegram_routing.guard_outbound_chat` so
    callers have a single import for role + scope enforcement.
    """
    return guard_outbound_chat(chat_id, text, admin_id=admin_id)


def scope_ok(text: Any) -> bool:
    """True when ``text`` is allowed to be broadcast in the whale channel."""
    return whale_scope_allowed(text)


__all__ = [
    "ADMIN_ACCOUNT",
    "ADMIN_USER_ID",
    "Identity",
    "KAIDONNO_ACCOUNT",
    "KAIDONNO_USER_ID",
    "KAIDONNO_USERNAME",
    "PARTNER_ACCOUNT",
    "PARTNER_USERNAME",
    "ROLE_ADMIN",
    "ROLE_KAIDONNO",
    "ROLE_PARTNER",
    "ROLE_SHIPMATE",
    "ROLE_SHIPMATE_FULL",
    "ROLE_STRANGER",
    "SHIPMATE_ACCOUNT",
    "SHIPMATE_FULL_USER_IDS",
    "SHIPMATE_FULL_USERNAME",
    "SHIPMATE_USERNAME",
    "STANDARD_SYSTEM_COMMANDS",
    "WHALE_COMMANDS",
    "WHALE_GROUP_CHAT_ID",
    "account_key_for",
    "allows_command",
    "can_manage_standard_system",
    "can_personalize_wallet",
    "can_use_whale",
    "classify_identity",
    "command_scope",
    "guard_group_text",
    "is_admin_user",
    "is_kaidonno_user",
    "is_partner_user",
    "is_shipmate_full_user",
    "is_shipmate_user",
    "is_whale_group",
    "scope_ok",
    "standard_denial_text",
    "wallet_denial_text",
    "whale_scope_denial_text",
]
