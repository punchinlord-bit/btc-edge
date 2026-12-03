"""Pirate News Desk — structured Telegram HTML formatter for ``@anchor15bot``.

Transforms raw :class:`Digest` batches and market-pulse snapshots into an organized
pirate maritime broadcast. Every dynamic string is passed through ``html.escape``
so special characters never break ``parse_mode="HTML"``.
"""

from __future__ import annotations

import html
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from btc_edge.anchor15.digests import Digest

MAX_MESSAGE_CHARS = 3900


def esc(value: Any) -> str:
    """HTML-escape any dynamic string (quote=False keeps attributes simple)."""
    return html.escape(str(value if value is not None else ""), quote=False)


def _et(ts: float | None = None) -> str:
    try:
        t = datetime.fromtimestamp(time.time() if ts is None else ts, tz=ZoneInfo("UTC"))
        return t.astimezone(ZoneInfo("America/New_York")).strftime("%b %d · %I:%M %p ET")
    except Exception:  # noqa: BLE001 - tzdb must never break formatting
        return datetime.utcnow().strftime("%b %d · %H:%M UTC")


def age_ago(source_ts: float, now: float | None = None) -> str:
    current = time.time() if now is None else float(now)
    seconds = max(0, int(current - float(source_ts or 0)))
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    return f"{seconds // 3600}h ago"


def sea_state_badge(rollover: bool, net_edge: float | None) -> str:
    if rollover:
        return "🌪️ MAELSTROM / ROLLOVER"
    if net_edge is not None and net_edge >= 0.02:
        return "⛈️ SQUALL WARNING"
    if net_edge is not None and net_edge < 0.0:
        return "🌊 CALM SEAS"
    return "🌊 CALM SEAS"


def _signed_cents(net_edge: float) -> str:
    """Net edge as a signed cent-per-contract string (e.g. ``+2.4¢``)."""
    return f"{net_edge * 100:+.1f}¢"


def format_quarterdeck_dispatch(
    *,
    ticker: str,
    pulse: dict[str, Any],
    model_p_up: float | None,
    net_edge: float | None,
) -> str:
    """The 🏴‍☠️ QUARTERDECK DISPATCH — a real-time 15m alert."""
    ctx = pulse.get("context") or {}
    spot = pulse.get("spot")
    strike = ctx.get("floor_strike")
    implied = pulse.get("implied_prob")
    imbalance = pulse.get("book_imbalance")
    rollover = bool(pulse.get("rollover"))
    badge = sea_state_badge(rollover, net_edge)

    lines = [
        "🏴‍☠️ <b>THE BLACK PEARL — 15M QUARTERDECK DISPATCH</b>",
        f"🕰️ {esc(_et())} · {esc(ticker)} · {badge}",
        "━━━━━━━━━━━━━━━━━━",
    ]
    if spot is not None:
        if strike is not None:
            d = pulse.get("distance_usd")
            dp = pulse.get("distance_pct")
            lines.append(
                f"⚓ Spot vs Strike: <b>${esc(f'{spot:,.0f}')}</b> "
                f"({'+' if (d or 0) >= 0 else ''}{esc(d)}$ / {'+' if (dp or 0) >= 0 else ''}{esc(dp)}%)"
            )
        else:
            lines.append(f"⚓ Composite Spot: <b>${esc(f'{spot:,.0f}')}</b>")
    if implied is not None:
        model = esc(f"{model_p_up * 100:.1f}%" if model_p_up is not None else "—")
        lines.append(f"🎲 Implied P(Up) <b>{esc(f'{implied * 100:.1f}%')}</b> vs Model <b>{model}</b>")
    if net_edge is not None:
        lines.append(f"📊 Post-Fee Net Edge: <b>{esc(_signed_cents(net_edge))}</b>")
    if imbalance is not None:
        lines.append(f"🌊 Book Imbalance: <b>{esc(f'{imbalance:+.3f}')}</b>")
    if rollover:
        lines.append("\n🧭 <i>Hold fire, mateys — Thursday rollover fog ahead.</i>")
    elif net_edge is not None and net_edge >= 0.01:
        lines.append("\n🧭 <i>Cannons primed on YES — net edge clears the reef after Kalshi's 7% toll.</i>")
    else:
        lines.append("\n🧭 <i>Steady as she goes — no edge worth a broadside this tick.</i>")
    return "\n".join(lines)


