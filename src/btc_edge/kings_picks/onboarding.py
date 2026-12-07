"""One-command automated member onboarding (registration → keys → plan → armed).

Turns the multi-step, previously hand-driven onboarding of a new full-tier tenant
into a SINGLE idempotent call: register the tenant at Kaidonno parity, bind their
OWN Kalshi credentials, grant a monthly or lifetime plan, and arm their auto-wager
— so a new person is live and pingable with zero per-user code.

All persistence is the EXISTING encrypted tenant vault (``data/tenants.db``) — this
module adds NO new store and never touches ADMIN/PARTNER/SHIPMATE/KAIDONNO state.
"""

from __future__ import annotations

import logging
from typing import Any

from btc_edge.kings_picks import tenants as tenants_mod
from btc_edge.kings_picks.tenants import (
    PLAN_TIER_FULL,
    PLAN_TIER_LABELS,
    PLAN_TIER_LIFETIME,
    PLAN_TIER_PICKS,
    PLAN_TIER_PRICE_CENTS,
    PLAN_TIERS,
    grant_plan,
    is_live_ready,
    register_shipmate_full,
    set_membership_expiry,
)

logger = logging.getLogger(__name__)

#: Plan identifiers.
PLAN_MONTHLY = "monthly"
PLAN_LIFETIME = "lifetime"
PLANS = (PLAN_MONTHLY, PLAN_LIFETIME)

#: Monthly subscription length (seconds) — mirrors the existing 30-day default.
MONTHLY_DAYS = 30

#: Far-future epoch (2100-01-01) used to represent a LIFETIME plan. Keeps the
#: existing ``membership_expires_at`` column (no schema change) while making the
#: subscription read as active and never-expiring.
LIFETIME_EXPIRY_EPOCH = 4102444800


def _coerce_user_id(user_id: Any) -> int:
    try:
        return int(user_id)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid telegram id: {user_id!r}") from exc


def _coerce_plan(plan: Any) -> str:
    p = str(plan or PLAN_MONTHLY).strip().lower()
    if p in ("lifetime", "forever", "life", "perm", "permanent"):
        return PLAN_LIFETIME
    if p in ("monthly", "month", "30d", "30", "m"):
        return PLAN_MONTHLY
    return PLAN_MONTHLY


def _coerce_tier(tier: Any) -> str:
    """Map a free-text tier to ``picks`` / ``full`` / ``lifetime`` (default full)."""
    t = str(tier or PLAN_TIER_FULL).strip().lower()
    if t in ("picks", "pick", "signals", "channel", "50", "readonly"):
        return PLAN_TIER_PICKS
    if t in ("full", "system", "everything", "100", "wager", "bots"):
        return PLAN_TIER_FULL
    if t in ("lifetime", "life", "forever", "perm", "permanent"):
        return PLAN_TIER_LIFETIME
    return PLAN_TIER_FULL


def plan_tier_label(tier: Any) -> str:
    """The human label + price for a tier (paybot card)."""
    t = _coerce_tier(tier)
    return PLAN_TIER_LABELS.get(t, t)


