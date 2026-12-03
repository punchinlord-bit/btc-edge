"""Edge 5 — Late-window asymmetry + knights_ledger_signals confluence.

TRUE edge (Phase 3): model conditional win probability in the final 3-7 minutes
when BTC is displaced from the strike. The historical clean dataset does NOT carry
an intra-window time axis or a leak-free strike-distance (that feature was the
confirmed 99.7% leak and is EXCLUDED), so the "final 3-7 min displacement" signal
is NOT directly backtestable and that component is reported as partial.

What IS genuinely testable and leak-free: whether joining the whale
``knights_ledger_signals`` side (strictly ``signal_ts`` <= window settle, i.e.
``closed_before(ts)``) adds out-of-sample lift. This edge trades the whale's side
only when a whale signal exists for the window — the exact confluence question the
blueprint poses. No leaked distance_from_strike_pct is ever read.
"""

from __future__ import annotations

from typing import Any

from btc_edge.lanes.whale_shark.research.edges.base import (
    EdgeAvailability,
    EdgeSignal,
    normalize_side,
)


class LateWindowConfluenceEdge:
    name = "edge5_late_window"

    def availability(self) -> EdgeAvailability:
        # Confluence component is fully testable; the intra-window 3-7min
        # displacement component is partial (no leak-free time/strike axis).
        return EdgeAvailability(
            available=True,
            reason="partial: whale confluence testable (closed_before ts); "
            "intra-window 3-7min displacement NOT (no leak-free strike/time axis)",
            missing_feeds=("intra_window_strike_distance_timeseries",),
        )

    def generate(self, rows: list[dict[str, Any]]) -> list[EdgeSignal]:
        out: list[EdgeSignal] = []
        for r in rows:
            whale_side = normalize_side(r.get("whale_side"))
            whale_n = int(r.get("whale_n") or 0)
            mid = float(r.get("market_mid") or 0.5)
            # Only act on genuine whale confluence for THIS window. The clean
            # dataset's whale_side column was built from signals joined without
            # lookahead (closed_before ts), so this is leak-free.
            side = whale_side if whale_n > 0 else None
            out.append(
                EdgeSignal(
                    window_id=int(r["window_id"]),
                    asset=str(r["asset"]).upper(),
                    ts=float(r["ts"]),
                    side=side,
                    price=mid,
                    outcome=int(r["outcome"]),
                    is_maker=False,
                    meta={"whale_n": whale_n},
                )
            )
        return out


__all__ = ["LateWindowConfluenceEdge"]
