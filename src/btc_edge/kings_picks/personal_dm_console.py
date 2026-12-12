"""Proactive personal Telegram DM onboarding + Whale Scaling Control Center.

Telegram's Bot API cannot DM a ``@username`` until that user has messaged the bot
at least once, so this module does three things and does them proactively:

1. **Startup onboarding.** The moment the engine starts it pushes a structured,
   self-contained HTML "Personal Whale Control Center" to the Admin DM
   (``8462870321``) and — when a member's numeric ``telegram_user_id`` is
   known from ``data/wallet_configs.db`` — to that member's DM as well. It also
   posts a setup card carrying the deep link ``https://t.me/<bot>?start=whale_setup``
   into the whale group (``-1004487238478``) so a member can claim their console.
2. **Deep-link capture.** The first time a known member messages the bot or
   taps a button (in the group or via the deep link) the numeric ``from_user.id``
   is persisted permanently to ``wallet_configs`` and the full console is pushed
   straight to their DM. No username is ever trusted as an identity — only the
   numeric id, bound through :mod:`btc_edge.kings_picks.rbac`.
3. **In-place editing.** Every button press acknowledges immediately, writes
   ``data/wallet_configs.db``, and edits the SAME dashboard message in place so
   the operator sees updated dollar stakes plus a ``✅ Saved at HH:MM:SS`` banner.

Why this module sends its own HTTP instead of going through ``TelegramAlerter``:
the alerter hard-routes every message to either the whale group or the Admin DM
(:meth:`TelegramAlerter._resolve_chat_id`). A personal console must target an
arbitrary ``chat_id`` and must use ``parse_mode="HTML"``, so it talks to the Bot
API directly. It never posts to the group except for the single setup card, and
it never bypasses the group firewall (:func:`guard_outbound_chat`) for that card.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import httpx

from btc_edge.kings_picks import rbac
from btc_edge.kings_picks import quartermaster_ui
from btc_edge.kings_picks.shark_controls import SHARK_CTRL_PREFIX
from btc_edge.kings_picks.wallet_store import (
    ACCOUNT_KEYS,
    ADMIN_ACCOUNT_KEY,
    DEFAULT_WHALE_1H_ALLOC_PCT,
    KAIDONNO_ACCOUNT_KEY,
    SHIPMATE_ACCOUNT_KEY,
    SHARK_HOURLY_SCALE_CHOICES,
    SHARK_SCALE_CHOICES,
    WHALE_1H_ALLOC_CHOICES,
    WalletConfig,
    _coerce_shark_hourly_scale,
    _coerce_shark_scale,
    ensure_wallet_configs,
    get_wallet_config_store,
)

logger = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"

# The wallet panel already owns this callback namespace, so console buttons and
# ``/wallet`` buttons share one tested handler.
CONSOLE_CALLBACK_PREFIX = "w_cfg:"
# 🐙 KRAKEN buttons ride their OWN namespace so a Kraken tap can never collide
# with a Whale-Watch or Shark tap (see wallet_panel.KRAKEN_CALLBACK_PREFIX).
KRAKEN_CALLBACK_PREFIX = "kraken:"

# 🦈 SHARK BOT buttons ride their own namespace (``s_cfg:``) so the poller can
# route a Shark tap without ever confusing it with a Whale-Watch tap. The shape
# mirrors the wallet namespace: ``s_cfg:<action>:<ACCOUNT>[:<value>]``.
SHARK_CALLBACK_PREFIX = "s_cfg:"

DEEP_LINK_PAYLOAD = "whale_setup"
KAIDONNO_USERNAME = "kaidonno"

CONSOLE_HEADER = "🐋🎛️ <b><u>THE BLACK PEARL PERSONAL WHALE CONTROL CENTER</u></b> 🎛️🐋"
HRULE = "━" * 22

SECTION_RULES = "💰 <b><u>YOUR CURRENT WHALE SCALING &amp; VAULT RULES</u></b> 💰"
SECTION_GUIDE = "📖 <b><u>HOW TO ADJUST YOUR WHALE SETTINGS ANYTIME</u></b> 📖"
SECTION_SHARK = "🦈 <b><u>SHARK BOT (OUR OWN ALGO ENGINE)</u></b> 🦈"
SECTION_QUARTERMASTER = "⚓ <b><u>QUARTERMASTER (EXECUTION GUARD)</u></b> ⚓"

ACCOUNT_LABEL = {
    ADMIN_ACCOUNT_KEY: "ADMIN WALLET",
    SHIPMATE_ACCOUNT_KEY: "SHIPMATE WALLET",
    KAIDONNO_ACCOUNT_KEY: "KAIDONNO WALLET",
}

# Commands registered with ``setMyCommands`` so Telegram's [ / ] menu lists them.
BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("setup", "🔐 Connect your Kalshi wallet (paid automation members)"),
    ("register", "🔐 Connect your Kalshi wallet (same as /setup)"),
    ("unsynced", "🧭 Members still needing a Kalshi wallet sync (ADMIN only)"),
    ("join", "💳 Choose your membership — 30-day or lifetime plans"),
    ("wallet", "Open your personal Whale Scaling Control Center"),
    ("whale_shark", "🦈 Whale Shark experimental lane status (ADMIN only)"),
    ("brain", "🧠 Daily brain update — Whale Shark vs Shark Bot (ADMIN only)"),
    ("plans", "💳 Paybot plans — picks / full / lifetime tiers (ADMIN only)"),
    ("invite", "🚪 Generate a fresh members'-room invite link (ADMIN only)"),
    ("stats", "📊 Live W/L record & tracked P&L"),
    ("support", "💬 Talk to admin / support"),
    ("trial", "🧪 Grant a free trial to a member (ADMIN only)"),
    ("grant", "🎛️ Grant a membership to a member (ADMIN only)"),
    ("pinpearl", "📌 Pin the Black Pearl Mini App launcher in both topics (ADMIN only)"),
    ("lock", "Lock a % of your bankroll untouched (e.g. /lock 40)"),
    ("std", "Set Regular 50-60c call scaling (e.g. /std 50)"),
    ("exp", "Set Experimental call scaling (e.g. /exp 25)"),
    ("longshot", "Set <=35c Longshot scaling (e.g. /longshot 15, or 0 = manual)"),
    ("bot", "Turn your auto-trading bot ON or OFF (/bot on | /bot off)"),
    ("whale_1h", "Toggle Hourly (1H) Whale Calls ON/OFF (/whale_1h on | /whale_1h off)"),
    ("shark", "Turn the 🦈 Shark Bot 15m engine ON or OFF (/shark on | /shark off)"),
    ("shark_1h", "Turn the 🦈 Shark 1H engine ON or OFF (/shark_1h on | /shark_1h off)"),
    ("shark_scale", "Set 🦈 Shark allocation scaling % (/shark_scale 10|25|50|100)"),
    (
        "shark_1h_scale",
        "Set 🦈 Shark 1H TRIAL scaling % (/shark_1h_scale 5|10|25|50|100)",
    ),
    ("showcase", "View the 3-Family Whale Grader Win/Loss leaderboard"),
    ("live", "🔴 Launch the Live Trading Floor (Kraken Mini App)"),
    ("help", "Show this console + instruction guide again"),
)

_BOT_USERNAME_CACHE: dict[str, str] = {}
_LAST_CONSOLE_MESSAGE: dict[str, Any] = {}


def _token(token: str | None = None) -> str:
    """Bot token (explicit argument -> ``TELEGRAM_BOT_TOKEN``)."""
    return str(token or os.getenv("TELEGRAM_BOT_TOKEN", "") or "").strip()


def admin_chat_id() -> str:
    """The Admin's personal DM id (``TELEGRAM_ADMIN_ID`` or the pinned default)."""
    return str(os.getenv("TELEGRAM_ADMIN_ID", "") or "").strip() or "8462870321"


KRAKEN_MINI_APP_DEFAULT = "https://blackpearl-live.duckdns.org/kraken/"


def kraken_live_button(chat_type: str = "private") -> dict[str, Any]:
    """Build the Kraken launch inline button, chat-type aware.

    Telegram's Bot API REJECTS a ``web_app`` button in group/supergroup/channel
    chats with ``400 Bad Request: BUTTON_TYPE_INVALID``. So:
    * private DM      -> ``web_app`` button (launches the Mini App in place);
    * group/channel   -> plain ``url`` button (``KRAKEN_DIRECT_LINK_URL`` when set,
      else falls back to ``KRAKEN_MINI_APP_URL``).
    """
    mini_app_url = os.getenv("KRAKEN_MINI_APP_URL", KRAKEN_MINI_APP_DEFAULT).strip()
    direct_link = os.getenv("KRAKEN_DIRECT_LINK_URL", "").strip()
    text = "🔴 Join Live Trading Floor"
    ctype = str(chat_type or "private").strip().lower()
    if ctype in ("group", "supergroup", "channel"):
        url = direct_link or mini_app_url
        return {"inline_keyboard": [[{"text": text, "url": url}]]}
    return {"inline_keyboard": [[{"text": text, "web_app": {"url": mini_app_url}}]]}


def _known_kaidonno_ids() -> list[str]:
    """Every numeric Kaidonno id we can prove: pre-bound id, wallet row, env."""
    found: list[str] = []
    pre = str(rbac.KAIDONNO_USER_ID)
    if pre not in found:
        found.append(pre)
    try:
        cfg = get_wallet_config_store().get(KAIDONNO_ACCOUNT_KEY)
        if cfg is not None and cfg.telegram_user_id is not None:
            found.append(str(cfg.telegram_user_id))
    except Exception as exc:  # noqa: BLE001 - a missing row must never raise
        logger.debug("kaidonno wallet row unavailable: %s", exc)
    for env_key in ("KAIDONNO_TELEGRAM_ID", "KAIDONNO_CHAT_ID"):
        raw = str(os.getenv(env_key, "") or "").strip()
        if raw and raw not in found:
            found.append(raw)
    return found


def kaidonno_chat_id() -> str | None:
    """The Kaidonno's personal DM id, or ``None`` when not captured yet."""
    ids = _known_kaidonno_ids()
    return ids[0] if ids else None


def _known_shipmate_ids() -> list[str]:
    """Every numeric Shipmate (@l1lmanss) id we can prove: pinned state, wallet
    row, env. The Shipmate's numeric id lives in ``data/shipmate_state.json``
    (mirroring the Partner/Kaidonno state files), so that is the primary source."""
    found: list[str] = []
    try:
        from btc_edge.kings_picks.shipmate_state import shipmate_state as _ss

        for raw in (_ss().user_id, _ss().chat_id):
            if raw is not None:
                sid = str(int(raw))
                if sid not in found:
                    found.append(sid)
    except Exception as exc:  # noqa: BLE001 - a missing file must never raise
        logger.debug("shipmate state unavailable: %s", exc)
    try:
        cfg = get_wallet_config_store().get(SHIPMATE_ACCOUNT_KEY)
        if cfg is not None and cfg.telegram_user_id is not None:
            sid = str(cfg.telegram_user_id)
            if sid not in found:
                found.append(sid)
    except Exception as exc:  # noqa: BLE001
        logger.debug("shipmate wallet row unavailable: %s", exc)
    for env_key in ("SHIPMATE_TELEGRAM_ID", "SHIPMATE_CHAT_ID"):
        raw = str(os.getenv(env_key, "") or "").strip()
        if raw and raw not in found:
            found.append(raw)
    return found


def shipmate_chat_id() -> str | None:
    """The Shipmate's personal DM id, or ``None`` when not captured yet."""
    ids = _known_shipmate_ids()
    return ids[0] if ids else None


def chat_id_for(account_key: str) -> str | None:
    """Personal DM id for one account key."""
    key = str(account_key or "").strip().upper()
    if key == SHIPMATE_ACCOUNT_KEY:
        return shipmate_chat_id()
    if key == KAIDONNO_ACCOUNT_KEY:
        return kaidonno_chat_id()
    # Full-tier tenant accounts are keyed ``USER_<numeric telegram id>``. Their
    # personal DM IS that numeric id (a private chat where ``chat_id == user_id``),
    # so a tenant console always targets the tenant's own DM — never the admin's.
    if key.startswith("USER_"):
        uid = key.split("_", 1)[1]
        if uid.isdigit():
            return uid
        return None
    return admin_chat_id()


def _fmt_pct(value: Any) -> str:
    try:
        return f"{float(value) * 100:.0f}%"
    except (TypeError, ValueError):
        return "0%"


def _money(cents: Any) -> str:
    try:
        return f"{float(cents) / 100.0:,.2f}"
    except (TypeError, ValueError):
        return "0.00"


