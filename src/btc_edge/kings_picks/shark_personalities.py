"""Four per-account pirate trading personalities for the regular ðŸ¦ˆ Shark Bot.

Each personality bundles the *entry-threshold* and *sizing* knobs that make the
Shark more or less opportunity-seeking, while the HARD safety rails (price cap,
daily drawdown kill-switch, fee-adjusted positive-EV floor, directional exposure
cap) stay constant and are never weakened by a personality.

A personality changes REAL backend behaviour: it feeds the ``RiskController``
(min net edge, longshot floor, fractional-Kelly fraction, per-trade bankroll cap)
and the per-window position cap. It is per-account, so one user's Hunter never
leaks into another user's Turtle.

Order of aggressiveness (most selective -> most opportunistic):

    TURTLE  ->  DECKHAND  ->  HUNTER  ->  BLOOD
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

PERSONALITY_ORDER: tuple[str, ...] = ("turtle", "deckhand", "hunter", "blood")
DEFAULT_PERSONALITY: str = "deckhand"


@dataclass(frozen=True)
class Personality:
    key: str
    emoji: str
    name: str
    description: str
    min_net_edge: float
    min_contract_price: float
    kelly_fraction: float
    max_bankroll_pct: float
    max_positions_per_window: int
    cooldown_seconds: int


PERSONALITIES: dict[str, Personality] = {
    "turtle": Personality(
        key="turtle", emoji="ðŸ¢", name="Turtle Waters",
        description="The patient hunter waits for the perfect strike.",
        min_net_edge=0.05, min_contract_price=0.20, kelly_fraction=0.10,
        max_bankroll_pct=0.02, max_positions_per_window=1, cooldown_seconds=900,
    ),
    "deckhand": Personality(
        key="deckhand", emoji="âš“", name="Deckhand",
        description="Always on patrol. Ready when opportunity appears.",
        min_net_edge=0.03, min_contract_price=0.10, kelly_fraction=0.15,
        max_bankroll_pct=0.03, max_positions_per_window=1, cooldown_seconds=300,
    ),
    "hunter": Personality(
        key="hunter", emoji="🦈", name="Hunter",
        description="The Hunter actively pursues opportunities instead of waiting endlessly.",
        min_net_edge=0.015, min_contract_price=0.03, kelly_fraction=0.20,
        max_bankroll_pct=0.05, max_positions_per_window=2, cooldown_seconds=120,
    ),
    "blood": Personality(
        key="blood", emoji="â˜ ï¸", name="Blood in the Water",
        description="When blood hits the water, the Shark goes hunting.",
        min_net_edge=0.01, min_contract_price=0.02, kelly_fraction=0.25,
        max_bankroll_pct=0.06, max_positions_per_window=3, cooldown_seconds=60,
    ),
}


def normalize_key(name: Any) -> str:
    """Map any input (key, name, or fuzzy) to a canonical key, else the default."""
    raw = str(name or "").strip().lower()
    for key, p in PERSONALITIES.items():
        if raw == key or raw == p.name.lower() or raw == p.emoji.strip():
            return key
    alias = {
        "turtle waters": "turtle", "conservative": "turtle",
        "balanced": "deckhand",
        "aggressive": "hunter",
        "blood in the water": "blood", "maximum": "blood",
    }.get(raw)
    return alias or DEFAULT_PERSONALITY


def get(name: Any) -> Personality:
    """Return the ``Personality`` for a key/name (never raises; falls back to deckhand)."""
    return PERSONALITIES[normalize_key(name)]


def next_personality(name: Any) -> str:
    """Cycle to the next-more-aggressive personality (wraps back to turtle)."""
    idx = PERSONALITY_ORDER.index(normalize_key(name))
    return PERSONALITY_ORDER[(idx + 1) % len(PERSONALITY_ORDER)]


def apply_personality(controller: Any, name: Any) -> Personality:
    """Apply a personality's thresholds to a ``RiskController``-like object.

    Mutates ``controller`` (``min_net_edge``, ``min_contract_price``,
    ``kelly_fraction``, ``max_bankroll_pct``) and returns the resolved
    ``Personality``. A ``None`` controller is a safe no-op (metadata only).
    """
    p = get(name)
    if controller is not None:
        controller.min_net_edge = p.min_net_edge
        controller.min_contract_price = p.min_contract_price
        controller.kelly_fraction = p.kelly_fraction
        controller.max_bankroll_pct = p.max_bankroll_pct
    return p


def personality_card(name: Any) -> dict[str, Any]:
    """Dashboard/telegram-facing summary of a personality and its effects."""
    p = get(name)
    return {
        "key": p.key, "emoji": p.emoji, "name": p.name,
        "description": p.description,
        "min_net_edge": p.min_net_edge,
        "min_contract_price": p.min_contract_price,
        "kelly_fraction": p.kelly_fraction,
        "max_bankroll_pct": p.max_bankroll_pct,
        "max_positions_per_window": p.max_positions_per_window,
        "cooldown_seconds": p.cooldown_seconds,
    }


__all__ = [
    "DEFAULT_PERSONALITY", "PERSONALITIES", "PERSONALITY_ORDER", "Personality",
    "apply_personality", "get", "next_personality", "normalize_key",
    "personality_card",
]
