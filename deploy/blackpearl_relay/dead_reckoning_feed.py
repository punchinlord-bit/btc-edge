"""Read-only Dead Reckoning data source for the relay (stdlib-only).

The relay cannot authenticate to Kalshi (it holds no Kalshi keys), so it cannot
reach the CF Benchmarks BRTI passthrough. It therefore serves the OFFICIAL
reference as ``UNAVAILABLE`` and Coinbase BTC-USD as a clearly-labelled PROXY,
and it builds candles from Coinbase Exchange's public OHLC (real open/high/low/
close, never synthesized).

Endpoints this feeds (in ``server.py``):
    GET /api/dead-reckoning/snapshot
    GET /api/dead-reckoning/candles?source=BRTI|COINBASE&interval=60&since=<epoch s>

Rules: no hardcoded strikes (``floor_strike`` comes from Kalshi); anti-stale
(a failed fetch marks feeds STALE/UNAVAILABLE, never a fabricated value);
stdlib-only HTTP so the headless relay needs no new dependency.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from kraken_strikes import (
    _http_get_json,
    active_window_markets,
    fetch_coinbase_spot,
    fetch_kalshi_markets,
    parse_utc,
)

logger = logging.getLogger(__name__)

COINBASE_EXCHANGE_CANDLES_URL = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
SERIES = "KXBTC15M"
#: Coinbase Exchange only offers 60 s and coarser granularities; sub-minute
#: requests are served at the nearest coarser (real) granularity.
COINBASE_GRANULARITIES = (60, 300, 900, 3600, 21600, 86400)
DEFAULT_GRANULARITY = 60


def _nearest_granularity(interval: int) -> int:
    if interval <= 0:
        return DEFAULT_GRANULARITY
    for g in COINBASE_GRANULARITIES:
        if interval <= g:
            return g
    return COINBASE_GRANULARITIES[-1]


def _num_str(value: Any) -> str | None:
    """Render a number as a decimal string (exact), or None when absent."""
    if value is None or value == "":
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f or f == float("inf") or f == float("-inf"):
        return None
    return format(f, "f")


def _int_ms(value: Any) -> int | None:
    ts = parse_utc(value)
    return int(round(ts * 1000)) if ts is not None else None


def _phase(status: str, open_ts: int | None, close_ts: int | None, now_ms: int) -> str:
    s = (status or "").lower()
    if s == "finalized":
        return "SETTLED"
    if s in ("determined", "amended"):
        return "DETERMINED"
    if s == "disputed":
        return "DISPUTED"
    if s == "closed":
        return "AWAITING SETTLEMENT"
    if close_ts is not None and now_ms >= close_ts:
        return "CLOSED"
    if s == "inactive":
        return "PAUSED"
    if s == "initialized" or (open_ts is not None and now_ms < open_ts):
        return "UPCOMING"
    return "OPEN"


def _build_contract(market: dict[str, Any], now_ms: int) -> dict[str, Any] | None:
    ticker = market.get("ticker")
    strike = _num_str(market.get("floor_strike"))
    if not ticker or strike is None or float(strike) <= 0:
        return None
    open_ts = _int_ms(market.get("open_time"))
    close_ts = _int_ms(market.get("close_time"))
    status = str(market.get("status") or "").lower()
    result = str(market.get("result") or "").strip().lower()
    result = result if result in ("yes", "no") else None

    def dollars(key: str) -> str | None:
        return _num_str(market.get(key))

    return {
        "ticker": ticker,
        "eventTicker": market.get("event_ticker"),
        "title": market.get("title"),
        "status": status or "unknown",
        "phase": _phase(status, open_ts, close_ts, now_ms),
        "openTs": open_ts,
        "closeTs": close_ts,
        "msToClose": (close_ts - now_ms) if close_ts is not None else None,
        "strike": strike,
        "strikeType": market.get("strike_type"),
        "yesBid": dollars("yes_bid_dollars"),
        "yesAsk": dollars("yes_ask_dollars"),
        "noBid": dollars("no_bid_dollars"),
        "noAsk": dollars("no_ask_dollars"),
        "lastPrice": dollars("last_price_dollars"),
        "volume": _num_str(market.get("volume_fp")),
        "result": result,
    }


def fetch_coinbase_candles(interval: int, start_ts: float, end_ts: float) -> list[dict[str, Any]]:
    """Fetch real Coinbase Exchange OHLC candles (newest-first on the wire)."""
    import datetime

    granularity = _nearest_granularity(interval)
    start = datetime.datetime.fromtimestamp(start_ts, tz=datetime.UTC).isoformat().replace("+00:00", "Z")
    end = datetime.datetime.fromtimestamp(end_ts, tz=datetime.UTC).isoformat().replace("+00:00", "Z")
    data = _http_get_json(
        COINBASE_EXCHANGE_CANDLES_URL,
        {"granularity": granularity, "start": start, "end": end},
    )
    if not isinstance(data, list):
        return []
    out: list[dict[str, Any]] = []
    for row in data:
        if not isinstance(row, list) or len(row) < 6:
            continue
        # Coinbase candle = [time(s), low, high, open, close, volume]
        t, low, high, open_, close, volume = row[0], row[1], row[2], row[3], row[4], row[5]
        try:
            t_i = int(float(t))
        except (TypeError, ValueError):
            continue
        out.append(
            {
                "time": t_i,
                "open": _num_str(open_),
                "high": _num_str(high),
                "low": _num_str(low),
                "close": _num_str(close),
                "volume": _num_str(volume),
                "count": 1,
                "partial": False,
                "seq": t_i,
            }
        )
    out.sort(key=lambda c: c["time"])
    return out


def build_snapshot(
    *, spot: dict[str, Any], markets: list[dict[str, Any]], now: float
) -> dict[str, Any]:
    """Assemble the ``/api/dead-reckoning/snapshot`` payload from live inputs.

    BRTI is reported ``UNAVAILABLE`` (no Kalshi credentials on the relay); the
    reference is Coinbase, labelled PROXY. Nothing is invented.
    """
    now_ms = int(now * 1000)
    spot_price = spot.get("price")
    spot_ok = spot_price is not None and spot_price == spot_price and spot_price > 0

    active = active_window_markets(markets, now)
    contract = _build_contract(active[0], now_ms) if active else None

    coinbase_last = (
        {
            "source": "COINBASE",
            "value": _num_str(spot_price),
            "eventTs": now_ms,
            "receiptTs": now_ms,
            "ageMs": 0,
            "transitMs": 0,
        }
        if spot_ok
        else None
    )

    distance = None
    if contract is not None and coinbase_last is not None:
        ref = float(coinbase_last["value"])
        strike = float(contract["strike"])
        diff = ref - strike
        side = "AT STRIKE" if abs(diff) < 0.005 else ("ABOVE STRIKE" if diff > 0 else "BELOW STRIKE")
        distance = {
            "basis": "PROXY",
            "label": "PROXY DISTANCE",
            "referenceSource": "COINBASE",
            "reference": coinbase_last["value"],
            "strike": contract["strike"],
            "value": format(round(diff, 2), ".2f"),
            "side": side,
            "referenceState": "LIVE" if spot_ok else "UNAVAILABLE",
        }

    kalshi_state = "LIVE" if active else "UNAVAILABLE"
    coinbase_state = "LIVE" if spot_ok else "STALE"

    return {
        "serverTime": now_ms,
        "mode": "LIVE",
        "product": "THE BLACK PEARL — DEAD RECKONING TERMINAL (relay proxy)",
        "series": SERIES,
        "settlementRule": (
            "YES if the simple average of the 60 seconds of CF Benchmarks BRTI before close is at "
            "least the simple average of the 60 seconds of BRTI before open (Kalshi KXBTC15M terms)."
        ),
        "official": {
            "available": False,
            "state": "UNAVAILABLE",
            "unavailableReason": "relay has no Kalshi credentials for the CF Benchmarks BRTI passthrough",
            "spot": None,
            "avg60": None,
            "finalMinuteAvg": None,
        },
        "coinbase": {
            "source": "COINBASE",
            "instrument": "BTC-USD",
            "last": coinbase_last,
        },
        "comparison": {
            "coinbase": _num_str(spot_price) if spot_ok else None,
            "coinbaseEventTs": now_ms if spot_ok else None,
            "official": None,
            "absDiff": None,
            "pctDiff": None,
        },
        "contract": contract,
        "book": None,
        "distance": distance,
        "feeds": {
            "kalshi": {"state": kalshi_state, "label": "KALSHI · KXBTC15M (public REST)"},
            "brti": {"state": "UNAVAILABLE", "label": "CF BENCHMARKS BRTI (unavailable)"},
            "coinbase": {"state": coinbase_state, "label": "COINBASE BTC-USD (REST)"},
        },
        "clock": {},
        "rollovers": [],
        "gaps": [],
        "candleSeq": 0,
        "stats": {"duplicates": 0, "rejected": 0},
    }


def build_candles(
    *, source: str, interval: int, candles: list[dict[str, Any]], since_s: int | None
) -> dict[str, Any]:
    """Assemble the ``/api/dead-reckoning/candles`` payload from live inputs."""
    src = "COINBASE" if str(source).upper() == "COINBASE" else "BRTI"
    granularity = _nearest_granularity(interval)
    if src == "BRTI":
        return {
            "source": "BRTI",
            "instrument": "BTC-USD",
            "interval": granularity,
            "candles": [],
            "gaps": [],
            "hasVolume": False,
            "seq": 0,
            "droppedLate": 0,
        }
    rows = candles if since_s is None else [c for c in candles if c["time"] >= since_s]
    return {
        "source": "COINBASE",
        "instrument": "BTC-USD",
        "interval": granularity,
        "candles": rows,
        "gaps": [],
        "hasVolume": bool(rows) and any(c["volume"] is not None for c in rows),
        "seq": rows[-1]["time"] if rows else 0,
        "droppedLate": 0,
    }


def fetch_snapshot() -> dict[str, Any]:
    """Sync top-level snapshot fetch (Kalshi contract + Coinbase spot)."""
    now = time.time()
    try:
        spot = fetch_coinbase_spot()
    except Exception as exc:  # noqa: BLE001 - a dead feed is marked stale, never raised
        logger.warning("dead-reckoning: coinbase spot failed: %s", exc)
        spot = {"price": float("nan"), "source": None, "fetched_at_ts": now}
    try:
        markets = fetch_kalshi_markets(SERIES)
    except Exception as exc:  # noqa: BLE001
        logger.warning("dead-reckoning: kalshi markets failed: %s", exc)
        markets = []
    return build_snapshot(spot=spot, markets=markets, now=now)


def fetch_candles(source: str, interval: int, since_s: int | None = None) -> dict[str, Any]:
    """Sync candles fetch (Coinbase Exchange OHLC)."""
    now = time.time()
    if str(source).upper() == "BRTI":
        return build_candles(source="BRTI", interval=interval, candles=[], since_s=since_s)
    granularity = _nearest_granularity(interval)
    start_ts = now - granularity * 200  # Coinbase caps each request at 300 candles
    try:
        candles = fetch_coinbase_candles(granularity, start_ts, now)
    except Exception as exc:  # noqa: BLE001
        logger.warning("dead-reckoning: coinbase candles failed: %s", exc)
        candles = []
    return build_candles(source="COINBASE", interval=interval, candles=candles, since_s=since_s)


__all__ = [
    "SERIES",
    "build_candles",
    "build_snapshot",
    "fetch_candles",
    "fetch_coinbase_candles",
    "fetch_snapshot",
    "_nearest_granularity",
]
