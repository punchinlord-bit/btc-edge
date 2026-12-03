"""Shared contract for Whale Shark research edges.

An edge consumes LEAK-FREE historical rows and emits a per-row directional signal
(``"yes"``/``"no"``/``None`` to abstain) plus the Kalshi mid it would trade
against. The harness turns these into fee-adjusted PnL under strict walk-forward
+ permutation controls. An edge whose required historical feed is absent returns
``available=False`` with a reason — the harness then reports it as SKIPPED and
fabricates NO metrics.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(slots=True)
class EdgeSignal:
    """One directional call for one window (or an abstain)."""

    window_id: int
    asset: str
    ts: float
    side: str | None  # "yes" | "no" | None (abstain)
    price: float  # Kalshi mid (dollars 0..1) the edge trades against
    outcome: int  # realized 1=yes won, 0=no won
    is_maker: bool = False
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class EdgeAvailability:
    """Whether an edge can run on the present historical data."""

    available: bool
    reason: str = ""
    missing_feeds: tuple[str, ...] = ()


class ResearchEdge(Protocol):
    """Protocol every edge module implements."""

    name: str

    def availability(self) -> EdgeAvailability:
        """Report whether required historical columns/feeds exist."""
        ...

    def generate(self, rows: list[dict[str, Any]]) -> list[EdgeSignal]:
        """Produce signals for the given chronological rows (no lookahead)."""
        ...


def normalize_side(side: Any) -> str | None:
    """Map up/down/yes/no to yes/no; anything else abstains (None)."""
    s = str(side or "").strip().lower()
    if s in ("yes", "up", "long", "above", "bull"):
        return "yes"
    if s in ("no", "down", "short", "below", "bear"):
        return "no"
    return None


__all__ = [
    "EdgeAvailability",
    "EdgeSignal",
    "ResearchEdge",
    "normalize_side",
]
