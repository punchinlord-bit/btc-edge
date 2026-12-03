"""Reusable Black Pearl Mini App launcher — send + pin in both main server topics.

Posts a clean launch message (inline ``url`` button — NOT a ``web_app`` button,
which Telegram rejects inside supergroups) to both main topic thread ids, then
pins each message so the launcher stays at the top of each topic.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

import httpx

GROUP_CHAT_ID = "-1004487238478"
TOPIC_THREAD_IDS: tuple[int, ...] = (1, 849)
MINI_APP_URL = "https://t.me/cleansebtcbot/blackpearl"
BUTTON_TEXT = "🏴‍☠️ Open The Black Pearl"
TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"

LAUNCH_TEXT = (
    "🏴‍☠️ <b>THE BLACK PEARL</b>\n"
    "Live 15m BTC edge · strike · countdown · Engine P(up) — tap to open:"
)


def _token() -> str:
    return os.getenv("TELEGRAM_BOT_TOKEN", "").strip()


async def _api(method: str, payload: dict[str, Any], timeout: float = 15.0) -> dict[str, Any] | None:
    bot_token = _token()
    if not bot_token:
        return None
    url = TELEGRAM_API.format(token=bot_token, method=method)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, json=payload)
        return resp.json()
    except Exception as exc:  # noqa: BLE001 - network fault must not raise
        return {"ok": False, "description": str(exc)}


async def pin_blackpearl_launchers(
    thread_ids: tuple[int, ...] = TOPIC_THREAD_IDS,
) -> list[dict[str, Any]]:
    """Send + pin the launcher in each topic. Returns one result dict per topic."""
    results: list[dict[str, Any]] = []
    for thread_id in thread_ids:
        result: dict[str, Any] = {
            "thread_id": thread_id, "sent": False, "pinned": False, "error": None,
        }
        # Thread id 1 is the "General" topic: reached by OMITTING message_thread_id
        # (passing message_thread_id=1 is rejected with "message thread not found").
        send_payload: dict[str, Any] = {
            "chat_id": GROUP_CHAT_ID,
            "text": LAUNCH_TEXT,
            "parse_mode": "HTML",
            "reply_markup": {
                "inline_keyboard": [[{"text": BUTTON_TEXT, "url": MINI_APP_URL}]]
            },
        }
        if int(thread_id) != 1:
            send_payload["message_thread_id"] = int(thread_id)
        sent = await _api("sendMessage", send_payload)
        if not sent or not sent.get("ok"):
            result["error"] = (sent or {}).get("description", "sendMessage failed")
            results.append(result)
            continue
        message_id = (sent.get("result") or {}).get("message_id")
        result["sent"] = True
        result["message_id"] = message_id
        if message_id is None:
            result["error"] = "no message_id in sendMessage result"
            results.append(result)
            continue
        pin_payload: dict[str, Any] = {
            "chat_id": GROUP_CHAT_ID,
            "message_id": message_id,
            "disable_notification": True,
        }
        if int(thread_id) != 1:
            pin_payload["message_thread_id"] = int(thread_id)
        pin = await _api("pinChatMessage", pin_payload)
        result["pinned"] = bool(pin and pin.get("ok"))
        if not result["pinned"]:
            result["error"] = (pin or {}).get("description", "pinChatMessage failed")
        results.append(result)
    return results