def _item_line(digest: Digest, now: float | None = None) -> str:
    source = esc(digest.source_name or digest.kind)
    age = esc(age_ago(digest.source_ts, now=now))
    topics = " · ".join(esc(t) for t in digest.topics) if digest.topics else ""
    tag = f"<code>[{topics}]</code> " if topics else ""
    takeaway = esc((digest.summary or "Signal sighted.")[:140])
    link = (
        f' <a href="{esc(digest.url)}">Read Dispatch</a>' if digest.url else ""
    )
    return (
        f"• <b>{esc(digest.title)}</b>\n"
        f"  🦜 <i>{takeaway}</i>\n"
        f"  {tag}🗞️ {source} · {age}{link}"
    )


def _split_messages(blocks: list[str]) -> list[str]:
    """Split section blocks into <= MAX_MESSAGE_CHARS messages on line boundaries.

    Splits cleanly on section boundaries first, then on item/line boundaries when a
    single section itself exceeds the Telegram limit.
    """
    messages: list[str] = []
    current: list[str] = []
    current_len = 0
    for block in blocks:
        for line in block.split("\n"):
            if current and current_len + len(line) + 1 > MAX_MESSAGE_CHARS:
                messages.append("\n".join(current))
                current = [line]
                current_len = len(line)
            else:
                current.append(line)
                current_len += len(line) + 1
    if current:
        messages.append("\n".join(current))
    return messages or [""]


def format_news_broadcast(
    digests: list[Digest],
    *,
    edition: int,
    sentiment: int | None = None,
    active_sources: int = 0,
    healthy_ratio: str = "0/0",
    now: float | None = None,
) -> list[str]:
    """The 📰 CROW'S NEST CHRONICLE — the fleet intelligence broadsheet."""
    breaking = [d for d in digests if d.urgency == "HIGH"]
    macro = [d for d in digests if "MACRO" in d.topics or d.kind in ("news", "macro")]
    rumors = [d for d in digests if d.kind == "x"]
    videos = [d for d in digests if d.kind == "youtube"]
    general = [d for d in digests if d not in breaking and d not in macro and d not in rumors and d not in videos]

    sentiment_label = (
        "🐂 Bullish" if (sentiment or 0) >= 60
        else "🐻 Bearish" if (sentiment or 0) <= 40
        else "🟡 Neutral"
    ) if sentiment is not None else "🟡 Neutral"

    blocks = [
        f"📰 <b>THE CROW'S NEST CHRONICLE — FLEET INTELLIGENCE BRIEF</b>\n"
        f"🗞️ Edition #{esc(edition)} · {esc(_et(now))} · {sentiment_label}\n"
        f"🔭 Active Sources: <b>{esc(active_sources)}</b> · Feed Health: <b>{esc(healthy_ratio)}</b>",
    ]

    if breaking:
        lines = ["🚨 <b>CANNONBALL BREAKING</b>"]
        lines.extend(_item_line(d, now=now) for d in breaking)
        blocks.append("\n".join(lines))

    if macro:
        lines = ["⚓ <b>MACRO & TREASURY TIDES</b>"]
        lines.extend(_item_line(d, now=now) for d in macro)
        blocks.append("\n".join(lines))

    if rumors:
        lines = ["🦜 <b>HARBOR RUMORS & X SIGNALS</b>"]
        lines.extend(_item_line(d, now=now) for d in rumors)
        blocks.append("\n".join(lines))

    if videos:
        lines = ["🔭 <b>SPYGLASS VIDEOS</b>"]
        lines.extend(_item_line(d, now=now) for d in videos)
        blocks.append("\n".join(lines))

    if general:
        lines = ["🗞️ <b>FLEET DISPATCHES</b>"]
        lines.extend(_item_line(d, now=now) for d in general)
        blocks.append("\n".join(lines))

    return _split_messages(blocks)


__all__ = [
    "MAX_MESSAGE_CHARS",
    "age_ago",
    "esc",
    "format_news_broadcast",
    "format_quarterdeck_dispatch",
    "sea_state_badge",
]

