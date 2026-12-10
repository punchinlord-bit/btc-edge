"""Thread-safe, TTL-cached, fail-closed Kalshi top-of-book reader.

The synchronous ``urllib`` fetch is offloaded by the trading loop via
``asyncio.to_thread`` so a 183ms-1.5s call never blocks the event loop. Short TTL
+ hard timeout + 429 backoff. Returns a normalized quote dict or ``None`` — NEVER
a synthetic book, never a fake 1.00/0.00 ask/bid.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from btc_edge.connectors.kalshi_client import KalshiOrderBook, parse_orderbook

DEFAULT_BASE_URL = "https://external-api.kalshi.com/trade-api/v2"
DEFAULT_TTL_S = 1.5
DEFAULT_TIMEOUT_S = 1.5


def book_to_quote(book: KalshiOrderBook | None) -> dict[str, float | None] | None:
    """Extract a fail-closed top-of-book quote from a parsed orderbook.

    ``parse_orderbook`` returns ``best_bid=0.0`` for an empty bid ladder and
    ``best_ask=1.0`` for an empty ask ladder — both are the "fake empty" sentinel
    this function treats as MISSING. Returns ``None`` on empty, crossed, or
    out-of-range books; otherwise the YES/NO top-of-book in dollars (0..1) plus
    ``spread_cents``.
    """
    if book is None:
        return None
    yes_bid = book.best_bid
    yes_ask = book.best_ask
    if yes_bid is None or yes_ask is None:
        return None
    if not (0.0 < yes_bid < 1.0) or not (0.0 < yes_ask < 1.0):
        return None  # empty side (0.0 bid / 1.0 ask sentinel) or invalid
    if yes_bid >= yes_ask:
        return None  # crossed book
    no_bid = round(1.0 - yes_ask, 6)
    no_ask = round(1.0 - yes_bid, 6)
    return {
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        "no_bid": no_bid,
        "no_ask": no_ask,
        "yes_bid_size": book.best_bid_size,
        "yes_ask_size": book.best_ask_size,
        "spread_cents": round((yes_ask - yes_bid) * 100.0, 2),
    }


@dataclass
class KalshiBookCache:
    """Synchronous orderbook cache keyed by full market ticker."""

    base_url: str = DEFAULT_BASE_URL
    ttl_s: float = DEFAULT_TTL_S
    timeout_s: float = DEFAULT_TIMEOUT_S

    def __post_init__(self) -> None:
        self._cache: dict[str, tuple[float, dict[str, float | None] | None]] = {}
        self._lock = threading.Lock()

    def get(self, ticker: str) -> dict[str, float | None] | None:
        """Return a fresh fail-closed quote, or ``None`` on miss/stale/error.

        Thread-safe (callers may run this via ``asyncio.to_thread``).
        """
        if not ticker:
            return None
        now = time.time()
        with self._lock:
            hit = self._cache.get(ticker)
            if hit and now - hit[0] < self.ttl_s:
                return hit[1]
        quote = self._fetch(ticker)
        with self._lock:
            self._cache[ticker] = (now, quote)
        return quote

    def _fetch(self, ticker: str) -> dict[str, float | None] | None:
        # ``depth=5`` keeps the payload tiny (top-5 levels, not the full book).
        url = f"{self.base_url.rstrip('/')}/markets/{ticker}/orderbook?depth=5"
        for attempt in range(3):
            req = urllib.request.Request(
                url, headers={"User-Agent": "blackpearl/1.0", "Accept": "application/json"}
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                book = parse_orderbook(payload, ticker)
                return book_to_quote(book)
            except urllib.error.HTTPError as exc:
                if exc.code != 429:
                    return None
                # Kalshi 429 has no Retry-After; honour X-RateLimit-Reset when
                # present, else bounded exponential backoff.
                reset = exc.headers.get("X-RateLimit-Reset") if exc.headers else None
                if reset:
                    try:
                        time.sleep(min(max(0.0, float(reset) - time.time()), 2.0))
                    except (TypeError, ValueError):
                        time.sleep(0.5 * (2 ** attempt))
                else:
                    time.sleep(0.5 * (2 ** attempt))
            except Exception:
                return None
        return None
