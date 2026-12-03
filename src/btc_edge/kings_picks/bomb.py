"""The "Dropped Bomb" EXPERIMENTAL whale-call snippet + multi-stage delivery.

When a call is classified ``EXPERIMENTAL`` (see
``btc_edge.kings_picks.signal_parser.classify_call_tier``), this module fires a
visually-distinct payload instead of the standard conviction banner:

* **Stage A** — a media drop (``sendVoice``/``sendAudio`` or ``sendAnimation``)
  from a local ``assets/dropped_bomb.*`` file, a ``DROP_BOMB_*`` env file_id/URL,
  or the zero-dependency synthesized ``assets/dropped_bomb.wav`` (whistle ->
  explosion), plus a ``💣``/``💥`` animated text sequence.
* **Stage B** — the high-contrast EXPERIMENTAL banner, unmistakably distinct from
  a full-size STANDARD call so the ``btc15`` group can tell them apart instantly.
"""

from __future__ import annotations

import logging
from typing import Any

from btc_edge.kings_picks.signal_parser import KingsSignal, clean_whale_text
from btc_edge.telegram_routing import resolve_bomb_media

logger = logging.getLogger(__name__)

_HRULE = "━━━━━━━━━━━━━━━━━━━━━━"


def clean_snippet(signal: KingsSignal) -> str:
    """Flatten the raw signal into a single-line, length-bounded snippet."""
    raw = clean_whale_text(signal.raw_text or "")
    return (raw[:160] + "…") if len(raw) > 160 else raw


def execution_mode_label(mode: str) -> str:
    """Human label for the ``KINGS_EXPERIMENTAL_MODE`` gate value."""
    mapping = {
        "off": "OFF (NO LIVE EXECUTION)",
        "shadow": "SHADOW-ONLY (NO LIVE ORDERS)",
        "micro": "MICRO-ALLOCATION (LIVE, CAPPED)",
    }
    return mapping.get((mode or "").strip().lower(), (mode or "SHADOW").upper())


def experimental_bomb_banner(
    signal: KingsSignal,
    ticker: str,
    entry_cents: int,
    window: str,
    mode: str,
    alloc_pct: float,
    kalshi_deep_link: str,
) -> str:
    """Render the EXPERIMENTAL "Dropped Bomb" alert banner (exact layout)."""
    side = (signal.side or "?").upper()
    label = execution_mode_label(mode)
    return (
        "💣⚠️ [THE BLACK PEARL: EXPERIMENTAL WHALE CALL] ⚠️💣\n"
        f"{_HRULE}\n"
        "🧪 TIER: EXPERIMENTAL / HIGH-VOLATILITY\n"
        f"🎯 ASSET / CONTRACT: {ticker} ({side})\n"
        f"💵 ENTRY PRICE: {entry_cents}¢ | EXPIRY: {window}\n"
        f"🛡️ RISK GATE: {label} (Size Capped: {alloc_pct:.0f}%)\n"
        "📊 BRAIN SEPARATION: Tracked in Experimental Bucket\n"
        f"🔗 Click Here to Match Rate on Kalshi: {kalshi_deep_link}\n"
        f"{_HRULE}\n"
        f"📝 Raw Signal: \"{clean_snippet(signal)}\""
    )


def standard_conviction_banner(
    signal: KingsSignal,
    ticker: str,
    entry_cents: int,
    window: str,
    alloc_pct: float,
    kalshi_deep_link: str,
) -> str:
    """Render the signature STANDARD conviction banner (full-size call)."""
    side = (signal.side or "?").upper()
    return (
        "⭐🔥 [THE BLACK PEARL CONVICTION WHALE CALL] 🔥⭐\n"
        f"{_HRULE}\n"
        f"🎯 ASSET / CONTRACT: {ticker} ({side})\n"
        f"💵 ENTRY PRICE: {entry_cents}¢ | EXPIRY: {window}\n"
        f"💰 ROYAL WAGER: {alloc_pct:.0f}% of equity (full preemption)\n"
        f"🔗 Click Here to Match Rate on Kalshi: {kalshi_deep_link}\n"
        f"{_HRULE}\n"
        f"📝 Raw Signal: \"{clean_snippet(signal)}\""
    )


class DroppedBombSender:
    """Dispatch the two-stage EXPERIMENTAL payload via injected send callbacks.

    Callbacks are optional and may be async or sync; each is invoked defensively
    so a missing media file or a failed send never raises and never blocks the
    whale pipeline. ``send_text`` is the only required callback.
    """

    def __init__(
        self,
        send_text: Any,
        *,
        send_audio: Any = None,
        send_animation: Any = None,
        send_voice: Any = None,
    ) -> None:
        self.send_text = send_text
        self.send_audio = send_audio
        self.send_animation = send_animation
        self.send_voice = send_voice

    async def _maybe_await(self, fn: Any, *args: Any) -> Any:
        if fn is None:
            return None
        import inspect

        try:
            result = fn(*args)
            if inspect.isawaitable(result):
                return await result
            return result
        except Exception as exc:  # noqa: BLE001 - media failure never blocks the banner
            logger.warning("bomb media dispatch failed: %s", exc)
            return None

    async def drop_media(self) -> bool:
        """Stage A: send the bomb media (audio/voice/animation), else a text drop."""
        media = resolve_bomb_media()
        kind = media.get("kind")

        if kind == "file_id":
            if self.send_animation is not None:
                await self._maybe_await(self.send_animation, media["value"])
                return True
            if self.send_audio is not None:
                await self._maybe_await(self.send_audio, media["value"])
                return True

        if kind == "animation" and self.send_animation is not None:
            await self._maybe_await(self.send_animation, media["path"])
            return True

        if kind == "audio":
            if self.send_voice is not None:
                await self._maybe_await(self.send_voice, media["path"])
                return True
            if self.send_audio is not None:
                await self._maybe_await(self.send_audio, media["path"])
                return True

        # Zero-dependency fallback: animated 💣 + 💥 text sequence.
        await self._maybe_await(self.send_text, "💣 🔥 💥 🔥 💣")
        return False

    async def deliver(
        self,
        signal: KingsSignal,
        ticker: str,
        entry_cents: int,
        window: str,
        mode: str,
        alloc_pct: float,
        kalshi_deep_link: str,
    ) -> str:
        """Run Stage A (media) then Stage B (banner); return the banner text."""
        await self.drop_media()
        banner = experimental_bomb_banner(
            signal, ticker, entry_cents, window, mode, alloc_pct, kalshi_deep_link
        )
        await self._maybe_await(self.send_text, banner)
        return banner
