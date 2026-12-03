"""Interactive Telegram Control Panel for Partner (@knowthyself777).

Provides:
- Auto-registration when partner messages /start or /panel
- Live balance display
- Toggle autonomous trading ON/OFF
- Adjust normal/experimental allocations
- Custom allocation commands (/set_normal 40, /set_exp 20)
- Strict access control (only partner and admin)
"""

from __future__ import annotations

import logging
from typing import Any

from btc_edge.kings_picks.links import kalshi_market_link

logger = logging.getLogger(__name__)

# Access control - only these users can trigger partner callbacks
PARTNER_USERNAME = "@knowthyself777"
ADMIN_USER_ID = 8462870321

# Callback data prefixes
P_CALLBACK_PREFIX = "p_ctl:"


def is_partner_user(user_id: int | None, username: str | None) -> bool:
    """Check if user is the partner or admin.

    Telegram usernames arrive WITHOUT the leading ``@`` while
    ``PARTNER_USERNAME`` carries it, so compare the stripped forms — the old
    substring test ("@knowthyself777" in "knowthyself777") never matched and the
    partner could not open their own panel.
    """
    if user_id is not None:
        try:
            if int(user_id) == ADMIN_USER_ID:
                return True
        except (TypeError, ValueError):
            pass
    if user_id is not None and username:
        target = PARTNER_USERNAME.lstrip("@").casefold()
        if target and target == username.lstrip("@").casefold():
            return True
    return False


def build_partner_panel_message(
    state: Any, balance_usd: float | None = None
) -> tuple[str, dict[str, Any]]:
    """Build the control panel message and inline keyboard.

    ``state`` is a ``PartnerState`` dataclass (attributes, not a dict) — calling
    ``state.get(...)`` on it raised ``AttributeError`` and broke the panel. A
    plain mapping is still accepted so callers/tests can pass a dict.
    """
    def _field(name: str, default: Any) -> Any:
        if isinstance(state, dict):
            return state.get(name, default)
        return getattr(state, name, default)

    enabled = bool(_field("enabled", True))
    normal_pct = float(_field("normal_alloc_pct", 0.50))
    exp_pct = float(_field("experimental_alloc_pct", 0.25))
    max_bet = float(_field("max_bet_usd", 250.0))

    auto_status = "🟢 AUTO-TRADING: ON" if enabled else "🔴 AUTO-TRADING: OFF"

    if balance_usd is None:
        balance_line = "💰 Live Balance: (tap Refresh)"
    else:
        balance_line = f"💰 Live Balance: ${balance_usd:,.2f}"

    text_lines = [
        "📊 **Partner Control Panel**",
        f"👤 User: {PARTNER_USERNAME}",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"{auto_status}",
        "",
        balance_line,
        "",
        f"Normal / Bomb Bet Allocation: {normal_pct * 100:.0f}%",
        f"Experimental Bet Allocation: {exp_pct * 100:.0f}%",
        "",
        f"Max Bet Per Trade: ${max_bet:.2f}",
    ]

    text = "\n".join(text_lines)

    inline_keyboard = {
        "inline_keyboard": [
            [
                {"text": "🟢 TURN AUTO ON", "callback_data": f"{P_CALLBACK_PREFIX}toggle:1"},
                {"text": "🔴 TURN AUTO OFF", "callback_data": f"{P_CALLBACK_PREFIX}toggle:0"},
            ],
            [
                {"text": "Normal: 10%", "callback_data": f"{P_CALLBACK_PREFIX}norm:0.10"},
                {"text": "25%", "callback_data": f"{P_CALLBACK_PREFIX}norm:0.25"},
                {"text": "50%", "callback_data": f"{P_CALLBACK_PREFIX}norm:0.50"},
                {"text": "75%", "callback_data": f"{P_CALLBACK_PREFIX}norm:0.75"},
            ],
            [
                {"text": "-5%", "callback_data": f"{P_CALLBACK_PREFIX}norm:-0.05"},
                {"text": "+5%", "callback_data": f"{P_CALLBACK_PREFIX}norm:+0.05"},
            ],
            [
                {"text": "Exp: 10%", "callback_data": f"{P_CALLBACK_PREFIX}exp:0.10"},
                {"text": "25%", "callback_data": f"{P_CALLBACK_PREFIX}exp:0.25"},
                {"text": "35%", "callback_data": f"{P_CALLBACK_PREFIX}exp:0.35"},
                {"text": "50%", "callback_data": f"{P_CALLBACK_PREFIX}exp:0.50"},
            ],
            [
                {"text": "-5%", "callback_data": f"{P_CALLBACK_PREFIX}exp:-0.05"},
                {"text": "+5%", "callback_data": f"{P_CALLBACK_PREFIX}exp:+0.05"},
            ],
            [
                {"text": "🔄 Refresh Live Balance", "callback_data": f"{P_CALLBACK_PREFIX}refresh"},
            ],
        ]
    }

    return text, inline_keyboard


