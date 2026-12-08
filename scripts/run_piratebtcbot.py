"""@piratebtcbot long-poller + public-channel join welcome handler.

Runs the public customer-onboarding bot as a single managed process:

* reads ``PIRATEBTCBOT_TOKEN`` from the environment (exits cleanly if missing),
* registers ``setMyCommands`` for /start /plans /stats /support,
* runs an async ``getUpdates`` long-poller with ``allowed_updates`` =
  [message, chat_member, my_chat_member] and persistent offset advancement so
  updates are never replayed or dropped on a network hiccup,
* dispatches /start /plans /stats /support to ``public_funnel`` handlers and wires
  ``build_new_member_welcome_handler`` for ``chat_member`` and
  ``message.new_chat_members`` join events.

Single-instance is enforced by a PID lock file (``data/piratebtcbot.pid``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Callable

import httpx

from dotenv import load_dotenv

# Load .env so PIRATEBTCBOT_TOKEN (and any other config) is in os.environ before
# any handler reads it — mirroring run_engine.py's load_dotenv() bootstrap.
load_dotenv(override=True)

ROOT = Path(__file__).resolve().parent.parent
TOKEN_ENV = "PIRATEBTCBOT_TOKEN"
API = "https://api.telegram.org/bot{token}/{method}"
PID_FILE = os.path.join("data", "piratebtcbot.pid")
OFFSET_FILE = os.path.join("data", "piratebtcbot_offset.json")

BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("start", "System architecture, live record & pricing"),
    ("plans", "Plans & pricing breakdown"),
    ("stats", "Live W/L record & tracked P&L"),
    ("support", "Talk to admin / support"),
)
ALLOWED_UPDATES = ["message", "chat_member", "my_chat_member", "callback_query"]

logger = logging.getLogger("piratebtcbot")


# --- single-instance PID lock ------------------------------------------------

def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_pid_lock(pid_file: str = PID_FILE, *, pid: int | None = None) -> bool:
    """Return True when this process holds the single-instance lock."""
    os.makedirs(os.path.dirname(pid_file) or ".", exist_ok=True)
    my_pid = int(pid if pid is not None else os.getpid())
    try:
        fd = os.open(pid_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(my_pid).encode())
        os.close(fd)
        return True
    except FileExistsError:
        try:
            with open(pid_file) as f:
                old_pid = int(f.read().strip() or 0)
        except (ValueError, OSError):
            old_pid = 0
        if old_pid and _pid_alive(old_pid):
            return False
        try:
            os.remove(pid_file)
        except OSError:
            return False
        return acquire_pid_lock(pid_file, pid=my_pid)


def release_pid_lock(pid_file: str = PID_FILE) -> None:
    try:
        os.remove(pid_file)
    except OSError:
        pass


# --- offset persistence ------------------------------------------------------

def _load_offset(offset_file: str = OFFSET_FILE) -> int:
    try:
        with open(offset_file) as f:
            return int(json.load(f).get("offset", 0) or 0)
    except (OSError, ValueError, json.JSONDecodeError):
        return 0


def _save_offset(offset: int, offset_file: str = OFFSET_FILE) -> None:
    os.makedirs(os.path.dirname(offset_file) or ".", exist_ok=True)
    with open(offset_file, "w") as f:
        json.dump({"offset": int(offset)}, f)


# --- update routing (pure, testable) -----------------------------------------

def _command_of(text: str) -> str:
    raw = (text or "").strip()
    if not raw.startswith("/"):
        return ""
    return raw.split()[0].split("@", 1)[0].lstrip("/").strip().lower()


async def route_command(
    command: str,
    chat_id: Any,
    *,
    send: Callable[..., Any],
    snapshot_fn: Callable[[], dict[str, Any]] | None = None,
) -> bool:
    from btc_edge.kings_picks import public_funnel as pf

    cmd = _command_of(command)
    if cmd == "start":
        return await pf.handle_start_command(chat_id, send=send, snapshot_fn=snapshot_fn)
    if cmd == "plans":
        # Send the CLICKABLE membership tiers (picks / full / lifetime) so a
        # prospect can tap a tier and proceed to the "ways to pay" card — the old
        # text-only card gave no reaction when they tried to "click" a plan.
        from btc_edge.kings_picks import paybot

        await send(
            chat_id,
            paybot.tier_selection_text(),
            reply_markup=paybot.tier_selection_keyboard(),
        )
        return True
    if cmd == "stats":
        return await pf.handle_stats_command(chat_id, send=send, snapshot_fn=snapshot_fn)
    if cmd == "support":
        return await pf.handle_support_command(chat_id, send=send)
    return False


async def dispatch_update(
    update: dict[str, Any],
    *,
    send: Callable[..., Any],
    snapshot_fn: Callable[[], dict[str, Any]] | None = None,
) -> bool:
    """Route one Telegram update (message / chat_member / my_chat_member)."""
    from btc_edge.kings_picks import public_funnel as pf

    msg = update.get("message") or update.get("edited_message")
    if msg:
        chat_id = (msg.get("chat") or {}).get("id")
        text = msg.get("text") or ""
        if text.startswith("/"):
            return await route_command(text, chat_id, send=send, snapshot_fn=snapshot_fn)
        new_members = msg.get("new_chat_members")
        if new_members:
            handler = pf.build_new_member_welcome_handler(send, snapshot_fn=snapshot_fn)
            return await handler(new_members, chat_id)
        return False

    cm = update.get("chat_member") or update.get("my_chat_member")
    if cm:
        new_cm = cm.get("new_chat_member") or {}
        old_cm = cm.get("old_chat_member") or {}
        new_status = str(new_cm.get("status") or "").lower()
        old_status = str(old_cm.get("status") or "").lower()
        user = new_cm.get("user") or cm.get("from")
        chat_id = (cm.get("chat") or {}).get("id")
        if new_status == "member" and old_status in ("left", "kicked") and user:
            if pf.should_welcome_join(user, old_status):
                handler = pf.build_new_member_welcome_handler(send, snapshot_fn=snapshot_fn)
                return await handler([user], chat_id)
        return False
    return False


# --- Telegram plumbing -------------------------------------------------------

async def _set_my_commands(token: str) -> bool:
    payload = {"commands": [{"command": c, "description": d} for c, d in BOT_COMMANDS]}
    async with httpx.AsyncClient(timeout=15) as cli:
        resp = await cli.post(API.format(token=token, method="setMyCommands"), json=payload)
    return bool(resp.status_code < 300)


async def _send_factory(token: str) -> Callable[..., Any]:
    async def send(chat_id, text, *, parse_mode: str | None = "HTML", reply_markup=None):
        payload: dict[str, Any] = {"chat_id": str(chat_id), "text": text}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup:
            payload["reply_markup"] = reply_markup
        async with httpx.AsyncClient(timeout=15) as cli:
            resp = await cli.post(
                API.format(token=token, method="sendMessage"), json=payload
            )
        return resp.json()

    return send


# --- paybot (membership purchase) callback handling --------------------------
# The @piratebtcbot /plans flow renders the three clickable membership tiers
# (picks / full / lifetime). Tapping a tier must react: this answers the query,
# edits the card to the "ways to pay" view, and (on "I sent payment") alerts the
# operator. Without ``callback_query`` in ALLOWED_UPDATES and this handler, the
# lifetime / 30-day buttons silently do nothing.

async def _answer_callback(token: str, callback_id: Any, text: str | None = None) -> None:
    payload: dict[str, Any] = {"callback_query_id": str(callback_id)}
    if text:
        payload["text"] = text
    async with httpx.AsyncClient(timeout=15) as cli:
        await cli.post(API.format(token=token, method="answerCallbackQuery"), json=payload)


async def _edit_message(token: str, chat_id: Any, message_id: Any, text: str, reply_markup: Any = None) -> None:
    payload: dict[str, Any] = {
        "chat_id": str(chat_id),
        "message_id": int(message_id),
        "text": text,
        "parse_mode": "HTML",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    async with httpx.AsyncClient(timeout=15) as cli:
        await cli.post(API.format(token=token, method="editMessageText"), json=payload)


async def handle_paybot_callback(token: str, cbq: dict[str, Any], send: Callable[..., Any]) -> bool:
    """Route one ``pay:`` inline-button press from the @piratebtcbot poller.

    Mirrors ``personal_dm_console.handle_paybot_callback`` but uses the
    @piratebtcbot token so the public bot owns its own purchase flow.
    """
    from btc_edge.kings_picks import paybot

    data = str(cbq.get("data") or "")
    if not data.startswith(paybot.PAYBOT_CALLBACK_PREFIX):
        return False
    cb_id = str(cbq.get("id") or "")
    frm = cbq.get("from") or {}
    chat = (cbq.get("message") or {}).get("chat") or {}
    mid = (cbq.get("message") or {}).get("message_id")
    action, tier = paybot.parse_paybot_callback(data)
    user_id = frm.get("id")
    username = frm.get("username")
    try:
        if action == "tier":
            await _answer_callback(token, cb_id, "💳 Choose yer payment method:")
            if chat.get("id") and mid:
                await _edit_message(
                    token, chat["id"], mid,
                    paybot.payment_card_text(tier),
                    paybot.payment_card_keyboard(tier),
                )
            else:
                await send(
                    chat.get("id") or str(user_id),
                    paybot.payment_card_text(tier),
                    reply_markup=paybot.payment_card_keyboard(tier),
                )
            return True
        if action == "sent":
            await _answer_callback(token, cb_id, "📨 Payment note received!")
            if chat.get("id") and mid:
                await _edit_message(token, chat["id"], mid, paybot.sent_receipt_text(tier))
            else:
                await send(chat.get("id") or str(user_id), paybot.sent_receipt_text(tier))
            # Alert the operator (uses the operator's Telegram id from env).
            admin_id = os.getenv("TELEGRAM_ADMIN_ID", "").strip()
            if admin_id:
                await send(admin_id, paybot.admin_notice_text(user_id, username, tier))
            return True
    except Exception as exc:  # noqa: BLE001 - a pay tap must never break the poller
        logger.warning("piratebtcbot: paybot callback failed (%r): %s", data, exc)
    await _answer_callback(token, cb_id)
    return True


async def plans_selection_text() -> str:
    from btc_edge.kings_picks import paybot

    return paybot.tier_selection_text()


async def plans_selection_keyboard() -> dict[str, Any]:
    from btc_edge.kings_picks import paybot

    return paybot.tier_selection_keyboard()


# --- main poller -------------------------------------------------------------

async def _poller(token: str) -> None:
    from btc_edge.kings_picks.public_funnel import get_public_performance_snapshot

    send = await _send_factory(token)
    offset = _load_offset()
    logger.info("piratebtcbot: poller starting at offset %d", offset)

    while True:
        try:
            params: dict[str, Any] = {"timeout": 30, "allowed_updates": ALLOWED_UPDATES}
            if offset:
                params["offset"] = offset
            async with httpx.AsyncClient(timeout=45) as cli:
                resp = await cli.post(API.format(token=token, method="getUpdates"), json=params)
            body = resp.json() if resp.status_code < 300 else {}
            updates = body.get("result") or []
            for upd in updates:
                upd_id = int(upd.get("update_id") or 0)
                try:
                    cbq = upd.get("callback_query")
                    if cbq:
                        # Inline-button press (paybot membership purchase flow).
                        await handle_paybot_callback(token, cbq, send)
                    else:
                        await dispatch_update(
                            upd, send=send, snapshot_fn=get_public_performance_snapshot
                        )
                except Exception as exc:  # noqa: BLE001 - one bad update never kills the poller
                    logger.warning("piratebtcbot: dispatch failed for update %s: %s", upd_id, exc)
                if upd_id >= offset:
                    offset = upd_id + 1
            if updates:
                _save_offset(offset)
        except Exception as exc:  # noqa: BLE001 - network hiccup, retry on next tick
            logger.warning("piratebtcbot: getUpdates failed: %s", exc)
            await asyncio.sleep(5.0)


async def _amain() -> int:
    token = os.getenv(TOKEN_ENV, "").strip()
    if not token:
        print(f"FAIL: {TOKEN_ENV} is not set in the environment.", file=sys.stderr)
        return 1
    if not acquire_pid_lock():
        print("FAIL: another @piratebtcbot instance is already running.", file=sys.stderr)
        return 1
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx logs full request URLs (which embed the bot token) at INFO — suppress it
    # so the token never leaks into the log file.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        await _set_my_commands(token)
        await _poller(token)
    finally:
        release_pid_lock()
    return 0


def main() -> int:
    try:
        return asyncio.run(_amain())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())

