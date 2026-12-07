"""Public acquisition + @piratebtcbot customer-onboarding funnel.

Backed by the LIVE win/loss & PnL storage already used by Kraken. Provides:

* ``get_public_performance_snapshot`` — read-only W/L + Kraken-scaled net P&L reader.
* public calls-channel business promo formatter + admin publish helper.
* new-member join welcome formatter/handler.
* ``@piratebtcbot`` /start /plans /stats /support onboarding formatters/handlers.

PNL SCALE: Kraken stores ``squid_trades.theo_pnl`` as DECIMAL DOLLARS (e.g. ``12.50``),
so every formatter here renders dollars directly (``+$12.50`` / ``-$8.40``) — never
``*100``. Tier prices in ``tenants.PLAN_TIER_PRICE_CENTS`` are INTEGER CENTS and are
converted with ``cents / 100``, mirroring ``paybot._price_text``.
"""

from __future__ import annotations

import html
import logging
import os
import sqlite3
import time
from typing import Any, Callable

logger = logging.getLogger(__name__)

#: Default Kraken settlement ledger (the source of truth for public W/L + PnL).
DEFAULT_PUBLIC_DB_PATH = "data/squid_trades.db"

#: Public calls deep-link into @piratebtcbot (from the public channel).
PIRATEBTCBOT_START_LINK = "https://t.me/piratebtcbot?start=from_public_channel"

#: Bot handle the public funnel routes customers to.
PIRATEBTCBOT_HANDLE = "@piratebtcbot"


def _fmt_pnl(net: float) -> str:
    """Format a dollar PnL exactly like Kraken's settlement cards (+$X / -$X)."""
    sign = "+" if net >= 0 else "-"
    return f"{sign}${abs(net):,.2f}"


def _fmt_cents(cents: int) -> str:
    """Format integer cents as a clean dollar string (``5000`` -> ``$50``)."""
    c = int(cents or 0)
    return f"${c // 100:,}" + (f".{c % 100:02d}" if c % 100 else "")


def get_public_performance_snapshot(
    db_path: str | None = None,
) -> dict[str, Any]:
    """Read-only live W/L + Kraken-scaled net P&L snapshot.

    Reads ``squid_trades`` (Kraken) where ``theo_pnl`` is DECIMAL DOLLARS, so the
    returned ``formatted_net_pnl`` is scaled identically to Kraken's settlement
    cards — zero 100x mismatch. Fault-isolated: a missing/locked DB returns a safe
    zeroed snapshot instead of raising.
    """
    snap: dict[str, Any] = {
        "wins": 0,
        "losses": 0,
        "total_settled": 0,
        "win_rate": "0.0%",
        "net_pnl": 0.0,
        "formatted_net_pnl": "$0.00",
        "last_synced_utc": "",
    }
    path = db_path or os.getenv("PUBLIC_PERF_DB_PATH", DEFAULT_PUBLIC_DB_PATH)
    if not path or not os.path.exists(path):
        return snap
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT theo_pnl, closed_at FROM squid_trades "
                "WHERE status IN ('CLOSED','SETTLED') AND theo_pnl IS NOT NULL"
            ).fetchall()
        finally:
            con.close()
    except Exception as exc:  # noqa: BLE001 - a locked DB must not crash the bot
        logger.warning("public funnel: snapshot read failed: %s", exc)
        return snap

    wins = losses = 0
    net = 0.0
    last_ts = 0.0
    for pnl, closed_at in rows:
        p = float(pnl or 0.0)
        net += p
        if p >= 0:
            wins += 1
        else:
            losses += 1
        try:
            last_ts = max(last_ts, float(closed_at or 0.0))
        except (TypeError, ValueError):
            pass

    total = wins + losses
    snap["wins"] = wins
    snap["losses"] = losses
    snap["total_settled"] = total
    snap["win_rate"] = f"{wins / total * 100:.1f}%" if total else "0.0%"
    snap["net_pnl"] = round(net, 2)
    snap["formatted_net_pnl"] = _fmt_pnl(net)
    snap["last_synced_utc"] = (
        time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(last_ts)) if last_ts else ""
    )
    return snap


def _tier_lines() -> list[str]:
    """Human tier labels + prices, pulled from the live tenants config."""
    from btc_edge.kings_picks.tenants import (
        PLAN_TIER_LABELS,
        PLAN_TIER_PRICE_CENTS,
        PLAN_TIERS,
    )

    out: list[str] = []
    for tier in PLAN_TIERS:
        label = PLAN_TIER_LABELS.get(tier, tier)
        price = _fmt_cents(PLAN_TIER_PRICE_CENTS.get(tier, 0))
        out.append(f"• <b>{label}</b> — <b>{price}</b>")
    return out


def _record_lines(snap: dict[str, Any]) -> list[str]:
    return [
        f"📊 Record: <b>{snap['wins']}W - {snap['losses']}L ({snap['win_rate']})</b>",
        f"💰 Net Tracked P&amp;L: <b>{html.escape(snap['formatted_net_pnl'])}</b>",
        f"🕒 Last Synced: {html.escape(str(snap.get('last_synced_utc') or '—'))}",
    ]


