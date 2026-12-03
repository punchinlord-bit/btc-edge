"""Interactive Telegram Control Panel for the KAIDONNO wallet (@kaidonno).

1:1 parity with :mod:`btc_edge.kings_picks.partner_control_panel`:
- Auto-registration when the KAIDONNO messages ``/kaidonno`` or ``/start``
- Live balance display from its OWN Kalshi wallet
- Toggle autonomous trading ON/OFF
- Adjust normal/experimental allocations
- Strict access control (only the kaidonno and the admin)

The callback prefix is ``k_ctl:`` so a PARTNER tap (``p_ctl:``) can never be
routed into the KAIDONNO wallet, or vice versa.
"""

from __future__ import annotations

import logging
from typing import Any

from btc_edge.kings_picks.links import kalshi_market_link

logger = logging.getLogger(__name__)

# Access control — only these users can trigger kaidonno callbacks.
# Stored WITHOUT the leading ``@`` so both ``kaidonno`` and ``@kaidonno`` match.
KAIDONNO_USERNAME = "kaidonno"
ADMIN_USER_ID = 8462870321

# Callback data prefixes
K_CALLBACK_PREFIX = "k_ctl:"


def is_kaidonno_user(user_id: int | None, username: str | None) -> bool:
    """Check if user is the kaidonno or admin.

    Telegram usernames arrive WITHOUT the leading ``@`` while operators may type
    either form, so both are stripped and case-folded before comparing.
    """
    if user_id is not None:
        try:
            if int(user_id) == ADMIN_USER_ID:
                return True
        except (TypeError, ValueError):
            pass
    if user_id is not None and username:
        target = KAIDONNO_USERNAME.lstrip("@").casefold()
        if target and target == str(username).lstrip("@").casefold():
            return True
    return False


def build_kaidonno_panel_message(
    state: Any, balance_usd: float | None = None
) -> tuple[str, dict[str, Any]]:
    """Build the control panel message and inline keyboard.

    ``state`` is a ``KaidonnoState`` dataclass (attributes, not a dict). A plain
    mapping is still accepted so callers/tests can pass a dict.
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
        balance_line = "💵 Live Balance: (tap Refresh)"
    else:
        balance_line = f"💵 Live Balance: ${balance_usd:,.2f}"

    text_lines = [
        "🚢 **Kaidonno Control Panel**",
        f"👤 User: @{KAIDONNO_USERNAME}",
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
                {"text": "🟢 TURN AUTO ON", "callback_data": f"{K_CALLBACK_PREFIX}toggle:1"},
                {"text": "🔴 TURN AUTO OFF", "callback_data": f"{K_CALLBACK_PREFIX}toggle:0"},
            ],
            [
                {"text": "Normal: 10%", "callback_data": f"{K_CALLBACK_PREFIX}norm:0.10"},
                {"text": "25%", "callback_data": f"{K_CALLBACK_PREFIX}norm:0.25"},
                {"text": "50%", "callback_data": f"{K_CALLBACK_PREFIX}norm:0.50"},
                {"text": "100%", "callback_data": f"{K_CALLBACK_PREFIX}norm:1.00"},
            ],
            [
                {"text": "-5%", "callback_data": f"{K_CALLBACK_PREFIX}norm:-0.05"},
                {"text": "+5%", "callback_data": f"{K_CALLBACK_PREFIX}norm:+0.05"},
            ],
            [
                {"text": "Exp: 10%", "callback_data": f"{K_CALLBACK_PREFIX}exp:0.10"},
                {"text": "25%", "callback_data": f"{K_CALLBACK_PREFIX}exp:0.25"},
                {"text": "50%", "callback_data": f"{K_CALLBACK_PREFIX}exp:0.50"},
            ],
            [
                {"text": "-5%", "callback_data": f"{K_CALLBACK_PREFIX}exp:-0.05"},
                {"text": "+5%", "callback_data": f"{K_CALLBACK_PREFIX}exp:+0.05"},
            ],
            [
                {"text": "🔄 Refresh Live Balance", "callback_data": f"{K_CALLBACK_PREFIX}refresh"},
            ],
        ]
    }

    return text, inline_keyboard


async def build_live_kaidonno_panel() -> tuple[str, dict[str, Any]]:
    """Panel text + inline keyboard, including the KAIDONNO's live Kalshi balance."""
    from btc_edge.kings_picks.kaidonno_state import kaidonno_state
    from btc_edge.kings_picks.kaidonno_wallet import (
        build_kaidonno_client,
        kaidonno_fetch_balance,
    )

    state = kaidonno_state()
    balance: float | None = None
    try:
        client = build_kaidonno_client()
        if client is not None:
            equity, _cash = await kaidonno_fetch_balance(client)
            balance = equity
    except Exception as exc:  # noqa: BLE001 - the panel must render regardless
        logger.warning("Kaidonno balance lookup failed: %s", exc)
    return build_kaidonno_panel_message(state, balance_usd=balance)


