"""King's Conviction tiers (Bronze / Silver / Gold / Platinum).

The passive Discord bridge flattens the embed, so conviction arrives inline in
``raw_text`` as ``Conviction: BRONZE`` / ``Conviction: SILVER`` (confirmed live in
``data/kings_picks_audit.db`` rows 5958/5960). This module:

* parses the label (plus the markdown / emoji variants the whale may post) via
  :func:`parse_conviction`,
* maps each tier to its pirate-talk badge + plain-English wager-importance line,
* maps each tier to a configurable sizing multiplier (env-overridable, NOT the
  ``config/config.yaml`` burn-in flags), and
* exposes :func:`apply_conviction_alloc` — the hard-cap invariant helper that
  applies the multiplier *before* clamping to the family ceiling.

``None`` is the legacy path: every helper returns a clean no-op so existing
callers stay byte-identical when no conviction label is present.
"""
from __future__ import annotations

import os
import re
from typing import Optional

CONVICTION_BRONZE = "BRONZE"
CONVICTION_SILVER = "SILVER"
CONVICTION_GOLD = "GOLD"
CONVICTION_PLATINUM = "PLATINUM"

CONVICTION_TIERS: tuple[str, ...] = (
    CONVICTION_BRONZE,
    CONVICTION_SILVER,
    CONVICTION_GOLD,
    CONVICTION_PLATINUM,
)

_TIER_MAP: dict[str, str] = {
    "bronze": CONVICTION_BRONZE,
    "silver": CONVICTION_SILVER,
    "gold": CONVICTION_GOLD,
    "platinum": CONVICTION_PLATINUM,
}

# Explicit ``Conviction: <tier>`` label (the live bridge format). Markdown
# (``**Gold**``) is stripped first so ``Conviction: **Bronze**`` still matches.
_CONVICTION_LABEL_RE = re.compile(
    r"conviction\s*[:=]?\s*(bronze|silver|gold|platinum)\b", re.IGNORECASE
)
# NO bare-word fallback. A bare tier word is NOT conviction framing: asset lists
# ("ETH/GOLD/SOL/BTC"), "Trading gold 15m" and chat ("he plays SOL/GOLD good",
# audit row 4746) all contain the word GOLD. Only these explicit framings count:
#
# * ``**Gold** conviction`` — the tier word immediately followed by "conviction".
_TIER_THEN_LABEL_RE = re.compile(
    r"\b(bronze|silver|gold|platinum)\s+conviction\b", re.IGNORECASE
)
# * A tier-badge emoji IMMEDIATELY before the tier (``🥇 Gold`` / ``💎 Platinum``).
#   Optional variation selector (U+FE0F) / ZWJ sequences are tolerated.
_TIER_BADGE_EMOJI = "🥉🥈🥇💎🪙⚔💰🏆👑🏴"
_EMOJI_TIER_RE = re.compile(
    r"[" + _TIER_BADGE_EMOJI + r"][️‍☠]*\s*(bronze|silver|gold|platinum)\b",
    re.IGNORECASE,
)
# * Our OWN pirate badge phrases (round-trip of :data:`CONVICTION_BADGE` text).
_BADGE_PHRASE_RE = re.compile(
    r"\b(copper skirmish|silver cutlass|captain's gold|black pearl plunder)\b",
    re.IGNORECASE,
)
_BADGE_PHRASE_MAP: dict[str, str] = {
    "copper skirmish": CONVICTION_BRONZE,
    "silver cutlass": CONVICTION_SILVER,
    "captain's gold": CONVICTION_GOLD,
    "black pearl plunder": CONVICTION_PLATINUM,
}

# Pirate-talk notification mapping: tier -> (badge, wager-importance line).
CONVICTION_BADGE: dict[str, tuple[str, str]] = {
    CONVICTION_BRONZE: ("🪙 Copper Skirmish", "Thin Edge · Light Powder (Reduced Wager)"),
    CONVICTION_SILVER: ("⚔️ Silver Cutlass", "Solid Edge · Standard Broadside"),
    CONVICTION_GOLD: ("💰 Captain's Gold", "Strong Edge · Heavy Cannons"),
    CONVICTION_PLATINUM: ("🏴‍☠️ Black Pearl Plunder", "Peak Edge · Top Priority (High Edge ≠ Guaranteed Win)"),
}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


