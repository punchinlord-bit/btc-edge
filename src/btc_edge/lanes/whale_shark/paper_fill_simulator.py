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


#: Kalshi contracts trade 1..99c; a paper fill outside that band is impossible
#: (the old simulator booked 99/100/101c fills from a synthetic mid+1 "ask").
MIN_PRICE_CENTS = 1
MAX_PRICE_CENTS = 99


@dataclass(slots=True)
class PaperFill:
    status: str  # "filled" | "unfilled" | "resting"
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

        ``book_snapshot`` is in the BOUGHT side's own terms: ``best_bid`` /
        ``best_ask`` (cents) of the contract we buy (YES quotes for ``yes``, the
        complementary NO quotes for ``no``).

        * Post-only maker: never fills on submit. If it would cross it is rejected
          (``unfilled``); otherwise it RESTS (``resting``) and only fills later via
          :meth:`maker_touch_fill` when the book trades down to its price.
        * Taker: lifts the real ask (+1c slippage), capped at the limit and 99c;
          no ask / ask above the limit / ask >= 100c -> ``unfilled``.
        """
        del side  # the snapshot is already side-normalised
        n = max(0, int(contracts))
        if n < 1:
            return PaperFill("unfilled", 0, 0, 0, is_maker=post_only)

        best_ask = int(book_snapshot.get("best_ask") or 0)
        limit = min(int(limit_price_cents), MAX_PRICE_CENTS)
        if limit < MIN_PRICE_CENTS:
            return PaperFill("unfilled", 0, 0, 0, is_maker=post_only)

        if post_only:
            if best_ask and limit >= best_ask:
                # Would cross -> a post-only order is REJECTED, never a taker fill.
                return PaperFill("unfilled", 0, 0, 0, is_maker=True)
            return PaperFill("resting", 0, limit, 0, is_maker=True)

        if not best_ask or best_ask > MAX_PRICE_CENTS or best_ask > limit:
            return PaperFill("unfilled", 0, 0, 0, is_maker=False)
        price = min(limit, best_ask + 1, MAX_PRICE_CENTS)
        fee = exact_taker_fee_cents(n, price / 100.0)
        return PaperFill("filled", n, price, fee, is_maker=False)

    def maker_touch_fill(
        self, *, contracts: int, limit_price_cents: int, book_snapshot: dict[str, Any],
    ) -> PaperFill:
        """Fill a RESTING maker bid only once the book touches/crosses it.

        Our bid at ``L`` is hit when the bought side's ``best_ask`` comes down to
        ``<= L`` (a seller met our level) or the ``best_bid`` falls below ``L``
        (our whole level traded through). Otherwise it keeps resting.
        """
        n = max(0, int(contracts))
        limit = min(int(limit_price_cents), MAX_PRICE_CENTS)
        best_bid = int(book_snapshot.get("best_bid") or 0)
        best_ask = int(book_snapshot.get("best_ask") or 0)
        touched = (best_ask and best_ask <= limit) or (best_bid and best_bid < limit)
        if n < 1 or not touched:
            return PaperFill("resting", 0, limit, 0, is_maker=True)
        fee = int(math.ceil(self.config.maker_fee_rate * n * (limit / 100.0) * (1 - limit / 100.0) * 100.0))
        return PaperFill("filled", n, limit, fee, is_maker=True)


__all__ = ["MAX_PRICE_CENTS", "MIN_PRICE_CENTS", "PaperFill", "PaperFillSimulator"]
