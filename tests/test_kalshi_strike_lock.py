"""Tests for the authoritative, zero-fallback Kalshi ``floor_strike`` lock."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from btc_edge.kalshi_strike_lock import (
    KalshiStrikeFetcher,
    LockStatus,
    StrikeUnavailableError,
    floor_strike_decimal,
    parse_utc,
    select_active_window,
)

NOW = datetime(2026, 12, 8, 13, 31, 0, tzinfo=UTC)
OPEN = datetime(2026, 12, 8, 13, 30, 0, tzinfo=UTC)
CLOSE = datetime(2026, 12, 8, 13, 45, 0, tzinfo=UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


class Clock:
    """Mutable clock so tests can advance time deterministically."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _market(ticker: str, open_ts: datetime, close_ts: datetime, floor_strike) -> dict:
    return {
        "ticker": ticker,
        "series_ticker": "KXBTC15M",
        "status": "open",
        "open_time": _iso(open_ts),
        "close_time": _iso(close_ts),
        "floor_strike": floor_strike,
    }


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), base_url="https://example.test")


def _async_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://example.test")


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------

def test_parse_utc_accepts_z_offsets_and_floats():
    assert parse_utc("2026-12-08T13:30:00Z") == OPEN
    assert parse_utc("2026-12-08T13:30:00+00:00") == OPEN
    assert parse_utc(OPEN.timestamp()) == OPEN
    assert parse_utc(None) is None
    assert parse_utc("garbage") is None


def test_floor_strike_decimal_requires_positive_finite():
    assert floor_strike_decimal({"floor_strike": "47575.74"}) == Decimal("47575.74")
    assert floor_strike_decimal({"floor_strike": 0}) is None
    assert floor_strike_decimal({"floor_strike": -1}) is None
    assert floor_strike_decimal({"floor_strike": None}) is None
    assert floor_strike_decimal({"floor_strike": ""}) is None
    assert floor_strike_decimal({"floor_strike": "abc"}) is None
    assert floor_strike_decimal({"floor_strike": "Infinity"}) is None


def test_select_active_window_ignores_markets_zero_ordering():
    upcoming = _market("UP", NOW + timedelta(minutes=15), NOW + timedelta(minutes=30), "50000")
    active_late = _market("ACT-LATE", OPEN, CLOSE, "47575.74")
    active_early = _market("ACT-EARLY", OPEN, CLOSE - timedelta(minutes=1), "47575.73")
    # markets[0] is an UPCOMING window, markets[1] is the real active window.
    chosen = select_active_window([upcoming, active_late], NOW)
    assert chosen is not None and chosen["ticker"] == "ACT-LATE"
    # Overlapping active windows: earliest close_time wins.
    chosen2 = select_active_window([active_late, active_early], NOW)
    assert chosen2 is not None and chosen2["ticker"] == "ACT-EARLY"
    # No open window -> None (caller blocks).
    assert select_active_window([upcoming], NOW) is None


# --------------------------------------------------------------------------
# Full fetcher flow (sync)
# --------------------------------------------------------------------------

def test_discovers_active_window_not_markets_zero():
    upcoming = _market("UP", NOW + timedelta(minutes=15), NOW + timedelta(minutes=30), "50000")
    active = _market("ACT", OPEN, CLOSE, "47575.74")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/markets":
            return httpx.Response(200, json={"markets": [upcoming, active]})
        return httpx.Response(200, json={"market": active})

    fetcher = KalshiStrikeFetcher(session=_client(handler), now_fn=Clock(NOW))
    lock = fetcher.get_locked_strike()
    assert lock.ticker == "ACT"
    assert lock.floor_strike == Decimal("47575.74")
    assert lock.status is LockStatus.LOCKED
    assert lock.open_time == OPEN and lock.close_time == CLOSE


def test_rollover_polls_until_floor_strike_valid_no_fallback():
    active = _market("ACT", OPEN, CLOSE, None)
    polls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/markets":
            return httpx.Response(200, json={"markets": [active]})
        polls["n"] += 1
        # poll 1 -> None, poll 2 -> 0, poll 3 -> exact Decimal
        values = [None, 0, "47575.74"]
        strike = values[min(polls["n"], 3) - 1]
        return httpx.Response(200, json={"market": dict(active, floor_strike=strike)})

    fetcher = KalshiStrikeFetcher(
        session=_client(handler), now_fn=Clock(NOW), poll_interval=0.0, max_wait_sec=10.0
    )
    lock = fetcher.get_locked_strike()
    assert polls["n"] == 3
    assert lock.floor_strike == Decimal("47575.74")  # exact Decimal, never float/spot


