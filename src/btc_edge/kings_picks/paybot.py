"""Interactive invite/pay flow for THE BLACK PEARL (button-based, mistake-proof).

Replaces the old text-only ``/plans`` card with a guided inline-button flow:

1. ``/join`` (or an admin ``/invite``) → three membership buttons.
2. Tap a tier → the **"ways to pay"** card (every accepted payment method), with the
   **"I sent payment"** button BELOW the methods — so a prospect always sees *how* to
   pay before being asked whether they *have* paid (the old flow asked first, which
   was what confused people).
3. Tap "I sent payment" → the operator is notified (who / tier / amount) to verify
   and grant, and the prospect gets a clear "sit tight" receipt.

Payment methods are configurable via environment variables (see ``PAYMENT_METHODS``)
so the operator can rotate addresses without a code edit. Trials and custom-length
invites are handled by :mod:`btc_edge.kings_picks.tenants` (``grant_trial`` /
``grant_custom``), not by hard-coding a single length.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from btc_edge.kings_picks.tenants import (
    PLAN_TIER_FULL,
    PLAN_TIER_LABELS,
    PLAN_TIER_LIFETIME,
    PLAN_TIER_PICKS,
    PLAN_TIER_PRICE_CENTS,
    PLAN_TIERS,
)

logger = logging.getLogger(__name__)

PAYBOT_CALLBACK_PREFIX = "pay:"

#: Accepted payment methods, in display order. ``detail`` is the address/tag the
#: prospect sends to; pull it from the environment so rotating a wallet never needs a
#: code change. A method whose detail is empty is skipped (never shown half-filled).
PAYMENT_METHODS: tuple[tuple[str, str, str], ...] = (
    # (label, env var, fallback detail — empty fallback hides the method until set)
    ("₿ Bitcoin (BTC)", "PAY_BTC_ADDRESS", ""),
    ("Ξ Ethereum (ETH / USDT-ERC20)", "PAY_ETH_ADDRESS", ""),
    ("◎ Solana (SOL)", "PAY_SOL_ADDRESS", ""),
    ("💵 Cash App", "PAY_CASHAPP_TAG", ""),
)


def _methods() -> list[tuple[str, str]]:
    """The resolved payment methods (label, detail) — skipping any empty detail."""
    out: list[tuple[str, str]] = []
    for label, env_key, fallback in PAYMENT_METHODS:
        detail = str(os.getenv(env_key, "") or "").strip() or fallback
        if detail:
            out.append((label, detail))
    return out


def _tier_of(raw: Any) -> str:
    t = str(raw or "").strip().lower()
    return t if t in PLAN_TIERS else PLAN_TIER_FULL


def _price_of(tier: str) -> int:
    return int(PLAN_TIER_PRICE_CENTS.get(tier, 0))


def _price_text(tier: str) -> str:
    cents = _price_of(tier)
    return f"${cents // 100:,}" + (f".{cents % 100:02d}" if cents % 100 else "")


def _tier_button(tier: str) -> dict[str, str]:
    label = PLAN_TIER_LABELS.get(tier, tier)
    return {"text": label, "callback_data": f"{PAYBOT_CALLBACK_PREFIX}tier:{tier}"}


def tier_selection_text() -> str:
    """The opening membership card."""
    lines = [
        "🏴‍☠️ <b>THE BLACK PEARL — CHOOSE YER MEMBERSHIP</b> 🏴‍☠️",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "Pick a plan, matey — tap a button below:",
        "",
    ]
    for tier in PLAN_TIERS:
        lines.append(f"• <b>{PLAN_TIER_LABELS.get(tier, tier)}</b>")
    lines += [
        "",
        "Every tier pings you on every whale call. Full + Lifetime add YOUR OWN",
        "Shark bot (trades for you) + Wallet Control + autonomous wagering.",
    ]
    return "\n".join(lines)


def tier_selection_keyboard() -> dict[str, Any]:
    """The three membership buttons."""
    return {"inline_keyboard": [[_tier_button(tier)] for tier in PLAN_TIERS]}


def payment_card_text(tier: str) -> str:
    """The "ways to pay" card for one tier (payment methods listed FIRST)."""
    methods = _methods()
    lines = [
        "💳 <b>HOW TO PAY — " + _price_text(tier) + "</b>",
        "<i>" + PLAN_TIER_LABELS.get(tier, tier) + "</i>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "Send yer payment one of these ways:",
        "",
    ]
    if not methods:
        lines.append("⚠️ <i>No payment methods configured yet — check with the operator.</i>")
    for label, detail in methods:
        lines.append(f"• <b>{label}:</b> <code>{detail}</code>")
    lines += [
        "",
        "Once sent, tap the button below to let the operator know.",
    ]
    return "\n".join(lines)


def payment_card_keyboard(tier: str) -> dict[str, Any]:
    """The "I sent payment" button — rendered BELOW the methods on the same card."""
    return {
        "inline_keyboard": [
            [
                {
                    "text": f"✅ I Sent Payment — {_price_text(tier)}",
                    "callback_data": f"{PAYBOT_CALLBACK_PREFIX}sent:{tier}",
                }
            ]
        ]
    }


def sent_receipt_text(tier: str) -> str:
    """The prospect's acknowledgment after tapping "I sent payment"."""
    return (
        "📨 <b>Payment note received, matey!</b>\n"
        f"Plan: <b>{PLAN_TIER_LABELS.get(tier, tier)}</b> ({_price_text(tier)})\n\n"
        "The operator will verify yer payment and grant access shortly. "
        "Sit tight — the sails are going up. ⛵"
    )