def _esc(value: Any) -> str:
    """Escape text for Telegram's ``parse_mode="HTML"``."""
    text = "" if value is None else str(value)
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _pct(value: Any) -> float:
    """Coerce a stored 0..1 fraction to a float, clamped to ``0.0 .. 1.0``."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number > 1.0:
        number /= 100.0
    return max(0.0, min(1.0, number))


def _stake_block(cfg: WalletConfig, balance_usd: float | None) -> dict[str, float]:
    """Dollar figures for the dashboard.

    Uses the identical order of operations as
    :meth:`WalletConfigStore.compute_sizing`: the locked reserve is taken off the
    TOTAL bankroll first, then each tier is ``tradable * base_unit * tier_alloc``.
    When the live balance is unknown every dollar figure renders ``0.00`` so the
    card still posts (the percentages are always truthful).
    """
    if balance_usd is None:
        return {
            "bankroll": 0.0,
            "locked": 0.0,
            "tradable": 0.0,
            "std": 0.0,
            "exp": 0.0,
            "lng": 0.0,
        }
    bankroll = max(0.0, float(balance_usd))
    locked = min(round(bankroll * _pct(cfg.locked_reserve_pct), 2), bankroll)
    tradable = max(0.0, bankroll - locked)
    unit = _pct(cfg.base_unit_pct)
    return {
        "bankroll": bankroll,
        "locked": locked,
        "tradable": tradable,
        "std": round(tradable * unit * _pct(cfg.standard_alloc_pct), 2),
        "exp": round(tradable * unit * _pct(cfg.experimental_alloc_pct), 2),
        "lng": round(tradable * unit * _pct(cfg.longshot_alloc_pct), 2),
    }


def _now_stamp() -> str:
    """Local ``HH:MM:SS`` confirmation stamp."""
    return time.strftime("%H:%M:%S")


def _status_line(cfg: WalletConfig) -> str:
    if cfg.bot_enabled:
        return "🟢 ACTIVE — AUTO-FIRING"
    return "🔴 PAUSED — MANUAL ONLY"


def _quartermaster_lines(account_key: str) -> list[str]:
    """Render the per-wallet Quartermaster block as dashboard lines."""
    cfg = quartermaster_ui.get_config(account_key)
    master = "🟢 ON" if cfg.enabled else "🔴 OFF"
    lines = [
        f"🛡️ <b>QUARTERMASTER MASTER:</b> <b>{master}</b> "
        "<i>(execution guard — defaults OFF)</i>",
    ]
    if cfg.enabled:
        lines.append(
            "📉 <b>DIP-STALK:</b> "
            f"<b>{'🟢 ON' if cfg.dip_stalking_enabled else '🔴 OFF'}</b>"
        )
        lines.append(
            "🤖 <b>AI VALIDATION:</b> "
            f"<b>{'🟢 ON' if cfg.ai_validation_enabled else '🔴 OFF'}</b>"
        )
        lines.append(
            "🛟 <b>DEAD-MONEY BAILOUT:</b> "
            f"<b>{'🟢 ON' if cfg.dead_money_bailout_enabled else '🔴 OFF'}</b>"
        )
        lines.append(
            "💰 <b>EARLY PROFIT LOCK:</b> "
            f"<b>{'🟢 ON' if cfg.early_profit_lock_enabled else '🔴 OFF'}</b>"
        )
    else:
        lines.append("<i>(OFF — baseline execution, no Quartermaster)</i>")
    return lines


def render_dashboard(
    cfg: WalletConfig,
    *,
    balance_usd: float | None = None,
    username: str | None = None,
    account_label: str | None = None,
    saved_at: str | None = None,
) -> str:
    """Section 1 — the live personal wallet status + scaling rules block."""
    key = str(cfg.account_key or "").strip().upper()
    label = _esc(account_label or ACCOUNT_LABEL.get(key, key or "WALLET"))
    handle = _esc(username or cfg.telegram_username or "private DM")
    stakes = _stake_block(cfg, balance_usd)
    lines = [
        CONSOLE_HEADER,
        f"👤 <b>ACCOUNT PROFILE:</b> <b>{label} ({handle})</b>",
        f"🤖 <b>WHALE AUTO-BOT STATUS:</b> <b>{_status_line(cfg)}</b>",
        HRULE,
        SECTION_RULES,
        (
            f"🔒 <b>LOCKED BANKROLL VAULT:</b> "
            f"<b>{_fmt_pct(cfg.locked_reserve_pct)} UNTOUCHABLE</b> "
            f"<i>(${stakes['locked']:,.2f} Floor Protected)</i>"
        ),
        (
            f"🏦 <b>TRADABLE WHALE POOL:</b> "
            f"<b>{_fmt_pct(1.0 - _pct(cfg.locked_reserve_pct))} ACTIVE</b> "
            f"<i>(${stakes['tradable']:,.2f} Available to Bet)</i>"
        ),
        (
            f"💎 <b>REGULAR CALLS (50-60¢ Sweet Spot):</b> "
            f"<b>{_fmt_pct(cfg.standard_alloc_pct)} Allocation</b> "
            f"<i>(~${stakes['std']:,.2f} / trade)</i>"
        ),
        (
            f"🧪 <b>EXPERIMENTAL CALLS (Tactical Tier):</b> "
            f"<b>{_fmt_pct(cfg.experimental_alloc_pct)} Allocation</b> "
            f"<i>(~${stakes['exp']:,.2f} / trade)</i>"
        ),
        (
            f"🎯 <b>LONGSHOT CALLS (≤35¢ High-Risk):</b> "
            f"<b>{_fmt_pct(cfg.longshot_alloc_pct)} Allocation</b> "
            f"<i>(~${stakes['lng']:,.2f} / trade + Sub-5ms Shield)</i>"
        ),
        (
            "🕒 <b>WHALE 1H (HOURLY) CALLS:</b> "
            f"<b>{'🟢 ON' if cfg.whale_hourly_enabled else '🔴 OFF'}</b> "
            "<i>("
            f"{'hourly KXBTCD calls live-fire' if cfg.whale_hourly_enabled else '15-minute KXBTC15M only'}"
            ")</i>"
        ),
        # 🕒 1H WHALE LANE SCALING — the HOURLY Whale Call dial, placed directly
        # under its own 1H arm toggle so the operator sees the two together.
        (
            "🕒 <b>WHALE 1H SCALE:</b> "
            f"<b>{_fmt_pct(_whale_1h_alloc(cfg.account_key))}</b> "
            "<i>(hourly calls only — SEPARATE from the 15m "
            f"{_fmt_pct(cfg.standard_alloc_pct)} Std band)</i>"
        ),
        HRULE,
        # 🦈 SHARK BOT — our OWN algo engine, shown alongside 🐋 Whale Watch so the
        # operator always sees BOTH. The Shark 1H switch is INDEPENDENT of the
        # 🕒 WHALE 1H lane above; neither can arm the other. Both default OFF.
        SECTION_SHARK,
        (
            "🦈 <b>SHARK BOT (15m ENGINE):</b> "
            f"<b>{'🟢 ON' if cfg.shark_bot_enabled else '🔴 OFF'}</b> "
            f"<i>({'our own 15m signal lane live-firing' if cfg.shark_bot_enabled else 'standing down'})</i>"
        ),
        (
            "🦈 <b>SHARK 1H ENGINE:</b> "
            f"<b>{'🟢 ON' if cfg.shark_hourly_enabled else '🔴 OFF'}</b> "
            "<i>("
            f"{'1H contracts live-fire' if cfg.shark_hourly_enabled else 'independent of the whale 1H lane'}"
            ")</i>"
        ),
        (
            "🦈 <b>SHARK SCALE (15m):</b> "
            f"<b>{_coerce_shark_scale(cfg.shark_scale_pct)}%</b> "
            "<i>(of standard position sizing when the Shark Bot is active)</i>"
        ),
        (
            "🦈 <b>SHARK 1H SCALE (trial):</b> "
            f"<b>{_coerce_shark_hourly_scale(cfg.shark_hourly_scale_pct)}%</b> "
            "<i>(of the 1H base stake — its own dial so the new hourly lane "
            "scales up gradually)</i>"
        ),
        # ⚓ QUARTERMASTER — the execution guard. Defaults OFF per wallet so the
        # baseline flow is untouched until the operator flips the master on and
        # tunes the four sub-toggles below.
        HRULE,
        SECTION_QUARTERMASTER,
        *_quartermaster_lines(cfg.account_key),
    ]
    if balance_usd is None:
        lines.append("📡 <i>Live Kalshi balance unavailable — tap 🔄 Sync to refresh.</i>")
    else:
        lines.append(f"💵 <b>LIVE KALSHI EQUITY:</b> <b>${stakes['bankroll']:,.2f}</b>")
    if saved_at:
        lines.append(f"✅ <b>Saved at {_esc(saved_at)}</b>")
    return "\n".join(lines)


def render_guide() -> str:
    """Section 2 — the "how to change your settings anytime" instruction block."""
    return "\n".join(
        [
            HRULE,
            SECTION_GUIDE,
            (
                "1️⃣ <b>ONE-TAP BUTTONS BELOW:</b> Tap any button below right here in "
                "your private DM to instantly toggle your bot <b>ON/OFF</b> or change your "
                "<b>Locked Bankroll %</b>, <b>Regular %</b>, <b>Experimental %</b>, or "
                "<b>Longshot %</b>."
            ),
            "2️⃣ <b>QUICK SLASH COMMANDS (DM OR GROUP):</b>",
            "   • <code>/wallet</code> — Open this interactive scaling menu anytime",
            "   • <code>/lock 40</code> — Lock <b>40%</b> of your total bankroll untouched",
            (
                "   • <code>/std 50</code> — Set Regular (50-60¢) Whale Calls to "
                "<b>50%</b> scaling"
            ),
            "   • <code>/exp 25</code> — Set Experimental Whale Calls to <b>25%</b> scaling",
            (
                "   • <code>/longshot 15</code> — Set ≤35¢ Longshot Calls to <b>15%</b> "
                "scaling (or <code>0</code> for manual-only)"
            ),
            (
                "   • <code>/unit 100</code> — Set the 💵 <b>BASE UNIT</b> to "
                "<b>10%</b>, <b>25%</b>, <b>50%</b> or <b>100%</b>. This multiplies "
                "EVERY tier, so it decides whether your orders are real wagers or "
                "one-contract dust"
            ),
            "   • <code>/bot on</code> or <code>/bot off</code> — Turn your auto-trading bot ON or OFF",
            (
                "   • <code>/whale_1h on</code> or <code>/whale_1h off</code> — Arm or "
                "disarm <b>Hourly (1H) Whale Calls</b> (default is <b>OFF</b>: 15m only)"
            ),
            (
                "   • <code>/h1 30</code> — Set the 🕒 <b>1H Whale lane scaling</b> to "
                "<b>10%</b>, <b>20%</b>, <b>30%</b>, <b>40%</b> or <b>50%</b> — a "
                "SEPARATE dial from the 15m <code>/std</code> band, for back-to-back "
                "hourly calls (<code>/h1 0</code> = fall back to the 15m band)"
            ),
            "4️⃣ <b>🦈 SHARK BOT (OUR OWN ALGO ENGINE):</b>",
            (
                "   • <code>/shark on</code> or <code>/shark off</code> — Master switch for "
                "the <b>Shark Bot 15m engine</b> (default is <b>OFF</b>)"
            ),
            (
                "   • <code>/shark_1h on</code> or <code>/shark_1h off</code> — Arm or "
                "disarm the <b>Shark 1H engine</b> (independent of Hourly Whale Calls)"
            ),
            (
                "   • <code>/shark_scale 25</code> — Set Shark allocation scaling to "
                "<b>10%</b>, <b>25%</b>, <b>50%</b> or <b>100%</b> of standard sizing"
            ),
            (
                "   • <code>/shark_1h_scale 10</code> — Set the <b>Shark 1H TRIAL "
                "sub-scale</b> to <b>5%</b>, <b>10%</b>, <b>25%</b>, <b>50%</b> or "
                "<b>100%</b> of the 1H base stake (its own dial, separate from "
                "<code>/shark_scale</code>)"
            ),
            "   • <code>/showcase</code> — View the 3-Family Whale Grader Win/Loss Leaderboard",
            "3️⃣ <b>NATURAL LANGUAGE AI (JUST TYPE TO THE BOT):</b>",
            (
                '   • Type in plain English: <i>"Lock 40% of my bankroll, set standard to '
                '50%, experimental to 25%, and longshots to 15%"</i> and the bot updates '
                "your profile automatically!"
            ),
        ]
    )


def _btn(text: str, callback_data: str) -> dict[str, str]:
    """One inline button. ``callback_data`` must stay under 64 bytes."""
    payload = str(callback_data)
    if len(payload.encode("utf-8")) > 64:  # Telegram hard limit
        payload = payload.encode("utf-8")[:64].decode("utf-8", "ignore")
    return {"text": text, "callback_data": payload}


def _hourly_state(account_key: str) -> bool:
    """Current 🕒 WHALE 1H CALLS state for ``account_key`` (fails closed to OFF)."""
    try:
        return bool(get_wallet_config_store().get_or_create(account_key).whale_hourly_enabled)
    except Exception as exc:  # noqa: BLE001 - a menu must always render
        logger.debug("personal_dm_console: hourly state read failed: %s", exc)
        return False


def _shark_state(account_key: str, lane: str) -> bool:
    """Current 🦈 SHARK BOT lane state for ``account_key`` (fails closed to OFF).

    ``lane`` is ``"main"`` for the 15-minute engine or ``"hourly"`` for the
    INDEPENDENT 1H engine. A menu must always render, so any read failure is
    treated as OFF — never as "armed".
    """
    try:
        cfg = get_wallet_config_store().get_or_create(account_key)
        return bool(cfg.shark_hourly_enabled if lane == "hourly" else cfg.shark_bot_enabled)
    except Exception as exc:  # noqa: BLE001 - a menu must always render
        logger.debug("personal_dm_console: shark %s state read failed: %s", lane, exc)
        return False


def _kraken_state(account_key: str) -> bool:
    """Current 🐙 KRAKEN COPY BOT state for ``account_key`` (fails closed to OFF)."""
    try:
        return bool(get_wallet_config_store().get_or_create(account_key).kraken_enabled)
    except Exception as exc:  # noqa: BLE001 - a menu must always render
        logger.debug("personal_dm_console: kraken state read failed: %s", exc)
        return False


def _kraken_alloc(account_key: str) -> float:
    """Current 🐙 KRAKEN copy wager % (fails soft to 0.10)."""
    try:
        cfg = get_wallet_config_store().get(account_key)
        if cfg is None:
            return 0.10
        return float(cfg.kraken_alloc_pct)
    except Exception as exc:  # noqa: BLE001 - the console must always render
        logger.debug("personal_dm_console: kraken alloc read failed: %s", exc)
        return 0.10


def _kraken_hourly_outside_state(account_key: str) -> bool:
    """Current 🐙 KRAKEN 1H "run outside the wallet" state (fails closed OFF)."""
    try:
        cfg = get_wallet_config_store().get_or_create(account_key)
        return bool(cfg.kraken_hourly_outside_wallet)
    except Exception as exc:  # noqa: BLE001 - the console must always render
        logger.debug("personal_dm_console: kraken hourly outside read failed: %s", exc)
        return False


def _whale_1h_alloc(account_key: str) -> float:
    """Current 🕒 1H WHALE LANE allocation fraction for ``account_key``.

    Fails soft to :data:`DEFAULT_WHALE_1H_ALLOC_PCT` so a broken read can never
    render an empty dial in the console.
    """
    try:
        cfg = get_wallet_config_store().get(account_key)
        if cfg is None:
            return DEFAULT_WHALE_1H_ALLOC_PCT
        return float(cfg.whale_1h_alloc_pct)
    except Exception as exc:  # noqa: BLE001 - the console must always render
        logger.debug("personal_dm_console: 1H whale alloc read failed: %s", exc)
        return DEFAULT_WHALE_1H_ALLOC_PCT


def _base_unit(account_key: str) -> float:
    """Current 💵 BASE UNIT fraction for ``account_key`` (fails soft to 0.10).

    The base unit is the master multiplier under EVERY tier, so it decides whether
    a wallet's orders are meaningful: a 10% unit on a 40%-locked wallet sizes a
    call at ~3% of equity (ONE contract on an 84¢ market) while a 100% unit sizes
    the same call at ~30%.
    """
    try:
        cfg = get_wallet_config_store().get(account_key)
        if cfg is None:
            return 0.10
        return float(cfg.base_unit_pct)
    except Exception as exc:  # noqa: BLE001 - the console must always render
        logger.debug("personal_dm_console: base unit read failed: %s", exc)
        return 0.10


def _shark_scale(account_key: str) -> int:
    """Current 🦈 SHARK SCALE percentage for ``account_key`` (fails soft to 25)."""
    try:
        cfg = get_wallet_config_store().get_or_create(account_key)
        return _coerce_shark_scale(cfg.shark_scale_pct)
    except Exception as exc:  # noqa: BLE001 - a menu must always render
        logger.debug("personal_dm_console: shark scale read failed: %s", exc)
        return 25


def _shark_hourly_scale(account_key: str) -> int:
    """Current 🦈 SHARK 1H TRIAL SUB-SCALE percentage (fails soft to 10).

    This is the hourly lane's OWN dial. A read failure must fall back to the
    conservative trial default, never to 100% — the 1H model is still training.
    """
    try:
        cfg = get_wallet_config_store().get_or_create(account_key)
        return _coerce_shark_hourly_scale(cfg.shark_hourly_scale_pct)
    except Exception as exc:  # noqa: BLE001 - a menu must always render
        logger.debug("personal_dm_console: shark 1H scale read failed: %s", exc)
        return 10


def console_keyboard(
    account_key: str,
    *,
    switch_targets: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Section 3 — the complete inline button grid for one account.

    Rows 1-11: master switch, locked vault floor, Regular scaling, Experimental
    scaling, Longshot scaling, the 🕒 WHALE 1H CALLS lane toggle, the four 🦈
    Shark rows (15m engine, 1H engine, 15m scale, 🦈 1H TRIAL SUB-SCALE), then
    live sync + grader. Every ``w_cfg:`` payload rides the shared namespace so
    the single tested
    :func:`btc_edge.kings_picks.wallet_panel.handle_wallet_callback` handler
    applies the change; the ``s_cfg:`` Shark payloads route through
    :func:`btc_edge.kings_picks.wallet_panel.handle_shark_callback`. The widest
    payload (``s_cfg:h1scale:SHIPMATE:100``) is 28 bytes — comfortably under
    Telegram's 64-byte ceiling.
    """
    key = str(account_key or ADMIN_ACCOUNT_KEY).strip().upper()
    prefix = CONSOLE_CALLBACK_PREFIX
    shark_prefix = SHARK_CALLBACK_PREFIX
    rows: list[list[dict[str, str]]] = [
        [
            _btn("🟢 Turn Whale Bot ON", f"{prefix}on:{key}"),
            _btn("🔴 Pause Whale Bot (OFF)", f"{prefix}off:{key}"),
        ],
        # 🚀 ONE-TAP 100% REBUILD MODE on its OWN row — never adjacent to a
        # partial-size button, so a rebuild can only ever be armed deliberately.
        [
            _btn("🚀 100% Whale Rebuild Mode (Use 100% Cash)", f"{prefix}rebuild:{key}"),
        ],
        [
            _btn("🔒 Lock 0%", f"{prefix}lock:{key}:0"),
            _btn("🔒 Lock 25%", f"{prefix}lock:{key}:25"),
            _btn("🔒 Lock 40%", f"{prefix}lock:{key}:40"),
            _btn("🔒 Lock 50%", f"{prefix}lock:{key}:50"),
        ],
        [
            _btn("💎 Std 25%", f"{prefix}std:{key}:25"),
            _btn("💎 Std 50%", f"{prefix}std:{key}:50"),
            _btn("💎 Std 75%", f"{prefix}std:{key}:75"),
            _btn("💎 Std 100%", f"{prefix}std:{key}:100"),
        ],
        [
            _btn("🧪 Exp 10%", f"{prefix}exp:{key}:10"),
            _btn("🧪 Exp 25%", f"{prefix}exp:{key}:25"),
            _btn("🧪 Exp 50%", f"{prefix}exp:{key}:50"),
            _btn("🧪 Exp 0% (Skip)", f"{prefix}exp:{key}:0"),
        ],
        [
            _btn("🎯 Lng 10%", f"{prefix}lng:{key}:10"),
            _btn("🎯 Lng 15%", f"{prefix}lng:{key}:15"),
            _btn("🎯 Lng 25%", f"{prefix}lng:{key}:25"),
            _btn("🛡️ Lng Manual (0%)", f"{prefix}lng:{key}:0"),
        ],
        # 💵 BASE UNIT — the master multiplier sitting UNDER every tier. This is the
        # dial that decides whether this wallet's orders are meaningful or
        # microscopic: at a 10% unit + 40% lock a call risks ~3% of equity (ONE
        # contract on an 84¢ market) while a 100% unit risks ~30%.
        [
            _btn(
                f"{'• ' if round(_base_unit(key) * 100) == pct else ''}💵 Unit {pct}%",
                f"{prefix}unit:{key}:{pct}",
            )
            for pct in (10, 25, 50, 100)
        ],
        # 🕒 WHALE 1H (HOURLY) CALLS — persistent lane toggle. OFF by default, so
        # the whale lane only snipes 15-minute KXBTC15M calls. The label always
        # shows the CURRENT state and the payload always carries the OPPOSITE
        # action, so one tap flips it. Payload is 19 bytes: ``w_cfg:hourly:ADMIN:on``.
        [
            _btn(
                "🕒 Whale 1H Calls: 🟢 ON" if _hourly_state(key) else "🕒 Whale 1H Calls: 🔴 OFF",
                f"{prefix}hourly:{key}:" + ("off" if _hourly_state(key) else "on"),
            )
        ],
        # 🕒 1H WHALE SCALE — the hourly lane's OWN percentage dial, placed directly
        # under the 1H arm toggle and deliberately NOT on the 15m Std row above. The
        # whale posts 2-3 hourly calls back to back (often with a 15m at the same
        # time), so these steps sit BELOW the 15m band. Payload: ``w_cfg:h1alloc:ADMIN:30``.
        [
            _btn(
                f"{'• ' if round(_whale_1h_alloc(key) * 100) == pct else ''}🕒 1H {pct}%",
                f"{prefix}h1alloc:{key}:{pct}",
            )
            for pct in WHALE_1H_ALLOC_CHOICES
        ],
        # 🦈 SHARK BOT — our OWN algo engine on THREE dedicated rows: the 15m
        # master switch, the INDEPENDENT 1H lane (never tied to the 🕒 whale 1H
        # toggle above) and the four scaling steps. Both lanes default OFF.
        # Widest payload is 25 bytes: ``s_cfg:scale:SHIPMATE:100``.
        [
            _btn(
                "🦈 Shark Bot (15m Engine): 🟢 ON"
                if _shark_state(key, "main")
                else "🦈 Shark Bot (15m Engine): 🔴 OFF",
                f"{shark_prefix}main:{key}:" + ("off" if _shark_state(key, "main") else "on"),
            )
        ],
        [
            _btn(
                "🦈 Shark 1H Engine: 🟢 ON"
                if _shark_state(key, "hourly")
                else "🦈 Shark 1H Engine: 🔴 OFF",
                f"{shark_prefix}hourly:{key}:" + ("off" if _shark_state(key, "hourly") else "on"),
            )
        ],
        [
            _btn(
                f"{'• ' if _shark_scale(key) == pct else ''}🦈 {pct}%",
                f"{shark_prefix}scale:{key}:{pct}",
            )
            for pct in SHARK_SCALE_CHOICES
        ],
        # 🦈 SHARK 1H TRIAL SUB-SCALE — the hourly lane's OWN percentage dial.
        # Five finer steps (5/10/25/50/100) because the 1H engine is brand-new and
        # gets scaled up incrementally as it proves itself. Payload rides the
        # ``h1scale`` action so a 1H tap can never move the 15m ``scale`` value.
        [
            _btn(
                f"{'• ' if _shark_hourly_scale(key) == pct else ''}🦈 1H {pct}%",
                f"{shark_prefix}h1scale:{key}:{pct}",
            )
            for pct in SHARK_HOURLY_SCALE_CHOICES
        ],
        [
            _btn("🔄 Sync Live Kalshi Balance", f"{prefix}sync:{key}"),
            _btn("🏆 View 3-Family Whale Grader", f"{prefix}grader:{key}"),
        ],
        # 🐙 KRAKEN COPY controls — auto-copy the admin's manual Kraken picks. These
        # are CUSTOMER/MEMBER participation controls ONLY: the ADMIN account is the
        # SOURCE being copied, so it never renders a copy toggle / alloc / 1H
        # outside-wallet row (nothing to copy from itself). The admin instead drives
        # the GLOBAL Kraken reporting kill-switch from the web Admin panel. OFF by
        # default. Payload: ``w_cfg:kraken:SHIPMATE:on``.
        *(
            [
                [
                    _btn(
                        "🐙 Kraken Copy Bot: 🟢 ON"
                        if _kraken_state(key)
                        else "🐙 Kraken Copy Bot: 🔴 OFF",
                        f"{prefix}kraken:{key}:" + ("off" if _kraken_state(key) else "on"),
                    )
                ],
                # 🐙 KRAKEN COPY % — the % of this wallet's bankroll to wager per Kraken play.
                [
                    _btn(
                        f"{'• ' if round(_kraken_alloc(key) * 100) == pct else ''}🐙 {pct}%",
                        f"{prefix}kraken_alloc:{key}:{pct}",
                    )
                    for pct in (5, 10, 25, 50)
                ],
                # 🐙 KRAKEN 1H "run outside the wallet" — a Kraken-namespaced toggle so it
                # never collides with the Whale 1H switch. When ON, a Kraken hourly copy is
                # sized OUTSIDE the locked-reserve budget. Renders exactly once.
                [
                    _btn(
                        "🐙 Kraken 1H Outside Wallet: 🟢 ON"
                        if _kraken_hourly_outside_state(key)
                        else "🐙 Kraken 1H Outside Wallet: 🔴 OFF",
                        f"{KRAKEN_CALLBACK_PREFIX}toggle_hourly_outside_wallet:{key}",
                    )
                ],
            ]
            if key != ADMIN_ACCOUNT_KEY
            else []
        ),
        # ⚙️ SHARK CONTROLS — per-account asset/risk submenu (``shark_ctrl:``).
        # The account rides the payload so the operator can drive ANY account's
        # Shark controls from the switch views (ADMIN / SHIPMATE /
        # KAIDONNO), not just their own.
        [
            _btn("⚙️ Shark Controls", f"{SHARK_CTRL_PREFIX}menu:main:{key}"),
        ],
        # ⚓ QUARTERMASTER — the execution guard. Master switch always visible;
        # the four sub-toggles (dip-stalk / AI validation / dead-money bailout /
        # early profit lock) only render once the master is ON. Defaults OFF.
        *quartermaster_ui.quartermaster_button_rows(key),
    ]
    others = [k for k in switch_targets if k and k != key]
    if others:
        # Short, readable names — two per row — so every wallet is actually visible.
        # (The old "🔀 Switch View: USER_6141174343" text was too long to read and
        # pushed the buttons off-screen.)
        for i in range(0, len(others), 2):
            chunk = others[i : i + 2]
            rows.append(
                [_btn(f"🔀 {_short_account_name(k)}", f"{prefix}sel:{k}") for k in chunk]
            )
    return {"inline_keyboard": rows}


