"""Telegram inline controls for per-account Shark asset/risk toggles.

Pure keyboard builders plus a synchronous action dispatcher, so the DM console
can render/edit in place (``edit_message_text`` + ``answer_callback_query``) and
the verification suite can drive the exact same code paths with no live bot.
Callbacks use the dedicated ``shark_ctrl:`` prefix, so they never collide with
the existing ``w_cfg:`` / ``s_c:`` namespaces.
"""

from __future__ import annotations

from typing import Any

from btc_edge.kings_picks.wallet_store import (
    RESERVE_CHOICES,
    TRADABLE_ASSETS,
    WalletConfig,
    WalletConfigStore,
)

SHARK_CTRL_PREFIX = "shark_ctrl:"


def _sc(key: Any, action: str) -> str:
    """Build a ``shark_ctrl:{action}:{ACCOUNT}`` payload — account rides the LAST
    segment so the handler can target the CURRENTLY VIEWED account (not just the
    tapper's own). ``papermode``/``paper_stats`` stay global but still carry the
    key so the re-rendered menu shows the right account's Shark state."""
    return f"{SHARK_CTRL_PREFIX}{action}:{str(key).strip().upper()}"


#: One-tap asset presets.
PRESETS: dict[str, dict[str, bool]] = {
    "BTC_ONLY": {"BTC": True, "ETH": False, "SOL": False, "XRP": False, "GOLD": False},
    "MAJORS": {"BTC": True, "ETH": True, "SOL": True, "XRP": False, "GOLD": False},
    "ALL": {"BTC": True, "ETH": True, "SOL": True, "XRP": True, "GOLD": True},
}


def _asset_enabled(cfg: WalletConfig, asset: str) -> bool:
    return bool(getattr(cfg, f"trade_{asset.lower()}", False))


def asset_label(cfg: WalletConfig, asset: str) -> str:
    """``✅ BTC`` / ``❌ BTC`` for the live toggle buttons."""
    return f"{'✅' if _asset_enabled(cfg, asset) else '❌'} {asset}"


def build_asset_keyboard(cfg: WalletConfig) -> dict[str, Any]:
    key = str(cfg.account_key).strip().upper()
    rows: list[list[dict[str, str]]] = [
        [
            {
                "text": asset_label(cfg, asset),
                "callback_data": _sc(key, f"asset:{asset}"),
            }
            for asset in TRADABLE_ASSETS[i : i + 2]
        ]
        for i in range(0, len(TRADABLE_ASSETS), 2)
    ]
    rows.append(
        [
            {"text": "BTC Only", "callback_data": _sc(key, "preset:BTC_ONLY")},
            {"text": "BTC/ETH/SOL", "callback_data": _sc(key, "preset:MAJORS")},
            {"text": "All Assets", "callback_data": _sc(key, "preset:ALL")},
        ]
    )
    rows.append([{"text": "⬅️ Back", "callback_data": _sc(key, "back")}])
    return {"inline_keyboard": rows}


def build_risk_keyboard(cfg: WalletConfig) -> dict[str, Any]:
    key = str(cfg.account_key).strip().upper()
    maker = "ON" if cfg.maker_only_mode else "OFF"
    band = "ON" if cfg.strict_price_band else "OFF"
    late = "ON" if cfg.late_window_guard else "OFF"
    reserve_pct = int(round(cfg.locked_reserve_pct * 100))
    return {
        "inline_keyboard": [
            [
                {
                    "text": f"Post-Only Maker ($0 Fee): {maker}",
                    "callback_data": _sc(key, "maker_only"),
                }
            ],
            [
                {
                    "text": f"Block 70¢-90¢ Trap Band: {band}",
                    "callback_data": _sc(key, "strict_band"),
                }
            ],
            [
                {
                    "text": f"Late-Window Guard (90s): {late}",
                    "callback_data": _sc(key, "late_guard"),
                }
            ],
            [
                {
                    "text": f"Cash Reserve Floor: {reserve_pct}%",
                    "callback_data": _sc(key, "reserve_cycle"),
                }
            ],
            [{"text": "⬅️ Back", "callback_data": _sc(key, "back")}],
        ]
    }


def paper_summary_text() -> str:
    """The paper ledger's WIN/LOSS summary (for the paper-stats button/command)."""
    from btc_edge.kings_picks.shark_paper_mode import get_shark_paper_ledger

    return get_shark_paper_ledger().format_panel_text()


