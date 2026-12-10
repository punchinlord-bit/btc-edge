"""Official Kalshi settlement lookup for the Battle-for-the-Caribbean panel (stdlib only).

READ-ONLY. Reads one public Kalshi market (``GET /markets/{ticker}``) so the battle
panel can play its victory sequence ONLY after Kalshi has officially resolved the
contract. It never authenticates, never touches an account, and never places orders.
"""

from __future__ import annotations

import re
import time
from typing import Any

#: KXBTC15M market tickers look like ``KXBTC15M-26DEC100015-15``. Anything else is
#: rejected before a URL is built (no path injection into the upstream request).
TICKER_RE = re.compile(r"^KXBTC15M-[A-Z0-9]{8,16}(?:-[A-Z0-9]{1,8})?$")
OFFICIAL_STATUSES = {"determined", "settled", "finalized"}


def valid_ticker(ticker: str) -> bool:
    return bool(TICKER_RE.match(ticker or ""))


def parse_settlement(data: Any, ticker: str, now: float | None = None) -> dict[str, Any]:
    """Normalise Kalshi's market payload. ``official`` is True only for a yes/no result
    on a market whose status says the outcome is final."""
    market = data.get("market") if isinstance(data, dict) else None
    market = market if isinstance(market, dict) else {}
    result = str(market.get("result") or "").strip().lower()
    status = str(market.get("status") or "").strip().lower()
    returned = str(market.get("ticker") or ticker)
    official = result in ("yes", "no") and status in OFFICIAL_STATUSES and returned == ticker
    return {
        "ticker": returned,
        "status": status or "unknown",
        "result": result if result in ("yes", "no") else None,
        "official": official,
        "expiration_value": market.get("expiration_value"),
        "close_time": market.get("close_time"),
        "fetched_at_ts": time.time() if now is None else now,
    }


def fetch_settlement(ticker: str) -> dict[str, Any]:
    """Blocking fetch via the relay's existing stdlib Kalshi helper."""
    from kraken_strikes import KALSHI_BASE_URL, _http_get_json  # same client the Kraken panel uses

    data = _http_get_json(f"{KALSHI_BASE_URL}/markets/{ticker}")
    return parse_settlement(data, ticker)
