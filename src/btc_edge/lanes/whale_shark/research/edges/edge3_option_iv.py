"""Edge 3 — Black-Scholes binary N(d2) fair value vs. Kalshi price.

Prices the 15-minute strike as a cash-or-nothing binary using short-dated BTC
implied volatility and trades when Kalshi's mid deviates from fair value beyond
fees + a safety buffer.

DATA STATUS: this edge REQUIRES (a) short-dated BTC implied vol history (Deribit)
and (b) a reliable strike + spot at window open. The historical dataset has
NEITHER a Deribit IV series NOR a populated strike table (``king_strike_setups``
is empty; ``knights.strike_price`` is sparse/noisy). Therefore this edge reports
``available=False`` and the harness SKIPS it — no metrics are fabricated.

The N(d2) math below is implemented and unit-tested so it is ready the moment a
Deribit IV + strike history ingest exists (Phase 3 feed work).
"""

from __future__ import annotations

import math
from typing import Any

from btc_edge.lanes.whale_shark.research.edges.base import (
    EdgeAvailability,
    EdgeSignal,
)

FAIR_VALUE_BUFFER = 0.03  # 3c edge required beyond fees before trading


def _norm_cdf(x: float) -> float:
    """Standard normal CDF via erf (no SciPy dependency)."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def binary_call_fair_value(
    spot: float, strike: float, iv_annual: float, minutes_to_expiry: float
) -> float:
    """Cash-or-nothing binary call fair value = N(d2).

    ``iv_annual`` is annualized implied vol (e.g. 0.60 = 60%). Returns the
    risk-neutral probability the spot finishes above the strike at expiry.
    """
    if spot <= 0 or strike <= 0 or iv_annual <= 0 or minutes_to_expiry <= 0:
        return 0.5
    t = minutes_to_expiry / (365.0 * 24.0 * 60.0)  # years
    vol_t = iv_annual * math.sqrt(t)
    if vol_t <= 0:
        return 1.0 if spot >= strike else 0.0
    d2 = (math.log(spot / strike) - 0.5 * iv_annual * iv_annual * t) / vol_t
    return _norm_cdf(d2)


class OptionIVEdge:
    name = "edge3_option_iv"

    def __init__(self, buffer: float = FAIR_VALUE_BUFFER) -> None:
        self.buffer = float(buffer)

    def availability(self) -> EdgeAvailability:
        # No Deribit IV history and no reliable strike/spot series -> cannot backtest.
        return EdgeAvailability(
            available=False,
            reason="missing_historical_feed: no Deribit short-dated IV history and "
            "no populated strike/spot series (king_strike_setups empty)",
            missing_feeds=("deribit_iv_history", "strike_spot_at_open"),
        )

    def generate(self, rows: list[dict[str, Any]]) -> list[EdgeSignal]:
        # Unreachable while availability().available is False (harness skips),
        # but kept correct for when the IV/strike feed lands.
        out: list[EdgeSignal] = []
        for r in rows:
            spot = r.get("spot")
            strike = r.get("strike")
            iv = r.get("iv_annual")
            ttm = r.get("minutes_to_expiry")
            mid = float(r.get("market_mid") or 0.5)
            side = None
            if None not in (spot, strike, iv, ttm):
                fair = binary_call_fair_value(float(spot), float(strike), float(iv), float(ttm))
                if fair - mid > self.buffer:
                    side = "yes"
                elif mid - fair > self.buffer:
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


__all__ = ["OptionIVEdge", "binary_call_fair_value"]
