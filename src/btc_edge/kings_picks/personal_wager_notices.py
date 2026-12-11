"""Per-wallet personal wager notices — every crew member hears about THEIR wager.

After a THE BLACK PEARL whale call fires, each wallet owner gets a SEPARATE
Cleansebot DM in plain, pirate-ship language explaining exactly what happened to
THEIR money (filled / held back / rejected) and why. The operator (ADMIN) also
gets a one-line report per wallet so nothing is ever silent.

This is a SEPARATE stream from the group whale card and the settlement grader —
it fires at ENTRY, the instant each lane's order resolves, so a crew member never
has to guess whether their wager went through.
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from btc_edge.kings_picks.links import _tenant_label, human_reason, short_order_id

logger = logging.getLogger(__name__)

#: The static wallet roster in dispatch order (account key -> greeting handle).
_STATIC_WALLETS: tuple[tuple[str, str], ...] = (
    ("ADMIN", "Captain"),
    ("PARTNER", "First Mate"),
    ("SHIPMATE", "@l1lmanss"),
    ("KAIDONNO", "@kaidonno"),
)

BRAND_HEADER = "🏴‍☠️ <b>THE BLACK PEARL — CREW REPORT</b> 🏴‍☠️"
HRULE = "━━━━━━━━━━━━━━━━━━━━━━"
FOOTER = "🛡️ The crew has your back — your coin is guarded. Not investment advice."


def _layman_reason(status: str, reason: Any, error: Any) -> str:
    """Translate a lane outcome into plain English the owner can read cold."""
    text = str(error or reason or "").strip()
    lowered = text.lower()

    if "insufficient" in lowered and ("cash" in lowered or "balance" in lowered or "bet" in lowered):
        return (
            "your wallet didn't have enough unlocked cash to cover even one "
            "contract after your vault reserve. Top up to auto-wager next call."
        )
    if lowered in ("wallet_paused", "bot off", "bot_disabled", "disabled", "paused"):
        return "your auto-wager switch is OFF. Flip it on to ride the next call."
    if "slippage" in lowered or "no liquidity" in lowered:
        return (
            "the market price moved faster than the call's entry, so the crew "
            "held your wager back rather than overpay. No coin was risked."
        )
    if "hourly" in lowered and "off" in lowered:
        return "this was an hourly call and the hourly lane is OFF right now."
    if "lease" in lowered:
        return "another engine already held that contract this instant."
    if "unresolved" in lowered:
        return "the exact contract couldn't be matched in time."
    if "primary only" in lowered or "standard tier" in lowered:
        return "this call tier doesn't include your wallet."
    if "contract" in lowered and "zero" in lowered:
        return "your allocation rounded to zero contracts on this call."
    if text:
        return f"the crew held it back — {human_reason(reason or text)}."
    return "the crew held your wager back this time."


def _wallet_chat_id(account_key: str) -> str | None:
    """Personal DM id for one account key (ADMIN/PARTNER/SHIPMATE/KAIDONNO/tenant)."""
    key = str(account_key or "").strip().upper()
    try:
        from btc_edge.kings_picks.personal_dm_console import chat_id_for

        if key == "SHIPMATE":
            from btc_edge.kings_picks.shipmate_state import get_shipmate_state_store

            chat = get_shipmate_state_store().get().chat_id
            return str(chat).strip() if chat else None
        return chat_id_for(key)
    except Exception as exc:  # noqa: BLE001 - a missing DM id must never raise
        logger.debug("personal notice: chat id resolution failed for %s: %s", key, exc)
        return None


def _wallet_label(account_key: str) -> str:
    key = str(account_key or "").strip().upper()
    if key == "SHIPMATE":
        return "⚓ SHIPMATE (@l1lmanss)"
    if key == "ADMIN":
        return "👑 ADMIN"
    if key == "PARTNER":
        return "🤝 PARTNER"
    if key == "KAIDONNO":
        return "⚓ KAIDONNO (@kaidonno)"
    return _tenant_label(key)


def _all_tenant_account_keys() -> list[str]:
    """Every registered full-tier tenant account key (fresh registry read)."""
    try:
        from btc_edge.kings_picks.tenants import ROLE_SHIPMATE_FULL, get_tenant_registry

        registry = get_tenant_registry()
        registry.reload_cache()  # pick up tenants onboarded after engine start
        return [
            f"USER_{int(profile.user_id)}"
            for profile in registry.all_tenants()
            if profile.role == ROLE_SHIPMATE_FULL
        ]
    except Exception:  # noqa: BLE001 - the report must still render
        return []


def _fmt_price_cents(outcome: Any, fallback: Any) -> int:
    if isinstance(outcome, dict):
        try:
            return int(round(float(outcome.get("price") or fallback or 0.0) * 100))
        except (TypeError, ValueError):
            pass
    return int(round(float(fallback or 0.0) * 100))


def _outcome_counts(outcome: Any) -> int:
    if not isinstance(outcome, dict):
        return 0
    for k in ("filled_contracts", "filled", "contracts"):
        try:
            v = int(outcome.get(k) or 0)
        except (TypeError, ValueError):
            continue
        if v > 0:
            return v
    return 0


def format_personal_notice(
    account_key: str,
    outcome: Any,
    *,
    side: Any,
    ticker: Any,
    price: Any,
    conviction: Any = None,
) -> str:
    """The pirate-ship, layman's-terms DM for ONE wallet's entry result."""
    label = _wallet_label(account_key)
    side_upper = str(side or "yes").strip().upper()
    price_cents = _fmt_price_cents(outcome, price)

    status = ""
    if isinstance(outcome, dict):
        status = str(outcome.get("status") or "").strip().lower()
    contracts = _outcome_counts(outcome)

    if status in ("executed", "filled", "partial"):
        emoji = "✅"
        headline = "WAGER LOCKED IN"
        explain = (
            f"the crew placed {contracts} contract{'s' if contracts != 1 else ''} "
            f"for you at {price_cents}¢. You're riding this call."
        )
        assurance = "🎉 Your wager is in — the fleet has you covered."
    elif status == "placed":
        emoji = "✅"
        headline = "ORDER RESTING"
        explain = (
            f"the crew rested your {contracts}-contract order on the book at "
            f"{price_cents}¢, waiting to fill."
        )
        assurance = "⏳ It's working — we'll grade it the moment it settles."
    else:
        reason = (outcome.get("reason") if isinstance(outcome, dict) else None)
        error = (outcome.get("error") if isinstance(outcome, dict) else None)
        if status in ("error", "unfilled", "rejected"):
            emoji = "⚠️"
            headline = "WAGER NOT PLACED"
        else:
            emoji = "⏸️"
            headline = "WAGER HELD BACK"
        explain = _layman_reason(status, reason, error)
        assurance = "🛡️ No coin left your wallet — your balance is safe."

    order_id = outcome.get("order_id") if isinstance(outcome, dict) else None
    oid = short_order_id(order_id)
    oid_line = f"\n🧾 Order: {oid}" if oid else ""

    from btc_edge.kings_picks.conviction import conviction_badge_line

    badge = conviction_badge_line(conviction)
    badge_line = f"🎖️ Conviction: {badge}" if badge else ""

    lines = [
        BRAND_HEADER,
        HRULE,
        f"⚓ Ahoy {label}! A wager was just run for your wallet.",
        "",
        f"📜 The call: BTC {side_upper} · {ticker}",
        f"💰 Entry: {price_cents}¢",
    ]
    if badge_line:
        lines.append(badge_line)
    lines.append("")
    lines.append(f"{emoji} <b>{headline}</b> — {explain}")
    lines.append(assurance)
    lines.append(oid_line)
    lines.append(HRULE)
    lines.append(FOOTER)
    return "\n".join(lines)


def format_admin_report(
    outcome: Any,
    *,
    side: Any,
    ticker: Any,
    price: Any,
    tenants: Any = None,
) -> str:
    """One consolidated ADMIN report listing every wallet's result."""
    lines = [BRAND_HEADER, HRULE, "📊 <b>Full crew report</b> for the latest call:", ""]
    rows: list[tuple[str, Any]] = [("ADMIN", outcome if isinstance(outcome, dict) else {"status": "off"})]
    if isinstance(outcome, dict):
        for key in ("partner", "shipmate", "kaidonno"):
            val = outcome.get(key)
            rows.append((key.upper(), val if isinstance(val, dict) else {"status": "off"}))
    # A full-tier tenant with no result still appears (as OFF) so the operator
    # sees the COMPLETE roster, never a silently-missing member. Enumerate EVERY
    # registered full-tier tenant (fresh registry read) and merge in the executed
    # outcomes, so a tenant that didn't trade — or was onboarded after the engine
    # started — still shows instead of silently vanishing.
    tenant_map: dict[str, Any] = dict(tenants) if isinstance(tenants, dict) else {}
    for account_key in _all_tenant_account_keys():
        tenant_map.setdefault(account_key, {"status": "off"})
    for key in sorted(tenant_map):
        val = tenant_map[key]
        rows.append((key, val if isinstance(val, dict) else {"status": "off"}))
    for account_key, val in rows:
        if not isinstance(val, dict):
            val = {"status": "off"}
        status = str(val.get("status") or "off").strip().lower()
        contracts = _outcome_counts(val)
        pc = _fmt_price_cents(val, price)
        if status in ("executed", "filled", "partial"):
            line = f"✅ {_wallet_label(account_key)}: FILLED {contracts}x @ {pc}¢"
        elif status == "placed":
            line = f"✅ {_wallet_label(account_key)}: RESTING {contracts}x @ {pc}¢"
        elif status in ("error", "unfilled", "rejected"):
            line = f"⚠️ {_wallet_label(account_key)}: NOT PLACED ({_layman_reason(status, val.get('reason'), val.get('error'))})"
        elif status in ("disabled", "off", "not_configured"):
            line = f"⏸️ {_wallet_label(account_key)}: OFF (not opted in / not configured)"
        else:
            line = f"⏸️ {_wallet_label(account_key)}: HELD BACK ({_layman_reason(status, val.get('reason'), val.get('error'))})"
        lines.append(line)
    lines.extend(["", HRULE, FOOTER])
    return "\n".join(lines)