def build_console_message(
    cfg: WalletConfig,
    *,
    balance_usd: float | None = None,
    username: str | None = None,
    switch_targets: tuple[str, ...] = (),
    saved_at: str | None = None,
    include_guide: bool = True,
) -> tuple[str, dict[str, Any]]:
    """The complete Personal Whale Control Center message + keyboard."""
    parts = [
        render_dashboard(
            cfg,
            balance_usd=balance_usd,
            username=username,
            saved_at=saved_at,
        )
    ]
    if include_guide:
        parts.append(render_guide())
    text = "\n".join(parts)
    return text, console_keyboard(cfg.account_key, switch_targets=switch_targets)


# --- Telegram Bot API transport ---------------------------------------------


async def _api(
    method: str,
    payload: dict[str, Any] | None = None,
    *,
    token: str | None = None,
    timeout: float = 12.0,
) -> dict[str, Any] | None:
    """Call one Bot API method. Returns the decoded body, or ``None`` on failure.

    A personal console must never crash the caller: an unreachable Telegram (or a
    revoked token) returns ``None`` and logs a warning so the engine keeps
    trading.
    """
    bot_token = _token(token)
    if not bot_token:
        logger.warning("personal_dm_console: TELEGRAM_BOT_TOKEN missing; %s skipped", method)
        return None
    url = TELEGRAM_API.format(token=bot_token, method=method)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, json=payload or {})
        body: Any
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001 - non-JSON error page
            body = None
        if isinstance(body, dict) and body.get("ok"):
            return body
        description = ""
        if isinstance(body, dict):
            description = str(body.get("description") or "")
        if "message is not modified" in description.lower():
            # Benign: an identical re-render. Log at debug, never as an error.
            logger.debug("personal_dm_console: %s unchanged (%s)", method, description)
        else:
            logger.warning(
                "personal_dm_console: %s failed (%s) %s", method, resp.status_code, description
            )
        return body if isinstance(body, dict) else None
    except Exception as exc:  # noqa: BLE001 - network faults must not propagate
        logger.warning("personal_dm_console: %s raised %s", method, exc)
        return None


async def get_bot_username(token: str | None = None) -> str | None:
    """Cached ``getMe`` username (needed to build the ``t.me`` deep link)."""
    cache_key = "username"
    if cache_key in _BOT_USERNAME_CACHE:
        return _BOT_USERNAME_CACHE[cache_key]
    body = await _api("getMe", token=token)
    if not body:
        return None
    username = str((body.get("result") or {}).get("username") or "").strip()
    if username:
        _BOT_USERNAME_CACHE[cache_key] = username
        return username
    return None


async def deep_link(token: str | None = None) -> str | None:
    """``https://t.me/<bot>?start=whale_setup`` — the Partner claim link."""
    username = await get_bot_username(token)
    if not username:
        return None
    return f"https://t.me/{username}?start={DEEP_LINK_PAYLOAD}"


async def set_my_commands(token: str | None = None) -> bool:
    """Register the bot's private-chat command menu (``setMyCommands``)."""
    payload = {
        "commands": [{"command": cmd, "description": desc} for cmd, desc in BOT_COMMANDS],
        "scope": {"type": "all_private_chats"},
    }
    body = await _api("setMyCommands", payload, token=token)
    ok = bool(body and body.get("ok"))
    if ok:
        logger.info("personal_dm_console: registered %d bot commands", len(BOT_COMMANDS))
    return ok


