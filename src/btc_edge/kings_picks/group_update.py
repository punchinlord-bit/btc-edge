"""Non-blocking whale-reentry group-update generator (Ollama / DeepSeek).

Converts a whale execution failure/reentry receipt into a short, reassuring,
layman's-terms Telegram message. The LLM call + broadcast run OUTSIDE the trade
execution path (via ``asyncio.create_task``) with a hard timeout, so a slow or
down LLM can never add latency to an entry or reentry.

All output is sanitised (no raw UUIDs / stack traces / API jargon), capped under
120 words, and the live-send safety guard (:func:`btc_edge.test_env.broadcast_blocked`)
is respected so tests never fire a real Telegram message.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

#: Raw UUIDs (Kalshi order ids look like this) -> ``(order)``.
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
#: API jargon / trace fragments that must never reach the group.
_JARGON_RE = re.compile(
    r"cancel_status\s*=\s*\S+|status\s*=\s*resting|RuntimeError|Traceback|"
    r"http\S+|refusing\s+to\s+retry|bot\d+|api\.telegram\S+"
)

MAX_WORDS = 120


def sanitize(text: str) -> str:
    """Strip raw UUIDs, stack traces and API jargon from any string."""
    text = _UUID_RE.sub("(order)", str(text or ""))
    text = _JARGON_RE.sub("", text)
    return " ".join(text.split())


def cap_words(text: str, limit: int = MAX_WORDS) -> str:
    """Truncate ``text`` to ``limit`` words on a word boundary (never mid-word)."""
    words = text.split()
    if len(words) <= limit:
        return text
    return " ".join(words[:limit]).rstrip(",. ") + "…"


def build_reentry_prompt(receipt: dict[str, Any]) -> list[dict[str, str]]:
    """Build the OpenRouter/Ollama chat messages for one reentry receipt."""
    ticker = str(receipt.get("ticker") or "this call").strip()
    filled = int(receipt.get("filled") or receipt.get("filled_count") or 0)
    remaining = int(receipt.get("remaining") or receipt.get("remaining_count") or 0)
    ceiling = receipt.get("max_dynamic_cents")
    attempts = receipt.get("attempts")
    skipped_balance = bool(receipt.get("skipped_balance"))
    user = (
        f"A whale entry on {ticker} was only partially filled or missed "
        f"({filled} filled, {remaining} still open)."
    )
    if ceiling is not None:
        user += f" We are instantly retrying within a safe price ceiling of {ceiling}¢."
    else:
        user += " We are instantly retrying within the safe price ceiling."
    if attempts:
        user += f" Up to {attempts} quick attempts."
    if skipped_balance:
        user += (
            " A couple of accounts were skipped because their balance was below the "
            "minimum bet size."
        )
    user += (
        " Write a short, plain-English, reassuring group update. Explain the entry "
        "missed because of a fast price/liquidity move (or a safety lock that "
        "prevents a double-fill), confirm the bot is already retrying within the "
        "safe ceiling, and reassure members we are locked in for the next call. If "
        "balance was the issue, remind members to check available balance WITHOUT "
        "naming anyone. Under 120 words."
    )
    return [
        {
            "role": "system",
            "content": (
                "You are a friendly crypto-trading assistant writing a short Telegram "
                "group update. Never include raw order IDs, UUIDs, stack traces, "
                "error codes, or API jargon. Be calm, clear, and under 120 words."
            ),
        },
        {"role": "user", "content": user},
    ]


def deterministic_fallback(receipt: dict[str, Any]) -> str:
    """A safe plain-English message when the LLM is down (no UUIDs/jargon)."""
    remaining = int(receipt.get("remaining") or receipt.get("remaining_count") or 0)
    ceiling = receipt.get("max_dynamic_cents")
    lines = [
        "⚓ Heads up crew: the entry just missed because the price moved faster than "
        "our limit could rest.",
    ]
    if ceiling is not None:
        lines.append(f"The bot is already retrying instantly within the safe {ceiling}¢ ceiling.")
    else:
        lines.append("The bot is already retrying instantly within the safe price ceiling.")
    lines.append(
        "A safety lock ensures we never double-fill — we're locked in and ready for the next call."
    )
    if receipt.get("skipped_balance"):
        lines.append("Quick tip: check your available balance so no lane is skipped next round.")
    if remaining:
        lines.append("We're chasing the remainder now, not leaving you hanging.")
    return cap_words(" ".join(lines))



async def generate_group_update(
    receipt: dict[str, Any], *, llm: Any = None, timeout: float = 3.0
) -> str:
    """Produce the final group-update text (LLM, with a deterministic fallback)."""
    try:
        client = llm if llm is not None else _get_llm()
        if client is None:
            return deterministic_fallback(receipt)
        messages = build_reentry_prompt(receipt)
        result = await asyncio.wait_for(
            client.chat(messages, temperature=0.4, max_tokens=160),
            timeout=timeout,
        )
        if getattr(result, "ok", False) and getattr(result, "text", ""):
            text = sanitize(result.text).strip()
            if text:
                return cap_words(text)
    except asyncio.TimeoutError:
        logger.warning("group update: LLM timed out; using deterministic fallback")
    except Exception as exc:  # noqa: BLE001 - a down LLM must never raise
        logger.warning("group update: LLM failed: %s", exc)
    return deterministic_fallback(receipt)


async def default_group_send(text: str) -> Any:
    """Send one plain-text update to the whale group (resolved lazily).

    Uses the production Telegram sender; imported inline so importing this module
    never drags in the console/telegram stack or triggers a network call.
    """
    from btc_edge.kings_picks.personal_dm_console import send_message
    from btc_edge.telegram_routing import group_chat_id

    return await send_message(group_chat_id(), text, parse_mode=None)


async def _dispatch(
    receipt: dict[str, Any], send: Callable[[str], Awaitable[Any]] | None
) -> None:
    """Generate + broadcast one update (runs inside a background task)."""
    try:
        from btc_edge.test_env import broadcast_blocked

        block = broadcast_blocked(ticker=receipt.get("ticker"))
        if block:
            logger.info("group update skipped: %s", block)
            return
        text = await generate_group_update(receipt)
        sender = send or default_group_send
        try:
            await sender(text)
        except Exception as exc:  # noqa: BLE001 - a send failure must not raise
            logger.warning("group update send failed: %s", exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("group update dispatch failed: %s", exc)


def schedule_group_update(
    receipt: dict[str, Any],
    send: Callable[[str], Awaitable[Any]] | None = None,
    *,
    loop: asyncio.AbstractEventLoop | None = None,
) -> None:
    """Fire-and-forget: generate + broadcast OUTSIDE the trade path.

    Synchronous + never raises, so the caller (the whale execution path) can call
    this and continue without any added latency. The LLM call + Telegram send run
    in a detached task with a hard timeout. When ``send`` is ``None`` the update
    is posted to the whale group via :func:`default_group_send`.
    """
    try:
        loop = loop or asyncio.get_running_loop()
        loop.create_task(_dispatch(receipt, send))
    except Exception as exc:  # noqa: BLE001 - scheduling must never raise
        logger.warning("group update schedule failed: %s", exc)


def _get_llm() -> Any:
    try:
        from btc_edge.ml.llm_provider import get_llm_client

        return get_llm_client()
    except Exception:  # noqa: BLE001 - LLM unavailable -> deterministic fallback
        return None


__all__ = [
    "build_reentry_prompt",
    "cap_words",
    "default_group_send",
    "deterministic_fallback",
    "generate_group_update",
    "sanitize",
    "schedule_group_update",
]
