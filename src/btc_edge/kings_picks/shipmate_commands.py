"""Telegram control surface for the Tier-3 Shipmate pool.

Adds a self-contained command surface on top of the existing Personal Whale
Control Center without touching the ADMIN or PARTNER lanes:

* ``/addmember /removemember /shipmates``  — Admin-only pool management.
* ``/sync /myaccount /pause /resume``      — per-Shipmate DM self-service.
* **Group leak guard** — a private key pasted into a group chat is deleted
  immediately and never reaches the vault.

Every handler is fault-isolated: a Telegram outage, a bad key or a corrupt
vault row returns a clean message and never raises into the update loop.
"""

from __future__ import annotations

import html
import logging
from typing import Any

from btc_edge.shipmate_vault import (
    Shipmate,
    get_shipmate_registry,
    normalize_kalshi_pem,
    verify_kalshi_credentials,
)

logger = logging.getLogger(__name__)

#: The whale group chat — keys must NEVER be pasted here.
WHALE_GROUP_CHAT_ID = "-1004487238478"

SHIPMATE_COMMANDS = frozenset(
    {
        "/addmember",
        "/removemember",
        "/removeuser",
        "/shipmates",
        "/sync",
        "/myaccount",
        "/pause",
        "/resume",
    }
)

#: Member-facing commands shown in a Shipmate's OWN Telegram [/] menu. Registered
#: per-chat (``scope.type == "chat"``) so the Admin and the Partner never see them.
SHIPMATE_BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("sync", "Link your Kalshi API key (paste the PEM, or attach the .pem file)"),
    ("myaccount", "Show your linked Kalshi account and verified balance"),
    ("pause", "Pause copying of Whale Calls"),
    ("resume", "Resume copying of Whale Calls"),
)

_KEY_MARKER = "-----BEGIN"
_PRIVATE_KEY_HINTS = ("PRIVATE KEY-----", "RSA PRIVATE KEY", "PRIVATE KEY")


def _esc(value: Any) -> str:
    """HTML-escape any operator-supplied string before it reaches Telegram."""
    return html.escape(str(value or ""), quote=False)


def _admin_id() -> str:
    """The Admin's Telegram id (mirrors ``personal_dm_console.admin_chat_id``)."""
    try:
        from btc_edge.kings_picks.personal_dm_console import admin_chat_id

        return admin_chat_id()
    except Exception:  # noqa: BLE001 - fall back to the pinned production id
        return "8462870321"


def _is_admin(user_id: Any) -> bool:
    return str(user_id or "").strip() == _admin_id()


def _looks_like_private_key(text: Any) -> bool:
    """True when ``text`` carries PEM private-key material (BEGIN..KEY)."""
    raw = str(text or "")
    if _KEY_MARKER not in raw:
        return False
    return any(hint in raw for hint in _PRIVATE_KEY_HINTS)


async def _reply(
    chat_id: Any,
    text: str,
    *,
    reply_markup: dict[str, Any] | None = None,
) -> None:
    """Send one HTML message via the shared console transport (never raises)."""
    try:
        from btc_edge.kings_picks.personal_dm_console import send_message

        await send_message(chat_id, text, reply_markup=reply_markup, parse_mode="HTML")
    except Exception as exc:  # noqa: BLE001 - a reply must never break the loop
        logger.warning("shipmate commands: reply failed: %s", exc)


async def register_shipmate_commands(chat_id: Any) -> bool:
    """Show the Shipmate [/] menu in THIS member's private chat only.

    Telegram's ``setMyCommands`` is scoped to the individual chat, so the
    dedicated ``/sync`` / ``/pause`` menu never leaks into the Admin's or the
    Partner's command list. Best-effort: a Telegram outage returns ``False`` and
    the member can still type the commands by hand.
    """
    raw = str(chat_id or "").strip()
    if not raw.lstrip("-").isdigit():
        return False
    try:
        from btc_edge.kings_picks.personal_dm_console import _api

        payload: dict[str, Any] = {
            "commands": [
                {"command": cmd, "description": desc}
                for cmd, desc in SHIPMATE_BOT_COMMANDS
            ],
            "scope": {"type": "chat", "chat_id": int(raw)},
        }
        body = await _api("setMyCommands", payload, timeout=10.0)
        ok = bool(body and body.get("ok"))
        if ok:
            logger.info("shipmate commands: registered [/] menu for chat %s", raw)
        return ok
    except Exception as exc:  # noqa: BLE001 - registering a menu must never raise
        logger.warning("shipmate commands: menu registration failed: %s", exc)
        return False