# --- DM reachability + safe send ---------------------------------------------

#: Production bot username + the activation deep-link logged when a DM is
#: unreachable (Forbidden / BadRequest) — the user must /start to open the DM.
BOT_USERNAME_DEFAULT = "cleansebtcbot"
ACTIVATION_LINK = f"https://t.me/{BOT_USERNAME_DEFAULT}?start={DEEP_LINK_PAYLOAD}"


async def generate_room_invite(token: str | None = None) -> str | None:
    """Generate a FRESH invite link to the private members' room.

    Uses ``ROOM_CHAT_ID`` (the private channel/group numeric id) + the bot's
    ``createChatInviteLink`` so the operator always has a working link to hand a
    member — bypassing the one-time-link "already used" trap when an invite
    glitches. Returns the ``https://t.me/+<hash>`` URL, or ``None`` when the room
    id is unconfigured or the bot lacks invite permission.
    """
    import os

    room_chat_id = os.getenv("ROOM_CHAT_ID", "").strip()
    if not room_chat_id:
        return None
    body = await _api(
        "createChatInviteLink",
        {"chat_id": room_chat_id, "member_limit": 0},
        token=token,
    )
    if not body or not body.get("ok"):
        return None
    result = body.get("result") or {}
    return str(result.get("invite_link") or "") or None

#: Telegram error descriptions that mean the DM is unreachable.
_DM_UNREACHABLE_MARKERS = (
    "bot can't initiate conversation",
    "bot was blocked by the user",
    "chat not found",
)

#: Per-chat DM reachability flags (optimistic until a send actually fails).
_dm_reachable: dict[str, bool] = {}


def dm_reachable(chat_id: Any) -> bool:
    """True when the last send to ``chat_id`` succeeded (optimistic default)."""
    return _dm_reachable.get(str(chat_id), True)


def set_dm_reachable(chat_id: Any, reachable: bool) -> None:
    _dm_reachable[str(chat_id)] = bool(reachable)


def _note_dm_failure(chat_id: Any, body: dict[str, Any] | None) -> bool:
    """Mark ``chat_id`` unreachable + log the activation link; True when handled.

    Handles ``Forbidden`` ("bot can't initiate conversation with a user" / "bot
    was blocked by the user") and ``BadRequest`` ("chat not found") without
    raising, so the worker loop never crashes on an uninitiated DM.
    """
    desc = str((body or {}).get("description") or "").lower()
    if not any(marker in desc for marker in _DM_UNREACHABLE_MARKERS):
        return False
    _dm_reachable[str(chat_id)] = False
    logger.warning(
        "personal_dm_console: DM to %s unreachable (%s) — forward %s to activate",
        chat_id,
        (body or {}).get("description"),
        ACTIVATION_LINK,
    )
    return True