async def _safe_send(send: Callable[..., Awaitable[Any]], chat_id: str, text: str) -> bool:
    try:
        result = await send(chat_id, text, parse_mode="HTML")
        return result is not None
    except TypeError:
        try:
            result = await send(chat_id, text)
            return result is not None
        except Exception as exc:  # noqa: BLE001
            logger.warning("personal notice: send failed (%s): %s", chat_id, exc)
            return False
    except Exception as exc:  # noqa: BLE001
        logger.warning("personal notice: send failed (%s): %s", chat_id, exc)
        return False


# In-memory dedupe: one admin report per (ticker, side). A replayed Discord
# signal (the bridge re-posting the same call) must never spam the operator with
# N copies of the same crew report.
_reported_keys: set[str] = set()


async def dispatch_personal_notices(
    outcome: Any,
    *,
    side: Any,
    ticker: Any,
    price: Any,
    send: Callable[..., Awaitable[Any]] | None = None,
) -> dict[str, bool]:
    """Send a separate personal DM to every wallet owner + an admin report.

    ``send`` defaults to :func:`personal_dm_console.send_message`. Returns
    ``{account_key: delivered}``. Never raises — one unreachable DM can never
    break the whale call. Deduplicates by (ticker, side) so a replayed call
    never double-posts the same report.
    """
    if send is None:
        from btc_edge.kings_picks.personal_dm_console import send_message

        send = send_message

    tick = str(ticker or "").strip().upper()
    side_l = str(side or "").strip().lower()
    dedupe_key = f"{tick}:{side_l}"
    if dedupe_key in _reported_keys:
        return {}
    _reported_keys.add(dedupe_key)

    delivered: dict[str, bool] = {}
    tenants = outcome.get("tenants") if isinstance(outcome, dict) else None
    logger.info(
        "personal notices: ticker=%s tenants=%s",
        tick, list(tenants.keys()) if isinstance(tenants, dict) else tenants,
    )

    for account_key, _handle in _STATIC_WALLETS:
        # ADMIN gets the consolidated report below — never a duplicate personal
        # notice — so the operator sees ONE message, not two.
        if account_key == "ADMIN":
            continue
        val = outcome.get(account_key.lower()) if isinstance(outcome, dict) else None
        # A wallet with NO result (e.g. lane not configured) has nothing to
        # report — never send a confusing empty notice for it.
        if val is None:
            continue
        chat = _wallet_chat_id(account_key)
        if chat is None:
            continue
        text = format_personal_notice(account_key, val, side=side, ticker=ticker, price=price)
        delivered[account_key] = await _safe_send(send, chat, text)

    if isinstance(tenants, dict):
        for account_key, val in tenants.items():
            chat = _wallet_chat_id(account_key)
            if chat is None:
                continue
            text = format_personal_notice(account_key, val, side=side, ticker=ticker, price=price)
            delivered[str(account_key)] = await _safe_send(send, chat, text)

    admin_chat = _wallet_chat_id("ADMIN")
    if admin_chat is not None:
        report = format_admin_report(outcome, side=side, ticker=ticker, price=price, tenants=tenants)
        delivered["ADMIN_report"] = await _safe_send(send, admin_chat, report)

    return delivered


__all__ = [
    "dispatch_personal_notices",
    "format_admin_report",
    "format_personal_notice",
]

