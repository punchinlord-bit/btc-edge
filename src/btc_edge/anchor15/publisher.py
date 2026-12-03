"""``@anchor15bot`` Telegram posting — real-time 15m alerts vs article/YouTube digests.

Two separate streams: (1) real-time 15-minute BTC/Kalshi alerts (gated on post-fee
edge + rollover awareness) and (2) scheduled article/YouTube/macro digests. Both
post through the SAME ``@anchor15bot`` token but route to separate chat/topic ids
so an alert never buries a digest (or vice-versa).
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

import httpx

logger = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"


def _token() -> str:
    return os.getenv("ANCHOR15_BOT_TOKEN", "").strip()


def alert_chat_id() -> str:
    return os.getenv("ANCHOR15_ALERT_CHAT_ID", "").strip()


def digest_chat_id() -> str:
    return os.getenv("ANCHOR15_DIGEST_CHAT_ID", "").strip()


def alert_thread_id() -> int | None:
    """Optional forum-topic id for the alert stream (``message_thread_id``)."""
    return _thread_id("ANCHOR15_ALERT_THREAD_ID")


def digest_thread_id() -> int | None:
    """Optional forum-topic id for the digest stream (``message_thread_id``)."""
    return _thread_id("ANCHOR15_DIGEST_THREAD_ID")


def _thread_id(name: str) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _thread_for(chat_id: str) -> int | None:
    """Resolve the forum-topic id for a chat id (alert vs digest)."""
    if chat_id and chat_id == alert_chat_id():
        return alert_thread_id()
    if chat_id and chat_id == digest_chat_id():
        return digest_thread_id()
    return None


async def _api(method: str, payload: dict[str, Any], *, timeout: float = 12.0) -> bool:
    token = _token()
    if not token:
        logger.warning("anchor15: ANCHOR15_BOT_TOKEN missing; %s skipped", method)
        return False
    # FAIL-CLOSED: never POST to Telegram unless ALLOW_LIVE_TELEGRAM=true, and
    # never from a test run. Defense-in-depth, not the only gate.
    from btc_edge.test_env import broadcast_blocked

    block_reason = broadcast_blocked()
    if block_reason:
        logger.warning("anchor15 %s skipped: %s", method, block_reason)
        return False
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(TELEGRAM_API.format(token=token, method=method), json=payload)
        body = resp.json()
        ok = bool(body.get("ok"))
        if not ok:
            logger.warning("anchor15 %s failed: %s", method, body.get("description"))
        return ok
    except Exception as exc:  # noqa: BLE001 - a post must never raise
        logger.warning("anchor15 %s raised: %s", method, exc)
        return False


def _send_payload(chat_id: str, text: str, *, parse_mode: str | None, thread_id: int | None) -> dict[str, Any]:
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if thread_id is not None:
        payload["message_thread_id"] = thread_id
    if parse_mode is not None:
        payload["parse_mode"] = parse_mode
    payload["disable_web_page_preview"] = True
    return payload


async def post_15m_alert(
    *,
    ticker: str,
    side: str,
    p_up: float,
    entry_price: float,
    net_edge: float,
    strike: Any,
    chat_id: str | None = None,
) -> bool:
    """Post a real-time 15m alert to the alert channel/topic."""
    target = chat_id or alert_chat_id()
    if not target:
        logger.warning("anchor15: ANCHOR15_ALERT_CHAT_ID missing; alert skipped")
        return False
    side_up = str(side).lower() in ("up", "yes")
    text = (
        "⚓ <b>ANCHOR 15M SIGNAL</b>\n"
        f"📈 {ticker} — {'UP' if side_up else 'DOWN'}\n"
        f"🎯 P(up): {float(p_up) * 100:.1f}% · Entry: {float(entry_price) * 100:.0f}¢\n"
        f"🧭 Strike: {strike}\n"
        f"📊 Net edge (after fees): {float(net_edge) * 100:+.2f}%"
    )
    return await _api(
        "sendMessage",
        _send_payload(target, text, parse_mode="HTML", thread_id=alert_thread_id()),
    )


async def post_digest(
    *,
    kind: str,
    title: str,
    url: str,
    summary: str = "",
    chat_id: str | None = None,
) -> bool:
    """Post a macro/news/X/article/YouTube digest to the digest channel/topic."""
    target = chat_id or digest_chat_id()
    if not target:
        logger.warning("anchor15: ANCHOR15_DIGEST_CHAT_ID missing; digest skipped")
        return False
    lines = [f"📰 <b>[{str(kind).upper()}] {title}</b>"]
    if summary:
        lines.append(summary)
    if url:
        lines.append(f"🔗 {url}")
    return await _api(
        "sendMessage",
        _send_payload(target, "\n".join(lines), parse_mode=None, thread_id=digest_thread_id()),
    )


async def post_html(chat_id: str, text: str) -> bool:
    """Post a raw pre-formatted HTML message to a chat (used for editions)."""
    if not chat_id:
        return False
    return await _api(
        "sendMessage",
        _send_payload(chat_id, text, parse_mode="HTML", thread_id=_thread_for(chat_id)),
    )


__all__ = [
    "alert_chat_id",
    "alert_thread_id",
    "digest_chat_id",
    "digest_thread_id",
    "post_15m_alert",
    "post_digest",
    "post_html",
]