async def send_message(
    chat_id: Any,
    text: str,
    *,
    reply_markup: dict[str, Any] | None = None,
    parse_mode: str | None = "HTML",
    token: str | None = None,
    disable_preview: bool = True,
) -> dict[str, Any] | None:
    """Send one HTML message to an arbitrary ``chat_id``; returns the raw result."""
    payload: dict[str, Any] = {
        "chat_id": str(chat_id),
        "text": text,
        "disable_web_page_preview": bool(disable_preview),
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup
    body = await _api("sendMessage", payload, token=token)
    if not body:
        return None
    if isinstance(body, dict) and not body.get("ok"):
        # Forbidden / BadRequest: unreachable DM -> mark + log the activation link.
        _note_dm_failure(chat_id, body)
        return None
    result = body.get("result") or {}
    if isinstance(result, dict):
        _LAST_CONSOLE_MESSAGE[str(chat_id)] = {
            "message_id": result.get("message_id"),
            "text": text,
        }
    return result if isinstance(result, dict) else None


async def edit_message_text(
    chat_id: Any,
    message_id: Any,
    text: str,
    *,
    reply_markup: dict[str, Any] | None = None,
    parse_mode: str | None = "HTML",
    token: str | None = None,
) -> dict[str, Any] | None:
    """Edit an existing DM dashboard in place. Returns ``None`` when unchanged.

    An empty text is skipped before any API call, and Telegram's benign
    ``Bad Request: message is not modified`` is downgraded to a debug log by
    :func:`_api`, so a re-render of an identical dashboard never looks like an
    error and never crashes the loop.
    """
    if not text:
        return None
    payload: dict[str, Any] = {
        "chat_id": str(chat_id),
        "message_id": int(message_id),
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup
    body = await _api("editMessageText", payload, token=token)
    if not body:
        return None
    result = body.get("result")
    return result if isinstance(result, dict) else None


async def answer_callback(
    callback_id: Any, text: str = "✅ Updated!", *, token: str | None = None
) -> bool:
    """Acknowledge a button press instantly (Telegram needs this within ~2s)."""
    if not callback_id:
        return False
    body = await _api(
        "answerCallbackQuery",
        {"callback_query_id": str(callback_id), "text": text},
        token=token,
        timeout=5.0,
    )
    return bool(body and body.get("ok"))


async def handle_paybot_callback(
    callback_id: Any,
    data: Any,
    user_id: Any,
    username: Any,
    chat_id: Any,
    message_id: Any = None,
) -> bool:
    """Handle one ``pay:`` inline-button press from the invite/pay flow.

    ``pay:tier:<tier>`` edits the message to the "ways to pay" card (methods listed
    first, then the "I sent payment" button BELOW). ``pay:sent:<tier>`` acknowledges,
    thanks the prospect, and alerts the operator to verify + grant. Returns True when
    consumed. Never raises — a pay tap must never break the poll loop.
    """
    from btc_edge.kings_picks import paybot

    payload = str(data or "")
    if not payload.startswith(paybot.PAYBOT_CALLBACK_PREFIX):
        return False
    action, tier = paybot.parse_paybot_callback(payload)
    target = str(chat_id or "").strip()
    mid = message_id

    try:
        if action == "tier":
            await answer_callback(callback_id, "💳 Choose yer payment method:")
            if target and mid:
                await edit_message_text(
                    target,
                    mid,
                    paybot.payment_card_text(tier),
                    reply_markup=paybot.payment_card_keyboard(tier),
                )
            else:
                await send_message(
                    target or str(user_id),
                    paybot.payment_card_text(tier),
                    reply_markup=paybot.payment_card_keyboard(tier),
                )
            return True

        if action == "sent":
            await answer_callback(callback_id, "📨 Payment note received!")
            if target and mid:
                await edit_message_text(target, mid, paybot.sent_receipt_text(tier))
            else:
                await send_message(target or str(user_id), paybot.sent_receipt_text(tier))
            # Alert the operator to verify + grant.
            await send_message(
                admin_chat_id(), paybot.admin_notice_text(user_id, username, tier)
            )
            logger.info(
                "paybot: %r (%r) claimed %s payment", username, user_id, tier
            )
            return True
    except Exception as exc:  # noqa: BLE001 - never break the poll loop
        logger.warning("paybot callback failed (%r): %s", payload, exc)

    # Unknown action — still ack so the spinner never hangs.
    await answer_callback(callback_id)
    return True


# --- identity + member capture ----------------------------------------------


def _as_int(value: Any) -> int | None:
    """Best-effort int coercion for Telegram ids."""
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _bound_kaidonno_identity(
    user_id: Any, username: Any = None, chat_id: Any = None
) -> rbac.Identity | None:
    """A ``KAIDONNO`` identity for a numeric id ALREADY bound to the KAIDONNO row."""
    uid = _as_int(user_id)
    if uid is None or rbac.is_admin_user(uid):
        return None
    try:
        row = get_wallet_config_store().by_telegram_user(uid)
    except Exception as exc:  # noqa: BLE001 - lookup must never raise
        logger.debug("kaidonno id lookup failed: %s", exc)
        return None
    if row is None or str(row.account_key or "").upper() != KAIDONNO_ACCOUNT_KEY:
        return None
    return rbac.Identity(
        role=rbac.ROLE_KAIDONNO,
        user_id=uid,
        username=username or row.telegram_username,
        chat_id=_as_int(chat_id),
        account_key=KAIDONNO_ACCOUNT_KEY,
    )


def resolve_identity(
    user_id: Any, username: Any = None, chat_id: Any = None
) -> rbac.Identity:
    """Classify a Telegram sender, honouring an already-bound Kaidonno id."""
    identity = rbac.classify_identity(user_id, username, chat_id)
    if identity.is_stranger:
        bound = _bound_kaidonno_identity(user_id, username, chat_id)
        if bound is not None:
            return bound
    return identity


def capture_kaidonno_user_id(user_id: Any, username: Any = None) -> bool:
    """Persist ``@kaidonno``'s numeric id the first time it is observed.

    Telegram forbids DMing a ``@username`` before the bot has seen that user's
    numeric ``from_user.id``, so the very first message or button tap (or the
    ``?start=whale_setup`` deep link) is the capture moment. Returns ``True``
    when a bind was written.
    """
    uid = _as_int(user_id)
    if uid is None or rbac.is_admin_user(uid):
        return False
    handle = str(username or "").lstrip("@")
    if not rbac.is_kaidonno_user(uid, handle):
        return False
    try:
        get_wallet_config_store().bind_telegram(KAIDONNO_ACCOUNT_KEY, uid, handle)
        logger.info("captured kaidonno telegram_user_id=%s (@%s)", uid, handle)
        return True
    except Exception as exc:  # noqa: BLE001 - never break an update over a bind
        logger.warning("kaidonno id capture failed for %s: %s", uid, exc)
        return False


def capture_shipmate_full_user_id(user_id: Any, username: Any = None) -> bool:
    """Persist a full-tier tenant's numeric id (``@skubycx``) to its OWN account.

    Auth is strictly on the immutable numeric id (``rbac.is_shipmate_full_user``);
    the username is display-only. The bind lands on ``USER_<id>`` so the tenant's
    personal console / Shark controls resolve to their own wallet row and never the
    admin/shipmate/kaidonno rows. Returns ``True`` when a bind was written.
    """
    uid = _as_int(user_id)
    if uid is None or rbac.is_admin_user(uid):
        return False
    if not rbac.is_shipmate_full_user(uid, username):
        return False
    account_key = f"USER_{uid}"
    try:
        store = get_wallet_config_store()
        # Ensure the tenant's wallet row exists (seeded at Kaidonno parity) and
        # bind the numeric id so ``by_telegram_user`` + DM routing resolve it.
        store.get_or_create(
            account_key,
            telegram_user_id=uid,
            telegram_username=str(username or "").lstrip("@")[:64],
        )
        store.bind_telegram(account_key, uid, str(username or "").lstrip("@"))
        logger.info("captured full-tier tenant telegram_user_id=%s (%s)", uid, username)
        return True
    except Exception as exc:  # noqa: BLE001 - never break an update over a bind
        logger.warning("full-tier tenant id capture failed for %s: %s", uid, exc)
        return False


async def _live_balance(account_key: str) -> float | None:
    """Live Kalshi equity for one account (``None`` when offline)."""
    try:
        from btc_edge.kings_picks.wallet_panel import account_balance

        return await account_balance(account_key)
    except Exception as exc:  # noqa: BLE001 - the dashboard must always render
        logger.warning("live balance lookup failed for %s: %s", account_key, exc)
        return None


#: Short, human names for the switch-view buttons (the old ``🔀 Switch View:
#: USER_6141174343`` text was far too long to read on a phone).
_SHORT_ACCOUNT_NAMES: dict[str, str] = {
    ADMIN_ACCOUNT_KEY: "Admin",
    SHIPMATE_ACCOUNT_KEY: "Shipmate",
    KAIDONNO_ACCOUNT_KEY: "Kaidonno",
}


def _short_account_name(account_key: str) -> str:
    """A short, readable name for one account (``@skubycx``, not ``USER_6141174343``)."""
    key = str(account_key or "").strip().upper()
    if key in _SHORT_ACCOUNT_NAMES:
        return _SHORT_ACCOUNT_NAMES[key]
    if key.startswith("USER_"):
        uid = key.split("_", 1)[1]
        # Prefer the tenant's username, then its wallet row's Telegram handle.
        try:
            if uid.isdigit():
                from btc_edge.kings_picks.tenants import get_tenant_registry

                profile = get_tenant_registry().get(int(uid))
                if profile is not None and profile.username:
                    return "@" + str(profile.username).lstrip("@")
        except Exception:  # noqa: BLE001 - fall through to the wallet row
            pass
        try:
            cfg = get_wallet_config_store().get(key)
            if cfg is not None and cfg.telegram_username:
                return "@" + str(cfg.telegram_username).lstrip("@")
        except Exception:  # noqa: BLE001 - a missing row must never raise
            pass
        return uid
    return key


def _switch_targets(account_key: str) -> tuple[str, ...]:
    """Wallets the operator may pivot between in the console switch view.

    The ADMIN may pivot to SHIPMATE, KAIDONNO AND every full-tier tenant
    (``USER_<id>`` — Calledtoclose, skubycx, …), so a new member is reachable
    from the switch buttons with zero per-user code. Non-admin accounts stay put.
    """
    key = str(account_key or "").strip().upper()
    if key == ADMIN_ACCOUNT_KEY:
        targets = [SHIPMATE_ACCOUNT_KEY, KAIDONNO_ACCOUNT_KEY]
        try:
            from btc_edge.kings_picks.tenants import ROLE_SHIPMATE_FULL, get_tenant_registry

            for profile in get_tenant_registry().all_tenants():
                if profile.role == ROLE_SHIPMATE_FULL:
                    targets.append(f"USER_{profile.user_id}")
        except Exception as exc:  # noqa: BLE001 - a broken vault must not hide the switch view
            logger.debug("console: tenant switch targets unavailable: %s", exc)
        return tuple(targets)
    return ()


async def push_console(
    account_key: str,
    *,
    chat_id: Any = None,
    balance_usd: float | None = None,
    username: str | None = None,
    saved_at: str | None = None,
    edit: bool = False,
    message_id: Any = None,
    include_guide: bool = True,
) -> dict[str, Any] | None:
    """Deliver (or in-place edit) the Personal Whale Control Center for one account.

    ``edit=True`` updates the previously tracked dashboard message so a button
    tap refreshes the SAME card instead of spamming the DM. Returns the Bot API
    ``result`` dict, or ``None`` when the DM target is not known yet.
    """
    key = str(account_key or ADMIN_ACCOUNT_KEY).strip().upper()
    target = str(chat_id).strip() if chat_id else chat_id_for(key)
    if not target:
        logger.info("personal_dm_console: no DM id captured for %s yet", key)
        return None
    try:
        cfg = get_wallet_config_store().get_or_create(key)
    except Exception as exc:  # noqa: BLE001 - a DB hiccup must not silence onboarding
        logger.warning("personal_dm_console: wallet row unavailable for %s: %s", key, exc)
        return None
    if balance_usd is None:
        balance_usd = await _live_balance(key)
    text, markup = build_console_message(
        cfg,
        balance_usd=balance_usd,
        username=username or cfg.telegram_username,
        switch_targets=_switch_targets(key),
        saved_at=saved_at or _now_stamp(),
        include_guide=include_guide,
    )
    if edit:
        mid = message_id
        if mid is None:
            mid = (_LAST_CONSOLE_MESSAGE.get(target) or {}).get("message_id")
        if mid is not None:
            edited = await edit_message_text(target, mid, text, reply_markup=markup)
            if edited is not None:
                return edited
        # Editing failed (message too old / deleted) -> fall through to a fresh send.
    return await send_message(target, text, reply_markup=markup)


async def onboard_account(account_key: str, *, username: str | None = None) -> bool:
    """Proactively push the console to one account's personal DM."""
    key = str(account_key or "").strip().upper()
    target = chat_id_for(key)
    if not target:
        logger.info("personal_dm_console: %s onboarding deferred (no numeric DM id)", key)
        return False
    result = await push_console(key, chat_id=target, username=username, include_guide=True)
    if result:
        logger.info("personal_dm_console: %s console delivered to DM %s", key, target)
        return True
    logger.warning("personal_dm_console: %s console delivery failed for %s", key, target)
    return False


def setup_card_text(link: str | None) -> str:
    """The group-safe claim card carrying the ``?start=whale_setup`` deep link."""
    lines = [
        "🐋 <b><u>THE BLACK PEARL WHALE CONTROL PANEL</u></b> 🐋",
        HRULE,
        "🔐 <b>Wallet settings</b> — your personal Whale Scaling Console is now live.",
        (
            "Tap the button below to open your <b>private</b> console in a DM with the "
            "bot. You will get your live bankroll split, locked vault floor, and "
            "one-tap scaling buttons."
        ),
        HRULE,
        "🛡️ <b>Private by design:</b> your percentages, bankroll and bot ON/OFF "
        "switch are only ever shown to you in DM — never posted in this channel.",
    ]
    if not link:
        lines.append(
            "⚠️ <i>Deep link unavailable right now — just send the bot any message "
            "and your console will be delivered automatically.</i>"
        )
    return "\n".join(lines)


def setup_card_keyboard(link: str | None) -> dict[str, Any] | None:
    """Inline keyboard with the deep-link button (``None`` when no link)."""
    if not link:
        return None
    return {
        "inline_keyboard": [
            [{"text": "📲 Open My Private Whale Control Panel (DM)", "url": link}]
        ]
    }


async def post_setup_card(*, chat_id: Any = None) -> bool:
    """Post the claim card + deep link into the whale group (``-1004487238478``).

    The text carries the canonical ``THE BLACK PEARL`` brand and the whale-scope
    ``Wallet settings`` marker, so :func:`guard_outbound_chat` keeps it in the
    group instead of rerouting it to the Admin DM.
    """
    from btc_edge.telegram_routing import guard_outbound_chat

    target = str(chat_id).strip() if chat_id else str(-1004487238478)
    link = await deep_link()
    text = setup_card_text(link)
    guarded = guard_outbound_chat(target, text)
    if guarded != target:
        logger.warning(
            "personal_dm_console: setup card out of whale scope; routed to %s", guarded
        )
        target = guarded
    result = await send_message(
        target, text, reply_markup=setup_card_keyboard(link), disable_preview=False
    )
    if result:
        logger.info("personal_dm_console: setup card posted to %s", target)
        return True
    return False


async def startup_onboard(*, post_card: bool = True) -> dict[str, Any]:
    """Startup sequence: register commands, DM both owners, post the claim card.

    Never raises — the trading engine calls this on the boot path and must not be
    blocked by a Telegram outage. The returned dict is safe to log.
    """
    report: dict[str, Any] = {
        "commands": False,
        "admin": False,
        "kaidonno": False,
        "card": False,
        "kaidonno_id": None,
        "deep_link": None,
    }
    try:
        ensure_wallet_configs()
    except Exception as exc:  # noqa: BLE001 - seeding is best-effort here
        logger.warning("personal_dm_console: wallet seeding failed: %s", exc)

    report["commands"] = await set_my_commands()

    try:
        report["admin"] = await onboard_account(ADMIN_ACCOUNT_KEY, username="admin")
    except Exception as exc:  # noqa: BLE001
        logger.warning("personal_dm_console: admin onboarding failed: %s", exc)

    kaidonno_id = kaidonno_chat_id()
    report["kaidonno_id"] = kaidonno_id
    if kaidonno_id:
        try:
            report["kaidonno"] = await onboard_account(
                KAIDONNO_ACCOUNT_KEY, username=KAIDONNO_USERNAME
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("personal_dm_console: kaidonno onboarding failed: %s", exc)

    # Full-tier tenants (@skubycx, @Calledtoclose, ...) each get their OWN console
    # proactively, keyed ``USER_<numeric id>``. Their DM id is their immutable
    # numeric id. Resolved from the tenant vault (dynamic) so onboarding a new
    # paid user needs NO per-user code here.
    report["full_tenants"] = []
    try:
        from btc_edge.kings_picks.tenants import get_tenant_registry

        full_tenant_ids = sorted(p.user_id for p in get_tenant_registry().all_tenants())
    except Exception:  # noqa: BLE001
        full_tenant_ids = []
    for uid in full_tenant_ids:
        account_key = f"USER_{uid}"
        try:
            ok = await onboard_account(account_key, username=f"user_{uid}")
            report["full_tenants"].append({account_key: ok})
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "personal_dm_console: full-tenant onboarding failed for %s: %s", uid, exc
            )

    report["deep_link"] = await deep_link()
    if post_card:
        try:
            report["card"] = await post_setup_card()
        except Exception as exc:  # noqa: BLE001
            logger.warning("personal_dm_console: setup card failed: %s", exc)
    # Check paid-subscription expiries on every boot (de-duplicated once/day).
    try:
        report["subscriptions"] = await check_subscription_alerts()
    except Exception as exc:  # noqa: BLE001
        logger.warning("personal_dm_console: subscription alert check failed: %s", exc)
    logger.info("personal_dm_console: startup onboarding %s", report)
    return report


# --- paid subscription / membership expiry alerts ----------------------------


#: Where "already reminded today" bookkeeping lives (per tenant user id).
_SUBSCRIPTION_ALERT_STATE_PATH = Path("data/subscription_alerts.json")
#: Remind at most once per day (seconds).
_SUBSCRIPTION_REMIND_EVERY_SEC = 86400


async def check_subscription_alerts() -> dict[str, Any]:
    """Alert the ADMIN (and each tenant) when a subscription nears expiry.

    Lists tenants within ``SUBSCRIPTION_ALERT_DAYS`` of expiry (or expired) and
    sends a reminder to the ADMIN DM plus the tenant's own DM. De-duplicated via a
    small state file so a tenant is reminded at most once per day — never spammed
    on every engine boot. Returns a report dict (never raises).
    """
    from btc_edge.kings_picks.tenants import (
        list_expiring_tenants,
        subscription_alert_text,
    )

    now = int(time.time())
    state: dict[str, int] = {}
    try:
        if _SUBSCRIPTION_ALERT_STATE_PATH.exists():
            state = json.loads(_SUBSCRIPTION_ALERT_STATE_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - a corrupt state file just re-alerts once
        state = {}
    report: dict[str, Any] = {"expiring": [], "admin_sent": False, "user_sent": []}
    try:
        expiring = list_expiring_tenants()
    except Exception as exc:  # noqa: BLE001
        logger.warning("personal_dm_console: subscription check failed: %s", exc)
        return report
    for profile in expiring:
        key = str(profile.user_id)
        last = int(state.get(key, 0) or 0)
        # Fail-safe: an EXPIRED tenant gets the sign-up offer ONCE (never spammed
        # daily on every 6h loop); an EXPIRING tenant is reminded at most once/day.
        if profile.membership_expired:
            if last > 0:
                continue
        elif now - last < _SUBSCRIPTION_REMIND_EVERY_SEC:
            continue
        admin_text, user_text = subscription_alert_text(profile)
        try:
            if await send_message(admin_chat_id(), admin_text, parse_mode="HTML"):
                report["admin_sent"] = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("personal_dm_console: admin subscription alert failed: %s", exc)
        # Attach the membership-tier inline buttons so the tenant can tap-to-join
        # instead of typing /join. The /join text CTA stays as a fallback.
        try:
            from btc_edge.kings_picks.paybot import tier_selection_keyboard

            markup = tier_selection_keyboard()
        except Exception:  # noqa: BLE001 - a missing keyboard must not block the alert
            markup = None
        user_ok = False
        try:
            if await send_message(
                str(profile.user_id), user_text, parse_mode="HTML", reply_markup=markup
            ):
                report["user_sent"].append(profile.user_id)
                user_ok = True
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "personal_dm_console: tenant %s subscription alert failed: %s",
                profile.user_id, exc,
            )
        # FALLBACK: a tenant who never tapped "Start" on the bot can't be DM'd, so
        # re-post their handle to the ADMIN DM for a manual nudge instead of silently
        # dropping them.
        if not user_ok:
            handle = (
                f"@{profile.username}" if profile.username else f"user_{profile.user_id}"
            )
            fallback = (
                f"⚠️ Couldn't DM {handle} ({profile.user_id}) — they likely never started "
                "the bot. Nudge them manually to /join."
            )
            try:
                await send_message(admin_chat_id(), fallback, parse_mode="HTML")
                report["fallback_admin_sent"] = True
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "personal_dm_console: fallback admin alert failed: %s", exc
                )
        state[key] = now
        report["expiring"].append(profile.user_id)
    try:
        _SUBSCRIPTION_ALERT_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _SUBSCRIPTION_ALERT_STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    return report


# --- slash commands + natural-language parsing -------------------------------

#: Command token -> console action. ``longshot``/``lng`` both map to ``lng``.
COMMAND_ACTIONS: dict[str, str] = {
    "lock": "lock",
    "std": "std",
    "standard": "std",
    "exp": "exp",
    "experimental": "exp",
    "longshot": "lng",
    "lng": "lng",
    # 💵 BASE UNIT — the master multiplier under every tier. Raising it is what
    # turns a wallet's orders from microscopic into a real wager: SHIPMATE at a
    # 10% unit bought ONE contract of a call ADMIN bought 30 of.
    "unit": "unit",
    "base_unit": "unit",
    "baseunit": "unit",
    "bot": "bot",
    # 🕒 WHALE 1H CALLS toggle. ``/whale_1h`` (and the ``/whale1h`` / ``/hourly``
    # aliases) arm or disarm the hourly KXBTCD lane. No argument = plain toggle.
    "whale_1h": "hourly",
    "whale1h": "hourly",
    "hourly": "hourly",
    # 🕒 1H WHALE LANE SCALING — a SEPARATE percentage dial for HOURLY Whale Calls.
    # Its own command so scaling the hourly lane can never move the 15m ``/std``
    # band. ``/h1 30`` sets 30%; ``/h1 0`` disables the override.
    "whale_1h_scale": "h1alloc",
    "whale_1h_alloc": "h1alloc",
    "whale1hscale": "h1alloc",
    "h1": "h1alloc",
    # 🦈 SHARK BOT — our OWN algo engine. ``/shark`` masters the 15-minute lane,
    # ``/shark_1h`` arms ONLY the Shark 1H lane (completely separate from the
    # whale ``hourly`` action above) and ``/shark_scale <pct>`` sets the scaling.
    "shark": "shark",
    "shark_bot": "shark",
    # ``set_my_commands`` registers ``/shark_1h`` itself (that is the exact
    # command the help text and the Telegram menu advertise), so it must be an
    # owned CONSOLE_COMMANDS key too — otherwise a registered command is not one
    # the console actually claims, and the 1H arm command 404s on dispatch.
    "shark_1h": "shark_1h",
    "shark1h": "shark_1h",
    "shark_hourly": "shark_1h",
    "shark_scale": "shark_scale",
    "sharkscale": "shark_scale",
    # 🦈 SHARK 1H TRIAL SUB-SCALE — the hourly lane's OWN percentage dial. It is
    # deliberately a separate command from ``/shark_scale`` so scaling the new
    # 1H lane up never moves the 15m engine's sizing.
    "shark_1h_scale": "shark_1h_scale",
    "shark1hscale": "shark_1h_scale",
    "shark_hourly_scale": "shark_1h_scale",
}

#: Commands that simply re-render the full dashboard.
DASHBOARD_COMMANDS: frozenset[str] = frozenset(
    {
        "wallet",
        "wallet_admin",
        "panel",
        "settings",
        "start",
        "help",
        "whale",
    }
)

#: Commands that render the 3-family grader showcase.
SHOWCASE_COMMANDS: frozenset[str] = frozenset({"showcase", "grader"})

#: Commands that render the live settlement scorecard.
SCORECARD_COMMANDS: frozenset[str] = frozenset({"scorecard", "scores", "duncalls"})

#: Commands handled directly by ``handle_message`` (before the generic
#: ``CONSOLE_COMMANDS`` router) but still registered in ``setMyCommands`` — so a
#: registered command is always one this module actually owns.
DIRECT_HANDLED_COMMANDS: frozenset[str] = frozenset(
    {"register", "setup", "unsynced", "join", "whale_shark", "brain", "plans", "trial", "grant",
     "pinpearl", "invite", "live"}
)

#: Public-facing acquisition commands (no whale RBAC gate — anyone may view the
#: live record / pricing / support). Rendered by :mod:`public_funnel`.
PUBLIC_COMMANDS: frozenset[str] = frozenset({"stats", "support"})

#: Discord account-linking command (no whale RBAC gate — anyone may bind their
#: Discord account). ``/link <code>`` verifies a 6-digit code issued by the
#: Discord bot's ``/link-telegram`` and binds this Telegram user to that Discord
#: account via :mod:`btc_edge.discord_links`.
LINK_COMMANDS: frozenset[str] = frozenset({"link"})

#: Every command this module owns (so the poller can claim or ignore an update).
CONSOLE_COMMANDS: frozenset[str] = frozenset(
    set(COMMAND_ACTIONS)
    | set(DASHBOARD_COMMANDS)
    | set(SHOWCASE_COMMANDS)
    | set(SCORECARD_COMMANDS)
    | set(DIRECT_HANDLED_COMMANDS)
    | set(PUBLIC_COMMANDS)
    | set(LINK_COMMANDS)
)

# Plain-English "Lock 40% of my bankroll, set standard to 50%, experimental to
# 25%, and longshots to 15%" — each pattern captures the first percentage that
# follows its keyword.
_NL_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\block(?:ed)?(?:\s+reserve)?\b[^%]{0,24}?(\d+(?:\.\d+)?)\s*%", "locked_reserve_pct"),
    (
        r"\b(?:regular|standard|std)\b[^%]{0,24}?(\d+(?:\.\d+)?)\s*%",
        "standard_alloc_pct",
    ),
    (r"\bexperimental\b[^%]{0,24}?(\d+(?:\.\d+)?)\s*%", "experimental_alloc_pct"),
    (r"\blongshot[s]?\b[^%]{0,24}?(\d+(?:\.\d+)?)\s*%", "longshot_alloc_pct"),
)