def build_main_keyboard(cfg: WalletConfig) -> dict[str, Any]:
    key = str(cfg.account_key).strip().upper()
    status = "🟢 Shark Bot: ON" if cfg.shark_bot_enabled else "🔴 Shark Bot: OFF"
    from btc_edge.kings_picks.shark_paper_mode import get_shark_paper_ledger
    from btc_edge.kings_picks.shark_personalities import get as _get_personality

    paper = "ON" if get_shark_paper_ledger().is_paper_mode() else "OFF"
    pers = _get_personality(cfg.shark_personality)
    return {
        "inline_keyboard": [
            [{"text": status, "callback_data": _sc(key, "master")}],
            [
                {
                    "text": f"{pers.emoji} Personality: {pers.name}",
                    "callback_data": _sc(key, "personality"),
                }
            ],
            [
                {
                    "text": "🪙 Asset Toggles",
                    "callback_data": _sc(key, "menu:assets"),
                }
            ],
            [
                {
                    "text": "🛡️ Risk & Execution",
                    "callback_data": _sc(key, "menu:risk"),
                }
            ],
            [
                {
                    "text": f"📄 Paper Mode: {paper}",
                    "callback_data": _sc(key, "papermode"),
                }
            ],
            [
                {
                    "text": "📊 Paper Stats",
                    "callback_data": _sc(key, "paper_stats"),
                }
            ],
        ]
    }


def handle_shark_action(
    store: WalletConfigStore,
    account_key: str,
    action: str,
    value: str | None = None,
) -> WalletConfig:
    """Apply one ``shark_ctrl:`` action to ``account_key`` and return the new row.

    ``menu:assets`` / ``menu:risk`` / ``back`` switch the visible menu only and
    never mutate state; every other action persists via the store.
    """
    key = str(account_key).strip().upper()
    if action == "master":
        return store.toggle_shark_bot_enabled(key)
    if action == "personality":
        return store.cycle_shark_personality(key)
    if action.startswith("asset:"):
        return store.toggle_trade_asset(key, action.split(":", 1)[1])
    if action.startswith("preset:"):
        preset = PRESETS.get(action.split(":", 1)[1], {})
        for asset, enabled in preset.items():
            store.set_trade_asset(key, asset, enabled)
        return store.get(key)
    if action == "maker_only":
        return store.set_maker_only_mode(key, not store.get(key).maker_only_mode)
    if action == "strict_band":
        return store.set_strict_price_band(key, not store.get(key).strict_price_band)
    if action == "late_guard":
        return store.set_late_window_guard(key, not store.get(key).late_window_guard)
    if action == "reserve_cycle":
        return store.cycle_reserve_pct(key)
    if action == "papermode":
        from btc_edge.kings_picks.shark_paper_mode import get_shark_paper_ledger

        get_shark_paper_ledger().toggle_paper_mode()
        return store.get(key)
    if action == "paper_flush":
        # Digest flush + send is handled by the callback (which returns the text).
        return store.get(key)
    if action == "paper_stats":
        return store.get(key)  # stats rendered via paper_summary_text()
    # ``menu:assets`` / ``menu:risk`` / ``back`` / unknown — no state change.
    return store.get(key)


def next_menu(action: str) -> str:
    """Which submenu to render after ``action`` (``main`` / ``assets`` / ``risk``)."""
    if action == "menu:assets" or action.startswith(("asset:", "preset:")):
        return "assets"
    if action == "menu:risk" or action in (
        "maker_only",
        "strict_band",
        "late_guard",
        "reserve_cycle",
    ):
        return "risk"
    return "main"


def keyboard_for_menu(cfg: WalletConfig, menu: str) -> dict[str, Any]:
    """Render the inline keyboard for ``menu`` (``main`` / ``assets`` / ``risk``)."""
    if menu == "assets":
        return build_asset_keyboard(cfg)
    if menu == "risk":
        return build_risk_keyboard(cfg)
    return build_main_keyboard(cfg)


def menu_text(cfg: WalletConfig, menu: str) -> str:
    """Short HTML header for the Shark controls submenu."""
    status = "🟢 ON" if cfg.shark_bot_enabled else "🔴 OFF"
    title = {
        "main": "⚙️ Shark Controls",
        "assets": "🪙 Asset Toggles",
        "risk": "🛡️ Risk &amp; Execution",
    }.get(menu, "⚙️ Shark Controls")
    return f"<b>{title}</b>\nShark Bot: {status}"