def test_timeout_raises_strike_unavailable_without_fallback():
    active = _market("ACT", OPEN, CLOSE, None)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/markets":
            return httpx.Response(200, json={"markets": [active]})
        return httpx.Response(200, json={"market": active})  # floor_strike stays None

    fetcher = KalshiStrikeFetcher(
        session=_client(handler), now_fn=Clock(NOW), poll_interval=0.0, max_wait_sec=0.2
    )
    with pytest.raises(StrikeUnavailableError):
        fetcher.get_locked_strike()


def test_no_open_window_raises():
    upcoming = _market("UP", NOW + timedelta(minutes=15), NOW + timedelta(minutes=30), "50000")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"markets": [upcoming]})

    fetcher = KalshiStrikeFetcher(session=_client(handler), now_fn=Clock(NOW))
    with pytest.raises(StrikeUnavailableError):
        fetcher.get_locked_strike()


def test_cache_expires_at_close_and_refetches_new_window():
    clock = Clock(NOW)
    active = _market("ACT", OPEN, CLOSE, "47575.74")
    next_open = CLOSE
    next_close = CLOSE + timedelta(minutes=15)
    next_market = _market("NEXT", next_open, next_close, "48000.00")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/markets":
            if clock.now < CLOSE:
                return httpx.Response(200, json={"markets": [active]})
            return httpx.Response(200, json={"markets": [next_market]})
        if request.url.path == "/markets/NEXT":
            return httpx.Response(200, json={"market": next_market})
        return httpx.Response(200, json={"market": active})

    fetcher = KalshiStrikeFetcher(session=_client(handler), now_fn=clock)
    first = fetcher.get_locked_strike()
    assert first.ticker == "ACT"
    assert fetcher.get_locked_strike() is first  # cached within the same window
    clock.now = CLOSE + timedelta(seconds=1)
    second = fetcher.get_locked_strike()
    assert second.ticker == "NEXT"
    assert second.floor_strike == Decimal("48000.00")
    assert second.open_time == next_open and second.close_time == next_close


def test_http_429_honors_retry_after_then_succeeds():
    active = _market("ACT", OPEN, CLOSE, "47575.74")
    calls = {"markets": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/markets":
            calls["markets"] += 1
            if calls["markets"] == 1:
                return httpx.Response(429, headers={"Retry-After": "0.01"})
            return httpx.Response(200, json={"markets": [active]})
        return httpx.Response(200, json={"market": active})

    fetcher = KalshiStrikeFetcher(session=_client(handler), now_fn=Clock(NOW))
    lock = fetcher.get_locked_strike()
    assert lock.floor_strike == Decimal("47575.74")
    assert calls["markets"] == 2  # retried once after the 429


# --------------------------------------------------------------------------
# Full fetcher flow (async)
# --------------------------------------------------------------------------

async def test_async_path_locks_and_reuses_cache():
    clock = Clock(NOW)
    active = _market("ACT", OPEN, CLOSE, "47575.74")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/markets":
            return httpx.Response(200, json={"markets": [active]})
        return httpx.Response(200, json={"market": active})

    fetcher = KalshiStrikeFetcher(session=_async_client(handler), now_fn=clock)
    first = await fetcher.get_locked_strike_async()
    assert first.floor_strike == Decimal("47575.74")
    assert await fetcher.get_locked_strike_async() is first  # cached
    await fetcher._session.aclose()  # type: ignore[union-attr]


async def test_async_rollover_poll_and_timeout():
    active = _market("ACT", OPEN, CLOSE, None)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/markets":
            return httpx.Response(200, json={"markets": [active]})
        return httpx.Response(200, json={"market": active})

    fetcher = KalshiStrikeFetcher(
        session=_async_client(handler), now_fn=Clock(NOW), poll_interval=0.0, max_wait_sec=0.2
    )
    with pytest.raises(StrikeUnavailableError):
        await fetcher.get_locked_strike_async()
    await fetcher._session.aclose()  # type: ignore[union-attr]