def _parse_command(text: Any) -> tuple[str, list[str]]:
    """Split ``/lock@mybot 40`` into ``("lock", ["40"])``."""
    raw = str(text or "").strip()
    if not raw.startswith("/"):
        return "", []
    parts = raw.split()
    head = parts[0].lstrip("/").split("@", 1)[0].strip().lower()
    return head, parts[1:]


def _target_account(identity: rbac.Identity, raw: Any = None) -> str | None:
    """Wallets ``identity`` may edit; ``raw`` may name a specific account."""
    allowed = [k for k in ACCOUNT_KEYS if rbac.can_personalize_wallet(identity, k)]
    # Full-tier tenants (@skubycx) own a ``USER_<id>`` account that is not in the
    # STATIC ``ACCOUNT_KEYS`` tuple. Add the tenant's OWN account so the console
    # can resolve + render it (strictly their own — never another tenant's).
    if identity.is_shipmate_full and identity.user_id is not None:
        own = f"USER_{int(identity.user_id)}"
        if own not in allowed:
            allowed.append(own)
    # ADMIN may target EVERY full-tier tenant account (``USER_<id>``) too, so the
    # operator can open any member's console via the switch view or ``/wallet``.
    if identity.is_admin:
        try:
            from btc_edge.kings_picks.tenants import ROLE_SHIPMATE_FULL, get_tenant_registry

            for profile in get_tenant_registry().all_tenants():
                if profile.role == ROLE_SHIPMATE_FULL:
                    tkey = f"USER_{int(profile.user_id)}"
                    if tkey not in allowed:
                        allowed.append(tkey)
        except Exception as exc:  # noqa: BLE001 - a broken vault must not hide the targets
            logger.debug("console: tenant targets unavailable: %s", exc)
    if not allowed:
        return None
    requested = str(raw or "").strip().upper()
    if requested in allowed:
        return requested
    if requested:
        # A member named another tenant's wallet: never honour it (they get their
        # OWN wallet) and leave a security trail without echoing the target.
        uid = identity.user_id
        logging.getLogger("btc_edge.security").warning(
            "SECURITY cross-tenant console request denied: caller=%s role=%s target=%s",
            f"…{str(uid)[-3:]}" if uid else "anonymous", identity.role, requested,
        )
    return allowed[0]


async def _apply_action(
    account_key: str, action: str, value: Any = None, identity: rbac.Identity | None = None
) -> str:
    """Run one wallet mutation through the tested ``w_cfg:`` callback handler.

    🦈 SHARK BOT actions (``shark``, ``shark_1h``, ``shark_scale``,
    ``shark_1h_scale``) are routed through the dedicated ``s_cfg:`` handler so
    the Shark namespace stays separate from the Whale-Watch one.
    """
    from btc_edge.kings_picks import wallet_panel as wallet_ui

    uid = identity.user_id if identity is not None else admin_chat_id()
    uname = identity.username if identity is not None else None
    cid = identity.chat_id if identity is not None else None
    shark_action = {
        "shark": "main",
        "shark_1h": "hourly",
        "shark_scale": "scale",
        # 🦈 SHARK 1H TRIAL SUB-SCALE — the hourly lane's dedicated percentage.
        "shark_1h_scale": "h1scale",
    }.get(action)
    if shark_action is not None:
        payload = f"{SHARK_CALLBACK_PREFIX}{shark_action}:{account_key}"
        if value is not None:
            payload += f":{value}"
        try:
            return await wallet_ui.handle_shark_callback(payload, uid, uname, cid)
        except Exception as exc:  # noqa: BLE001 - a menu must always answer
            logger.warning("personal_dm_console: shark action %s failed: %s", action, exc)
            return "❌ Shark update failed — try /wallet"
    payload = f"{CONSOLE_CALLBACK_PREFIX}{action}:{account_key}"
    if value is not None:
        payload += f":{value}"
    try:
        return await wallet_ui.handle_wallet_callback(payload, uid, uname, cid)
    except Exception as exc:  # noqa: BLE001 - a menu must always answer
        logger.warning("personal_dm_console: action %s failed: %s", action, exc)
        return "❌ Wallet update failed — try /wallet"


def parse_natural_language(text: Any) -> dict[str, float]:
    """Extract wallet percentages from a plain-English sentence.

    Returns a partial field map (``locked_reserve_pct`` etc.) — empty when the
    sentence carries no actionable setting. This is the deterministic half of the
    "just type to the bot" affordance; it never guesses.
    """
    import re

    lowered = str(text or "").casefold()
    if not lowered.strip():
        return {}
    updates: dict[str, float] = {}
    for pattern, field in _NL_PATTERNS:
        match = re.search(pattern, lowered)
        if not match:
            continue
        try:
            pct = _pct(match.group(1))
        except (TypeError, ValueError):
            continue
        if pct > 0 or field == "longshot_alloc_pct":
            updates[field] = pct
    return updates


#: Verb ... state pairs for the plain-English bot switch. The ``[^.;]{0,24}`` gap
#: is what lets "turn my bot on" / "switch the auto-trader off" both match.
_BOT_ON_RE = r"\b(?:turn|switch|set|put|flip)\b[^.;]{0,24}?\b(?:on|enable|enabled|start|resume|active)\b"
_BOT_OFF_RE = (
    r"\b(?:turn|switch|set|put|flip)\b[^.;]{0,24}?\b(?:off|disable|disabled|stop|pause|halt)\b"
)


def parse_natural_language_bot_state(text: Any) -> bool | None:
    """Detect ``"turn my bot on"`` / ``"pause my bot"`` in plain English."""
    import re

    lowered = str(text or "").casefold()
    if not any(k in lowered for k in ("bot", "auto-trad", "autotrad", "trading")):
        return None
    if re.search(_BOT_ON_RE, lowered):
        return True
    if re.search(_BOT_OFF_RE, lowered):
        return False
    if "enable" in lowered or "resume" in lowered:
        return True
    if "disable" in lowered or "pause" in lowered or "halt" in lowered:
        return False
    return None


def _showcase_text() -> str:
    """The 3-family Whale Grader showcase card (HTML), or a graceful fallback."""
    try:
        from btc_edge.kings_picks.whale_grader import format_showcase_only, get_grader_store

        stats, overall = get_grader_store().showcase_stats()
        return format_showcase_only(family_stats=stats, overall=overall)
    except Exception as exc:  # noqa: BLE001 - a menu must always answer
        logger.warning("personal_dm_console: showcase render failed: %s", exc)
        return "🏆 <b>Whale Grader:</b> no graded calls yet."


async def _refresh_console(
    account_key: str,
    *,
    chat_id: Any,
    username: str | None = None,
    include_guide: bool = False,
    edit: bool = False,
    message_id: Any = None,
) -> bool:
    """Push or in-place edit the dashboard for ``account_key``.

    PRIVATE-DM-ONLY FIREWALL: a dashboard carrying live equity balances must
    never land in the whale group. If ``chat_id`` resolves to the group the send
    is refused and the account's own DM id is used instead.
    """
    try:
        from btc_edge.kings_picks import rbac as _rbac
    except Exception:  # noqa: BLE001 - firewall must never break the dashboard
        _rbac = None  # type: ignore[assignment]
    if _rbac is not None and _rbac.is_whale_group(chat_id):
        dm_target = chat_id_for(account_key)
        if not dm_target:
            logger.info(
                "personal_dm_console: refused group dashboard for %s (DM-only)",
                account_key,
            )
            return False
        logger.info(
            "personal_dm_console: group dashboard for %s rerouted to its DM",
            account_key,
        )
        chat_id = dm_target
    result = await push_console(
        account_key,
        chat_id=chat_id,
        username=username,
        saved_at=_now_stamp(),
        edit=edit,
        message_id=message_id,
        include_guide=include_guide,
    )
    return result is not None


async def handle_command(
    text: Any,
    user_id: Any,
    username: Any = None,
    chat_id: Any = None,
    *,
    identity: rbac.Identity | None = None,
) -> bool:
    """Handle one console slash command. Returns ``True`` when consumed.

    Private DMs always get the full dashboard. A command typed in the whale group
    sends the short receipt to the group and the full dashboard to the owner's DM,
    so per-user percentages are never broadcast.

    ``identity`` lets the caller pass an ALREADY-authorized
    :class:`rbac.Identity` (the desk agent's identity-pinning firewall runs first),
    so this module never has to re-litigate an identity the caller already vetted.
    """
    cmd, args = _parse_command(text)
    if not cmd or cmd not in CONSOLE_COMMANDS:
        return False
    # --- PUBLIC ACQUISITION COMMANDS (no whale RBAC gate) --------------------
    if cmd in PUBLIC_COMMANDS:
        from btc_edge.kings_picks import public_funnel

        target = str(chat_id) if chat_id else None
        if not target:
            return True
        if cmd == "stats":
            await public_funnel.handle_stats_command(target, send=send_message)
        elif cmd == "support":
            await public_funnel.handle_support_command(target, send=send_message)
        return True
    # --- DISCORD ACCOUNT LINK (no whale RBAC gate) ----------------------------
    if cmd in LINK_COMMANDS:
        from btc_edge.discord_links import get_link_store

        target = str(chat_id) if chat_id else str(user_id)
        code = str(args[0]).strip() if args else ""
        if not code:
            await send_message(target, "Usage: <code>/link 123456</code>", parse_mode="HTML")
            return True
        discord_id = get_link_store().verify(code, user_id)
        if discord_id:
            await send_message(
                target,
                "✅ Discord account linked. Your Discord wallet controls are now live.",
                parse_mode=None,
            )
        else:
            await send_message(
                target,
                "❌ Invalid or expired code. Run <b>/link-telegram</b> in Discord for a fresh code.",
                parse_mode="HTML",
            )
        return True
    identity = identity or resolve_identity(user_id, username, chat_id)
    if not rbac.can_use_whale(identity):
        return False
    in_group = rbac.is_whale_group(chat_id)
    group_target = str(chat_id) if chat_id else None
    account = _target_account(identity, args[0] if args else None)
    if account is None:
        return False
    dm = chat_id_for(account)

    if cmd in SHOWCASE_COMMANDS:
        card = _showcase_text()
        if dm:
            await send_message(dm, card)
        if in_group and group_target:
            await send_message(group_target, card)
        return True

    if cmd in SCORECARD_COMMANDS:
        from btc_edge.kings_picks import wallet_panel as wallet_ui

        card = wallet_ui.build_wallet_scorecard_text(account)
        if dm:
            await send_message(dm, card, parse_mode=None)
        if in_group and group_target:
            await send_message(group_target, card, parse_mode=None)
        return True

    if cmd in DASHBOARD_COMMANDS:
        # --- PRIVATE-DM-ONLY FIREWALL (control center + live equity) ----------
        # The 🐋🎛️ THE BLACK PEARL PERSONAL WHALE CONTROL CENTER shows locked vault
        # percentages AND live equity balances. It is STRICTLY private: it is
        # never posted to the whale group. When the owner's DM id is not known we
        # refuse and send a short group-safe notice instead of leaking balances.
        if not dm:
            logger.info(
                "personal_dm_console: %s dashboard suppressed in group (no DM id)", account
            )
            if in_group and group_target:
                await send_message(
                    group_target,
                    _esc(
                        "🔐 Your personal Whale Control Center is DM-only. "
                        "Send the bot any message in a private chat to receive it."
                    ),
                    parse_mode="HTML",
                )
            return True
        await _refresh_console(
            account, chat_id=dm, username=identity.username, include_guide=True
        )
        return True

    action = COMMAND_ACTIONS.get(cmd)
    if action is None:
        return False
    value: Any = args[0] if args else None
    if action == "bot":
        want = str(value or "").strip().lower()
        if want in {"on", "true", "1", "start", "enable", "resume"}:
            action = "on"
        elif want in {"off", "false", "0", "stop", "pause", "disable", "halt"}:
            action = "off"
        else:
            usage = "usage: /bot on | /bot off"
            if dm:
                await send_message(dm, _esc(usage), parse_mode="HTML")
            elif group_target:
                await send_message(group_target, _esc(usage), parse_mode="HTML")
            return True
        value = None
    elif action == "hourly":
        # 🕒 WHALE 1H CALLS. ``/whale_1h on`` / ``/whale_1h off`` are explicit;
        # a bare ``/whale_1h`` flips the current state (the natural "toggle").
        want = str(value or "").strip().lower()
        if want in {"on", "true", "1", "start", "enable", "resume", "arm", "armed"}:
            value = "on"
        elif want in {"off", "false", "0", "stop", "pause", "disable", "halt", "disarm"}:
            value = "off"
        else:
            value = None  # plain toggle
    elif action in {"shark", "shark_1h"}:
        # 🦈 SHARK BOT lanes. ``/shark on|off`` masters the 15m engine and
        # ``/shark_1h on|off`` arms ONLY the Shark 1H lane (independent of the
        # whale 1H lane above). A bare command flips the current state.
        want = str(value or "").strip().lower()
        if want in {"on", "true", "1", "start", "enable", "resume", "arm", "armed"}:
            value = "on"
        elif want in {"off", "false", "0", "stop", "pause", "disable", "halt", "disarm"}:
            value = "off"
        else:
            value = None  # plain toggle
    elif action == "shark_scale":
        # ``/shark_scale 25`` sets the scaling percentage. A bare command shows
        # the current value instead of guessing a change.
        raw_pct = str(value or "").strip()
        if not raw_pct:
            usage = "usage: /shark_scale 10 | 25 | 50 | 100"
            if dm:
                await send_message(dm, _esc(usage), parse_mode="HTML")
            elif group_target:
                await send_message(group_target, _esc(usage), parse_mode="HTML")
            return True
        value = _coerce_shark_scale(raw_pct)
    elif action == "shark_1h_scale":
        # 🦈 SHARK 1H TRIAL SUB-SCALE — ``/shark_1h_scale 10`` sets the hourly
        # lane's OWN percentage. Separate from ``/shark_scale`` so the brand-new
        # 1H lane can be scaled to Telegram incrementally. A bare command prints
        # usage rather than guessing a change.
        raw_pct = str(value or "").strip()
        if not raw_pct:
            usage = "usage: /shark_1h_scale 5 | 10 | 25 | 50 | 100"
            if dm:
                await send_message(dm, _esc(usage), parse_mode="HTML")
            elif group_target:
                await send_message(group_target, _esc(usage), parse_mode="HTML")
            return True
        value = _coerce_shark_hourly_scale(raw_pct)

    receipt = await _apply_action(account, action, value, identity)
    if in_group and group_target:
        from btc_edge.kings_picks import wallet_panel as wallet_ui

        await send_message(
            group_target, _esc(wallet_ui.wallet_scope_text(receipt)), parse_mode="HTML"
        )
    if dm:
        await _refresh_console(account, chat_id=dm, username=identity.username)
    return True