async def delete_message(chat_id: Any, message_id: Any) -> bool:
    """Delete a message from a chat (used to wipe leaked keys)."""
    if message_id is None:
        return False
    try:
        from btc_edge.kings_picks.personal_dm_console import _api

        body = await _api(
            "deleteMessage",
            {"chat_id": str(chat_id), "message_id": int(message_id)},
            timeout=8.0,
        )
        return bool(body and body.get("ok"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("shipmate commands: deleteMessage failed: %s", exc)
        return False


async def _guard_group_leak(msg: Any, chat_id: Any, text: Any) -> bool:
    """Wipe a leaked key/``/sync`` in a group and warn. True when consumed.

    CRITICAL SECURITY: called BEFORE any command dispatch. A private key that
    lands in the group — pasted as text OR attached as a ``.pem`` document —
    must be deleted from history in the same tick.
    """
    if str(chat_id or "") != WHALE_GROUP_CHAT_ID:
        return False
    raw = str(text or "")
    head = raw.split()[0].lstrip("/").split("@", 1)[0].lower() if raw.strip() else ""
    document = (msg or {}).get("document") if isinstance(msg, dict) else None
    doc_name = (
        str((document or {}).get("file_name") or "").lower()
        if isinstance(document, dict)
        else ""
    )
    key_doc = doc_name.endswith((".pem", ".key", ".p8", ".pkcs8"))
    if head != "sync" and not _looks_like_private_key(raw) and not key_doc:
        return False
    message_id = (msg or {}).get("message_id") if isinstance(msg, dict) else None
    await delete_message(chat_id, message_id)
    logger.warning(
        "shipmate commands: blocked a private-key leak in group %s (message deleted)",
        chat_id,
    )
    await _reply(
        chat_id,
        "⚠️ <b>Security Alert:</b> Never paste or upload API keys in group chat! "
        "Your message was deleted.\n\nOpen a private DM with me and run "
        "<code>/sync</code> there.",
    )
    return True


# --- admin commands -----------------------------------------------------------


async def _handle_addmember(args: list[str], chat_id: Any) -> None:
    """``/addmember <telegram_id> <handle> [scale_pct]`` — pre-authorize a member."""
    if len(args) < 2:
        await _reply(
            chat_id,
            "usage: <code>/addmember &lt;telegram_id&gt; &lt;@handle&gt; [scale_pct]</code>",
        )
        return
    try:
        telegram_id = int(str(args[0]).strip())
    except (TypeError, ValueError):
        await _reply(chat_id, "❌ telegram_id must be an integer.")
        return
    handle = str(args[1]).strip()
    scale = 1.0
    if len(args) >= 3:
        try:
            scale = float(args[2])
        except (TypeError, ValueError):
            await _reply(chat_id, "❌ scale_pct must be a number (e.g. 1.0).")
            return
    try:
        registry = get_shipmate_registry()
        mate = registry.add_member(telegram_id, handle, scale_pct=scale)
    except Exception as exc:  # noqa: BLE001 - admin path must never crash
        logger.error("shipmate /addmember failed: %s", exc)
        await _reply(chat_id, f"❌ Could not add member: {_esc(type(exc).__name__)}")
        return
    # Pre-arm the member's own [/] menu so /sync is discoverable the moment they
    # open the bot (best-effort; re-armed on a successful /sync too).
    await register_shipmate_commands(mate.telegram_id)
    await _reply(
        chat_id,
        f"✅ <b>Shipmate whitelisted</b> (PENDING_SYNC)\n"
        f"• Handle: <b>{_esc(mate.handle)}</b>\n"
        f"• Telegram id: <code>{mate.telegram_id}</code>\n"
        f"• Scale: <b>{mate.scale_pct}x</b>\n"
        f"• 15M: {'ON' if mate.enabled_15m else 'OFF'} | "
        f"1H: {'ON' if mate.enabled_1h else 'OFF'} | "
        f"Whale: {'ON' if mate.whale_enabled else 'OFF'}\n\n"
        f"Forward this to them:\n"
        f"<blockquote>Open a private DM with me and run "
        f"<code>/sync &lt;KALSHI_KEY_ID&gt;</code> then paste your private "
        f"key (or attach the .pem file).</blockquote>",
    )


async def _handle_removemember(args: list[str], chat_id: Any) -> None:
    """``/removemember <telegram_id>`` — scrub keys and deactivate."""
    if not args:
        await _reply(chat_id, "usage: <code>/removemember &lt;telegram_id&gt;</code>")
        return
    try:
        telegram_id = int(str(args[0]).strip())
    except (TypeError, ValueError):
        await _reply(chat_id, "❌ telegram_id must be an integer.")
        return
    try:
        registry = get_shipmate_registry()
        mate = registry.get(telegram_id)
        removed = registry.remove_member(telegram_id)
    except Exception as exc:  # noqa: BLE001
        logger.error("shipmate /removemember failed: %s", exc)
        await _reply(chat_id, f"❌ Could not remove member: {_esc(type(exc).__name__)}")
        return
    if not removed or mate is None:
        await _reply(chat_id, f"❌ No Shipmate with id <code>{telegram_id}</code>.")
        return
    await _reply(
        chat_id,
        f"🗑️ <b>Removed {_esc(mate.handle)}</b> "
        f"(<code>{telegram_id}</code>). Keys wiped, cache hot-reloaded.",
    )


async def _handle_removeuser(args: list[str], chat_id: Any) -> None:
    """``/removeuser <telegram_id>`` — offboard a full-tier tenant AND their wallet.

    Deletes the tenant profile (``data/tenants.db``) AND their ``USER_<id>`` row in
    the admin's wallet settings (``data/wallet_configs.db``) plus any open score
    ledger rows, so a discontinued / non-paying user is removed from auto-wagering
    and never surfaces as a blank member again.
    """
    if not args:
        await _reply(chat_id, "usage: <code>/removeuser &lt;telegram_id&gt;</code>")
        return
    try:
        telegram_id = int(str(args[0]).strip())
    except (TypeError, ValueError):
        await _reply(chat_id, "❌ telegram_id must be an integer.")
        return

    handle = f"user_{telegram_id}"
    tenant_removed = False
    try:
        from btc_edge.kings_picks.tenants import get_tenant_registry

        registry = get_tenant_registry()
        profile = registry.get(telegram_id)
        if profile is not None and profile.username:
            handle = f"@{profile.username}"
        tenant_removed = registry.remove(telegram_id)
    except Exception as exc:  # noqa: BLE001 - admin path must never crash
        logger.error("removeuser tenant removal failed: %s", exc)

    wallet_removed = False
    try:
        from btc_edge.kings_picks.wallet_store import get_wallet_config_store

        wallet_removed = get_wallet_config_store().remove_account(f"USER_{telegram_id}")
    except Exception as exc:  # noqa: BLE001
        logger.error("removeuser wallet removal failed: %s", exc)

    if not tenant_removed and not wallet_removed:
        await _reply(chat_id, f"❌ No member found for id <code>{telegram_id}</code>.")
        return

    await _reply(
        chat_id,
        f"🗑️ <b>Offboarded {_esc(handle)}</b> (<code>{telegram_id}</code>).\n"
        f"• Tenant profile: {'removed' if tenant_removed else 'none'}\n"
        f"• Wallet settings: {'removed' if wallet_removed else 'none'}\n\n"
        f"They are now removed from auto-wagering and the wallet settings.",
    )


def _render_shipmates(registry: Any) -> tuple[str, list[Shipmate]]:
    mates = registry.all_shipmates()
    if not mates:
        return "🚢 <b>Shipmate Pool</b>\n\n<i>No members registered yet.</i>", []
    lines = [f"🚢 <b>Shipmate Pool</b> ({len(mates)} member(s))", ""]
    for mate in mates:
        icon = "🟢" if mate.ready else "🟡"
        lines.append(
            f"{icon} <b>{_esc(mate.handle)}</b> "
            f"(<code>{mate.telegram_id}</code>) · <b>{mate.status}</b>\n"
            f"   scale {mate.scale_pct}x · "
            f"15M {'ON' if mate.enabled_15m else 'OFF'} · "
            f"1H {'ON' if mate.enabled_1h else 'OFF'} · "
            f"Whale {'ON' if mate.whale_enabled else 'OFF'}"
        )
    return "\n".join(lines), mates


async def _shipmates_keyboard(mates: list[Shipmate]) -> dict[str, Any] | None:
    """Inline keyboard: per-member 15M / 1H / active toggles."""
    if not mates:
        return None
    rows: list[list[dict[str, str]]] = []
    for mate in mates[:10]:
        tid = mate.telegram_id
        rows.append(
            [
                {"text": f"15M {mate.handle}", "callback_data": f"ship:t15m:{tid}"},
                {"text": "1H", "callback_data": f"ship:t1h:{tid}"},
                {"text": "⏸" if mate.ready else "▶️", "callback_data": f"ship:tact:{tid}"},
            ]
        )
    return {"inline_keyboard": rows}


async def _handle_shipmates(chat_id: Any) -> None:
    try:
        registry = get_shipmate_registry()
        text, mates = _render_shipmates(registry)
        keyboard = await _shipmates_keyboard(mates)
    except Exception as exc:  # noqa: BLE001
        logger.error("shipmate /shipmates failed: %s", exc)
        await _reply(chat_id, f"❌ Could not list members: {_esc(type(exc).__name__)}")
        return
    await _reply(chat_id, text, reply_markup=keyboard)


# --- member DM commands -------------------------------------------------------


async def _download_document(file_id: str) -> str | None:
    """Fetch a Telegram document's text content (a pasted ``.pem`` file)."""
    try:
        import httpx

        from btc_edge.kings_picks.personal_dm_console import _api, _token

        body = await _api("getFile", {"file_id": str(file_id)}, timeout=15.0)
        if not body or not body.get("ok"):
            return None
        path = str((body.get("result") or {}).get("file_path") or "")
        if not path:
            return None
        url = f"https://api.telegram.org/file/bot{_token()}/{path}"
        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.get(url)
        if resp.status_code != 200:
            return None
        return resp.text
    except Exception as exc:  # noqa: BLE001 - download faults must not raise
        logger.warning("shipmate commands: document download failed: %s", exc)
        return None


def _extract_pem(args: list[str]) -> str:
    """Join the free-form remainder of a ``/sync`` command into one PEM blob."""
    return " ".join(args[1:]).strip()


async def _handle_sync(args: list[str], chat_id: Any, user_id: Any, msg: Any) -> None:
    """``/sync <KEY_ID> [PEM]`` or ``/sync <KEY_ID>`` with a ``.pem`` attachment."""
    registry = get_shipmate_registry()
    raw_id = str(user_id or "").strip()
    mate = registry.get(int(raw_id)) if raw_id.lstrip("-").isdigit() else None
    if mate is None:
        await _reply(
            chat_id,
            "🔒 You are not whitelisted yet. Ask the Admin to run "
            "<code>/addmember</code> with your Telegram id first.",
        )
        return
    if not args:
        await _reply(
            chat_id,
            "usage: <code>/sync &lt;KALSHI_KEY_ID&gt; &lt;PRIVATE_KEY_PEM&gt;</code>\n"
            "…or send <code>/sync &lt;KALSHI_KEY_ID&gt;</code> with the .pem "
            "attached as a file.",
        )
        return

    key_id = str(args[0]).strip()
    pem_raw = _extract_pem(args)
    message_id = (msg or {}).get("message_id") if isinstance(msg, dict) else None
    document = (msg or {}).get("document") if isinstance(msg, dict) else None

    # Wipe the plaintext key from the DM history before doing anything else.
    await delete_message(chat_id, message_id)

    if not pem_raw and isinstance(document, dict):
        file_id = document.get("file_id")
        if file_id:
            pem_raw = await _download_document(str(file_id)) or ""
    if not pem_raw:
        await _reply(chat_id, "❌ No key found. Paste the PEM text or attach the .pem file.")
        return

    try:
        pem = normalize_kalshi_pem(pem_raw)
    except Exception as exc:  # noqa: BLE001 - report, never crash
        await _reply(chat_id, f"❌ Key could not be normalized: {_esc(exc)}")
        return

    valid, balance, error = await verify_kalshi_credentials(key_id, pem)
    if not valid:
        await _reply(
            chat_id,
            f"❌ <b>Kalshi rejected these credentials.</b>\n<code>{_esc(error)}</code>",
        )
        return

    try:
        saved = registry.save_verified_credentials(int(user_id), key_id, pem)
    except Exception as exc:  # noqa: BLE001
        logger.error("shipmate /sync save failed: %s", exc)
        await _reply(
            chat_id, f"❌ Could not save credentials: {_esc(type(exc).__name__)}"
        )
        return
    if saved is None:
        await _reply(
            chat_id, "❌ Your Shipmate row vanished mid-sync. Ask Admin to re-add."
        )
        return

    await _reply(
        chat_id,
        f"✅ <b>Shipmate Account Synced &amp; Hot-Loaded!</b>\n"
        f"• Handle: <b>{_esc(saved.handle)}</b>\n"
        f"• Kalshi Balance: <b>${balance:,.2f}</b>\n"
        f"• Scale: <b>{saved.scale_pct}x</b>\n"
        f"• 15M Engine: <b>{'ON' if saved.enabled_15m else 'OFF'}</b>\n"
        f"• 1H Engine: <b>{'ON' if saved.enabled_1h else 'OFF'}</b>",
    )
    notice = (
        f"🚢 <b>New Shipmate Online:</b> {_esc(saved.handle)} "
        f"(Balance: ${balance:,.2f}) synced and added to execution pool."
    )
    for target in {_admin_id(), WHALE_GROUP_CHAT_ID}:
        try:
            await _reply(target, notice)
        except Exception as exc:  # noqa: BLE001
            logger.warning("shipmate commands: notice to %s failed: %s", target, exc)

    # Arm this member's [/] menu now that we have proof their DM is reachable.
    await register_shipmate_commands(chat_id)


def _lookup(user_id: Any) -> Shipmate | None:
    raw_id = str(user_id or "").strip()
    if not raw_id.lstrip("-").isdigit():
        return None
    try:
        return get_shipmate_registry().get(int(raw_id))
    except Exception as exc:  # noqa: BLE001 - a broken vault yields no account
        logger.error("shipmate lookup failed: %s", exc)
        return None


async def _handle_myaccount(chat_id: Any, user_id: Any) -> None:
    """Show a Shipmate their balance, scale and toggles."""
    mate = _lookup(user_id)
    if mate is None:
        await _reply(chat_id, "🔒 You are not registered as a Shipmate yet.")
        return

    balance_line = "— (not synced)"
    if mate.ready:
        try:
            client = get_shipmate_registry().client_for(mate)
            data = await client.get_balance()
            cents = (data or {}).get("balance")
            if cents is not None:
                balance_line = f"${float(cents) / 100.0:,.2f}"
        except Exception as exc:  # noqa: BLE001 - balance lookups may fail
            balance_line = f"— (lookup failed: {_esc(type(exc).__name__)})"

    await _reply(
        chat_id,
        f"👤 <b>Your Shipmate Account</b>\n"
        f"• Handle: <b>{_esc(mate.handle)}</b>\n"
        f"• Status: <b>{mate.status}</b>\n"
        f"• Kalshi Balance: <b>{balance_line}</b>\n"
        f"• Scale: <b>{mate.scale_pct}x</b>\n"
        f"• 15M Engine: <b>{'ON' if mate.enabled_15m else 'OFF'}</b> "
        f"(<code>/toggle15m</code>)\n"
        f"• 1H Engine: <b>{'ON' if mate.enabled_1h else 'OFF'}</b> "
        f"(<code>/toggle1h</code>)\n"
        f"• Whale calls: <b>{'ON' if mate.whale_enabled else 'OFF'}</b>\n\n"
        f"<code>/pause</code> or <code>/resume</code> to stop/start execution.",
    )


async def _handle_pause_resume(user_id: Any, chat_id: Any, *, active: bool) -> None:
    """Pause/resume a Shipmate's own participation in the execution pool."""
    mate = _lookup(user_id)
    if mate is None:
        await _reply(chat_id, "🔒 You are not registered as a Shipmate yet.")
        return
    try:
        updated = get_shipmate_registry().set_flags(int(user_id), is_active=active)
    except Exception as exc:  # noqa: BLE001
        logger.error("shipmate pause/resume failed: %s", exc)
        await _reply(
            chat_id, f"❌ Could not update your account: {_esc(type(exc).__name__)}"
        )
        return
    if updated is None:
        await _reply(chat_id, "❌ Your Shipmate row could not be updated.")
        return
    await _reply(
        chat_id,
        f"{'▶️ <b>Resumed</b>' if active else '⏸️ <b>Paused</b>'} — "
        f"status is now <b>{updated.status}</b>.",
    )


async def _handle_toggle(chat_id: Any, user_id: Any, lane: str) -> None:
    """Toggle a Shipmate's own 15m / 1h lane from DM."""
    mate = _lookup(user_id)
    if mate is None:
        await _reply(chat_id, "🔒 You are not registered as a Shipmate yet.")
        return
    try:
        registry = get_shipmate_registry()
        if lane == "15m":
            updated = registry.set_flags(int(user_id), enabled_15m=not mate.enabled_15m)
            label = "15M Engine"
        else:
            updated = registry.set_flags(int(user_id), enabled_1h=not mate.enabled_1h)
            label = "1H Engine"
    except Exception as exc:  # noqa: BLE001
        logger.error("shipmate toggle %s failed: %s", lane, exc)
        await _reply(chat_id, f"❌ Could not toggle {lane}: {_esc(type(exc).__name__)}")
        return
    if updated is None:
        await _reply(chat_id, "❌ Your Shipmate row could not be updated.")
        return
    state = updated.enabled_15m if lane == "15m" else updated.enabled_1h
    await _reply(chat_id, f"✅ <b>{label}</b> is now <b>{'ON' if state else 'OFF'}</b>.")


async def handle_shipmate_message(
    user_id: Any,
    username: Any,
    chat_id: Any,
    text: Any,
    msg: Any = None,
) -> bool:
    """Route a Shipmate command. Returns ``True`` when this module consumed it.

    Runs BEFORE the desk narrator in the Telegram poll loop. The group-leak
    guard executes first so a pasted key is never even parsed as a command.
    """
    raw = str(text or "").strip()

    # CRITICAL: the group leak guard runs before EVERYTHING else — even before
    # the empty-text check, so a key uploaded as a document (no caption at all)
    # is still wiped from the group history.
    try:
        if await _guard_group_leak(msg, chat_id, raw):
            return True
    except Exception as exc:  # noqa: BLE001 - the guard must never break the loop
        logger.error("shipmate group-leak guard failed: %s", exc)

    if not raw:
        return False

    head = raw.split()[0].lstrip("/").split("@", 1)[0].strip().lower()
    known = {c.lstrip("/") for c in SHIPMATE_COMMANDS}
    if head not in known and head not in {"toggle15m", "toggle1h"}:
        return False
    args = raw.split()[1:]

    try:
        if head in {"addmember", "removemember", "removeuser", "shipmates"}:
            if not _is_admin(user_id):
                await _reply(chat_id, "❌ Access denied. Admin only.")
                return True
            if head == "addmember":
                await _handle_addmember(args, chat_id)
            elif head == "removemember":
                await _handle_removemember(args, chat_id)
            elif head == "removeuser":
                await _handle_removeuser(args, chat_id)
            else:
                await _handle_shipmates(chat_id)
            return True
        if head == "sync":
            await _handle_sync(args, chat_id, user_id, msg)
            return True
        if head == "myaccount":
            await _handle_myaccount(chat_id, user_id)
            return True
        if head == "pause":
            await _handle_pause_resume(user_id, chat_id, active=False)
            return True
        if head == "resume":
            await _handle_pause_resume(user_id, chat_id, active=True)
            return True
        if head == "toggle15m":
            await _handle_toggle(chat_id, user_id, "15m")
            return True
        if head == "toggle1h":
            await _handle_toggle(chat_id, user_id, "1h")
            return True
    except Exception as exc:  # noqa: BLE001 - never raise into the poll loop
        logger.error("shipmate command /%s failed: %s", head, exc)
        await _reply(chat_id, f"❌ Command failed: {_esc(type(exc).__name__)}")
        return True
    return False


async def handle_shipmate_callback(data: str, chat_id: Any) -> bool:
    """Handle ``ship:t15m:<id>`` / ``ship:t1h:<id>`` / ``ship:tact:<id>`` buttons."""
    if not str(data or "").startswith("ship:"):
        return False
    try:
        _prefix, action, raw_id = str(data).split(":", 2)
        telegram_id = int(raw_id)
    except (TypeError, ValueError):
        return True
    try:
        registry = get_shipmate_registry()
        mate = registry.get(telegram_id)
        if mate is not None:
            if action == "t15m":
                registry.set_flags(telegram_id, enabled_15m=not mate.enabled_15m)
            elif action == "t1h":
                registry.set_flags(telegram_id, enabled_1h=not mate.enabled_1h)
            elif action == "tact":
                registry.set_flags(telegram_id, is_active=not mate.ready)
        text, mates = _render_shipmates(registry)
        await _reply(chat_id, text, reply_markup=await _shipmates_keyboard(mates))
    except Exception as exc:  # noqa: BLE001
        logger.error("shipmate callback %s failed: %s", data, exc)
    return True


__all__ = [
    "SHIPMATE_BOT_COMMANDS",
    "SHIPMATE_COMMANDS",
    "WHALE_GROUP_CHAT_ID",
    "delete_message",
    "handle_shipmate_callback",
    "handle_shipmate_message",
    "register_shipmate_commands",
]