def admin_notice_text(user_id: Any, username: Any, tier: str) -> str:
    """The operator's alert that a prospect has paid (who / tier / amount)."""
    handle = str(username or "").lstrip("@") or f"user_{user_id}"
    return (
        "💰 <b>PAYMENT CLAIMED — VERIFY &amp; GRANT</b> 💰\n"
        f"👤 {handle} ({user_id})\n"
        f"📋 Tier: <b>{PLAN_TIER_LABELS.get(tier, tier)}</b>\n"
        f"💵 Amount: <b>{_price_text(tier)}</b>\n\n"
        f"Grant with <code>/grant {user_id} {tier}</code> "
        f"(or <code>/grant {user_id} {tier} 14</code> for a custom length)."
    )


def format_plans_card() -> str:
    """The (button-companion) paybot tiers card."""
    lines = [
        "💳 <b>THE BLACK PEARL — PAYBOT PLANS</b> 💳",
        "━━━━━━━━━━━━━━━━━━━━━━",
    ]
    for tier in PLAN_TIERS:
        lines.append(f"• <b>{PLAN_TIER_LABELS.get(tier, tier)}</b>")
    lines += [
        "",
        "Every tier pings you on every whale call. Full + Lifetime add YOUR OWN",
        "Shark bot (trades for you) + Wallet Control + autonomous wagering.",
    ]
    return "\n".join(lines)


def parse_paybot_callback(payload: str) -> tuple[str, str]:
    """Split ``pay:<action>:<tier>`` into ``(action, tier)``."""
    parts = str(payload or "")[len(PAYBOT_CALLBACK_PREFIX):].split(":")
    action = parts[0].strip().lower() if parts else ""
    tier = parts[1].strip().lower() if len(parts) > 1 else PLAN_TIER_FULL
    return action, _tier_of(tier)


__all__ = [
    "PAYBOT_CALLBACK_PREFIX",
    "PAYMENT_METHODS",
    "admin_notice_text",
    "format_plans_card",
    "parse_paybot_callback",
    "payment_card_keyboard",
    "payment_card_text",
    "sent_receipt_text",
    "tier_selection_keyboard",
    "tier_selection_text",
]