def register_new_member(
    user_id: Any,
    username: Any,
    *,
    kalshi_key_id: str,
    kalshi_private_key: str,
    tier: Any = PLAN_TIER_FULL,
    arm: bool | None = None,
) -> dict[str, Any]:
    """Onboard a NEW member end-to-end and return a status summary.

    Steps (each fail-closed, never partial-writes a bad state):
      1. Register the full-tier tenant at Kaidonno parity.
      2. Bind their OWN Kalshi credentials (encrypted at rest).
      3. Grant the paybot tier (``picks`` / ``full`` / ``lifetime``) + its price.
      4. Map the tier to features — ``picks`` = signals only (no auto-wager, no
         bots); ``full`` / ``lifetime`` = auto-wager + the individual Shark bot.

    Idempotent: re-running for an existing tenant refreshes keys/tier/arm without
    duplicating the tenant row. Raises ``ValueError`` on invalid inputs only.
    """
    uid = _coerce_user_id(user_id)
    handle = str(username or "").strip()
    if not handle:
        handle = f"user_{uid}"
    key_id = str(kalshi_key_id or "").strip()
    pem = str(kalshi_private_key or "").strip()
    if not key_id or not pem:
        raise ValueError("Kalshi key id and private key are both required")
    tier_key = _coerce_tier(tier)

    registry = tenants_mod.get_tenant_registry()
    profile = register_shipmate_full(uid, handle)

    # Bind + verify the member's OWN Kalshi credentials (encrypted at rest).
    saved = registry.save_verified_credentials(uid, key_id, pem, environment="live")
    if saved is not None:
        profile = saved

    # Grant the paybot tier (stores tier + price + expiry atomically).
    renewed = grant_plan(uid, tier=tier_key)
    if renewed is not None:
        profile = renewed

    # Map tier -> features. ``picks`` = signals only (arm OFF, bots OFF);
    # ``full`` / ``lifetime`` = auto-wager + the individual Shark bot.
    if arm is None:
        arm = tier_key != PLAN_TIER_PICKS
    if arm:
        flagged = registry.set_flags(uid, armed=True, shark_15m=True, shark_1h=True)
    else:
        flagged = registry.set_flags(uid, armed=False, shark_15m=False, shark_1h=False)
    if flagged is not None:
        profile = flagged

    logger.info(
        "onboarding: registered %s (%s) tier=%s live_ready=%s armed=%s",
        handle, uid, tier_key, is_live_ready(uid), bool(arm),
    )
    return {
        "status": "registered",
        "user_id": uid,
        "username": handle,
        "tier": tier_key,
        "plan_label": PLAN_TIER_LABELS.get(tier_key, tier_key),
        "plan_price_cents": PLAN_TIER_PRICE_CENTS.get(tier_key, 0),
        "live_ready": is_live_ready(uid),
        "armed": bool(arm),
        "account_key": f"USER_{uid}",
        "membership_days_left": profile.membership_days_left,
    }


def room_invite_link() -> str:
    """The private members-room Telegram invite link (``ROOM_INVITE_LINK``).

    When a new member is invited/onboarded they must be handed the ROOM invite so
    they actually enter the private channel — never just dumped on the bot. Blank
    when the operator has not configured it yet.
    """
    import os

    return os.getenv("ROOM_INVITE_LINK", "").strip()


def format_welcome_message(result: dict[str, Any]) -> str:
    """The pirate-ship welcome/setup card sent to a newly-registered member."""
    handle = str(result.get("username") or "").lstrip("@")
    plan_label = str(result.get("plan_label") or plan_tier_label(result.get("tier")))
    live = bool(result.get("live_ready"))
    armed = bool(result.get("armed"))
    account_key = str(result.get("account_key") or "")

    live_line = (
        "✅ <b>Keys verified — your wallet is LIVE.</b>"
        if live
        else "⚠️ <b>Keys still pending — your wagers stay paper until verified.</b>"
    )
    wager_line = (
        "🛡️ <b>Auto-wager:</b> ARMED — your wallet fires the instant a call lands."
        if armed
        else "📡 <b>Auto-wager:</b> OFF — signals only. Upgrade to the Full tier to arm it."
    )
    lines = [
        "🏴‍☠️ <b>THE BLACK PEARL — WELCOME ABOARD</b> 🏴‍☠️",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"⚓ Ahoy {handle}! You've been added to the fleet.",
        "",
        f"📋 <b>Plan:</b> {plan_label}",
        f"🆔 <b>Wallet:</b> {account_key}",
        live_line,
        wager_line,
    ]
    room = room_invite_link()
    if room:
        lines += [
            "",
            "🚪 <b>Enter the members' room now:</b>",
            f"<a href=\"{room}\">Join the private channel</a>",
        ]
    lines += [
        "",
        "You can flip your bot OFF anytime with /bot off.",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "🛡️ Your coin is guarded. Not investment advice.",
    ]
    return "\n".join(lines)


def format_plans_card() -> str:
    """The paybot tiers card (picks / full / lifetime with prices)."""
    lines = [
        "💳 <b>THE BLACK PEARL — PAYBOT PLANS</b> 💳",
        "━━━━━━━━━━━━━━━━━━━━━━",
    ]
    for t in PLAN_TIERS:
        label = PLAN_TIER_LABELS.get(t, t)
        lines.append(f"• <b>{t.title()}</b> — {label}")
    lines.append("")
    lines.append("Every tier pings you on every whale call. The Full + Lifetime tiers")
    lines.append("add YOUR OWN Shark bot (trades for you, controlled individually).")
    return "\n".join(lines)


