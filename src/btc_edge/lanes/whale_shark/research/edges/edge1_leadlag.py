"""Edge 1 — Spot-to-Kalshi lead-lag (CF Benchmarks proxy).

TRUE edge (Phase 3): ingest Coinbase/Kraken spot ticks and trade when Kalshi's
book lags a sharp spot move. The historical dataset has NO raw spot tick stream,
so the full edge is NOT backtestable here. The best leak-free PROXY available is
``btc_velocity_15s_bps`` (short-horizon spot velocity captured at window open)
combined with the Kalshi ``market_mid`` — i.e. "when spot is moving fast but the
Kalshi mid is still near 0.5, lean in the direction of the velocity."

This proxy is clearly labelled as a proxy; it does NOT claim to be the latency
edge. A ``velocity_threshold_bps`` gate keeps it from trading noise.
"""

from __future__ import annotations

from typing import Any

from btc_edge.lanes.whale_shark.research.edges.base import (
    EdgeAvailability,
    EdgeSignal,
)

VELOCITY_THRESHOLD_BPS = 5.0
MID_NEUTRAL_BAND = 0.08  # only act when the mid is still within 0.5 +/- band


class LeadLagEdge:
    name = "edge1_leadlag"

    def __init__(self, velocity_threshold_bps: float = VELOCITY_THRESHOLD_BPS) -> None:
        self.velocity_threshold_bps = float(velocity_threshold_bps)

    def availability(self) -> EdgeAvailability:
        # Proxy-only: raw spot ticks absent. Runs on velocity proxy but flags it.
        return EdgeAvailability(
            available=True,
            reason="proxy_only: using btc_velocity_15s_bps (no raw spot tick history)",
            missing_feeds=("coinbase_ws_ticks", "kraken_ws_ticks"),
        )

    def generate(self, rows: list[dict[str, Any]]) -> list[EdgeSignal]:
        out: list[EdgeSignal] = []
        for r in rows:
            vel = float(r.get("btc_velocity_15s_bps") or 0.0)
            mid = float(r.get("market_mid") or 0.5)
            # Only lean in when velocity is decisive AND the mid hasn't caught up.
            if abs(vel) < self.velocity_threshold_bps:
                side = None
            elif abs(mid - 0.5) > MID_NEUTRAL_BAND:
                side = None  # the book already moved; no lag to exploit
            else:
                side = "yes" if vel > 0 else "no"
            out.append(
                EdgeSignal(
                    window_id=int(r["window_id"]),
                    asset=str(r["asset"]).upper(),
                    ts=float(r["ts"]),
                    side=side,
                    price=mid,
                    outcome=int(r["outcome"]),
                    is_maker=False,
                    meta={"velocity_bps": vel, "proxy": True},
                )
            )
        return out


__all__ = ["LeadLagEdge"]
