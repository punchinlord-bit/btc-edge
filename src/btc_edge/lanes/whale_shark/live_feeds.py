"""Whale Shark live market-data feeds + stale-feed kill-switch (Phase 3).

Unifies the READ-ONLY public spot anchors (Coinbase + Kraken) that CF Benchmarks
aggregates for the ``KXBTC15M`` settlement index, and enforces the hard stale-feed
kill-switch: if ANY subscribed spot feed is older than ``max_spot_staleness_ms``
(default 500ms), :meth:`feeds_fresh` returns False and the strategy loop must
cancel all resting quotes. Also exposes optional Deribit IV and Polymarket 15m
reads by wrapping the existing connectors — never duplicating transport.

Everything here is read-only data; this module places NO orders and shares NO
mutable state with any other lane.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from btc_edge.connectors.kraken_ws import KrakenTickBuffer
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig
from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class FeedHealth:
    name: str
    fresh: bool
    age_ms: float | None


class WhaleSharkLiveFeeds:
    """Spot-anchor freshness gate + optional IV / cross-venue reads.

    When a ``ledger`` is supplied, every successfully-read tick (spot price,
    DVOL, Polymarket odds, Kalshi order-book snapshot) is persisted into
    ``whale_shark_ticks`` for forward telemetry/backfill. Logging NEVER raises
    and NEVER blocks the freshness gate — a ledger write failure only logs a
    debug line.
    """

    def __init__(
        self,
        config: WhaleSharkConfig,
        *,
        coinbase_buffer: Any | None = None,
        kraken_buffer: KrakenTickBuffer | None = None,
        deribit_client: Any | None = None,
        gamma_client: Any | None = None,
        kalshi_client: Any | None = None,
        ledger: WhaleSharkLedger | None = None,
    ) -> None:
        self.config = config
        # Coinbase buffer is the existing RollingPriceBuffer (duck-typed: last tick).
        self.coinbase_buffer = coinbase_buffer
        self.kraken_buffer = kraken_buffer
        self.deribit_client = deribit_client
        self.gamma_client = gamma_client
        self.kalshi_client = kalshi_client
        self.ledger = ledger


    # -- spot freshness -------------------------------------------------------
    def _coinbase_age_ms(self, now: float) -> float | None:
        buf = self.coinbase_buffer
        if buf is None:
            return None
        # Support both the Kraken-style buffer and the Coinbase RollingPriceBuffer.
        if hasattr(buf, "age_ms"):
            return buf.age_ms(now)
        samples = getattr(buf, "_samples", None)
        if samples:
            last_ts = samples[-1][0]
            return max(0.0, (now - last_ts) * 1000.0)
        return None

    def feed_health(self, now: float | None = None) -> list[FeedHealth]:
        now = time.time() if now is None else now
        cap = float(self.config.max_spot_staleness_ms)
        out: list[FeedHealth] = []
        cb_age = self._coinbase_age_ms(now)
        cb_fresh = cb_age is not None and cb_age <= cap
        out.append(FeedHealth("coinbase", cb_fresh, cb_age))
        if cb_fresh:
            self._log("coinbase", {"price": self.spot_anchor_price(), "age_ms": cb_age})
        if self.kraken_buffer is not None:
            kr_age = self.kraken_buffer.age_ms(now)
            kr_fresh = kr_age is not None and kr_age <= cap
            out.append(FeedHealth("kraken", kr_fresh, kr_age))
            if kr_fresh:
                self._log("kraken", {"price": self.kraken_buffer.last_price(), "age_ms": kr_age})
        return out

    def _log(self, source: str, payload: dict[str, Any]) -> None:
        """Best-effort tick log; a ledger write failure must never break a feed read."""
        if self.ledger is None:
            return
        try:
            self.ledger.log_tick(source=source, payload=payload)
        except Exception as exc:  # noqa: BLE001 - telemetry must never raise
            logger.debug("whale_shark: tick log failed (%s): %s", source, exc)

    def feeds_fresh(self, now: float | None = None) -> bool:
        """True only if EVERY configured spot feed is within the staleness cap.

        Fails CLOSED: a feed that has never ticked (age None) is treated as stale.
        """
        health = self.feed_health(now)
        if not health:
            return False
        return all(h.fresh for h in health)

    def spot_anchor_price(self) -> float | None:
        """Best available spot (prefer Coinbase, fall back to Kraken)."""
        if self.coinbase_buffer is not None and hasattr(self.coinbase_buffer, "last"):
            t = self.coinbase_buffer.last
            if t is not None:
                return getattr(t, "price", None)
        if self.kraken_buffer is not None:
            return self.kraken_buffer.last_price()
        return None

    # -- optional IV / cross-venue (read-only, best-effort) -------------------
    def deribit_iv(self) -> float | None:
        """Annualized BTC implied vol (DVOL) via the existing Deribit client."""
        if self.deribit_client is None:
            return None
        try:
            dvol = float(self.deribit_client.get_dvol())
            self._log("deribit", {"dvol": dvol})
            return dvol
        except Exception as exc:  # noqa: BLE001 - IV read must never raise
            logger.debug("whale_shark: deribit IV read failed: %s", exc)
            return None

    def polymarket_odds(self, slug: str, timeframe_seconds: int, window_ts: int) -> dict[str, Any] | None:
        """Polymarket 15m BTC window implied prob via the existing GammaClient.

        Wraps :meth:`GammaClient.resolve_market` (read-only REST). Returns
        ``{"up_price", "down_price"}`` or ``None`` on any failure/absence.
        """
        if self.gamma_client is None:
            return None
        try:
            resolution = self.gamma_client.resolve_market(slug, timeframe_seconds, window_ts)
            if resolution is None:
                return None
            payload = {
                "up_price": resolution.up_price(),
                "down_price": resolution.down_price(),
            }
            self._log("polymarket", payload)
            return payload
        except Exception as exc:  # noqa: BLE001 - cross-venue read must never raise
            logger.debug("whale_shark: polymarket read failed: %s", exc)
            return None

    async def kalshi_book_snapshot(self, ticker: str) -> dict[str, Any] | None:
        """Kalshi ``KXBTC15M`` order-book snapshot via the existing read-only GET.

        Wraps :meth:`KalshiClient.get_orderbook` — NEVER places an order. Logged
        to the tick ledger for forward telemetry/backfill.
        """
        if self.kalshi_client is None:
            return None
        try:
            book = await self.kalshi_client.get_orderbook(ticker)
            payload = {"ticker": ticker, "book": book}
            self._log("kalshi_book", payload)
            return payload
        except Exception as exc:  # noqa: BLE001 - a book read must never raise
            logger.debug("whale_shark: kalshi orderbook read failed (%s): %s", ticker, exc)
            return None


__all__ = ["FeedHealth", "WhaleSharkLiveFeeds"]
