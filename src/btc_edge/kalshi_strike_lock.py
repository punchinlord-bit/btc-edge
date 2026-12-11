"""Authoritative, zero-fallback Kalshi ``floor_strike`` lock (single source of truth).

The 15-minute series (``KXBTC15M`` / ``KXETH15M`` / ``KXSOL15M``) settle against
Kalshi's own ``floor_strike`` (the reference printed at the window's open). Several
code paths historically substituted an approximation (Coinbase spot, a candle open, a
60s TWAP, a tick near ``t0``) when ``floor_strike`` was not yet available — the exact
class of bug behind the ``47592.13`` vs ``47575.74`` strike drift.

This module is the ONLY resolver for the active 15m window and its strike:

* **Zero fallbacks** — invalid/missing ``floor_strike`` raises :class:`StrikeUnavailableError`
  (never ``None``, never Coinbase/Binance/spot/candle/tick).
* **Hard gate** — trade gates catch the error, log "Blocking trade: Kalshi strike not
  locked yet", and skip the cycle.
* **Active-window discovery** — ``GET /markets?series_ticker=..&status=open&limit=20``,
  filtered strictly to ``open_time <= now < close_time``; earliest ``close_time`` wins;
  ``markets[0]`` is NEVER trusted blindly.
* **Low-latency verify** — ``GET /markets/{ticker}`` polled until ``floor_strike`` is a
  valid ``Decimal > 0`` (shorter edge-cache lag than the filtered list).
* **Auto-expiring cache + rollover safety** — the lock lives only while ``now < close_time``;
  at close it is invalidated and the next window re-discovered; a missing strike right
  after rollover is polled every ``0.4s`` for up to ``max_wait_sec`` (default 15s).

``floor_strike`` is held as :class:`decimal.Decimal` (exact penny precision); use
``.as_float()`` only at an interface that genuinely requires ``float``.

Both sync and async accessors are provided; they share the selection/locking logic and
the same in-memory cache.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://external-api.kalshi.com/trade-api/v2"
DEFAULT_POLL_INTERVAL_SEC = 0.4
DEFAULT_MAX_WAIT_SEC = 15.0
MAX_RETRY_AFTER_SEC = 5.0
DISCOVERY_LIMIT = 20


class StrikeUnavailableError(RuntimeError):
    """Kalshi has not published a valid ``floor_strike`` for the active window.

    Callers MUST treat this as a hard block (skip the cycle) — never as an
    invitation to approximate the strike from spot/Coinbase/candle data.
    """


class LockStatus(StrEnum):
    LOCKED = "locked"
    PENDING = "pending"
    ROLLOVER = "rollover"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class StrikeLock:
    """One immutable, authoritative strike lock for a single 15m window."""

    ticker: str
    floor_strike: Decimal
    open_time: datetime
    close_time: datetime
    status: LockStatus = LockStatus.LOCKED
    locked_at_utc: datetime | None = None

    def as_float(self) -> float:
        return float(self.floor_strike)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "floor_strike": str(self.floor_strike),
            "open_time": _iso(self.open_time),
            "close_time": _iso(self.close_time),
            "status": self.status.value,
            "locked_at_utc": _iso(self.locked_at_utc) if self.locked_at_utc else None,
        }


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_utc(value: Any) -> datetime | None:
    """Parse a Kalshi ISO timestamp to a timezone-aware UTC ``datetime`` (or ``None``)."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=UTC)
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def floor_strike_decimal(market: dict[str, Any]) -> Decimal | None:
    """The market's ``floor_strike`` as a strictly-positive ``Decimal`` (or ``None``)."""
    raw = market.get("floor_strike") if isinstance(market, dict) else None
    if raw in (None, ""):
        return None
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not value.is_finite() or value <= 0:
        return None
    return value


