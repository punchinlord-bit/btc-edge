"""Async, TTL-cached, single-flight market-data fetcher (no secrets, read-only).

Fetches real BTC-USD OHLCV candles (Coinbase Exchange → Kraken fallback), 24h
stats, and the Crypto Fear & Greed Index. Every fetch is TTL-cached with
single-flight (asyncio.Lock) deduplication and stale-while-revalidate: on an
upstream failure the last cached value is returned; if there is none, the
endpoint surfaces ``None``/unavailable rather than fabricating a number.

All HTTP is via ``httpx`` (already a project dependency). No keys required.
"""

from __future__ import annotations

import asyncio
import math
import time
from typing import Any, Awaitable, Callable

import httpx

COINBASE_CANDLES = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
COINBASE_STATS = "https://api.exchange.coinbase.com/products/BTC-USD/stats"
KRAKEN_OHLC = "https://api.kraken.com/0/public/OHLC"
KRAKEN_TICKER = "https://api.kraken.com/0/public/Ticker"
FNG = "https://api.alternative.me/fng/"

_cache: dict[str, tuple[float, Any]] = {}
_locks: dict[str, asyncio.Lock] = {}

_MINUTES_PER_YEAR = 525600.0  # 60 * 24 * 365


def _lock(name: str) -> asyncio.Lock:
    if name not in _locks:
        _locks[name] = asyncio.Lock()
    return _locks[name]


async def _cached(name: str, ttl: float, fetch: Callable[[], Awaitable[Any]]) -> Any:
    """Single-flight TTL cache with stale-while-revalidate."""
    now = time.time()
    hit = _cache.get(name)
    if hit is not None and now - hit[0] < ttl:
        return hit[1]

    lock = _lock(name)
    async with lock:
        now = time.time()
        hit = _cache.get(name)
        if hit is not None and now - hit[0] < ttl:
            return hit[1]  # another coroutine filled it while we waited
        try:
            val = await fetch()
            if val is not None:
                _cache[name] = (time.time(), val)
            return val
        except Exception:
            hit = _cache.get(name)
            if hit is not None:
                return hit[1]  # stale-while-revalidate
            raise


def _ema(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    k = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def _realized_vol_60m(closes: list[float]) -> float | None:
    """Annualized realized volatility from the last 60 one-minute closes."""
    recent = closes[-60:]
    if len(recent) < 2:
        return None
    rets = [math.log(recent[i] / recent[i - 1]) for i in range(1, len(recent))]
    if len(rets) < 2:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var * _MINUTES_PER_YEAR)


async def _coinbase_candles(granularity: int, limit: int) -> list[dict]:
    async with httpx.AsyncClient(timeout=15.0) as c:
        r = await c.get(COINBASE_CANDLES, params={"granularity": granularity, "limit": limit})
        r.raise_for_status()
        rows = r.json()
    # Coinbase: [time, low, high, open, close, volume], time in epoch seconds.
    out = []
    for row in rows:
        t, low, high, open_, close, vol = row
        out.append({"t": int(t), "o": float(open_), "h": float(high), "l": float(low), "c": float(close), "v": float(vol)})
    return out


async def _kraken_candles(limit: int) -> list[dict]:
    async with httpx.AsyncClient(timeout=15.0) as c:
        r = await c.get(KRAKEN_OHLC, params={"pair": "XBTUSD", "interval": 1})
        r.raise_for_status()
        data = r.json()
    rows = (data.get("result") or {}).get("XBTUSD") or []
    out = []
    for row in rows[-limit:]:
        t, o, h, l, cl = row[0], row[1], row[2], row[3], row[4]
        vol = row[6] if len(row) > 6 else 0
        out.append({"t": int(t), "o": float(o), "h": float(h), "l": float(l), "c": float(cl), "v": float(vol)})
    return out


async def _fetch_candles(granularity: int, limit: int) -> list[dict]:
    try:
        return await _coinbase_candles(granularity, limit)
    except Exception:
        return await _kraken_candles(limit)


def _dedup_sort(candles: list[dict]) -> list[dict]:
    seen: dict[int, dict] = {}
    for c in candles:
        seen[c["t"]] = c  # last-wins on duplicate timestamp
    return [seen[t] for t in sorted(seen)]


async def get_candles(granularity: int = 60, limit: int = 300) -> dict[str, Any]:
    raw = await _cached(f"candles:{granularity}:{limit}", 15.0, lambda: _fetch_candles(granularity, limit))
    candles = _dedup_sort(raw)
    closes = [c["c"] for c in candles]
    return {
        "candles": candles,
        "ema9": _ema(closes, 9),
        "ema21": _ema(closes, 21),
        "realized_vol_60m": _realized_vol_60m(closes),
    }


async def _coinbase_stats() -> dict[str, float]:
    async with httpx.AsyncClient(timeout=15.0) as c:
        r = await c.get(COINBASE_STATS)
        r.raise_for_status()
        s = r.json()
    return {
        "high": float(s["high"]),
        "low": float(s["low"]),
        "open": float(s["open"]),
        "last": float(s["last"]),
        "volume": float(s["volume"]),
    }


async def _kraken_ticker() -> dict[str, float | None]:
    async with httpx.AsyncClient(timeout=15.0) as c:
        r = await c.get(KRAKEN_TICKER, params={"pair": "XBTUSD"})
        r.raise_for_status()
        data = r.json()
    res = (data.get("result") or {}).get("XBTUSD") or {}

    def _f(key: str, idx: int) -> float | None:
        arr = res.get(key)
        if isinstance(arr, list) and len(arr) > idx:
            return float(arr[idx])
        if isinstance(arr, list) and arr:
            return float(arr[0])
        return None

    o = res.get("o")
    return {
        "open": float(o) if o is not None else None,
        "high": _f("h", 1) or _f("h", 0),
        "low": _f("l", 1) or _f("l", 0),
        "last": _f("c", 0),
        "volume": _f("v", 1) or _f("v", 0),
    }


async def _fetch_stats() -> dict[str, float | None]:
    try:
        return await _coinbase_stats()
    except Exception:
        return await _kraken_ticker()


async def get_24h_stats() -> dict[str, float | None]:
    return await _cached("stats:24h", 30.0, _fetch_stats)


async def _fetch_fear_greed() -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=15.0) as c:
        r = await c.get(FNG, params={"limit": 1})
        r.raise_for_status()
        data = r.json()
    d = (data.get("data") or [{}])[0]
    try:
        value = int(d.get("value", 0))
    except (TypeError, ValueError):
        value = None
    return {"value": value, "label": d.get("value_classification", "")}


async def get_fear_greed() -> dict[str, Any]:
    return await _cached("fng", 900.0, _fetch_fear_greed)

