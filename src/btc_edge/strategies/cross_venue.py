"""Cross-venue relative mispricing signal (Polymarket vs. Kalshi).

Ports the relative-mispricing logic from
``btc_edge.lanes.whale_shark.research.edges.edge4_cross_venue`` into a clean,
dependency-free helper usable by the live Shark loop. Compares the implied
probability for the SAME 15m BTC window across Polymarket and Kalshi and
returns the side to trade on Kalshi when the gap clears fees + buffer.

The historical whale-shark harness reports ``available=False`` because there is
no Polymarket 15m history feed; the LIVE loop has both venues in memory and can
therefore evaluate this edge in real time (shadow-only by default).
"""

from __future__ import annotations

from dataclasses import dataclass

DISCREPANCY_BUFFER = 0.04  # 4c cross-venue gap required before trading


@dataclass(frozen=True, slots=True)
class CrossVenueSignal:
    side: str | None   # "yes" (buy Kalshi up) | "no" (buy Kalshi down) | None
    gap: float         # polymarket_prob - kalshi_mid


def cross_venue_signal(
    kalshi_mid: float,
    polymarket_prob: float,
    buffer: float = DISCREPANCY_BUFFER,
) -> CrossVenueSignal:
    """Return the Kalshi side to trade given a Polymarket-vs-Kalshi gap.

    * ``polymarket_prob - kalshi_mid > buffer``  -> Kalshi "yes" is underpriced.
    * ``kalshi_mid - polymarket_prob > buffer``  -> Kalshi "no" is underpriced.
    * otherwise -> no trade (gap inside the buffer).

    ``polymarket_prob`` of ``None`` is treated as "no feed" and returns no side.
    """
    if polymarket_prob is None:
        return CrossVenueSignal(None, 0.0)
    if kalshi_mid is None:
        return CrossVenueSignal(None, 0.0)
    mid = float(kalshi_mid)
    poly = float(polymarket_prob)
    gap = poly - mid
    if gap > buffer:
        return CrossVenueSignal("yes", gap)
    if -gap > buffer:
        return CrossVenueSignal("no", gap)
    return CrossVenueSignal(None, gap)


__all__ = ["CrossVenueSignal", "cross_venue_signal", "DISCREPANCY_BUFFER"]