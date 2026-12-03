"""Kraken BTC/USD public WebSocket ticker connector.

Kraken is one of the exchanges CF Benchmarks aggregates for the BTC settlement
index that ``KXBTC15M`` resolves against, so it is a first-class spot anchor for
the Whale Shark lead-lag edge. This connector is READ-ONLY market data (public
``wss://ws.kraken.com`` ``ticker`` channel) — no auth, no order placement.

The pure ``KrakenTickBuffer`` (timestamped last-price ring) is decoupled from the
socket so the stale-feed kill-switch and unit tests never need a live connection.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from dataclasses import dataclass

logger = logging.getLogger(__name__)

KRAKEN_WS_URL = "wss://ws.kraken.com"
DEFAULT_PAIR = "XBT/USD"


@dataclass(slots=True)
class KrakenTick:
    ts: float
    price: float


class KrakenTickBuffer:
    """Rolling last-price buffer with staleness tracking (pure, testable)."""

    def __init__(self, maxlen: int = 2000) -> None:
        self._ticks: deque[KrakenTick] = deque(maxlen=maxlen)

    def add(self, ts: float, price: float) -> None:
        self._ticks.append(KrakenTick(ts=float(ts), price=float(price)))

    @property
    def last(self) -> KrakenTick | None:
        return self._ticks[-1] if self._ticks else None

    def last_price(self) -> float | None:
        t = self.last
        return t.price if t is not None else None

    def age_ms(self, now: float | None = None) -> float | None:
        """Milliseconds since the last tick (None if never ticked)."""
        t = self.last
        if t is None:
            return None
        now = time.time() if now is None else now
        return max(0.0, (now - t.ts) * 1000.0)

    def is_stale(self, max_age_ms: float, now: float | None = None) -> bool:
        """True if there is no tick or the last tick exceeds ``max_age_ms``."""
        age = self.age_ms(now)
        return age is None or age > float(max_age_ms)


def parse_ticker_message(raw: str) -> float | None:
    """Extract the last trade price from a Kraken ``ticker`` WS frame, or None.

    Kraken ticker payload shape: ``[channelID, {"c": [last, lotVolume], ...},
    "ticker", pair]``. Heartbeats / subscription acks return None.
    """
    try:
        msg = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(msg, list) or len(msg) < 4:
        return None
    payload = msg[1]
    if not isinstance(payload, dict):
        return None
    c = payload.get("c")
    if isinstance(c, list) and c:
        try:
            return float(c[0])
        except (TypeError, ValueError):
            return None
    return None


class KrakenSpotFeed:
    """Live Kraken BTC/USD ticker stream feeding a :class:`KrakenTickBuffer`."""

    def __init__(self, pair: str = DEFAULT_PAIR, buffer: KrakenTickBuffer | None = None) -> None:
        self.pair = pair
        self.buffer = buffer or KrakenTickBuffer()
        self._running = False

    async def run(self) -> None:  # pragma: no cover - requires a live socket
        import websockets

        self._running = True
        sub = json.dumps(
            {"event": "subscribe", "pair": [self.pair], "subscription": {"name": "ticker"}}
        )
        while self._running:
            try:
                async with websockets.connect(KRAKEN_WS_URL, ping_interval=20) as ws:
                    await ws.send(sub)
                    async for raw in ws:
                        price = parse_ticker_message(raw)
                        if price is not None:
                            self.buffer.add(time.time(), price)
            except Exception as exc:  # noqa: BLE001 - reconnect with backoff
                logger.warning("kraken ws error: %s; reconnecting in 2s", exc)
                await asyncio.sleep(2.0)

    def stop(self) -> None:
        self._running = False


__all__ = [
    "DEFAULT_PAIR",
    "KRAKEN_WS_URL",
    "KrakenSpotFeed",
    "KrakenTick",
    "KrakenTickBuffer",
    "parse_ticker_message",
]
