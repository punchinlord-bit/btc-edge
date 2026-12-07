"""Non-blocking Discord webhook publisher (``asyncio.Queue`` + rate-limit aware).

All Discord outbound publishing runs through a background queue worker with a
3-second HTTP timeout so a slow/down/rate-limited Discord can NEVER block the
Kalshi/Telegram execution loop. Respects Discord's per-webhook rate-limit bucket
(``X-RateLimit-Remaining`` / ``X-RateLimit-Reset-After``), sleeps ``retry_after``
on HTTP 429 and retries exactly once, and NEVER retries HTTP 400/403 (prevents the
10,000-invalid-requests/10m Cloudflare IP ban).

Webhook URLs are read from ``.env`` keys (``DISCORD_WEBHOOK_*``) — never hardcoded.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)

TIMEOUT_SEC = 3.0
MAX_RETRIES_ON_429 = 1

# Embed colors (Discord integer form).
COLOR_GREEN = 0x2ECC71
COLOR_RED = 0xE74C3C
COLOR_GOLD = 0xF1C40F
COLOR_ORANGE = 0xE67E22

# channel -> .env webhook key name
WEBHOOK_PUBLIC_BTC = "DISCORD_WEBHOOK_PUBLIC_BTC"
WEBHOOK_PUBLIC_ALTS = "DISCORD_WEBHOOK_PUBLIC_ALTS"
WEBHOOK_NEWS = "DISCORD_WEBHOOK_NEWS"
WEBHOOK_PUBLIC_RECAPS = "DISCORD_WEBHOOK_PUBLIC_RECAPS"
WEBHOOK_CHARTS = "DISCORD_WEBHOOK_CHARTS"
WEBHOOK_PUBLIC_LEDGER = "DISCORD_WEBHOOK_PUBLIC_LEDGER"
WEBHOOK_VIP_WHALE_LEDGER = "DISCORD_WEBHOOK_VIP_WHALE_LEDGER"
WEBHOOK_VIP_KRAKEN = "DISCORD_WEBHOOK_VIP_KRAKEN"
WEBHOOK_VIP_RECEIPTS = "DISCORD_WEBHOOK_VIP_RECEIPTS"
WEBHOOK_VIP_ALERTS = "DISCORD_WEBHOOK_VIP_ALERTS"
WEBHOOK_DUNE_CALLS = "DISCORD_WEBHOOK_DUNE_CALLS"
WEBHOOK_SPORTS_NEWS = "DISCORD_WEBHOOK_SPORTS_NEWS"
WEBHOOK_SPORTS_LEDGER = "DISCORD_WEBHOOK_SPORTS_LEDGER"
WEBHOOK_ADMIN_TELEMETRY = "DISCORD_WEBHOOK_ADMIN_TELEMETRY"

# Black Pearl (provisioned server) ledger + call rooms.
WEBHOOK_PNL_SCORECARDS = "DISCORD_WEBHOOK_PNL_SCORECARDS"
WEBHOOK_DAILY_LEDGER = "DISCORD_WEBHOOK_DAILY_LEDGER"
WEBHOOK_LIVE_CALLS = "DISCORD_WEBHOOK_LIVE_CALLS"
WEBHOOK_ANNOUNCEMENTS = "DISCORD_WEBHOOK_ANNOUNCEMENTS"
WEBHOOK_ALERTS = "DISCORD_WEBHOOK_ALERTS"

_ALL_WEBHOOK_KEYS = (
    WEBHOOK_PUBLIC_BTC,
    WEBHOOK_PUBLIC_ALTS,
    WEBHOOK_NEWS,
    WEBHOOK_PUBLIC_RECAPS,
    WEBHOOK_CHARTS,
    WEBHOOK_PUBLIC_LEDGER,
    WEBHOOK_VIP_WHALE_LEDGER,
    WEBHOOK_VIP_KRAKEN,
    WEBHOOK_VIP_RECEIPTS,
    WEBHOOK_VIP_ALERTS,
    WEBHOOK_DUNE_CALLS,
    WEBHOOK_SPORTS_NEWS,
    WEBHOOK_SPORTS_LEDGER,
    WEBHOOK_ADMIN_TELEMETRY,
    WEBHOOK_PNL_SCORECARDS,
    WEBHOOK_DAILY_LEDGER,
    WEBHOOK_LIVE_CALLS,
    WEBHOOK_ANNOUNCEMENTS,
    WEBHOOK_ALERTS,
)


def load_webhooks(env: Any = None) -> dict[str, str]:
    """Read every configured ``DISCORD_WEBHOOK_*`` URL from the environment."""
    source = os.environ if env is None else env
    out: dict[str, str] = {}
    for key in _ALL_WEBHOOK_KEYS:
        url = str(source.get(key, "") or "").strip()
        if url:
            out[key] = url
    return out


def build_embed(
    *,
    title: str,
    description: str = "",
    color: int = COLOR_GOLD,
    fields: list[dict[str, Any]] | None = None,
    footer: str | None = None,
) -> dict[str, Any]:
    """Build one Discord embed dict (field values truncated to 1024)."""
    embed: dict[str, Any] = {
        "title": str(title)[:256],
        "description": str(description)[:4096],
        "color": int(color),
    }
    if fields:
        embed["fields"] = [
            {
                "name": str(f.get("name", ""))[:256],
                "value": str(f.get("value", ""))[:1024],
                "inline": bool(f.get("inline", False)),
            }
            for f in fields
        ]
    if footer:
        embed["footer"] = {"text": str(footer)[:2048]}
    return embed


def webhook_payload(embeds: list[dict[str, Any]], content: str = "") -> dict[str, Any]:
    return {"content": content, "embeds": embeds}


async def _default_send(url: str, payload: dict[str, Any]) -> tuple[int, dict[str, str], str]:
    import httpx

    async with httpx.AsyncClient(timeout=TIMEOUT_SEC) as cli:
        resp = await cli.post(url, json=payload)
        return resp.status_code, dict(resp.headers), resp.text


class DiscordPublisher:
    """Queue-based, rate-limit-aware webhook publisher."""

    def __init__(
        self,
        *,
        webhooks: dict[str, str] | None = None,
        timeout: float = TIMEOUT_SEC,
        send: Callable[[str, dict[str, Any]], Awaitable[tuple[int, dict[str, str], str]]] | None = None,
    ) -> None:
        self._webhooks = webhooks if webhooks is not None else load_webhooks()
        self._timeout = timeout
        self._send = send or _default_send
        self._queue: asyncio.Queue[tuple[str, str, dict[str, Any]]] = asyncio.Queue()
        self._worker_task: asyncio.Task | None = None
        self._bucket: dict[str, dict[str, float]] = {}

    @property
    def configured(self) -> bool:
        return bool(self._webhooks)

    def url_for(self, key: str) -> str:
        return self._webhooks.get(key, "")

    async def start(self) -> None:
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._worker())

    async def stop(self) -> None:
        if self._worker_task is not None:
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._worker_task
            self._worker_task = None

    def publish_nowait(self, key: str, payload: dict[str, Any]) -> bool:
        """Enqueue a webhook payload WITHOUT awaiting Discord (fire-and-forget)."""
        url = self._webhooks.get(key)
        if not url:
            return False
        try:
            self._queue.put_nowait((key, url, payload))
        except asyncio.QueueFull:
            logger.warning("discord: queue full, dropping %s", key)
            return False
        return True

    def publish_embed(
        self,
        key: str,
        *,
        title: str,
        description: str = "",
        color: int = COLOR_GOLD,
        fields: list[dict[str, Any]] | None = None,
        footer: str | None = None,
    ) -> bool:
        return self.publish_nowait(
            key,
            webhook_payload([build_embed(
                title=title, description=description, color=color,
                fields=fields, footer=footer,
            )]),
        )

    def publish_ledger_embed(
        self, embed: dict[str, Any] | None, key: str = WEBHOOK_PNL_SCORECARDS,
    ) -> bool:
        """Post a pre-built rich ledger embed (pirate ledger) to a webhook key."""
        if not embed:
            return False
        return self.publish_nowait(key, webhook_payload([embed]))

    def publish_dune_call(self, payload: dict[str, Any]) -> bool:
        """Publish a DuneCalls sports play to the sportsbook feed (ready for merge)."""
        title = str(payload.get("title") or payload.get("ticker") or "Dune Call")
        side = str(payload.get("side") or "").lower()
        color = COLOR_GREEN if side in ("yes", "up", "over") else COLOR_RED
        fields = [
            {"name": k, "value": str(v), "inline": True}
            for k, v in payload.items()
            if k not in ("title", "side", "description")
        ]
        return self.publish_embed(
            WEBHOOK_DUNE_CALLS,
            title=f"🏟️ {title}",
            description=str(payload.get("description") or ""),
            color=color,
            fields=fields,
        )




    async def _worker(self) -> None:
        while True:
            _key, url, payload = await self._queue.get()
            try:
                await self._send_with_ratelimit(url, payload)
            except Exception as exc:  # noqa: BLE001 - never kill the worker
                logger.warning("discord webhook send failed: %s", exc)
            finally:
                self._queue.task_done()

    async def _send_with_ratelimit(self, url: str, payload: dict[str, Any]) -> bool:
        await self._wait_if_limited(url)
        for _attempt in range(MAX_RETRIES_ON_429 + 1):
            status, headers, body = await self._send(url, payload)
            self._update_bucket(url, headers)
            if status in (200, 204):
                return True
            if status == 429:
                retry_after = float(
                    headers.get("retry-after")
                    or headers.get("x-ratelimit-reset-after")
                    or 1.0
                )
                logger.warning("discord 429 on %s, sleeping %.2fs", url, retry_after)
                await asyncio.sleep(retry_after)
                continue
            logger.warning("discord webhook rejected HTTP %s: %s", status, str(body)[:160])
            return False
        return False

    async def _wait_if_limited(self, url: str) -> None:
        bucket = self._bucket.get(url)
        if bucket and bucket.get("remaining", 1) <= 0:
            wait = float(bucket.get("reset_after", 0.0))
            if wait > 0:
                logger.info("discord: proactively sleeping %.2fs (bucket empty)", wait)
                await asyncio.sleep(wait)

    def _update_bucket(self, url: str, headers: dict[str, str]) -> None:
        remaining = headers.get("x-ratelimit-remaining")
        reset_after = headers.get("x-ratelimit-reset-after")
        if remaining is None and reset_after is None:
            return
        try:
            rem = float(remaining) if remaining is not None else 1.0
        except (TypeError, ValueError):
            rem = 1.0
        try:
            reset = float(reset_after) if reset_after is not None else 0.0
        except (TypeError, ValueError):
            reset = 0.0
        self._bucket[url] = {"remaining": rem, "reset_after": reset}


#: Process-level singleton publisher (shared across outbound dispatch layers).
_publisher: DiscordPublisher | None = None


def get_publisher(webhooks: dict[str, str] | None = None) -> DiscordPublisher:
    global _publisher
    if _publisher is None:
        _publisher = DiscordPublisher(webhooks=webhooks)
    return _publisher


def reset_publisher() -> None:
    global _publisher
    _publisher = None


__all__ = [
    "COLOR_GOLD",
    "COLOR_GREEN",
    "COLOR_ORANGE",
    "COLOR_RED",
    "DiscordPublisher",
    "WEBHOOK_ADMIN_TELEMETRY",
    "WEBHOOK_ALERTS",
    "WEBHOOK_ANNOUNCEMENTS",
    "WEBHOOK_CHARTS",
    "WEBHOOK_DAILY_LEDGER",
    "WEBHOOK_DUNE_CALLS",
    "WEBHOOK_LIVE_CALLS",
    "WEBHOOK_NEWS",
    "WEBHOOK_PNL_SCORECARDS",
    "WEBHOOK_PUBLIC_ALTS",
    "WEBHOOK_PUBLIC_BTC",
    "WEBHOOK_PUBLIC_LEDGER",
    "WEBHOOK_PUBLIC_RECAPS",
    "WEBHOOK_SPORTS_LEDGER",
    "WEBHOOK_SPORTS_NEWS",
    "WEBHOOK_VIP_ALERTS",
    "WEBHOOK_VIP_KRAKEN",
    "WEBHOOK_VIP_RECEIPTS",
    "WEBHOOK_VIP_WHALE_LEDGER",
    "build_embed",
    "get_publisher",
    "load_webhooks",
    "reset_publisher",
    "webhook_payload",
]
