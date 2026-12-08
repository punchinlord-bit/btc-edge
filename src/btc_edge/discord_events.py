"""Deterministic event model + idempotency for the Black Pearl Discord cockpit.

This module is intentionally **pure** (no network, no DB) so it is trivially unit
testable and safe to import anywhere in the engine loop.

It answers one question for every outbound Discord action: *"is this a distinct
event, or a retry/reconnect/backfill of one I already handled?"*

* :func:`content_digest` — stable sha256 over normalised event fields.
* :class:`DeskEvent` — a normalised ``btc-edge`` event with a deterministic
  :attr:`DeskEvent.event_id`. Because the id folds in the content digest, an
  *edit* that changes the payload yields a **new** id (so the caller can update
  the live card in place) while an identical retry yields the **same** id (so it
  is dropped as a duplicate).
* :func:`is_service_event` — filters Telegram ``joined/boosted/created topic`` /
  date-banner noise so service chatter is never ingested or mirrored.
* :class:`LifecycleState` / :func:`can_transition` — the legal live-card state
  machine (``OPEN -> UPDATED -> SETTLED``), guarding against out-of-order updates.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

__all__ = [
    "KIND_COLORS",
    "KIND_ROUTES",
    "KIND_TITLES",
    "DeskEvent",
    "EventKind",
    "LifecycleState",
    "ServiceFilterStats",
    "build_event",
    "can_transition",
    "content_digest",
    "event_id",
    "is_service_event",
    "normalise_text",
    "route_for_kind",
]


# --------------------------------------------------------------------------- #
# Event kinds + routing (webhook/channel keys — never new channels)
# --------------------------------------------------------------------------- #
class EventKind(StrEnum):
    """Every operationally meaningful Discord-worthy occurrence."""

    SIGNAL = "signal"
    POSITION_OPENED = "position_opened"
    POSITION_UPDATED = "position_updated"
    POSITION_CLOSED = "position_closed"
    SETTLEMENT = "settlement"
    ALERT = "alert"
    HEALTH = "health"
    RAW_MESSAGE = "raw_message"
    RAW_EDIT = "raw_edit"
    RAW_DELETE = "raw_delete"
    SERVICE = "service"  # Telegram service/banner noise — never mirrored


#: event kind -> webhook/channel key (matches ``discord_channel_map.json``)
KIND_ROUTES: dict[EventKind, str] = {
    EventKind.SIGNAL: "live_calls",
    EventKind.POSITION_OPENED: "live_calls",
    EventKind.POSITION_UPDATED: "live_calls",
    EventKind.POSITION_CLOSED: "pnl_scorecards",
    EventKind.SETTLEMENT: "pnl_scorecards",
    EventKind.ALERT: "alerts",
    EventKind.HEALTH: "admin_telemetry",
    EventKind.RAW_MESSAGE: "news",
    EventKind.RAW_EDIT: "news",
    EventKind.RAW_DELETE: "news",
    EventKind.SERVICE: "",
}

#: pirate-themed card titles per kind
KIND_TITLES: dict[EventKind, str] = {
    EventKind.SIGNAL: "\u2694\ufe0f Black Pearl Call",
    EventKind.POSITION_OPENED: "\u2694\ufe0f Position Opened",
    EventKind.POSITION_UPDATED: "\U0001f4c8 Position Update",
    EventKind.POSITION_CLOSED: "\U0001f3c1 Position Closed",
    EventKind.SETTLEMENT: "\U0001f3c6 Graded Wager",
    EventKind.ALERT: "\u26a0\ufe0f Storm Warning",
    EventKind.HEALTH: "\U0001f916 Engine Telemetry",
    EventKind.RAW_MESSAGE: "\U0001f4e1 Fleet Wire",
    EventKind.RAW_EDIT: "\U0001f4e1 Fleet Wire (edited)",
    EventKind.RAW_DELETE: "\U0001f4e1 Fleet Wire (removed)",
}

KIND_COLORS: dict[EventKind, int] = {
    EventKind.SIGNAL: 0x00E5FF,
    EventKind.POSITION_OPENED: 0x00E5FF,
    EventKind.POSITION_UPDATED: 0x29D1B1,
    EventKind.POSITION_CLOSED: 0xD4AF37,
    EventKind.SETTLEMENT: 0x00FF7F,
    EventKind.ALERT: 0xF59E0B,
    EventKind.HEALTH: 0x8B93A0,
    EventKind.RAW_MESSAGE: 0x8B93A0,
    EventKind.RAW_EDIT: 0x8B93A0,
    EventKind.RAW_DELETE: 0x8B93A0,
}

COLOR_LOSS = 0xDC2626
COLOR_KRAKEN = 0x9B59B6

_LOSS_MARKERS = ("loss", "lost", "\u274c", "\U0001f534", "stop", "drawdown", "-$")
_KRAKEN_MARKERS = ("kraken", "\U0001f419")


def route_for_kind(kind: EventKind, text: str = "") -> str:
    """Resolve the webhook key for an event kind (Kraken wins over the default)."""
    low = (text or "").lower()
    if kind in (EventKind.SETTLEMENT, EventKind.POSITION_CLOSED) and (
        any(m in low for m in _KRAKEN_MARKERS)
    ):
        return "kraken_live"
    return KIND_ROUTES.get(kind, "")


def color_for_kind(kind: EventKind, text: str = "", route: str = "") -> int:
    """Accent colour, with a red tint for losses and Kraken purple for its desk."""
    if route == "kraken_live":
        return COLOR_KRAKEN
    low = (text or "").lower()
    if kind in (EventKind.SETTLEMENT, EventKind.POSITION_CLOSED) and any(
        m in low for m in _LOSS_MARKERS
    ):
        return COLOR_LOSS
    return KIND_COLORS.get(kind, 0x8B93A0)


# --------------------------------------------------------------------------- #
# Deterministic digest + idempotency key
# --------------------------------------------------------------------------- #
_WS = re.compile(r"\s+")


def normalise_text(text: Any) -> str:
    """Collapse whitespace and strip so cosmetic differences do not change identity."""
    return _WS.sub(" ", str(text or "")).strip()


def content_digest(*parts: Any, length: int = 32) -> str:
    """Stable sha256 (truncated) over normalised parts — the content fingerprint."""
    joined = "\u241f".join(normalise_text(p) for p in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:length]


def event_id(kind: EventKind | str, source: Any, subject: Any, digest: str) -> str:
    """``"<kind>:<source>:<subject>:<digest>"`` — the single idempotency contract."""
    k = kind.value if isinstance(kind, EventKind) else str(kind)
    return f"{k}:{normalise_text(source)}:{normalise_text(subject)}:{digest}"


# --------------------------------------------------------------------------- #
# Telegram service / banner noise filter
# --------------------------------------------------------------------------- #
SERVICE_PATTERNS: tuple[str, ...] = (
    "joined the group",
    "joined the channel",
    "left the group",
    "boosted the group",
    "boosted the channel",
    "created the topic",
    "created topic",
    "pinned a message",
    "pinned the message",
    "pinned \u00ab",
    "changed the group name",
    "changed the photo",
    "changed the username",
    "changed group permissions",
    "converted this group",
    "group photo changed",
    "message was deleted",
    "invited ",
)


@dataclass(slots=True)
class ServiceFilterStats:
    """Counters for a service-filter pass (for telemetry without log spam)."""

    seen: int = 0
    skipped: int = 0

    @property
    def kept(self) -> int:
        return self.seen - self.skipped


_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"

#: A bare date-change banner, e.g. "December 8, 2026", "8 December 2026", "08.12.2026".
_DATE_BANNER = re.compile(
    rf"(?:(?:\d{{1,2}}\s+)?{_MONTH}\.?\s+\d{{1,2}},?\s+\d{{4}}"   # 8 December 2026 / December 8, 2026
    rf"|{_MONTH}\.?\s+\d{{4}}"                                     # December 2026
    rf"|\d{{1,2}}[./-]\d{{1,2}}[./-]\d{{2,4}})",                   # 08.12.2026 / 8/12/26
    re.IGNORECASE,
)


def is_service_event(text: Any, *, is_service_flag: bool = False) -> bool:
    """True when a Telegram message is service/banner noise, not content.

    ``is_service_flag`` is Telegram's own ``MessageService`` marker and is always
    authoritative; the text patterns catch exports that only carry the banner text.
    """
    if is_service_flag:
        return True
    low = normalise_text(text).lower()
    if not low:
        return False
    if any(p in low for p in SERVICE_PATTERNS):
        return True
    return bool(_DATE_BANNER.fullmatch(low))


# --------------------------------------------------------------------------- #
# The normalised event
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class DeskEvent:
    """One normalised, idempotent ``btc-edge`` event destined for Discord."""

    kind: EventKind
    source: str = "engine"          # engine | sentinel | telegram | backfill
    subject: str = ""               # ticker / signal id / chat:message
    title: str = ""
    description: str = ""
    state: str = ""                 # LifecycleState value (live cards)
    color: int | None = None
    ts: float = 0.0
    payload: dict[str, Any] = field(default_factory=dict)

    @property
    def digest(self) -> str:
        """Content fingerprint — changes iff the rendered content changes."""
        return content_digest(self.title, self.description, self.state, self.subject)

    @property
    def route(self) -> str:
        return route_for_kind(self.kind, f"{self.title} {self.description}")

    @property
    def event_id(self) -> str:
        """Deterministic idempotency key (same event -> same id, edit -> new id)."""
        return event_id(self.kind, self.source, self.subject, self.digest)

    def resolved_color(self) -> int:
        if self.color is not None:
            return int(self.color)
        return color_for_kind(self.kind, f"{self.title} {self.description}", self.route)


def build_event(
    kind: EventKind | str,
    *,
    text: str = "",
    source: str = "engine",
    subject: str = "",
    title: str = "",
    state: str = "",
    ts: float = 0.0,
    payload: dict[str, Any] | None = None,
) -> DeskEvent | None:
    """Build a :class:`DeskEvent`; returns ``None`` for filtered service noise."""
    k = kind if isinstance(kind, EventKind) else EventKind(str(kind))
    if is_service_event(text, is_service_flag=(k is EventKind.SERVICE)):
        return None
    return DeskEvent(
        kind=k,
        source=source,
        subject=subject,
        title=title or KIND_TITLES.get(k, "Black Pearl"),
        description=normalise_text(text),
        state=state,
        ts=ts,
        payload=dict(payload or {}),
    )


# --------------------------------------------------------------------------- #
# Live-card lifecycle state machine
# --------------------------------------------------------------------------- #
class LifecycleState(StrEnum):
    """Live card states — terminal states never accept further transitions."""

    OPEN = "open"
    UPDATED = "updated"
    SETTLED = "settled"
    CLOSED = "closed"
    ARCHIVED = "archived"


_TERMINAL = frozenset({LifecycleState.SETTLED, LifecycleState.CLOSED, LifecycleState.ARCHIVED})

_TRANSITIONS: dict[LifecycleState, frozenset[LifecycleState]] = {
    LifecycleState.OPEN: frozenset(
        {LifecycleState.UPDATED, LifecycleState.SETTLED, LifecycleState.CLOSED}
    ),
    LifecycleState.UPDATED: frozenset(
        {LifecycleState.UPDATED, LifecycleState.SETTLED, LifecycleState.CLOSED}
    ),
    LifecycleState.SETTLED: frozenset({LifecycleState.ARCHIVED}),
    LifecycleState.CLOSED: frozenset({LifecycleState.ARCHIVED}),
    LifecycleState.ARCHIVED: frozenset(),
}


def can_transition(src: LifecycleState | str | None, dst: LifecycleState | str) -> bool:
    """True when ``src -> dst`` is legal (``None`` src means *new card*)."""
    d = dst if isinstance(dst, LifecycleState) else LifecycleState(str(dst))
    if src is None:
        return d in (LifecycleState.OPEN, LifecycleState.UPDATED)
    s = src if isinstance(src, LifecycleState) else LifecycleState(str(src))
    if s in _TERMINAL and d is not LifecycleState.ARCHIVED:
        return False
    return d in _TRANSITIONS.get(s, frozenset())