async def handle_plans_command(user_id: Any, chat_id: Any, send: Any) -> bool:
    """Handle the ``/plans`` paybot command — ADMIN only. Returns True always."""
    from btc_edge.kings_picks import rbac

    if not rbac.is_admin_user(user_id):
        await send(str(chat_id or ""), "⛔ Paybot plans are ADMIN-only.", parse_mode=None)
        return True
    await send(str(chat_id or ""), format_plans_card(), parse_mode="HTML")
    return True

def _split_onboard(raw_text: str) -> tuple[str, str, str, str, str]:
    """Parse ``/onboard <tid> <username> <key_id> <tier>`` + optional PEM block.

    Returns ``(telegram_id, username, key_id, tier, pem)``. The PEM is everything
    after the first newline (so a multi-line Kalshi private key survives intact).
    """
    text = str(raw_text or "").strip()
    lines = text.split("\n", 1)
    head = lines[0].split()
    if head and head[0].lstrip("/").split("@", 1)[0].lower() == "onboard":
        head = head[1:]
    tid = head[0] if len(head) > 0 else ""
    username = head[1] if len(head) > 1 else ""
    key_id = head[2] if len(head) > 2 else ""
    tier = head[3] if len(head) > 3 else PLAN_TIER_FULL
    pem = lines[1].strip() if len(lines) > 1 else ""
    return tid, username, key_id, tier, pem


async def handle_onboard_command(
    raw_text: Any,
    user_id: Any,
    chat_id: Any,
    send: Any,
) -> bool:
    """Handle an ADMIN-only ``/onboard`` command end-to-end.

    Registers the member, binds their OWN Kalshi keys (when a PEM block is
    included), grants the monthly/lifetime plan, arms auto-wager, then pings the
    new member with the welcome card and confirms to the operator. Returns True
    when consumed. Never raises.
    """
    from btc_edge.kings_picks.personal_dm_console import admin_chat_id, chat_id_for

    try:
        from btc_edge.kings_picks import rbac

        if not rbac.is_admin_user(user_id):
            await send(str(chat_id or admin_chat_id()),
                       "⛔ Only the operator may onboard new members.", parse_mode=None)
            return True

        tid, username, key_id, tier, pem = _split_onboard(str(raw_text or ""))
        if not tid or not username or not key_id:
            await send(
                str(chat_id or admin_chat_id()),
                "usage: /onboard <telegram_id> <username> <kalshi_key_id> <picks|full|lifetime>\\n"
                "<private key PEM on the following lines>",
                parse_mode=None,
            )
            return True

        result = register_new_member(
            tid, username, kalshi_key_id=key_id, kalshi_private_key=pem, tier=tier
        )
    except ValueError as exc:
        await send(str(chat_id or admin_chat_id()),
                   f"⛔ Onboard failed: {exc}", parse_mode=None)
        return True
    except Exception as exc:  # noqa: BLE001 - onboarding must never raise into the bot
        logger.warning("onboarding command failed: %s", exc)
        await send(str(chat_id or admin_chat_id()),
                   f"⛔ Onboard failed: {exc}", parse_mode=None)
        return True

    # Ping the new member with the welcome card (their own DM).
    member_dm = chat_id_for(f"USER_{result['user_id']}")
    if member_dm:
        await send(member_dm, format_welcome_message(result), parse_mode="HTML")

    # Confirm to the operator.
    confirm = (
        f"✅ Onboarded @{result['username']} ({result['user_id']})\\n"
        f"📋 Plan: {result['plan_label']}\\n"
        f"🔑 Live-ready: {result['live_ready']}\\n"
        f"🛡️ Armed: {result['armed']}"
    )
    await send(str(chat_id or admin_chat_id()), confirm, parse_mode=None)
    return True


__all__ = [
    "LIFETIME_EXPIRY_EPOCH",
    "MONTHLY_DAYS",
    "PLAN_LIFETIME",
    "PLAN_MONTHLY",
    "PLANS",
    "format_plans_card",
    "format_welcome_message",
    "handle_onboard_command",
    "handle_plans_command",
    "plan_tier_label",
    "register_new_member",
]
