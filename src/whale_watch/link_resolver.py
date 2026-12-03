"""OSINT link resolution for the Whale Watch intelligence engine.

Detects outbound identity / monetization links in whale bios and comment text:

* Discord invite links (``discord.gg/...``, ``discord.com/invite/...``)
* Telegram handles / channels (``t.me/...``, ``@handle``)
* Twitter / X handles (``twitter.com/...``, ``x.com/...``)
* Signal subscriptions and storefronts (Whop, Patreon, Substack, Linktree)

The result is cross-referenced against a curated list of known high-conviction
trading groups (``knightsbets``, ``knights``, ``whale``, VIP signal services)
so the database can flag whales who are actually selling membership access.

All parsing is pure (no network I/O) and therefore trivially unit-testable.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# Link / handle regex patterns
# ---------------------------------------------------------------------------

# Discord invite links, both short and canonical forms.
DISCORD_PATTERN = re.compile(
    r"(?:https?://)?(?:www\.)?discord(?:\.gg|\.com/invite)/(?P<code>[A-Za-z0-9_-]{2,32})",
    re.IGNORECASE,
)

# Telegram channel / handle links: t.me/..., telegram.me/..., and @handle mentions.
TELEGRAM_PATTERN = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/(?P<handle>[A-Za-z0-9_]{4,64})",
    re.IGNORECASE,
)
TELEGRAM_HANDLE_PATTERN = re.compile(
    r"(?<![@\w])@(?P<handle>[A-Za-z0-9_]{4,32})\b(?!@)",
)

# Twitter / X profile links.
TWITTER_PATTERN = re.compile(
    r"(?:https?://)?(?:www\.)?(?:twitter\.com|x\.com)/(?P<handle>[A-Za-z0-9_]{1,15})",
    re.IGNORECASE,
)

# Signal subscription / storefront links.
WHOP_PATTERN = re.compile(
    r"(?:https?://)?(?:www\.)?whop\.com/(?P<slug>[A-Za-z0-9_-]{2,64})",
    re.IGNORECASE,
)
PATREON_PATTERN = re.compile(
    r"(?:https?://)?(?:www\.)?patreon\.com/(?P<slug>[A-Za-z0-9_.-]{2,64})",
    re.IGNORECASE,
)
SUBSTACK_PATTERN = re.compile(
    r"(?:https?://)?(?:www\.)?(?P<slug>[A-Za-z0-9-]{2,64})\.substack\.com",
    re.IGNORECASE,
)
LINKTREE_PATTERN = re.compile(
    r"(?:https?://)?(?:www\.)?(?:linktr\.ee|linktree\.com)/(?P<slug>[A-Za-z0-9_-]{2,64})",
    re.IGNORECASE,
)

# Any other http(s) URL (used to capture "other" outbound links).
GENERIC_URL_PATTERN = re.compile(r"https?://[^\s<>()\"']+", re.IGNORECASE)

# ---------------------------------------------------------------------------
# Known high-conviction groups
# ---------------------------------------------------------------------------

# Canonical group name -> alias keywords (all matched case-insensitively against
# the lower-cased source text). A whale whose bio or links contain any alias is
# flagged as affiliated with that group.
KNOWN_HIGH_CONVICTION_GROUPS: dict[str, tuple[str, ...]] = {
    "knightsbets": ("knightsbets", "knight's bets", "knights bets", "knights bet"),
    "knights": ("knights", "knight", "knigts", "kngts", "knight's"),
    "whale": ("whale", "whales", "whale alert", "whale watch", "whale gang"),
    "kings": ("kings picks", "kingspicks", "king's", "king picks", "kings"),
    "vip": ("vip signals", "vip group", "vip calls", "vip membership", "vip"),
    "signals": (
        "signal service",
        "signals",
        "signal",
        "alpha calls",
        "alpha",
        "premium calls",
        "premium signals",
    ),
}

# Keywords that strongly indicate the profile is monetizing access (a membership
def _dedupe_preserve_order(items: list[str]) -> list[str]:
    """De-duplicate a list while preserving first-seen order."""
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        key = item.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


@dataclass(slots=True)
class ResolvedLinks:
    """Structured result of link/handle extraction from a piece of text."""

    discord_invites: list[str] = field(default_factory=list)
    telegram: list[str] = field(default_factory=list)
    twitter: list[str] = field(default_factory=list)
    whop: list[str] = field(default_factory=list)
    patreon: list[str] = field(default_factory=list)
    substack: list[str] = field(default_factory=list)
    linktree: list[str] = field(default_factory=list)
    other_urls: list[str] = field(default_factory=list)
    matched_groups: list[str] = field(default_factory=list)

    @property
    def has_links(self) -> bool:
        """True if any outbound identity/monetization link was found."""
        return bool(
            self.discord_invites
            or self.telegram
            or self.twitter
            or self.whop
            or self.patreon
            or self.substack
            or self.linktree
            or self.other_urls
        )

    @property
    def signal_channels(self) -> list[str]:
        """Handles/channels that look like broadcast signal channels.

        Telegram handles and Discord invites are treated as the primary signal
        channels; Whop/Patreon/Substack/Linktree storefronts are appended as
        monetization channels.
        """
        channels = [f"telegram:{h}" for h in self.telegram]
        channels += [f"discord:{c}" for c in self.discord_invites]
        channels += [f"whop:{s}" for s in self.whop]
        channels += [f"patreon:{s}" for s in self.patreon]
        channels += [f"substack:{s}" for s in self.substack]
        channels += [f"linktree:{s}" for s in self.linktree]
        return _dedupe_preserve_order(channels)

    @property
    def is_membership_seller(self) -> bool:
        """True when the profile monetizes access (storefront / paid signal links)."""
        return bool(self.whop or self.patreon or self.substack or self.linktree)

    def external_links_dict(self) -> dict[str, Any]:
        """JSON-serializable mapping used for the ``external_links`` column."""
        return {
            "discord": _dedupe_preserve_order(self.discord_invites),
            "telegram": _dedupe_preserve_order(self.telegram),
            "twitter": _dedupe_preserve_order(self.twitter),
            "whop": _dedupe_preserve_order(self.whop),
            "patreon": _dedupe_preserve_order(self.patreon),
            "substack": _dedupe_preserve_order(self.substack),
            "linktree": _dedupe_preserve_order(self.linktree),
            "other": _dedupe_preserve_order(self.other_urls),
        }

    def signal_channels_dict(self) -> dict[str, Any]:
        """JSON-serializable mapping used for the ``signal_channels`` column."""
        return {
            "channels": self.signal_channels,
            "matched_groups": _dedupe_preserve_order(self.matched_groups),
        }


def resolve_links(text: str) -> ResolvedLinks:
    """Extract every recognizable outbound link / handle from ``text``.

    Never raises: malformed or empty input yields an empty ``ResolvedLinks``.
    """
    result = ResolvedLinks()
    if not text:
        return result

    for m in DISCORD_PATTERN.finditer(text):
        result.discord_invites.append(m.group("code"))

    for m in TELEGRAM_PATTERN.finditer(text):
        result.telegram.append(m.group("handle"))
    for m in TELEGRAM_HANDLE_PATTERN.finditer(text):
        result.telegram.append(m.group("handle"))

    for m in TWITTER_PATTERN.finditer(text):
        result.twitter.append(m.group("handle"))

    for m in WHOP_PATTERN.finditer(text):
        result.whop.append(m.group("slug"))
    for m in PATREON_PATTERN.finditer(text):
        result.patreon.append(m.group("slug"))
    for m in SUBSTACK_PATTERN.finditer(text):
        result.substack.append(m.group("slug"))
    for m in LINKTREE_PATTERN.finditer(text):
        result.linktree.append(m.group("slug"))

    # Capture remaining URLs not already claimed by a specialized pattern.
    known_spans: list[tuple[int, int]] = []
    for pat in (
        DISCORD_PATTERN,
        TELEGRAM_PATTERN,
        TWITTER_PATTERN,
        WHOP_PATTERN,
        PATREON_PATTERN,
        SUBSTACK_PATTERN,
        LINKTREE_PATTERN,
    ):
        for m in pat.finditer(text):
            known_spans.append(m.span())
    for m in GENERIC_URL_PATTERN.finditer(text):
        if any(s <= m.start() < e for s, e in known_spans):
            continue
        result.other_urls.append(m.group(0).rstrip(".,;:!?"))

    result.matched_groups = match_high_conviction(text)
    return result


def match_high_conviction(text: str) -> list[str]:
    """Return the canonical names of known high-conviction groups referenced."""
    if not text:
        return []
    lowered = text.casefold()
    matched: list[str] = []
    for group, aliases in KNOWN_HIGH_CONVICTION_GROUPS.items():
        if any(alias.casefold() in lowered for alias in aliases):
            matched.append(group)
    return matched


def classify_membership_seller(text: str, links: ResolvedLinks | None = None) -> bool:
    """Heuristically classify a profile as monetizing access (a membership seller).

    Combines the presence of storefront links (Whop/Patreon/Substack/Linktree)
    with membership/signal keywords in the free text.
    """
    links = links if links is not None else resolve_links(text)
    if links.is_membership_seller:
        return True
    lowered = (text or "").casefold()
    return any(kw.casefold() in lowered for kw in _MEMBERSHIP_KEYWORDS)

# seller rather than a pure trader).
_MEMBERSHIP_KEYWORDS = (
    "membership",
    "premium",
    "paid",
    "subscribe",
    "subscription",
    "whop",
    "patreon",
    "substack",
    "signal service",
    "signals",
    "vip",
    "discord",
    "telegram",
)

# ---------------------------------------------------------------------------
# Contract direction / side normalization
# ---------------------------------------------------------------------------

_YES_WORDS = ("yes", "up", "long", "above", "over", "call", "bull", "bullish", ">")
_NO_WORDS = ("no", "down", "short", "below", "under", "put", "bear", "bearish", "<")


def classify_direction(text: str) -> str:
    """Classify a comment as ``YES``, ``NO``, or ``NONE`` (no directional signal).

    YES keywords take precedence over NO keywords when both are present; the
    ``NONE`` bucket is used for neutral chatter.
    """
    if not text:
        return "NONE"
    lowered = text.casefold()
    if any(w in lowered for w in _YES_WORDS):
        return "YES"
    if any(w in lowered for w in _NO_WORDS):
        return "NO"
    return "NONE"


def normalize_side(side: str) -> str:
    """Normalize an arbitrary side token to ``YES`` / ``NO`` / ``NONE``."""
    if not side:
        return "NONE"
    s = side.strip().upper()
    if s in {"YES", "UP", "LONG", "ABOVE", "OVER", "BULL", "BULLISH", "CALL"}:
        return "YES"
    if s in {"NO", "DOWN", "SHORT", "BELOW", "UNDER", "BEAR", "BEARISH", "PUT"}:
        return "NO"
    return classify_direction(side)