def format_public_promo(snapshot: dict[str, Any] | None = None) -> str:
    """The public calls-channel business advertisement + live record."""
    snap = snapshot if snapshot is not None else get_public_performance_snapshot()
    lines = [
        "🏴‍☠️ <b>THE BLACK PEARL // PUBLIC CALLS &amp; LIVE TELEMETRY</b> ⚓",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "📡 <b>LIVE VERIFIED RECORD</b>",
        *_record_lines(snap),
        "",
        "🛠️ <b>FULL SUITE ABILITIES</b>",
        "• <b>🦈 Shark &amp; Whale-Shark Ensemble</b> — multi-asset quantitative "
        "signals across BTC, ETH &amp; SOL (15m &amp; hourly Kalshi contracts) with "
        "risk personalities (Turtle, Deckhand, Hunter, Blood) and post-fee edge gating.",
        "• <b>🐙 Kraken Manual Whale Calls &amp; Copy Bot</b> — real-time manual whale "
        "picks with auto-wager fanout (5% / 10% / 25% / 50% bankroll sizing) on each "
        "member's isolated Kalshi wallet + instant Barbossa DM receipts.",
        "• <b>🛡️ Quartermaster &amp; Personal Whale Control Center</b> — anti-shakeout "
        "exit/sweep logic, per-user Telegram control panel, and live chart overlays.",
        "",
        f"👉 Full structure, pricing &amp; setup → <a href=\"{PIRATEBTCBOT_START_LINK}\">{PIRATEBTCBOT_HANDLE}</a>",
        "",
        "⚠️ <i>Trading involves risk. Past performance does not guarantee future results.</i>",
    ]
    return "\n".join(lines)


def format_piratebtcbot_onboarding(snapshot: dict[str, Any] | None = None) -> str:
    """The @piratebtcbot /start onboarding (architecture + live record + pricing)."""
    snap = snapshot if snapshot is not None else get_public_performance_snapshot()
    lines = [
        "🏴‍☠️ <b>THE BLACK PEARL — SYSTEM, LIVE RECORD &amp; PRICING</b> ⚓",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "🏗️ <b>HOW IT WORKS</b>",
        "• Signal &amp; telemetry engine — 15m &amp; hourly BTC/ETH/SOL on Kalshi.",
        "• Isolated per-user wallet execution (non-custodial API keys, fault-isolated fanout).",
        "• Telegram Personal Whale Control Center + Barbossa DM receipts.",
        "",
        "📡 <b>LIVE VERIFIED PERFORMANCE</b>",
        *_record_lines(snap),
        "",
        "💳 <b>PLANS &amp; PRICING</b>",
        *_tier_lines(),
        "",
        "🚀 <b>NEXT STEPS</b>",
        "Tap a button below to see live stats, compare plans, or talk to support.",
        f"Get started → <a href=\"{PIRATEBTCBOT_START_LINK}\">{PIRATEBTCBOT_HANDLE}</a>",
    ]
    return "\n".join(lines)


def format_stats_card(snapshot: dict[str, Any] | None = None) -> str:
    """The /stats live W/L + Kraken-scaled P&L card."""
    snap = snapshot if snapshot is not None else get_public_performance_snapshot()
    return "\n".join([
        "📊 <b>THE BLACK PEARL — LIVE PERFORMANCE</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        *_record_lines(snap),
        "",
        f"More detail → <a href=\"{PIRATEBTCBOT_START_LINK}\">{PIRATEBTCBOT_HANDLE}</a>",
    ])


def format_plans_card() -> str:
    """The /plans tier comparison + pricing card."""
    lines = [
        "💳 <b>THE BLACK PEARL — PLANS &amp; PRICING</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        *_tier_lines(),
        "",
        "• <b>Picks</b> — every whale call pinged to you (signals only).",
        "• <b>Full</b> — adds YOUR OWN bots + Wallet Control + auto-wager.",
        "• <b>Lifetime</b> — everything, forever, one payment.",
        "",
        f"Subscribe → <a href=\"{PIRATEBTCBOT_START_LINK}\">{PIRATEBTCBOT_HANDLE}</a>",
    ]
    return "\n".join(lines)


def format_support_card() -> str:
    """The /support contact card."""
    return "\n".join([
        "💬 <b>THE BLACK PEARL — SUPPORT</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "Need a hand? Message the operator directly:",
        f"• <b>{PIRATEBTCBOT_HANDLE}</b> (this bot) — for plans &amp; billing.",
        "• <b>@cleansebtcbot</b> (Barbossa) — for live wager receipts.",
        "",
        "We typically reply within a few hours. ⚓",
    ])


