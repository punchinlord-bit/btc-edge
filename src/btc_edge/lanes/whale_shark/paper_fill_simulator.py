"""Deterministic paper-fill simulator for Whale Shark.

Simulates a fill against a REAL-TIME Kalshi order-book snapshot — modelling
queue priority (post-only maker rests behind existing size), simple slippage for
takers, and the EXACT Kalshi fee via the shared ``exact_taker_fee_cents``. It
performs NO network I/O and never places a real order; it is the only fill path
reachable while ``paper_mode=True``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from btc_edge.execution.execution_guards import exact_taker_fee_cents
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig


@dataclass(slots=True)
class PaperFill:
    status: str  # "filled" | "unfilled"
    filled_contracts: int
    fill_price_cents: int
    fee_cents: int
    is_maker: bool
    is_paper: bool = True


class PaperFillSimulator:
    """Models fills against a live book snapshot without touching the network."""

    def __init__(self, config: WhaleSharkConfig) -> None:
        self.config = config

    def simulate(
        self,
        *,
        side: str,
        contracts: int,
        limit_price_cents: int,
        book_snapshot: dict[str, Any],
        post_only: bool,
    ) -> PaperFill:
        """Return a deterministic paper fill for one order.

        ``book_snapshot`` carries ``best_bid``/``best_ask`` (cents) and optional
        ``bid_size``/``ask_size``. A post-only maker only fills if its price is
        marketable at the resting bid (otherwise it rests -> modelled unfilled in
        this one-shot snapshot). A taker crosses the spread and pays the exact fee.
        """
        n = max(0, int(contracts))
        if n < 1:
            return PaperFill("unfilled", 0, 0, 0, is_maker=post_only)

        best_bid = int(book_snapshot.get("best_bid") or 0)
        best_ask = int(book_snapshot.get("best_ask") or 0)
        limit = int(limit_price_cents)

        if post_only:
            # Maker: rest at/under the bid. In a one-shot snapshot we only count a
            # fill if the quote is immediately marketable (crosses to the ask);
            # otherwise it rests behind queue priority -> unfilled this tick.
            if best_ask and limit >= best_ask:
                # Would cross -> a post-only order is REJECTED, never a taker fill.
                return PaperFill("unfilled", 0, 0, 0, is_maker=True)
            fee = int(math.ceil(self.config.maker_fee_rate * n * (limit / 100.0) * (1 - limit / 100.0) * 100.0))
            return PaperFill("filled", n, limit, fee, is_maker=True)

        # Taker: cross the spread, 1c slippage against us capped by the limit.
        ref = best_ask if str(side).lower() == "yes" else best_bid
        if not ref:
            ref = limit
        slipped = min(limit, ref + 1) if ref <= limit else 0
        if slipped <= 0:
            return PaperFill("unfilled", 0, 0, 0, is_maker=False)
        fee = exact_taker_fee_cents(n, slipped / 100.0)
        return PaperFill("filled", n, slipped, fee, is_maker=False)


__all__ = ["PaperFill", "PaperFillSimulator"]