#: ``shark_ctrl:`` actions that only switch menus / read stats (never mutate).
_SHARK_CTRL_READ_ONLY = frozenset({"paper_stats", "paper_flush", "back"})
#: ``shark_ctrl:`` actions with GLOBAL effect: admin only.
_SHARK_CTRL_ADMIN_ONLY = frozenset({"papermode"})


def _console_callback_refusal(identity: rbac.Identity, payload: str) -> str | None:
    """The refusal text for one console tap, or ``None`` when it may proceed."""
    from btc_edge.accounts.access_control import (
        CLASS_CONFIGURE,
        CLASS_PROTECTIVE,
        GENERIC_DENIAL,
    )
    from btc_edge.kings_picks import wallet_panel as wallet_ui

    security = logging.getLogger("btc_edge.security")
    masked = f"…{str(identity.user_id)[-3:]}" if identity.user_id else "anonymous"

    if payload.startswith(SHARK_CTRL_PREFIX):
        raw = payload[len(SHARK_CTRL_PREFIX):]
        parts = raw.rsplit(":", 1)
        action = parts[0]
        hint = parts[1].strip().upper() if len(parts) == 2 else ""
        if action in _SHARK_CTRL_ADMIN_ONLY and not identity.is_admin:
            security.warning("SECURITY admin-only console control denied: caller=%s action=%s",
                             masked, action)
            return GENERIC_DENIAL
        account = _target_account(identity, hint or None)
        if not account or (hint and hint != account):
            return GENERIC_DENIAL
        read_only = action in _SHARK_CTRL_READ_ONLY or action.startswith("menu")
        return wallet_ui._deny(identity, account, CLASS_PROTECTIVE if read_only else CLASS_CONFIGURE)

    if payload.startswith(quartermaster_ui.QM_CALLBACK_PREFIX):
        parts = payload[len(quartermaster_ui.QM_CALLBACK_PREFIX):].split(":")
        hint = parts[1].strip().upper() if len(parts) > 1 else ""
        account = _target_account(identity, hint or None)
        if not account or (hint and hint != account):
            return GENERIC_DENIAL
        # Quartermaster guards protect EXITS: never blocked by tier or lifecycle.
        return wallet_ui._deny(identity, account, CLASS_PROTECTIVE)

    if payload.startswith(KRAKEN_CALLBACK_PREFIX):
        parts = payload[len(KRAKEN_CALLBACK_PREFIX):].split(":")
        hint = parts[1].strip().upper() if len(parts) > 1 else ""
        account = _target_account(identity, hint or None)
        if not account or (hint and hint != account):
            return GENERIC_DENIAL
        return wallet_ui._deny(identity, account, CLASS_CONFIGURE)

    if payload.startswith(SHARK_CALLBACK_PREFIX):
        pieces = payload[len(SHARK_CALLBACK_PREFIX):].split(":")
        action = pieces[0].strip().lower() if pieces else ""
        account = str(pieces[1] if len(pieces) > 1 else "").strip().upper()
        value = pieces[2] if len(pieces) > 2 else None
        if not account:
            return None  # legacy payload: the handler resolves + checks it
        return wallet_ui._deny(identity, account, wallet_ui._shark_action_class(action, value, account))

    if payload.startswith(CONSOLE_CALLBACK_PREFIX):
        pieces = payload[len(CONSOLE_CALLBACK_PREFIX):].split(":")
        action = pieces[0].strip().lower() if pieces else ""
        account = str(pieces[1] if len(pieces) > 1 else "").strip().upper()
        value = pieces[2] if len(pieces) > 2 else None
        if not account:
            return None
        return wallet_ui._deny(identity, account, wallet_ui._wallet_action_class(action, value, account))
    return None


async def handle_callback(
    callback_id: Any,
    data: Any,
    user_id: Any = None,
    username: Any = None,
    chat_id: Any = None,
    message_id: Any = None,
    *,
    identity: rbac.Identity | None = None,
) -> bool:
    """Handle one inline button press from the personal console.

    Order matters: acknowledge FIRST (Telegram requires an ``answerCallbackQuery``
    within ~2 seconds or the button spins), then mutate the row, then edit the
    dashboard in place so the operator sees fresh dollar stakes plus the
    ``✅ Saved at HH:MM:SS`` banner.
    """
    payload = str(data or "")
    is_shark = payload.startswith(SHARK_CALLBACK_PREFIX)
    is_shark_ctrl = payload.startswith(SHARK_CTRL_PREFIX)
    is_qm = payload.startswith(quartermaster_ui.QM_CALLBACK_PREFIX)
    is_kraken = payload.startswith(KRAKEN_CALLBACK_PREFIX)
    if not (
        is_shark
        or is_shark_ctrl
        or is_qm
        or is_kraken
        or payload.startswith(CONSOLE_CALLBACK_PREFIX)
    ):
        return False
    # Authenticate BEFORE acknowledging: a stranger's tap must never be told
    # "✅ Updated!" for a mutation that was refused.
    identity = identity or resolve_identity(user_id, username, chat_id)
    if not rbac.can_use_whale(identity):
        return False
    # Zero-trust gate BEFORE the ack: cross-tenant payloads, admin-only controls,
    # signals-only tiers (upgrade prompt) and lifecycle blocks are answered with
    # the refusal itself, never with "✅ Updated!".
    refusal = _console_callback_refusal(identity, payload)
    if refusal is not None:
        await answer_callback(callback_id, refusal[:190])
        return True
    await answer_callback(callback_id, "✅ Updated!")

    from btc_edge.kings_picks import wallet_panel as wallet_ui

    target = str(chat_id).strip() if chat_id else ""

    # 🦈 SHARK BOT callbacks (``s_cfg:``) — our OWN algo engine. Routed through
    # the dedicated shark handler so a Shark tap never touches the Whale-Watch
    # mutation path (and vice versa).
    if is_shark:
        shark_action = (
            payload[len(SHARK_CALLBACK_PREFIX):].split(":", 1)[0].strip().lower()
        )
        account = wallet_ui.callback_shark_account(payload) or _target_account(identity)
        if not account:
            return False
        receipt = await wallet_ui.handle_shark_callback(
            payload, identity.user_id, identity.username, identity.chat_id
        )
        dm = target or chat_id_for(account)
        if dm:
            await _refresh_console(
                account,
                chat_id=dm,
                username=identity.username,
                edit=True,
                message_id=message_id,
            )
        logger.info(
            "personal_dm_console: shark callback %s -> %s by user=%r",
            shark_action,
            receipt.splitlines()[0] if receipt else "",
            user_id,
        )
        return True

    # ⚙️ SHARK CONTROLS (``shark_ctrl:``) — per-account asset/risk toggles. The
    # account rides the LAST segment of the payload (``shark_ctrl:action:ACCOUNT``)
    # so the operator can drive ANY account's Shark controls. It is STILL
    # validated against the tapper's RBAC identity, so a non-privileged user can
    # never mutate a wallet they don't own.
    if is_shark_ctrl:
        raw = payload[len(SHARK_CTRL_PREFIX) :]
        parts = raw.rsplit(":", 1)
        action = parts[0]
        account_hint = parts[1] if len(parts) == 2 else ""
        account = _target_account(identity, account_hint or None)
        if not account:
            return False
        from btc_edge.kings_picks import shark_controls

        cfg = shark_controls.handle_shark_action(
            get_wallet_config_store(), account, action
        )
        menu = shark_controls.next_menu(action)
        dm = target or chat_id_for(account)
        text = (
            shark_controls.paper_summary_text()
            if action == "paper_stats"
            else shark_controls.menu_text(cfg, menu)
        )
        if dm and message_id:
            await edit_message_text(
                dm,
                message_id,
                text,
                reply_markup=shark_controls.keyboard_for_menu(cfg, menu),
            )
        if action == "paper_flush" and dm:
            from btc_edge.kings_picks.shark_paper_mode import get_shark_paper_ledger

            digest = get_shark_paper_ledger().pop_digest()
            if digest:
                await send_message(dm, digest)
        logger.info(
            "personal_dm_console: shark_ctrl %s -> %s by user=%r",
            action,
            cfg.account_key,
            user_id,
        )
        return True

    # ⚓ QUARTERMASTER callbacks (``qm_cfg:``) — per-wallet execution-guard
    # toggles. The account rides the payload's LAST segment (``qm_cfg:action:ACCOUNT``)
    # and is validated against the tapper's RBAC identity, so a stranger can never
    # flip another wallet's guard.
    if is_qm:
        raw = payload[len(quartermaster_ui.QM_CALLBACK_PREFIX):]
        parts = raw.split(":")
        action_hint = parts[0].strip().lower() if parts else ""
        account_hint = parts[1].strip().upper() if len(parts) > 1 else ""
        account = _target_account(identity, account_hint or None)
        if not account:
            return False
        receipt = await quartermaster_ui.handle_quartermaster_callback(
            payload, identity.user_id, identity.username, identity.chat_id
        )
        dm = target or chat_id_for(account)
        if dm:
            await _refresh_console(
                account,
                chat_id=dm,
                username=identity.username,
                edit=True,
                message_id=message_id,
            )
        logger.info(
            "personal_dm_console: quartermaster callback %s -> %s by user=%r",
            action_hint,
            account,
            user_id,
        )
        return True

    # 🐙 KRAKEN callbacks (``kraken:``) — the 1H "run outside the wallet" switch.
    # Rides its OWN namespace so it can never collide with a Whale or Shark tap.
    # The account rides the payload's LAST segment (``kraken:action:ACCOUNT``) and
    # is validated against the tapper's RBAC identity.
    if is_kraken:
        raw = payload[len(KRAKEN_CALLBACK_PREFIX):]
        parts = raw.split(":")
        account_hint = parts[1].strip().upper() if len(parts) > 1 else ""
        account = _target_account(identity, account_hint or None)
        if not account:
            return False
        receipt = await wallet_ui.handle_kraken_callback(
            payload, identity.user_id, identity.username, identity.chat_id
        )
        dm = target or chat_id_for(account)
        if dm:
            await _refresh_console(
                account,
                chat_id=dm,
                username=identity.username,
                edit=True,
                message_id=message_id,
            )
        logger.info(
            "personal_dm_console: kraken callback -> %s by user=%r",
            receipt.splitlines()[0] if receipt else "",
            user_id,
        )
        return True

    action = payload[len(CONSOLE_CALLBACK_PREFIX) :].split(":", 1)[0].strip().lower()

    if action == "grader":
        card = _showcase_text()
        if target:
            await send_message(target, card)
        return True

    account = wallet_ui.callback_account(payload)
    if not account or action == "sel":
        # ``sel`` carries the account we are switching TO.
        pieces = payload[len(CONSOLE_CALLBACK_PREFIX) :].split(":")
        if action == "sel" and len(pieces) > 1:
            account = str(pieces[1]).strip().upper()
    if not account:
        account = _target_account(identity)
    if not account:
        return False

    receipt = await wallet_ui.handle_wallet_callback(
        payload, identity.user_id, identity.username, identity.chat_id
    )
    dm = target or chat_id_for(account)
    if dm:
        await _refresh_console(
            account,
            chat_id=dm,
            username=identity.username,
            edit=True,
            message_id=message_id,
        )
    else:
        logger.info("personal_dm_console: %s callback applied with no DM target", action)
    logger.info(
        "personal_dm_console: callback %s -> %s by user=%r",
        action,
        receipt.splitlines()[0] if receipt else "",
        user_id,
    )
    return True


def apply_natural_language(
    text: Any, account_key: str
) -> tuple[dict[str, Any], str | None]:
    """Apply a plain-English settings sentence to ``account_key``.

    Returns ``(applied_fields, receipt)``. ``applied_fields`` is empty when the
    sentence carried nothing actionable, in which case ``receipt`` is ``None`` and
    the caller should fall through to the normal reply path.
    """
    updates = parse_natural_language(text)
    bot_state = parse_natural_language_bot_state(text)
    applied: dict[str, Any] = {}
    try:
        store = get_wallet_config_store()
        if updates:
            store.update(account_key, **updates)
            applied.update(updates)
        if bot_state is not None:
            store.set_bot_enabled(account_key, bot_state)
            applied["bot_enabled"] = bot_state
    except Exception as exc:  # noqa: BLE001 - validation errors must not crash a DM
        logger.warning("personal_dm_console: natural language apply failed: %s", exc)
        return {}, "❌ Could not apply that — try /wallet"
    if not applied:
        return {}, None
    parts: list[str] = []
    if "locked_reserve_pct" in applied:
        parts.append(f"🔒 lock → {_fmt_pct(applied['locked_reserve_pct'])}")
    if "standard_alloc_pct" in applied:
        parts.append(f"💎 regular → {_fmt_pct(applied['standard_alloc_pct'])}")
    if "experimental_alloc_pct" in applied:
        parts.append(f"🧪 experimental → {_fmt_pct(applied['experimental_alloc_pct'])}")
    if "longshot_alloc_pct" in applied:
        parts.append(f"🎯 longshot → {_fmt_pct(applied['longshot_alloc_pct'])}")
    if "bot_enabled" in applied:
        parts.append("🟢 bot ON" if applied["bot_enabled"] else "🔴 bot OFF")
    receipt = "✅ Saved from plain English: " + ", ".join(parts)
    return applied, receipt


ACTIVATION_FAILED_TEXT = (
    "⛔ This activation link is invalid, expired or already used. "
    "If you just paid, contact support from the checkout page."
)


