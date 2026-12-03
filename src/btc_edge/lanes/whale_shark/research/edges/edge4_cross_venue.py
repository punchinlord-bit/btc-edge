"""Edge 4 — Cross-venue implied-probability discrepancy (Polymarket vs. Kalshi).

Compares the implied probability for the SAME 15m BTC window across Polymarket
(and a spot anchor) vs. Kalshi, and trades the mispricing when it exceeds fees +
buffer.

DATA STATUS: the historical dataset contains NO Polymarket 15m window history and
no Binance/Coinbase anchor series aligned to these windows. This edge therefore
reports ``available=False`` and the harness SKIPS it — no fabricated metrics. The
discrepancy logic is implemented and unit-tested so it is ready when a Polymarket
15m history ingest exists.
"""

from __future__ import annotations

from typing import Any

from btc_edge.lanes.whale_shark.research.edges.base import (
    EdgeAvailability,
    EdgeSignal,
)

DISCREPANCY_BUFFER = 0.04  # 4c cross-venue gap required before trading


class CrossVenueEdge:
    name = "edge4_cross_venue"

    def __init__(self, buffer: float = DISCREPANCY_BUFFER) -> None:
        self.buffer = float(buffer)

    def availability(self) -> EdgeAvailability:
        return EdgeAvailability(
            available=False,
            reason="missing_historical_feed: no Polymarket 15m window history and "
            "no aligned Binance/Coinbase anchor series",
            missing_feeds=("polymarket_15m_history", "binance_anchor_series"),
        )

    def generate(self, rows: list[dict[str, Any]]) -> list[EdgeSignal]:
        # Unreachable while availability is False; correct for when the feed lands.
        out: list[EdgeSignal] = []
        for r in rows:
            poly_prob = r.get("polymarket_prob")
            mid = float(r.get("market_mid") or 0.5)
            side = None
            if poly_prob is not None:
                gap = float(poly_prob) - mid
                if gap > self.buffer:
                    side = "yes"  # Polymarket richer -> Kalshi yes underpriced
                elif -gap > self.buffer:
                    side = "no"
            out.append(
                EdgeSignal(
                    window_id=int(r["window_id"]),
                    asset=str(r["asset"]).upper(),
                    ts=float(r["ts"]),
                    side=side,
                    price=mid,
                    outcome=int(r["outcome"]),
                    is_maker=False,
                )
            )
        return out


__all__ = ["CrossVenueEdge"]
