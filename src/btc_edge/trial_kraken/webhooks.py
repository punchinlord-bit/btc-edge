"""Trial Kraken Discord webhook delivery — non-blocking async + retry backoff.

Strictly separated from the paid Telegram/Discord channels: this posts ONLY to
``TRIAL_KRAKEN_DISCORD_WEBHOOK_URL`` (anonymized/aggregated fleet stats), with
exponential backoff on 429/5xx and a hard timeout so a slow webhook can never
block the fan-out.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

MAX_RETRIES = 3
TIMEOUT_SEC = 10.0


class DiscordWebhookDispatcher:
    """Fire-and-forget Discord webhook sender (retry + backoff, isolated)."""

    def __init__(
        self,
        *,
        url: str | None = None,
        transport: Callable[..., Any] | None = None,
    ) -> None:
        self.url = (url or os.getenv("TRIAL_KRAKEN_DISCORD_WEBHOOK_URL") or "").strip()
        self.transport = transport or _default_transport

    @property
    def configured(self) -> bool:
        return bool(self.url)

    async def send(self, text: str) -> bool:
        """Non-blocking: spawn a task so the caller never waits on Discord."""
        if not self.configured:
            return False
        asyncio.create_task(self._send_with_retry(text))
        return True

    async def _send_with_retry(self, text: str) -> bool:
        for attempt in range(MAX_RETRIES):
            try:
                status, body = await asyncio.wait_for(
                    self.transport(self.url, text), timeout=TIMEOUT_SEC
                )
                if status in (200, 204):
                    return True
                if status == 429 or status >= 500:
                    await asyncio.sleep(2 ** attempt * 0.5)
                    continue
                logger.warning("trial webhook rejected HTTP %s: %s", status, body[:160])
                return False
            except Exception as exc:  # noqa: BLE001 - a webhook failure must never raise
                logger.warning("trial webhook send failed (attempt %d): %s", attempt + 1, exc)
                await asyncio.sleep(2 ** attempt * 0.5)
        return False


async def _default_transport(url: str, text: str) -> tuple[int, str]:
    import httpx

    async with httpx.AsyncClient(timeout=TIMEOUT_SEC) as cli:
        resp = await cli.post(url, json={"content": text})
        return resp.status_code, resp.text


__all__ = ["DiscordWebhookDispatcher"]
