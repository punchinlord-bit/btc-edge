"""Isolated multi-asset operational lane framework.

Each asset runs in its own lane with:
  * an independent sizing policy (isolated capital allocation),
  * its own "brain point" (decoupled feature-fusion + scoring),
  * its own executor (so a failure in one lane can never bleed threads or capital
    into another).

The BTC 15m lane is the protected primary core; SOL/XRP DEX lanes are low-risk
learning sandboxes with a hardcoded $0.10-$0.40 per-trade cap.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import StrEnum


class LaneTag(StrEnum):
    BTC_15M = "[BTC-15M]"
    BTC_1H = "[BTC-1H]"
    ETH_1H = "[ETH-1H]"
    SOL_DEX = "[SOL-DEX]"
    XRP_DEX = "[XRP-DEX]"


@dataclass(slots=True, frozen=True)
class LaneSizing:
    """Isolated per-lane capital allocation policy."""

    min_stake: float
    max_stake: float

    def clamp(self, amount: float) -> float:
        return max(self.min_stake, min(amount, self.max_stake))

    def in_bounds(self, amount: float) -> bool:
        return self.min_stake <= amount <= self.max_stake


class LaneBrain:
    """Decoupled per-lane feature-fusion + scoring (no cross-lane contamination).

    Each lane instantiates its OWN brain; the ``features`` dict it consumes is scoped
    strictly to that lane's inputs (BTC sentiment never pollutes SOL/XRP order flow,
    and vice versa).
    """

    def __init__(self, lane_id: str, weights: dict[str, float] | None = None) -> None:
        self.lane_id = lane_id
        self.weights = dict(weights or {})

    def score(self, features: dict[str, float]) -> float:
        """Return a conviction score in [0, 1] from this lane's features."""
        if not self.weights:
            return 0.5
        num = 0.0
        den = 0.0
        for k, w in self.weights.items():
            v = float(features.get(k, 0.0))
            num += w * max(0.0, min(1.0, v))
            den += abs(w)
        if den <= 0:
            return 0.5
        return num / den


@dataclass(slots=True)
class LaneResult:
    lane_id: str
    tag: str
    asset: str
    side: str
    amount: float
    status: str  # "DRY_RUN" | "EXECUTED" | "REJECTED" | "ERROR"
    score: float = 0.0
    slippage: float = 0.0
    detail: str = ""
    ts: float = field(default_factory=time.time)


class Lane:
    """A self-contained operational lane (isolated sizing + brain + executor)."""

    def __init__(
        self,
        lane_id: str,
        tag: LaneTag,
        asset: str,
        sizing: LaneSizing,
        brain: LaneBrain | None = None,
    ) -> None:
        self.lane_id = lane_id
        self.tag = tag
        self.asset = asset
        self.sizing = sizing
        self.brain = brain or LaneBrain(lane_id)
        # Per-lane state (isolated; a lane's failure never touches another lane).
        self._enabled = True
        self._last_error: str | None = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    def disable(self, reason: str) -> None:
        self._enabled = False
        self._last_error = reason

    def enable(self) -> None:
        self._enabled = True
        self._last_error = None

    def size(self, base: float) -> float:
        """Clamp a proposed stake into this lane's isolated sizing band."""
        return self.sizing.clamp(base)

    def label(self, text: str) -> str:
        """Prefix a message with this lane's tag (for logs + Telegram)."""
        return f"{self.tag} {text}"
