"""Telegram broadcast for autonomous whale-trade receipts.

Formats a high-visibility ``AUTO-EXECUTED WHALE TRADE`` receipt (fill price,
order id, quantity, source channel) and posts it to Telegram via the Bot API.
The Kalshi contract deep-link is included as a *secondary monitoring link* only
— execution is already autonomous, so there is no manual-click step.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import Any

logger = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org"


def format_execution_alert(receipt: Mapping[str, Any]) -> str:
    """Render a compact Telegram receipt from an ``ExecutionReceipt`` mapping."""
    ticker = receipt.get("ticker") or "?"
    timeframe = receipt.get("timeframe") or "?"
    side = str(receipt.get("side") or "?").upper()
    count = receipt.get("count") or 0
    price = float(receipt.get("price") or 0.0)
    order_id = receipt.get("order_id") or "—"
    username = receipt.get("whale_username") or receipt.get("source") or "whale"
    channel = receipt.get("channel") or "unknown"
    status = str(receipt.get("status") or "").upper()
    url = receipt.get("url") or ""

    lines = [
        "👑💥🚨 AUTO-EXECUTED WHALE TRADE",
        f"Market: {ticker} ({timeframe})",
        f"Side: {side} | Quantity: {int(count)} contracts",
        f"Fill Price: ${price:.2f} | Order ID: {order_id}",
        f"Source: {username} ({channel})",
    ]
    if status:
        lines.append(f"Status: {status}")
    if url:
        lines.append(f"🔗 Monitor: {url}")
    return "\n".join(lines)


class TelegramNotifier:
    """Minimal Telegram Bot API sender (httpx), fail-open on any network error."""

    def __init__(
        self,
        bot_token: str | None = None,
        chat_id: str | None = None,
    ) -> None:
        self.bot_token = bot_token if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN", "")
        self.chat_id = chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID", "")

    @property
    def configured(self) -> bool:
        return bool(self.bot_token) and bool(self.chat_id)

    async def _post(self, method: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        """POST a Bot API ``method``; return the decoded ``result`` or ``None``.

        Fail-open: any network/API error logs a warning and returns ``None`` so
        the trading pipeline is never blocked by a Telegram outage.
        """
        if not self.configured:
            logger.info("Telegram not configured — suppressing %s", method)
            return None
        import httpx

        url = f"{TELEGRAM_API}/bot{self.bot_token}/{method}"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(url, json=payload)
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:  # noqa: BLE001 - alerts must never crash the pipeline
            logger.warning("Telegram %s failed: %s", method, exc)
            return None
        if isinstance(data, dict) and data.get("ok"):
            result = data.get("result")
            return result if isinstance(result, dict) else {}
        logger.warning("Telegram %s rejected: %s", method, str(data)[:400])
        return None

    async def send(
        self,
        text: str,
        *,
        disable_preview: bool = False,
        parse_mode: str | None = "HTML",
    ) -> bool:
        """Post ``text`` to Telegram. Returns True on success (False on failure)."""
        return (
            await self.send_message(
                text, disable_preview=disable_preview, parse_mode=parse_mode
            )
        ) is not None

    async def send_message(
        self,
        text: str,
        *,
        disable_preview: bool = False,
        parse_mode: str | None = "HTML",
        reply_markup: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Post ``text`` and return the Telegram ``Message`` object.

        The ``Message`` carries ``message_id`` so callers can later patch the
        same bubble in place via :meth:`edit_message_text` (the two-phase
        deterministic-blurb-then-Ollama-blurb upgrade).
        """
        from btc_edge.telegram_routing import guard_outbound_chat

        payload: dict[str, Any] = {
            "chat_id": guard_outbound_chat(self.chat_id, text),
            "text": text,
            "disable_web_page_preview": disable_preview,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup:
            payload["reply_markup"] = dict(reply_markup)
        return await self._post("sendMessage", payload)

    async def edit_message_text(
        self,
        message_id: int,
        text: str,
        *,
        disable_preview: bool = False,
        parse_mode: str | None = "HTML",
        reply_markup: Mapping[str, Any] | None = None,
    ) -> bool:
        """Patch an existing Telegram bubble in place (``editMessageText``).

        Used to swap the deterministic tactical blurb for the Ollama blurb
        without spamming a second message. Returns True on success.
        """
        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "message_id": int(message_id),
            "text": text,
            "disable_web_page_preview": disable_preview,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup:
            payload["reply_markup"] = dict(reply_markup)
        return await self._post("editMessageText", payload) is not None

    async def send_execution_receipt(self, receipt: Mapping[str, Any]) -> bool:
        return await self.send(format_execution_alert(receipt), parse_mode=None)
