"""Quartermaster toggle UI for the personal console.

Exposes the per-wallet Quartermaster config (master switch + the four sub-toggles)
as Telegram inline buttons, backed by :class:`QuartermasterConfigStore`. Every
wallet defaults to ``enabled=False`` (bypass Quartermaster) until the operator
flips it on — so a paid user's existing baseline flow is never disturbed.

Payload namespace is ``qm_cfg:<action>:<ACCOUNT>``; the sub-toggle buttons are
only rendered once the master switch is ON (they are inactive while disabled).
"""

from __future__ import annotations

import logging
from typing import Any

from btc_edge.quartermaster.stores import QuartermasterConfigStore

logger = logging.getLogger(__name__)

QM_CALLBACK_PREFIX = "qm_cfg:"

#: Short action -> Quartermaster config field.
_FIELD_BY_ACTION: dict[str, str] = {
    "enabled": "enabled",
    "dip": "dip_stalking_enabled",
    "ai": "ai_validation_enabled",
    "bailout": "dead_money_bailout_enabled",
    "profit": "early_profit_lock_enabled",
}

_LABEL_BY_ACTION: dict[str, tuple[str, str]] = {
    "enabled": ("⚓ Quartermaster", "🛡️"),
    "dip": ("📉 Dip-stalk", "📉"),
    "ai": ("🤖 AI validation", "🤖"),
    "bailout": ("🛟 Dead-money bailout", "🛟"),
    "profit": ("💰 Early profit lock", "💰"),
}

_STORE: QuartermasterConfigStore | None = None


def _store() -> QuartermasterConfigStore:
    global _STORE
    if _STORE is None:
        _STORE = QuartermasterConfigStore()
    return _STORE


def reset_store() -> None:
    """Drop the cached store so tests (and reconnects) can point it elsewhere."""
    global _STORE
    if _STORE is not None:
        try:
            _STORE.close()
        except Exception:  # noqa: BLE001 - best-effort teardown
            pass
    _STORE = None


def get_config(wallet_id: str):
    """Return the Quartermaster config for ``wallet_id`` (defaults to disabled)."""
    return _store().get(wallet_id)


def build_quartermaster_text(account_key: str) -> str:
    """The Quartermaster status block for one account (HTML for the console)."""
    cfg = get_config(account_key)
    master = "🟢 ON" if cfg.enabled else "🔴 OFF"
    lines = [
        "⚓ <b>QUARTERMASTER</b> (execution guard)",
        f"🛡️ Master: {master}",
    ]
    if cfg.enabled:
        lines.append(f"📉 Dip-stalk: {'🟢 ON' if cfg.dip_stalking_enabled else '🔴 OFF'}")
        lines.append(f"🤖 AI validation: {'🟢 ON' if cfg.ai_validation_enabled else '🔴 OFF'}")
        lines.append(
            f"🛟 Dead-money bailout: {'🟢 ON' if cfg.dead_money_bailout_enabled else '🔴 OFF'}"
        )
        lines.append(
            f"💰 Early profit lock: {'🟢 ON' if cfg.early_profit_lock_enabled else '🔴 OFF'}"
        )
    else:
        lines.append("   (OFF — baseline execution, no Quartermaster)")
    return "\n".join(lines)


def build_quartermaster_plain_text(account_key: str) -> str:
    """The Quartermaster status block as PLAIN text (for the ``/wallet`` panel)."""
    cfg = get_config(account_key)
    master = "🟢 ON" if cfg.enabled else "🔴 OFF (default)"
    lines = [f"⚓ Quartermaster (execution guard): {master}"]
    if cfg.enabled:
        lines.append(
            f"   📉 Dip-stalk: {'🟢 ON' if cfg.dip_stalking_enabled else '🔴 OFF'}"
            f"  ·  🤖 AI: {'🟢 ON' if cfg.ai_validation_enabled else '🔴 OFF'}"
        )
        lines.append(
            f"   🛟 Bailout: {'🟢 ON' if cfg.dead_money_bailout_enabled else '🔴 OFF'}"
            f"  ·  💰 Profit lock: {'🟢 ON' if cfg.early_profit_lock_enabled else '🔴 OFF'}"
        )
    return "\n".join(lines)


def quartermaster_button_rows(account_key: str) -> list[list[dict[str, str]]]:
    """The Quartermaster toggle rows for ``account_key``.

    The master switch is always shown. The four sub-toggles are only shown when
    ``enabled`` is ON (they are inactive otherwise). Every label shows the CURRENT
    state and the payload flips it on tap.
    """
    key = str(account_key or "ADMIN").strip().upper()
    cfg = get_config(key)
    prefix = QM_CALLBACK_PREFIX
    rows: list[list[dict[str, str]]] = []

    def _toggle(action: str, current: bool) -> dict[str, str]:
        label, _icon = _LABEL_BY_ACTION[action]
        state = "🟢 ON" if current else "🔴 OFF"
        return {
            "text": f"{label}: {state}",
            "callback_data": f"{prefix}{action}:{key}",
        }

    rows.append([_toggle("enabled", cfg.enabled)])
    if cfg.enabled:
        rows.append(
            [
                _toggle("dip", cfg.dip_stalking_enabled),
                _toggle("ai", cfg.ai_validation_enabled),
            ]
        )
        rows.append(
            [
                _toggle("bailout", cfg.dead_money_bailout_enabled),
                _toggle("profit", cfg.early_profit_lock_enabled),
            ]
        )
    return rows


async def handle_quartermaster_callback(
    payload: str, user_id: Any, username: Any, chat_id: Any
) -> str:
    """Apply one ``qm_cfg:`` toggle. Returns a receipt line. Never raises."""
    if not str(payload or "").startswith(QM_CALLBACK_PREFIX):
        return "❌ Invalid Quartermaster callback"
    parts = str(payload)[len(QM_CALLBACK_PREFIX):].split(":")
    action = parts[0].strip().lower() if parts else ""
    account = parts[1].strip().upper() if len(parts) > 1 else "ADMIN"
    field = _FIELD_BY_ACTION.get(action)
    if field is None:
        return f"❌ Unknown Quartermaster toggle: {action!r}"

    cfg = get_config(account)
    current = bool(getattr(cfg, field))
    new_value = not current
    cfg = _store().set_toggle(account, field, new_value)
    label, _icon = _LABEL_BY_ACTION[action]
    state = "🟢 ON" if new_value else "🔴 OFF"
    return f"✅ {account} Quartermaster — {label}: {state}"
