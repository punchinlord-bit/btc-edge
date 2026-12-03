"""Edge 2 — Post-only maker spread capture with adverse-selection guard.

Quotes a post-only maker to capture the bid-ask spread (paying $0 maker fee) and
skips windows where adverse selection is likely. The historical ``window_snapshots``
table DOES carry ``bid_ask_spread`` and ``book_imbalance``, so this edge is
genuinely backtestable on microstructure (unlike edges needing live spot/IV).

Model: only quote when the spread is wide enough to be worth capturing AND the
book is not heavily imbalanced against us (imbalance proxies adverse selection /
impending spot jump). Side is chosen toward the heavier resting side (we provide
liquidity to the dominant flow). Fills are modelled as maker (is_maker=True) so
the harness applies the maker fee, not the taker fee.
"""

from __future__ import annotations

from typing import Any

from btc_edge.lanes.whale_shark.research.edges.base import (
    EdgeAvailability,
    EdgeSignal,
)

MIN_SPREAD = 0.02          # 2c minimum spread to bother capturing
MAX_ADVERSE_IMBALANCE = 0.65  # abstain if book_imbalance exceeds this (adverse)


class MakerSpreadEdge:
    name = "edge2_maker_spread"

    def __init__(
        self,
        min_spread: float = MIN_SPREAD,
        max_adverse_imbalance: float = MAX_ADVERSE_IMBALANCE,
    ) -> None:
        self.min_spread = float(min_spread)
        self.max_adverse_imbalance = float(max_adverse_imbalance)

    def availability(self) -> EdgeAvailability:
        return EdgeAvailability(
            available=True,
            reason="backtestable: bid_ask_spread + book_imbalance present in window_snapshots",
        )

    def generate(self, rows: list[dict[str, Any]]) -> list[EdgeSignal]:
        out: list[EdgeSignal] = []
        for r in rows:
            spread = r.get("bid_ask_spread")
            imbalance = r.get("book_imbalance")
            mid = float(r.get("market_mid") or 0.5)
            if spread is None or imbalance is None:
                side = None
            else:
                spread_f = float(spread)
                imb = float(imbalance)  # expected in [-1, 1] or [0,1]; treat |imb|
                if spread_f < self.min_spread:
                    side = None  # not worth capturing
                elif abs(imb) > self.max_adverse_imbalance:
                    side = None  # adverse-selection / spot-jump guard
                else:
                    # Provide liquidity toward the heavier resting side.
                    side = "yes" if imb >= 0 else "no"
            out.append(
                EdgeSignal(
                    window_id=int(r["window_id"]),
                    asset=str(r["asset"]).upper(),
                    ts=float(r["ts"]),
                    side=side,
                    price=mid,
                    outcome=int(r["outcome"]),
                    is_maker=True,
                    meta={"spread": spread, "imbalance": imbalance},
                )
            )
        return out


__all__ = ["MakerSpreadEdge"]