async def build_live_partner_panel() -> tuple[str, dict[str, Any]]:
    """Panel text + inline keyboard, including the partner's live Kalshi balance."""
    from btc_edge.kings_picks.partner_executor import (
        build_partner_client,
        partner_fetch_balance,
    )
    from btc_edge.kings_picks.partner_state import partner_state

    state = partner_state()
    balance: float | None = None
    try:
        client = build_partner_client()
        if client is not None:
            equity, _cash = await partner_fetch_balance(client)
            balance = equity
    except Exception as exc:  # noqa: BLE001 - the panel must render regardless
        logger.warning("Partner balance lookup failed: %s", exc)
    return build_partner_panel_message(state, balance_usd=balance)


def build_partner_execution_receipt(execution: dict[str, Any]) -> str:
    """Build a Telegram message showing partner execution result."""
    if execution.get("status") == "disabled":
        manual = str(execution.get("manual_link", "")).rstrip("/").split("/")[-1]
        return (
            "⏸️ THE BLACK PEARL signal skipped (Your Auto-Trader is currently OFF).\n"
            f"🔗 Manual link: {kalshi_market_link(manual)}"
        )

    ok_statuses = ("executed", "filled", "acknowledged", "placed", "planned")
    if str(execution.get("status", "")).lower() not in ok_statuses:
        # NEVER surface a blind "Unknown error": the exchange's real message/code
        # is probed first so a partner rejection is always diagnosable.
        from btc_edge.kings_picks.links import _raw_error_text

        return f"❌ Partner execution failed: {_raw_error_text(execution)}"

    tier = execution.get("tier", "UNKNOWN")
    contracts = execution.get("contracts", 0)
    wager = execution.get("wager_usd", 0.0)
    price = execution.get("price", 0.0)
    ticker = execution.get("ticker", "")
    execution.get("side", "")
    alloc_pct = execution.get("alloc_pct", 0.0)

    # Tiers are STANDARD / EXPERIMENTAL; anything non-experimental is a normal call.
    tier_label = "Experimental" if str(tier).upper() == "EXPERIMENTAL" else "Normal / Bomb"

    text_lines = [
        "✅ **Partner Execution Confirmed**",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"📊 Tier: {tier_label}",
        f"💰 Allocation: {alloc_pct * 100:.0f}%",
        f" Contracts: {contracts}",
        f"Entry Price: ${price:.2f}",
        f"Total USD: ${wager:.2f}",
        "",
        f"🔗 Kalshi Market: {kalshi_market_link(ticker)}",
    ]

    return "\n".join(text_lines)


async def handle_partner_callback(
    callback_data: str,
    user_id: int,
    username: str | None,
    chat_id: str,
    send_message: Any,
    store: Any = None,
) -> str:
    """Handle a partner control panel callback.

    ``store`` defaults to the process-wide ``PartnerStateStore``; tests may inject
    an isolated one so they never touch the live partner state file.
    """
    if not callback_data.startswith(P_CALLBACK_PREFIX):
        return "❌ Invalid callback data"

    if not is_partner_user(user_id, username):
        return "❌ Access denied. This panel is for @knowthyself777 only."

    action = callback_data[len(P_CALLBACK_PREFIX):]

    if ":" in action:
        action_type, value = action.split(":", 1)
    else:
        action_type = action
        value = None

    if store is None:
        from btc_edge.kings_picks.partner_state import get_partner_state_store

        store = get_partner_state_store()

    def update_partner_state(**kwargs: Any) -> Any:
        return store.update(**kwargs)

    state = store.get()

    if action_type == "toggle":
        new_enabled = value == "1"
        state = update_partner_state(enabled=new_enabled)
        status = "🟢 AUTO-TRADING: ON" if new_enabled else "🔴 AUTO-TRADING: OFF"
        return f"✅ {status}"

    elif action_type == "norm":
        if value == "-0.05":
            new_pct = state.normal_alloc_pct - 0.05
        elif value == "+0.05":
            new_pct = state.normal_alloc_pct + 0.05
        else:
            new_pct = float(value)
        new_pct = max(0.0, min(1.0, new_pct))
        state = update_partner_state(normal_alloc_pct=new_pct)
        return f"✅ Normal / Bomb allocation: {new_pct * 100:.0f}%"

    elif action_type == "exp":
        if value == "-0.05":
            new_pct = state.experimental_alloc_pct - 0.05
        elif value == "+0.05":
            new_pct = state.experimental_alloc_pct + 0.05
        else:
            new_pct = float(value)
        new_pct = max(0.0, min(1.0, new_pct))
        state = update_partner_state(experimental_alloc_pct=new_pct)
        return f"✅ Experimental allocation: {new_pct * 100:.0f}%"

    elif action_type == "refresh":
        from btc_edge.kings_picks.partner_executor import build_partner_client, partner_fetch_balance
        client = build_partner_client()
        equity, cash = await partner_fetch_balance(client) if client else (0.0, 0.0)
        return f"💰 Live Balance: ${equity:.2f} (Equity) / ${cash:.2f} (Available)"

    return "❌ Unknown action"
