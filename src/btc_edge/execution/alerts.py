"""Out-of-band alerting via Telegram (group + admin DM routing).

Sends human-readable alerts when the bot goes down, is stuck, breaches a risk
limit, or needs attention. Every outbound call funnels through
:meth:`TelegramAlerter._post`, which transparently handles Telegram supergroup
migration (HTTP 400 ``parameters.migrate_to_chat_id``) by persisting the new
``-100...`` id and retrying once, so an alert is never dropped on upgrade.

HARD ROUTING FIREWALL:
- GROUP_CHAT_ID = "-1004487238478" (btc15 group): ONLY Knights Ledger / THE BLACK PEARL whale signals
- ADMIN_DM_ID = "8462870321": ALL other messages (background BTC/ETH/SOL, charts, diagnostics)
- If channel_type != "knights_group", message auto-routes to ADMIN_DM_ID
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from btc_edge.telegram_routing import (
    TelegramRoutingStore,
    extract_migrate_chat_id,
)
from btc_edge.telegram_routing import (
    admin_user_id as resolve_admin_user_id,
)
from btc_edge.telegram_routing import (
    group_chat_id as resolve_group_chat_id,
)

logger = logging.getLogger(__name__)

# Hard routing constants
GROUP_CHAT_ID = "-1004487238478"
ADMIN_DM_ID = "8462870321"


def _mime_for(path: str) -> str:
    ext = Path(path).suffix.lower()
    return {
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
        ".ogg": "audio/ogg",
        ".opus": "audio/ogg",
        ".gif": "image/gif",
    }.get(ext, "application/octet-stream")


class TelegramAlerter:
    """Group + admin-DM Telegram sender with supergroup migration resilience."""

    def __init__(
        self,
        bot_token: str = "",
        chat_id: Any = None,
        admin_user_id: Any = None,
        store: TelegramRoutingStore | None = None,
    ) -> None:
        self.bot_token = bot_token
        self.chat_id = str(chat_id if chat_id is not None else resolve_group_chat_id())
        self.admin_user_id = admin_user_id if admin_user_id is not None else resolve_admin_user_id()
        self._store = store if store is not None else TelegramRoutingStore()
        # Default channel type (for routing firewall) - defaults to admin DM
        self._channel_type: str = "admin_dm"

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token) and bool(self.chat_id)

    def set_channel_type(self, channel_type: str) -> None:
        """Set the channel type for routing firewall.

        Args:
            channel_type: "knights_group" for group, anything else for admin DM
        """
        self._channel_type = channel_type

    def _resolve_chat_id(self, channel_type: str | None = None) -> str:
        """Apply routing firewall: only knights_group goes to group chat."""
        ct = channel_type or self._channel_type
        if ct == "knights_group":
            return GROUP_CHAT_ID
        return ADMIN_DM_ID

    async def _post_body(
        self,
        method: str,
        *,
        payload: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        timeout: float = 20.0,
        channel_type: str | None = None,
        guard: bool = True,
    ) -> dict[str, Any] | None:
        """POST one Telegram API call; auto-migrate + retry once on upgrade.

        Returns the parsed Telegram response body on success and ``None`` on
        failure, so callers that need the ``message_id`` (the post-then-edit whale
        card) can read ``result.message_id`` without a second round trip.
        ``guard=False`` skips the group routing firewall — used by
        ``editMessageText``, where the message is ALREADY posted and re-routing a
        bare edit would target a chat the message does not live in.
        """
        import httpx

        # Apply routing firewall
        resolved_chat_id = self._resolve_chat_id(channel_type)
        if guard:
            from btc_edge.telegram_routing import guard_outbound_chat

            content = str((payload or {}).get("text") or (data or {}).get("caption") or "")
            # The THE BLACK PEARL whale alerts carry their Kalshi market link on the inline
            # button, not in the body text. Without feeding that URL to the guard every
            # genuine whale alert would be mistaken for unverified text and silently
            # rerouted to the admin DM instead of the main group. Append the button URLs
            # so the guard can verify the brand AND the real market link.
            markup = (payload or {}).get("reply_markup")
            if isinstance(markup, dict):
                for row in markup.get("inline_keyboard") or []:
                    for button in row or []:
                        url = button.get("url") if isinstance(button, dict) else None
                        if url:
                            content = f"{content}\n{url}"
            resolved_chat_id = guard_outbound_chat(resolved_chat_id, content, admin_id=ADMIN_DM_ID)

        url = f"https://api.telegram.org/bot{self.bot_token}/{method}"
        err_desc = ""
        for attempt in (0, 1):
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    if payload is not None:
                        payload["chat_id"] = resolved_chat_id
                    if data is not None:
                        data["chat_id"] = resolved_chat_id
                    resp = await client.post(url, json=payload, data=data, files=files)
                if resp.status_code < 400:
                    try:
                        body = resp.json()
                    except Exception:  # noqa: BLE001 - a non-JSON 200 is still a success
                        return {}
                    return body if isinstance(body, dict) else {}
                if resp.status_code >= 400:
                    try:
                        err_desc = str((resp.json() or {}).get("description") or "")
                    except Exception:  # noqa: BLE001 - a non-JSON error page
                        err_desc = ""
                migrated = extract_migrate_chat_id(resp)
                if migrated is not None and attempt == 0:
                    logger.info("Telegram migration: %s -> %s", resolved_chat_id, migrated)
                    if payload is not None:
                        payload["chat_id"] = str(migrated)
                    if data is not None:
                        data["chat_id"] = str(migrated)
                    resolved_chat_id = str(migrated)
                    continue
                resp.raise_for_status()
            except Exception as exc:  # noqa: BLE001 - alerting must never crash the engine
                low = err_desc.lower()
                if "not enough rights" in low or "chat_write_forbidden" in low:
                    logger.error(
                        "Telegram %s PERMISSION DENIED to %s (%s): the bot is not an "
                        "admin in that chat (or the chat restricts member posts). "
                        "Promote @cleansebtcbot to administrator in the group to "
                        "restore whale-call delivery.",
                        method,
                        resolved_chat_id,
                        err_desc,
                    )
                else:
                    logger.warning("Telegram %s failed: %s (%s)", method, exc, err_desc)
                return None
        return None

    async def _post(
        self,
        method: str,
        *,
        payload: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        timeout: float = 20.0,
        channel_type: str | None = None,
    ) -> bool:
        """Boolean wrapper over :meth:`_post_body` for every legacy caller."""
        return await self._post_body(
            method,
            payload=payload,
            data=data,
            files=files,
            timeout=timeout,
            channel_type=channel_type,
        ) is not None

    async def send_and_capture(
        self,
        text: str,
        reply_markup: dict | None = None,
        channel_type: str | None = None,
        parse_mode: str | None = None,
    ) -> int | None:
        """Send a text message and return Telegram's ``message_id`` (``None`` on fail).

        This is the post-then-edit primitive: the whale card goes out the instant the
        call is parsed, and the SAME message is edited with the execution receipt once
        the order ladder finishes. Without the id the card could only be posted after
        the ladder — the ~30 s Discord->Telegram delay the operator reported.
        """
        if not self.enabled:
            return None
        payload: dict[str, Any] = {"text": text[:4000]}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup:
            payload["reply_markup"] = reply_markup
        body = await self._post_body("sendMessage", payload=payload, channel_type=channel_type)
        if not body:
            return None
        result = body.get("result")
        if isinstance(result, dict):
            mid = result.get("message_id")
            return int(mid) if mid is not None else None
        return None

    async def edit_message(
        self,
        message_id: Any,
        text: str,
        *,
        channel_type: str | None = None,
        parse_mode: str | None = None,
        reply_markup: dict | None = None,
    ) -> bool:
        """Edit an already-posted message in place (the receipt half of the whale card).

        ``guard=False`` because the message is ALREADY delivered: the routing firewall
        only decides where a NEW message may land, and re-routing an edit would target
        a chat the message does not live in.
        """
        if not self.enabled or message_id is None:
            return False
        try:
            mid = int(message_id)
        except (TypeError, ValueError):
            return False
        payload: dict[str, Any] = {"message_id": mid, "text": text[:4000]}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup:
            payload["reply_markup"] = reply_markup
        body = await self._post_body(
            "editMessageText", payload=payload, channel_type=channel_type, guard=False
        )
        return body is not None

    async def send(
        self,
        text: str,
        reply_markup: dict | None = None,
        channel_type: str | None = None,
        parse_mode: str | None = None,
    ) -> bool:
        """Send a text message with routing firewall.

        ``parse_mode="HTML"`` is REQUIRED for the whale cards, caution banners and
        the 3-family Grader showcase: they are authored as HTML (``<b>``, ``<u>``,
        ``<code>``) by :mod:`btc_edge.kings_picks.opsec_formatter`. Without it
        Telegram renders the tags literally, so the "structured, bold" cards the
        operator is supposed to read arrive as raw markup. Defaults to ``None`` so
        every pre-existing plain-text caller is byte-for-byte unchanged.
        """
        if not self.enabled:
            return False
        payload: dict[str, Any] = {"text": text[:4000]}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return await self._post("sendMessage", payload=payload, channel_type=channel_type)

    async def send_verbose(
        self,
        text: str,
        reply_markup: dict | None = None,
        channel_type: str | None = None,
        parse_mode: str | None = None,
    ) -> bool:
        """Send ROUTINE chatter — suppressed unless ``TELEGRAM_VERBOSE_BROADCAST``.

        TELEGRAM SPAM PURGE: scanner updates, ``WINDOW START`` / ``WINDOW SETTLED``
        cards, mid-window flow samplers, entry-pause / round-skip notices and the
        Ollama desk narrator's skip quips are diagnostics — NOT feed events. When
        the master switch is off this is a no-op that only writes to the local
        Python log, so the production group stays reserved for fills and live
        whale calls (the hourly recap is personal-bot/DM only).
        """
        from btc_edge.execution.broadcast_policy import verbose_broadcast_enabled

        if not verbose_broadcast_enabled():
            if text:
                logger.debug(
                    "telegram suppressed (verbose broadcast off): %s",
                    str(text)[:200].replace("\n", " | "),
                )
            return False
        return await self.send(
            text,
            reply_markup=reply_markup,
            channel_type=channel_type,
            parse_mode=parse_mode,
        )

    async def send_photo(
        self,
        png_bytes: bytes,
        caption: str = "",
        channel_type: str | None = None,
    ) -> bool:
        """Send a photo with routing firewall.

        TELEGRAM SPAM PURGE: photo uploads were the single worst offender (a 3-panel
        flow chart every 180s). They are hard-blocked unless verbose broadcast is
        explicitly enabled, so no chart can ever bury a whale call again.
        """
        from btc_edge.execution.broadcast_policy import verbose_broadcast_enabled

        if not verbose_broadcast_enabled():
            logger.debug("telegram suppressed (photo upload; verbose broadcast off)")
            return False
        if not self.enabled:
            return False
        data: dict[str, Any] = {}
        if caption:
            data["caption"] = caption[:1000]
        files = {"photo": ("flow_chart.png", png_bytes, "image/png")}
        return await self._post("sendPhoto", data=data, files=files, channel_type=channel_type)

    async def send_audio(
        self,
        audio_path: str,
        caption: str = "",
        channel_type: str | None = None,
    ) -> bool:
        """Send audio with routing firewall."""
        if not self.enabled or not Path(audio_path).is_file():
            return False
        data: dict[str, Any] = {}
        if caption:
            data["caption"] = caption
        with open(audio_path, "rb") as fh:
            files = {"audio": (os.path.basename(audio_path), fh, _mime_for(audio_path))}
            return await self._post("sendAudio", data=data, files=files, channel_type=channel_type)

    async def send_voice(
        self,
        audio_path: str,
        caption: str = "",
        channel_type: str | None = None,
    ) -> bool:
        """Send voice with routing firewall."""
        if not self.enabled or not Path(audio_path).is_file():
            return False
        data: dict[str, Any] = {}
        if caption:
            data["caption"] = caption
        with open(audio_path, "rb") as fh:
            files = {"voice": (os.path.basename(audio_path), fh, _mime_for(audio_path))}
            return await self._post("sendVoice", data=data, files=files, channel_type=channel_type)

    async def send_animation(
        self,
        gif_path: str,
        caption: str = "",
        channel_type: str | None = None,
    ) -> bool:
        """Send animation with routing firewall."""
        if not self.enabled or not Path(gif_path).is_file():
            return False
        data: dict[str, Any] = {}
        if caption:
            data["caption"] = caption
        with open(gif_path, "rb") as fh:
            files = {"animation": (os.path.basename(gif_path), fh, _mime_for(gif_path))}
            return await self._post("sendAnimation", data=data, files=files, channel_type=channel_type)

    async def send_audio_file_id(
        self,
        file_id: str,
        caption: str = "",
        channel_type: str | None = None,
    ) -> bool:
        """Send a pre-uploaded Telegram audio by file_id (no re-upload)."""
        if not self.enabled:
            return False
        payload: dict[str, Any] = {"audio": file_id}
        if caption:
            payload["caption"] = caption
        return await self._post("sendAudio", payload=payload, channel_type=channel_type)

    async def send_dm(self, text: str) -> bool:
        """Route a message strictly to the operator DM (never the group)."""
        return await self.send(text, channel_type="admin_dm")

    def send_sync(self, text: str, channel_type: str | None = None) -> bool:
        """Synchronous send wrapper."""
        import asyncio

        try:
            return asyncio.run(self.send(text, channel_type=channel_type))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Telegram alert (sync) failed: %s", exc)
            return False


def build_alerter(settings: Any = None) -> TelegramAlerter:
    return TelegramAlerter(
        bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
        chat_id=os.getenv("TELEGRAM_CHAT_ID", "") or resolve_group_chat_id(),
        admin_user_id=os.getenv("TELEGRAM_ADMIN_ID", "") or resolve_admin_user_id(),
    )