async def handle_portal_activation(
    user_id: Any, username: Any, chat_id: Any, token: str
) -> bool:
    """``/start <token>``: bind the AUTHENTICATED Telegram id to a paid account."""
    from btc_edge.accounts import provisioning

    uid = _as_int(user_id)
    target = chat_id or user_id
    if uid is None or rbac.is_admin_user(uid):
        await send_message(target, ACTIVATION_FAILED_TEXT)
        return True
    try:
        node = provisioning.activate_with_token(token, uid, str(username or ""))
    except provisioning.ActivationFailed as exc:
        logger.info("portal activation refused (%s)", exc)
        await send_message(target, ACTIVATION_FAILED_TEXT)
        return True
    set_dm_reachable(uid, True)
    if node.capabilities.can_auto_trade:
        nxt = ("Next: send /setup and Barbossa will help you connect your Kalshi API key. "
               "Auto-trading stays OFF until your wallet verifies.")
    else:
        nxt = "Your signal alerts are live. Upgrade any time at blackpearlbtc.com."
    tier = node.tier.replace("_", " ")
    await send_message(target, f"✅ Welcome aboard! Your {tier} membership is active.\n{nxt}")
    try:
        await send_message(
            admin_chat_id(),
            f"🔑 Portal activation: {node.tenant_id} bound ({node.tier}).",
        )
    except Exception as exc:  # noqa: BLE001 - the admin alert is best-effort
        logger.warning("activation admin alert failed: %s", exc)
    return True


async def handle_message(
    user_id: Any,
    username: Any = None,
    chat_id: Any = None,
    text: Any = None,
    *,
    identity: rbac.Identity | None = None,
    chat_type: str = "private",
) -> bool:
    """Handle a DM/group message. Returns ``True`` when the console consumed it."""
    raw = str(text or "").strip()
    if not raw:
        return False

    # Capture any known operator's numeric id on ANY message (not just /start),
    # so the FIRST DM from @kaidonno (or a full-tier tenant like @skubycx) binds
    # their id and the console can reach them from then on.
    # Idempotent — a stranger never matches.
    capture_kaidonno_user_id(user_id, username)
    capture_shipmate_full_user_id(user_id, username)
    # Any message from this user proves their DM is reachable.
    if user_id is not None:
        set_dm_reachable(user_id, True)

    # 1) Member capture + deep-link claim. ``/start`` is also the claim path.
    cmd, args = _parse_command(raw)
    if cmd == "start":
        captured = capture_kaidonno_user_id(user_id, username)
        if not captured:
            captured = capture_shipmate_full_user_id(user_id, username)
        if captured:
            logger.info("personal_dm_console: deep-link claim captured for %r", username)
        payload = args[0].strip().lower() if args else ""
        if payload == DEEP_LINK_PAYLOAD or captured:
            resolved = identity or resolve_identity(user_id, username, chat_id)
            if rbac.can_use_whale(resolved):
                account = _target_account(resolved)
                if account:
                    target = chat_id_for(account) or chat_id
                    if target:
                        await _refresh_console(
                            account,
                            chat_id=target,
                            username=resolved.username,
                            include_guide=True,
                        )
                        return True
            return False

    # 1.4) 🌳 Account tree (ADMIN only). Any other caller gets the generic
    #      denial plus a security log line; nothing about the tree leaks.
    if cmd == "tree":
        if rbac.is_admin_user(_as_int(user_id)):
            from btc_edge.accounts.provisioning import tree_overview_text

            from btc_edge.kings_picks.barbossa_sync import tree_sync_footer

            await send_message(
                chat_id or admin_chat_id(),
                tree_overview_text() + "\n\n" + tree_sync_footer(),
                parse_mode="HTML",
            )
        else:
            logging.getLogger("btc_edge.security").warning(
                "SECURITY admin-only /tree denied: caller=%s",
                f"…{str(user_id)[-3:]}" if user_id else "anonymous",
            )
            await send_message(chat_id or str(user_id), "⛔ Access denied.")
        return True

    # 1.5) Wallet sync. ``/register`` + ``/setup`` belong to Barbossa's DM-only,
    #      tree-gated sync flow: the tier ALWAYS comes from the tenant tree
    #      (portal / admin), never from the member, so this can never grant a
    #      plan or revive a revoked member. ``/unsynced`` is the Admin radar.
    #      (The poller normally routes these to Barbossa before the console;
    #      this branch keeps the console safe when called directly.)
    if cmd in ("register", "setup", "unsynced"):
        from btc_edge.kings_picks import barbossa_sync

        await barbossa_sync.handle_message({
            "from": {"id": user_id, "username": username},
            "chat": {"id": chat_id or user_id, "type": chat_type},
            "text": raw,
        })
        return True

    # 1.6) 🦈 Whale Shark lane status (ADMIN only) — a read-only card for the
    #      isolated experimental model, so the operator can watch it without
    #      touching the Shark/Whale bots.
    if cmd == "whale_shark":
        from btc_edge.kings_picks.whale_shark_console import handle_whale_shark_command

        return await handle_whale_shark_command(user_id, chat_id, send_message)

    # 1.7) 🧠 Daily brain update (ADMIN only) — the Whale Shark vs Shark Bot
    #      side-by-side comparison, on demand.
    if cmd == "brain":
        from btc_edge.kings_picks.brain_update import format_brain_update
        from btc_edge.kings_picks.whale_shark_console import is_admin

        if not is_admin(user_id):
            await send_message(
                chat_id or str(user_id), "⛔ Brain update is ADMIN-only for now.", parse_mode=None
            )
            return True
        await send_message(chat_id or str(user_id), format_brain_update(), parse_mode="HTML")
        return True

    # 1.8) 💳 Paybot plans (ADMIN only) — the picks / full / lifetime tier card.
    if cmd == "plans":
        from btc_edge.kings_picks.onboarding import handle_plans_command

        return await handle_plans_command(user_id, chat_id, send_message)

    # 1.9) 🏴‍☠️ Self-serve membership (button-based, anyone). ``/join`` shows the
    #      three membership buttons; a prospect taps a tier → "ways to pay" card →
    #      "I sent payment". No RBAC gate — a stranger must be able to join.
    if cmd == "join":
        from btc_edge.kings_picks import paybot

        await send_message(
            chat_id or str(user_id),
            paybot.tier_selection_text(),
            reply_markup=paybot.tier_selection_keyboard(),
        )
        return True

    # 1.10) 🧪 Trial grant (ADMIN only) — ``/trial <telegram_id> [days]`` grants
    #       FULL access for 2–7 days (default 3, any positive length for a VIP).
    if cmd == "trial":
        from btc_edge.kings_picks import rbac as _rbac
        from btc_edge.kings_picks.tenants import TRIAL_DEFAULT_DAYS, grant_trial

        if not _rbac.is_admin_user(user_id):
            await send_message(
                chat_id or str(user_id), "⛔ Trial grants are ADMIN-only.", parse_mode=None
            )
            return True
        tid = str(args[0]).strip() if args else ""
        days_raw = str(args[1]).strip() if len(args) > 1 else ""
        if not tid.isdigit():
            await send_message(
                chat_id or str(user_id),
                "usage: /trial <telegram_id> [days]  (e.g. /trial 123456789 5)",
                parse_mode=None,
            )
            return True
        try:
            days = int(days_raw) if days_raw.isdigit() else TRIAL_DEFAULT_DAYS
            profile = grant_trial(int(tid), days=days)
        except Exception as exc:  # noqa: BLE001
            await send_message(chat_id or str(user_id), f"⛔ Trial failed: {exc}", parse_mode=None)
            return True
        if profile is None:
            await send_message(
                chat_id or str(user_id),
                f"⚠️ No tenant found for id {tid} — onboard them first (/onboard).",
                parse_mode=None,
            )
            return True
        await send_message(
            chat_id or str(user_id),
            f"✅ Trial granted: @{profile.username} ({tid}) — FULL access for {days} day(s).",
            parse_mode=None,
        )
        return True

    # 1.11) 🎛️ Custom membership grant (ADMIN only) — ``/grant <id> <tier> [days]``
    #       grants picks/full/lifetime, optionally for a custom length.
    if cmd == "grant":
        from btc_edge.kings_picks import rbac as _rbac
        from btc_edge.kings_picks.tenants import grant_custom

        if not _rbac.is_admin_user(user_id):
            await send_message(
                chat_id or str(user_id), "⛔ Membership grants are ADMIN-only.", parse_mode=None
            )
            return True
        tid = str(args[0]).strip() if args else ""
        tier = str(args[1]).strip().lower() if len(args) > 1 else ""
        days_raw = str(args[2]).strip() if len(args) > 2 else ""
        if not tid.isdigit() or tier not in ("picks", "full", "lifetime"):
            await send_message(
                chat_id or str(user_id),
                "usage: /grant <telegram_id> <picks|full|lifetime> [days]",
                parse_mode=None,
            )
            return True
        try:
            days = int(days_raw) if days_raw.isdigit() else None
            profile = grant_custom(int(tid), tier=tier, days=days)
        except Exception as exc:  # noqa: BLE001
            await send_message(chat_id or str(user_id), f"⛔ Grant failed: {exc}", parse_mode=None)
            return True
        if profile is None:
            await send_message(
                chat_id or str(user_id),
                f"⚠️ No tenant found for id {tid} — onboard them first (/onboard).",
                parse_mode=None,
            )
            return True
        length = f"{days} day(s)" if days else "standard length"
        await send_message(
            chat_id or str(user_id),
            f"✅ Granted {tier} ({length}) to @{profile.username} ({tid}).",
            parse_mode=None,
        )
        return True

    # 1.11b) 🚪 Fresh members'-room invite (ADMIN only) — generates a NEW invite
    #        link so the operator can always hand someone a working link when an
    #        invite glitches into "already used".
    if cmd == "invite":
        from btc_edge.kings_picks import rbac as _rbac

        if not _rbac.is_admin_user(user_id):
            await send_message(
                chat_id or str(user_id), "⛔ Invite links are ADMIN-only.", parse_mode=None
            )
            return True
        link = await generate_room_invite()
        if not link:
            await send_message(
                chat_id or str(user_id),
                "⚠️ Couldn't generate a room invite — set ROOM_CHAT_ID "
                "(and make the bot an admin of that room).",
                parse_mode=None,
            )
            return True
        await send_message(
            chat_id or str(user_id),
            f"🚪 Fresh members'-room invite (reusable):\n{link}",
            parse_mode=None,
        )
        return True

    # 1.12) 📌 Pin the Black Pearl Mini App launcher in both main server topics
    #       (ADMIN only) — sends a clean launch message with an inline url button
    #       and pins it at the top of both topics.
    if cmd == "pinpearl":
        from btc_edge.kings_picks import rbac as _rbac
        from btc_edge.kings_picks.blackpearl_launcher import pin_blackpearl_launchers

        if not _rbac.is_admin_user(user_id):
            await send_message(
                chat_id or str(user_id), "⛔ Pinning the launcher is ADMIN-only.", parse_mode=None
            )
            return True
        try:
            results = await pin_blackpearl_launchers()
        except Exception as exc:  # noqa: BLE001
            await send_message(
                chat_id or str(user_id), f"⛔ Pin failed: {exc}", parse_mode=None
            )
            return True
        lines = []
        for r in results:
            status = "✅ pinned" if r.get("pinned") else f"❌ {r.get('error') or 'failed'}"
            lines.append(f"• topic {r.get('thread_id')}: {status}")
        await send_message(
            chat_id or str(user_id),
            "📌 Black Pearl launcher:\n" + "\n".join(lines),
            parse_mode=None,
        )
        return True

    # 1.13) 🔴 Kraken Live Trading Floor — chat-type aware (web_app in DM, plain
    #       url button in group/supergroup/channel where Telegram rejects web_app).
    if cmd == "live":
        await send_message(
            chat_id or str(user_id),
            "🦑 <b>KRAKEN — LIVE TRADING FLOOR</b>\n\n"
            "Sub-second WebRTC live screen share + real-time chat + 1-click "
            "prediction voting.\n\n"
            "Tap below to launch the Mini App:",
            reply_markup=kraken_live_button(chat_type),
            parse_mode="HTML",
        )
        return True

    # 2) Automated member onboarding (ADMIN-only). Handled BEFORE the generic
    #    router so the multi-line Kalshi private key is extracted from the RAW
    #    text (whitespace-splitting would mangle the PEM into garbage).
    if cmd == "onboard":
        from btc_edge.kings_picks.onboarding import handle_onboard_command

        return await handle_onboard_command(raw, user_id, chat_id, send_message)

    # 3) Any console slash command.
    if cmd and cmd in CONSOLE_COMMANDS:
        return await handle_command(raw, user_id, username, chat_id, identity=identity)

    # 4) Plain-English settings sentence.
    resolved = identity or resolve_identity(user_id, username, chat_id)
    if not rbac.can_use_whale(resolved):
        return False
    account = _target_account(resolved)
    if not account:
        return False
    _applied, receipt = apply_natural_language(raw, account)
    if not receipt:
        return False
    dm = chat_id_for(account)
    if dm:
        await send_message(dm, _esc(receipt), parse_mode="HTML")
        await _refresh_console(account, chat_id=dm, username=resolved.username)
    return True


__all__ = [
    "BOT_COMMANDS",
    "COMMAND_ACTIONS",
    "CONSOLE_CALLBACK_PREFIX",
    "CONSOLE_COMMANDS",
    "CONSOLE_HEADER",
    "DASHBOARD_COMMANDS",
    "DEEP_LINK_PAYLOAD",
    "KAIDONNO_USERNAME",
    "SCORECARD_COMMANDS",
    "SECTION_SHARK",
    "SHARK_CALLBACK_PREFIX",
    "SHOWCASE_COMMANDS",
    "admin_chat_id",
    "answer_callback",
    "apply_natural_language",
    "build_console_message",
    "capture_kaidonno_user_id",
    "capture_shipmate_full_user_id",
    "chat_id_for",
    "check_subscription_alerts",
    "console_keyboard",
    "deep_link",
    "edit_message_text",
    "get_bot_username",
    "handle_callback",
    "handle_command",
    "handle_message",
    "kaidonno_chat_id",
    "onboard_account",
    "parse_natural_language",
    "parse_natural_language_bot_state",
    "post_setup_card",
    "push_console",
    "render_dashboard",
    "render_guide",
    "resolve_identity",
    "send_message",
    "set_my_commands",
    "setup_card_keyboard",
    "setup_card_text",
    "startup_onboard",
]
