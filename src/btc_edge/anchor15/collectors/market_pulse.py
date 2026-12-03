"""Multi-venue 15m ``KXBTC15M`` + spot basis & depth context.

Pulls live ``KXBTC15M`` market state alongside concurrent Coinbase + Kraken spot
tickers to compute a composite spot price, cross-exchange spread, spot-vs-strike
distance ($ and %), implied probability skew, orderbook imbalance and rollover
status. Fully fault-isolated: a dead exchange just contributes ``None``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from btc_edge.anchor15.market_context import (
    MarketContext,
    fetch_market_context,
    is_rollover_window,
)

logger = logging.getLogger(__name__)

COINBASE_TICKER = "https://api.exchange.coinbase.com/products/BTC-USD/ticker"
KRAKEN_TICKER = "https://api.kraken.com/0/public/Ticker?pair=XBTUSD"


async def _coinbase_spot(client: Any) -> float | None:
    try:
        resp = await client.get(COINBASE_TICKER)
        resp.raise_for_status()
        return float(resp.json().get("price"))
    except Exception as exc:  # noqa: BLE001
        logger.debug("market_pulse: coinbase spot failed: %s", exc)
        return None


async def _kraken_spot(client: Any) -> float | None:
    try:
        resp = await client.get(KRAKEN_TICKER)
        resp.raise_for_status()
        data = (resp.json().get("result") or {}).get("XBTUSD") or {}
        c = (data.get("c") or [None])[0]
        return float(c) if c is not None else None
    except Exception as exc:  # noqa: BLE001
        logger.debug("market_pulse: kraken spot failed: %s", exc)
        return None


def _composite(coinbase: float | None, kraken: float | None) -> float | None:
    vals = [v for v in (coinbase, kraken) if v is not None]
    if not vals:
        return None
    return round(sum(vals) / len(vals), 2)


async def collect_market_pulse(client: Any) -> dict[str, Any]:
    """Gather KXBTC15M context + multi-venue spot basis in one pass."""
    ctx = await fetch_market_context()
    coinbase, kraken = await asyncio.gather(
        _coinbase_spot(client), _kraken_spot(client), return_exceptions=True
    )
    cb = coinbase if isinstance(coinbase, float) else None
    kr = kraken if isinstance(kraken, float) else None
    spot = _composite(cb, kr)
    cross_spread = (abs(cb - kr) if (cb is not None and kr is not None) else None)

    strike = ctx.floor_strike
    distance_usd = (spot - strike) if (spot is not None and strike is not None) else None
    distance_pct = ((spot - strike) / strike * 100.0) if distance_usd is not None and strike else None

    implied = ctx.prob_up
    skew = (implied - 0.5) if implied is not None else None  # implied prob skew from 50%

    return {
        "context": ctx.to_dict(),
        "spot": spot,
        "coinbase": cb,
        "kraken": kr,
        "cross_exchange_spread": cross_spread,
        "distance_usd": round(distance_usd, 2) if distance_usd is not None else None,
        "distance_pct": round(distance_pct, 3) if distance_pct is not None else None,
        "implied_prob": implied,
        "prob_skew": skew,
        "book_imbalance": ctx.book_imbalance,
        "rollover": is_rollover_window(),
    }


__all__ = ["collect_market_pulse"]
