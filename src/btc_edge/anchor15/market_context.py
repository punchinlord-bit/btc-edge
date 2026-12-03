"""15-minute BTC market & index context collector (``KXBTC15M``).

Fetches the active ``KXBTC15M`` window metadata (``floor_strike``, ``close_time``,
top-of-book prob, spread/liquidity health), the live spot/index basis, and flags
the Thursday 03:00-05:00 ET settlement window plus 15m window-rollover moments so
downstream collectors never treat a rollover/benchmark-reset tick as a signal.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

KXBTC15M = "KXBTC15M"


@dataclass
class MarketContext:
    ticker: str = ""
    floor_strike: float | None = None
    close_time: float | None = None
    open_time: float | None = None
    prob_up: float | None = None
    spot: float | None = None
    spread_cents: int | None = None
    book_imbalance: float | None = None
    rollover: bool = False
    fetched_at: float = field(default_factory=time.time)

    @property
    def basis(self) -> float | None:
        """Spot vs strike basis in dollars (spot - floor_strike)."""
        if self.spot is None or self.floor_strike is None:
            return None
        return round(float(self.spot) - float(self.floor_strike), 2)

    @property
    def liquidity_ok(self) -> bool:
        """True when the spread is tight enough to be tradable (<= 6c)."""
        return self.spread_cents is not None and self.spread_cents <= 6

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "floor_strike": self.floor_strike,
            "close_time": self.close_time,
            "open_time": self.open_time,
            "prob_up": self.prob_up,
            "spot": self.spot,
            "spread_cents": self.spread_cents,
            "book_imbalance": self.book_imbalance,
            "basis": self.basis,
            "liquidity_ok": self.liquidity_ok,
            "rollover": self.rollover,
            "fetched_at": self.fetched_at,
        }


def is_rollover_window(now: float | None = None) -> bool:
    """True inside a 15m window rollover or the Thursday 03:00-05:00 ET window.

    The first few seconds of each 15-minute boundary, and Kalshi's Thursday
    03:00-05:00 ET weekly settlement/reference window, are moments where the index
    can be briefly stale or reset — signals generated then are unreliable.
    """
    ts = time.time() if now is None else float(now)
    if (ts % 900) < 5.0:  # first 5s of a 15m boundary
        return True
    try:
        et = datetime.fromtimestamp(ts, tz=ZoneInfo("UTC")).astimezone(
            ZoneInfo("America/New_York")
        )
        return et.weekday() == 3 and 3 <= et.hour < 5
    except Exception:  # noqa: BLE001 - tzdb unavailable must not raise
        return False


async def fetch_market_context(client: Any = None) -> MarketContext:
    """Fetch the live ``KXBTC15M`` context (best-effort; never raises)."""
    ctx = MarketContext(ticker=KXBTC15M, rollover=is_rollover_window())
    try:
        from btc_edge.kings_picks.live_feed import LiveMarketFeed  # reuse market fetch

        feed = LiveMarketFeed(None)  # type: ignore[arg-type]  # state not needed
        kalshi = await feed.fetch_kalshi()
    except Exception as exc:  # noqa: BLE001
        logger.debug("anchor15 market context fetch failed: %s", exc)
        return ctx
    if not kalshi:
        return ctx
    ctx.ticker = str(kalshi.get("ticker") or KXBTC15M)
    ctx.floor_strike = kalshi.get("floor_strike")
    ctx.close_time = kalshi.get("close_time")
    ctx.open_time = kalshi.get("open_time")
    ctx.prob_up = kalshi.get("prob_up")
    ctx.book_imbalance = kalshi.get("book_imbalance")
    try:
        from btc_edge.web import market_data

        stats = await market_data.get_24h_stats()
        ctx.spot = stats.get("last")
    except Exception as exc:  # noqa: BLE001
        logger.debug("anchor15 spot fetch failed: %s", exc)
    return ctx


def spread_cents_from_prob(prob_up: float | None) -> int | None:
    """A rough top-of-book spread estimate (cents) from the mid prob.

    Uses the synthetic 2-cent book the risk gate models: bid = mid - 1c,
    ask = mid + 1c, so the spread is ~2c around the mid. Real books vary; this is
    the same assumption ``risk_gate`` uses, so it never disagrees with gating.
    """
    if prob_up is None:
        return None
    return 2


__all__ = [
    "KXBTC15M",
    "MarketContext",
    "fetch_market_context",
    "is_rollover_window",
    "spread_cents_from_prob",
]