# Configurable conviction sizing multipliers (env-overridable). Deliberately NOT
# read from ``config/config.yaml`` — these are kings_picks lane knobs.
CONVICTION_MULTIPLIERS: dict[str, float] = {
    CONVICTION_BRONZE: _env_float("KINGS_CONVICTION_BRONZE_MULT", 0.50),
    CONVICTION_SILVER: _env_float("KINGS_CONVICTION_SILVER_MULT", 1.00),
    CONVICTION_GOLD: _env_float("KINGS_CONVICTION_GOLD_MULT", 1.15),
    CONVICTION_PLATINUM: _env_float("KINGS_CONVICTION_PLATINUM_MULT", 1.25),
    None: 1.00,
}

SKIP_BRONZE_DEFAULT = False


def parse_conviction(text_or_payload) -> Optional[str]:
    """Return the canonical tier (``BRONZE``/``SILVER``/``GOLD``/``PLATINUM``) or ``None``.

    Requires EXPLICIT conviction framing: ``Conviction: BRONZE``,
    ``Conviction: **Gold**``, ``**Gold** conviction``, a tier-badge emoji
    (``💎 Platinum`` / ``🥇 Gold``), our own badge phrase (``Silver Cutlass``), or
    a value that is exactly a canonical tier (a structured column/embed field,
    e.g. ``"GOLD"``). A bare tier word inside prose or an asset list
    (``"ETH/GOLD/SOL/BTC"``, ``"Trading gold 15m"``) returns ``None``.
    """
    if text_or_payload is None:
        return None
    if isinstance(text_or_payload, dict):
        text = " ".join(str(v) for v in text_or_payload.values())
    else:
        text = str(text_or_payload)
    if not text.strip():
        return None
    plain = text.replace("**", "").replace("__", "").replace("`", "")
    # Structured value: the whole field IS the tier (audit column / embed value).
    whole = plain.strip().lower()
    if whole in _TIER_MAP:
        return _TIER_MAP[whole]
    for regex in (_CONVICTION_LABEL_RE, _TIER_THEN_LABEL_RE, _EMOJI_TIER_RE):
        m = regex.search(plain)
        if m:
            return _TIER_MAP[m.group(1).lower()]
    m = _BADGE_PHRASE_RE.search(plain)
    if m:
        return _BADGE_PHRASE_MAP[m.group(1).lower()]
    return None


def _canonical(conviction) -> Optional[str]:
    """Normalize a tier-or-raw-text input to a canonical tier (or ``None``)."""
    if conviction is None:
        return None
    s = str(conviction).strip().upper()
    if s in CONVICTION_TIERS:
        return s
    return parse_conviction(conviction)


def conviction_badge(conviction) -> str:
    tier = _canonical(conviction)
    return CONVICTION_BADGE.get(tier, ("", ""))[0]


def conviction_wager_importance(conviction) -> str:
    tier = _canonical(conviction)
    return CONVICTION_BADGE.get(tier, ("", ""))[1]


def conviction_badge_line(conviction) -> str:
    """One-line badge + wager-importance for notifications; ``""`` when ``None``."""
    tier = _canonical(conviction)
    if tier is None:
        return ""
    badge, importance = CONVICTION_BADGE[tier]
    return f"{badge} — {importance}"


def conviction_multiplier(conviction) -> float:
    tier = _canonical(conviction)
    return CONVICTION_MULTIPLIERS.get(tier, CONVICTION_MULTIPLIERS[None])


def should_skip_bronze() -> bool:
    return _env_bool("KINGS_SKIP_BRONZE", SKIP_BRONZE_DEFAULT)


def apply_conviction_alloc(tier_alloc: float, conviction) -> float:
    """Apply the conviction multiplier to a family alloc, clamped to the family cap.

    This is the HARD-CAP INVARIANT (``min(sized_stake, hard_cap)``): the multiplier
    may only LOWER the band (BRONZE) or leave it unchanged (GOLD/PLATINUM are
    clamped back to the family ceiling). A PLATINUM longshot can therefore never
    exceed the 15% longshot cap, and a PLATINUM regular call never exceeds the
    regular ceiling.
    """
    tier = _canonical(conviction)
    if tier == CONVICTION_BRONZE and should_skip_bronze():
        return 0.0
    mult = conviction_multiplier(tier)
    return min(float(tier_alloc) * mult, float(tier_alloc))


__all__ = [
    "CONVICTION_BADGE",
    "CONVICTION_BRONZE",
    "CONVICTION_GOLD",
    "CONVICTION_MULTIPLIERS",
    "CONVICTION_PLATINUM",
    "CONVICTION_SILVER",
    "CONVICTION_TIERS",
    "SKIP_BRONZE_DEFAULT",
    "apply_conviction_alloc",
    "conviction_badge",
    "conviction_badge_line",
    "conviction_multiplier",
    "conviction_wager_importance",
    "parse_conviction",
    "should_skip_bronze",
]