def select_active_window(markets: list[dict[str, Any]], now_utc: datetime) -> dict[str, Any] | None:
    """Pick the ACTIVE 15m window (``open_time <= now < close_time``, earliest close wins).

    ``markets[0]`` is never trusted blindly. Returns ``None`` when no window is open.
    """
    active: list[dict[str, Any]] = []
    for m in markets:
        if not isinstance(m, dict):
            continue
        open_ts = parse_utc(m.get("open_time"))
        close_ts = parse_utc(m.get("close_time"))
        if open_ts is None or close_ts is None:
            continue
        if open_ts <= now_utc < close_ts:
            active.append(m)
    if not active:
        return None
    active.sort(key=lambda m: parse_utc(m.get("close_time")) or datetime.max.replace(tzinfo=UTC))
    return active[0]


def _honor_retry_after(response: Any) -> float:
    raw = None
    try:
        raw = response.headers.get("Retry-After")
    except (AttributeError, TypeError):
        raw = None
    if raw is None:
        return 1.0
    try:
        return min(float(raw), MAX_RETRY_AFTER_SEC)
    except (TypeError, ValueError):
        return 1.0


class KalshiStrikeFetcher:
    """Discover + lock the active 15m window's ``floor_strike`` with zero fallback."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        max_wait_sec: float = DEFAULT_MAX_WAIT_SEC,
        poll_interval: float = DEFAULT_POLL_INTERVAL_SEC,
        now_fn: Callable[[], datetime] | None = None,
        session: Any | None = None,
    ) -> None:
        self.base_url = (base_url or os.getenv("KALSHI_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.max_wait_sec = float(max_wait_sec)
        self.poll_interval = float(poll_interval)
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._session = session  # optional injected transport (tests)
        self._cache: StrikeLock | None = None

    def _now_utc(self) -> datetime:
        return self._now_fn()

    def _client(self, sync: bool) -> Any:
        expected = httpx.Client if sync else httpx.AsyncClient
        if isinstance(self._session, expected):
            return self._session
        if sync:
            return httpx.Client(base_url=self.base_url, timeout=10.0)
        return httpx.AsyncClient(base_url=self.base_url, timeout=10.0)

    def _cached(self) -> StrikeLock | None:
        if self._cache is None:
            return None
        if self._now_utc() < self._cache.close_time:
            return self._cache
        self._cache = None
        return None

    def _get_sync(self, client: httpx.Client, path: str, params: dict[str, Any] | None) -> Any:
        for _ in range(3):
            resp = client.get(path, params=params)
            if getattr(resp, "status_code", 200) == 429:
                time.sleep(_honor_retry_after(resp))
                continue
            resp.raise_for_status()
            return resp
        resp.raise_for_status()
        return resp

    async def _get_async(self, client: httpx.AsyncClient, path: str, params: dict[str, Any] | None) -> Any:
        for _ in range(3):
            resp = await client.get(path, params=params)
            if getattr(resp, "status_code", 200) == 429:
                await asyncio.sleep(_honor_retry_after(resp))
                continue
            resp.raise_for_status()
            return resp
        resp.raise_for_status()
        return resp

    @staticmethod
    def _markets_from(payload: Any) -> list[dict[str, Any]]:
        if not isinstance(payload, dict):
            return []
        markets = payload.get("markets")
        return markets if isinstance(markets, list) else []

    @staticmethod
    def _market_from(payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            return {}
        market = payload.get("market")
        return market if isinstance(market, dict) else payload

    def _discover_sync(self, client: httpx.Client, series: str) -> str | None:
        resp = self._get_sync(
            client, "/markets",
            {"series_ticker": series, "status": "open", "limit": DISCOVERY_LIMIT},
        )
        market = select_active_window(self._markets_from(resp.json()), self._now_utc())
        return market.get("ticker") if market else None

    async def _discover_async(self, client: httpx.AsyncClient, series: str) -> str | None:
        resp = await self._get_async(
            client, "/markets",
            {"series_ticker": series, "status": "open", "limit": DISCOVERY_LIMIT},
        )
        market = select_active_window(self._markets_from(resp.json()), self._now_utc())
        return market.get("ticker") if market else None

    def _verify_sync(self, client: httpx.Client, ticker: str) -> tuple[Decimal | None, dict[str, Any]]:
        resp = self._get_sync(client, f"/markets/{ticker}", None)
        market = self._market_from(resp.json())
        return floor_strike_decimal(market), market

    async def _verify_async(
        self, client: httpx.AsyncClient, ticker: str
    ) -> tuple[Decimal | None, dict[str, Any]]:
        resp = await self._get_async(client, f"/markets/{ticker}", None)
        market = self._market_from(resp.json())
        return floor_strike_decimal(market), market

    def _build_lock(self, ticker: str, market: dict[str, Any], strike: Decimal) -> StrikeLock:
        now = self._now_utc()
        return StrikeLock(
            ticker=ticker,
            floor_strike=strike,
            open_time=parse_utc(market.get("open_time")) or now,
            close_time=parse_utc(market.get("close_time")) or now,
            status=LockStatus.LOCKED,
            locked_at_utc=now,
        )

    # -- public API ---------------------------------------------------------
    def get_locked_strike(self, series: str = "KXBTC15M") -> StrikeLock:
        cached = self._cached()
        if cached is not None:
            return cached
        client = self._client(True)
        try:
            ticker = self._discover_sync(client, series)
        finally:
            if client is not self._session:
                client.close()
        if ticker is None:
            raise StrikeUnavailableError(
                f"no active {series} window is open; cannot lock floor_strike"
            )
        deadline = time.monotonic() + self.max_wait_sec
        client = self._client(True)
        try:
            while True:
                strike, market = self._verify_sync(client, ticker)
                if strike is not None:
                    lock = self._build_lock(ticker, market, strike)
                    self._cache = lock
                    return lock
                if time.monotonic() >= deadline:
                    raise StrikeUnavailableError(
                        f"{ticker} floor_strike not published within {self.max_wait_sec}s"
                    )
                time.sleep(self.poll_interval)
        finally:
            if client is not self._session:
                client.close()

    async def get_locked_strike_async(self, series: str = "KXBTC15M") -> StrikeLock:
        cached = self._cached()
        if cached is not None:
            return cached
        client = self._client(False)
        try:
            ticker = await self._discover_async(client, series)
        finally:
            if client is not self._session:
                await client.aclose()
        if ticker is None:
            raise StrikeUnavailableError(
                f"no active {series} window is open; cannot lock floor_strike"
            )
        deadline = time.monotonic() + self.max_wait_sec
        client = self._client(False)
        try:
            while True:
                strike, market = await self._verify_async(client, ticker)
                if strike is not None:
                    lock = self._build_lock(ticker, market, strike)
                    self._cache = lock
                    return lock
                if time.monotonic() >= deadline:
                    raise StrikeUnavailableError(
                        f"{ticker} floor_strike not published within {self.max_wait_sec}s"
                    )
                await asyncio.sleep(self.poll_interval)
        finally:
            if client is not self._session:
                await client.aclose()


def _locked_ms(lock: StrikeLock) -> int:
    if lock.locked_at_utc is None:
        return 0
    delta = datetime.now(UTC) - lock.locked_at_utc
    return max(0, int(delta.total_seconds() * 1000))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Print the authoritative Kalshi 15m floor_strike lock.")
    ap.add_argument("--series", default="KXBTC15M")
    ap.add_argument("--max-wait", type=float, default=DEFAULT_MAX_WAIT_SEC)
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    fetcher = KalshiStrikeFetcher(max_wait_sec=args.max_wait)
    try:
        lock = fetcher.get_locked_strike(args.series)
    except StrikeUnavailableError as exc:
        print(f"StrikeUnavailableError: {exc}", file=sys.stderr)
        return 1
    print(f"Ticker: {lock.ticker}")
    print(f"Floor Strike: {lock.floor_strike}")
    print(f"Status: {lock.status.value}")
    print(f"Window (UTC): {_iso(lock.open_time)} -> {_iso(lock.close_time)}")
    print(f"Locked In (ms): {_locked_ms(lock)}")
    return 0


__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_MAX_WAIT_SEC",
    "DEFAULT_POLL_INTERVAL_SEC",
    "KalshiStrikeFetcher",
    "LockStatus",
    "StrikeLock",
    "StrikeUnavailableError",
    "floor_strike_decimal",
    "parse_utc",
    "select_active_window",
]


if __name__ == "__main__":
    raise SystemExit(main())