def format_new_member_welcome(
    snapshot: dict[str, Any] | None,
    first_name: str,
) -> str:
    """The public-channel new-member join welcome (HTML-safe)."""
    snap = snapshot if snapshot is not None else get_public_performance_snapshot()
    name = html.escape(str(first_name or "matey"))
    lines = [
        f"🏴‍☠️ <b>Ahoy, {name}! Welcome to THE BLACK PEARL.</b> ⚓",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"📊 <b>Live record:</b> <b>{snap['wins']}W - {snap['losses']}L ({snap['win_rate']})</b>",
        "",
        "1️⃣ Watch the live calls &amp; <b>W-L</b> record here.",
    ]
    room = os.getenv("ROOM_INVITE_LINK", "").strip()
    if room:
        lines.append(f"2️⃣ Join the members' room: <a href=\"{room}\">private channel</a>")
    lines += [
        f"3️⃣ Open <b>{PIRATEBTCBOT_HANDLE}</b> for the full structure &amp; pricing.",
        "4️⃣ Manage your risk — never bet what you can't afford to lose.",
    ]
    return "\n".join(lines)


def welcome_button() -> dict[str, Any]:
    """Inline URL button(s) for the join welcome (room invite first, plans second)."""
    rows: list[list[dict[str, str]]] = []
    room = os.getenv("ROOM_INVITE_LINK", "").strip()
    if room:
        rows.append([{"text": "🚪 Join the Members' Room", "url": room}])
    rows.append([
        {"text": "🚀 View Plans, Structure & Pricing", "url": PIRATEBTCBOT_START_LINK}
    ])
    return {"inline_keyboard": rows}


def _field(obj: Any, name: str, default: Any = None) -> Any:
    """Read ``name`` off either a dict (Telegram update) or an object (test fake)."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def should_welcome_join(user: Any, old_status: str | None = None) -> bool:
    """True for a genuine new human join (not a bot, not an admin promotion)."""
    if _field(user, "is_bot", False):
        return False
    status = str(_field(user, "status", "") or "").lower()
    if status in ("administrator", "creator"):
        return False
    if old_status is not None and str(old_status).lower() in ("administrator", "creator"):
        return False
    return True


async def handle_start_command(chat_id: Any, *, send: Callable[..., Any], snapshot_fn: Callable[[], dict[str, Any]] | None = None) -> bool:
    """``@piratebtcbot`` /start (incl. ``/start from_public_channel``)."""
    snap = (snapshot_fn or get_public_performance_snapshot)()
    await send(str(chat_id), format_piratebtcbot_onboarding(snap), parse_mode="HTML")
    return True


async def handle_plans_command(chat_id: Any, *, send: Callable[..., Any]) -> bool:
    await send(str(chat_id), format_plans_card(), parse_mode="HTML")
    return True


async def handle_stats_command(chat_id: Any, *, send: Callable[..., Any], snapshot_fn: Callable[[], dict[str, Any]] | None = None) -> bool:
    snap = (snapshot_fn or get_public_performance_snapshot)()
    await send(str(chat_id), format_stats_card(snap), parse_mode="HTML")
    return True


async def handle_support_command(chat_id: Any, *, send: Callable[..., Any]) -> bool:
    await send(str(chat_id), format_support_card(), parse_mode="HTML")
    return True


def build_new_member_welcome_handler(
    send: Callable[..., Any],
    *,
    snapshot_fn: Callable[[], dict[str, Any]] | None = None,
) -> Callable[..., Any]:
    """Return an async join handler ``(new_chat_members, chat_id) -> bool``.

    ``send`` is an async ``send(chat_id, text, parse_mode=..., reply_markup=...)``.
    Fires on genuine new human joins only; ignores bots and admin role changes.
    Wrapped in try/except so a Telegram rate-limit/permission quirk never raises.
    """

    async def handler(new_chat_members: Any, chat_id: Any) -> bool:
        try:
            members = [
                u for u in (new_chat_members or [])
                if should_welcome_join(u)
            ]
            if not members:
                return False
            snap = (snapshot_fn or get_public_performance_snapshot)()
            for u in members:
                name = (
                    _field(u, "first_name", "")
                    or _field(u, "username", "")
                    or "matey"
                )
                text = format_new_member_welcome(snap, name)
                # Send the welcome to the member's PERSONAL DM (their numeric id),
                # never into the group/call-center — the "Ahoy, welcome aboard"
                # card must be private, not broadcast to the channel.
                target = _field(u, "id")
                if target is None:
                    continue
                await send(
                    str(target),
                    text,
                    parse_mode="HTML",
                    reply_markup=welcome_button(),
                )
            return True
        except Exception as exc:  # noqa: BLE001 - a join welcome must never crash the bot
            logger.warning("public funnel: join welcome failed: %s", exc)
            return False

    return handler


__all__ = [
    "DEFAULT_PUBLIC_DB_PATH",
    "PIRATEBTCBOT_HANDLE",
    "PIRATEBTCBOT_START_LINK",
    "build_new_member_welcome_handler",
    "format_new_member_welcome",
    "format_piratebtcbot_onboarding",
    "format_plans_card",
    "format_public_promo",
    "format_stats_card",
    "format_support_card",
    "get_public_performance_snapshot",
    "handle_plans_command",
    "handle_start_command",
    "handle_stats_command",
    "handle_support_command",
    "should_welcome_join",
    "welcome_button",
]