def build_kaidonno_execution_receipt(execution: dict[str, Any]) -> str:
    """Build a Telegram message showing the KAIDONNO execution result."""
    if execution.get("status") == "disabled":
        manual = str(execution.get("manual_link", "")).rstrip("/").split("/")[-1]
        return (
            "⏸️ THE BLACK PEARL signal skipped (Kaidonno Auto-Trader is currently OFF).\n"
            f"🔗 Manual link: {kalshi_market_link(manual)}"
        )

    ok_statuses = ("executed", "filled", "acknowledged", "placed", "planned")
    if str(execution.get("status", "")).lower() not in ok_statuses:
        # NEVER surface a blind "Unknown error": the exchange's real message/code
        # is probed first so a kaidonno rejection is always diagnosable.
        from btc_edge.kings_picks.links import _raw_error_text

        return f"❌ Kaidonno execution failed: {_raw_error_text(execution)}"

    tier = execution.get("tier", "UNKNOWN")
    contracts = execution.get("contracts", 0)
    wager = execution.get("wager_usd", 0.0)
    price = execution.get("price", 0.0)
    ticker = execution.get("ticker", "")
    alloc_pct = execution.get("alloc_pct", 0.0)

    # Tiers are STANDARD / EXPERIMENTAL; anything non-experimental is a normal call.
    tier_label = "Experimental" if str(tier).upper() == "EXPERIMENTAL" else "Normal / Bomb"

    text_lines = [
        "✅ **Kaidonno Execution Confirmed**",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"📊 Tier: {tier_label}",
        f"💵 Allocation: {float(alloc_pct or 0) * 100:.0f}%",
        f" Contracts: {contracts}",
        f"Entry Price: ${float(price or 0):.2f}",
        f"Total USD: ${float(wager or 0):.2f}",
        "",
        f"🔗 Kalshi Market: {kalshi_market_link(ticker)}",
    ]

    return "\n".join(text_lines)


async def handle_kaidonno_callback(
    callback_data: str,
    user_id: int,
    username: str | None,
    chat_id: str,
    send_message: Any,
    store: Any = None,
) -> str:
    """Handle a kaidonno control panel callback.

    ``store`` defaults to the process-wide ``KaidonnoStateStore``; tests may
    inject an isolated one so they never touch the live kaidonno state file.
    """
    del chat_id, send_message  # accepted for parity with the partner handler
    if not callback_data.startswith(K_CALLBACK_PREFIX):
        return "❌ Invalid callback data"

    if not is_kaidonno_user(user_id, username):
        return "❌ Access denied. This panel is for @kaidonno only."

    action = callback_data[len(K_CALLBACK_PREFIX) :]

    if ":" in action:
        action_type, value = action.split(":", 1)
    else:
        action_type = action
        value = None

    if store is None:
        from btc_edge.kings_picks.kaidonno_state import get_kaidonno_state_store

        store = get_kaidonno_state_store()

    state = store.get()

    if action_type == "toggle":
        new_enabled = value == "1"
        state = store.update(enabled=new_enabled)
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
        store.update(normal_alloc_pct=new_pct)
        return f"✅ Normal / Bomb allocation: {new_pct * 100:.0f}%"

    elif action_type == "exp":
        if value == "-0.05":
            new_pct = state.experimental_alloc_pct - 0.05
        elif value == "+0.05":
            new_pct = state.experimental_alloc_pct + 0.05
        else:
            new_pct = float(value)
        new_pct = max(0.0, min(1.0, new_pct))
        store.update(experimental_alloc_pct=new_pct)
        return f"✅ Experimental allocation: {new_pct * 100:.0f}%"

    elif action_type == "refresh":
        from btc_edge.kings_picks.kaidonno_wallet import (
            build_kaidonno_client,
            kaidonno_fetch_balance,
        )

        client = build_kaidonno_client()
        equity, cash = await kaidonno_fetch_balance(client) if client else (0.0, 0.0)
        return f"💵 Live Balance: ${equity:.2f} (Equity) / ${cash:.2f} (Available)"

    return "❌ Unknown action"


__all__ = [
    "K_CALLBACK_PREFIX",
    "KAIDONNO_USERNAME",
    "build_live_kaidonno_panel",
    "build_kaidonno_execution_receipt",
    "build_kaidonno_panel_message",
    "handle_kaidonno_callback",
    "is_kaidonno_user",
]
