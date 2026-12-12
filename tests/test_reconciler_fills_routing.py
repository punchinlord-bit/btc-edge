"""P2 regression: reconciler routes recent fills to /portfolio/fills and only
touches /historical/fills when the lookback crosses /historical/cutoff."""

from __future__ import annotations

import asyncio
import time

from btc_edge.execution.reconciler import KalshiReconciler, parse_fills_cutoff


class _Cursor:
    def get(self, key):
        return 0.0

    def advance(self, key, ts):
        pass


class _Client:
    def __init__(self, cutoff):
        self.cutoff = cutoff
        self.calls: list[tuple[str, dict]] = []

    async def get_fills(self, **kw):
        self.calls.append(("/portfolio/fills", kw))
        return {"fills": [{"ticker": "KXBTC15M-26DEC120115-15", "count_fp": "1.00"},
                          {"ticker": "KXETH15M-26DEC120115-15", "count_fp": "2.00"}], "cursor": ""}

    async def get_historical_cutoff(self):
        self.calls.append(("/historical/cutoff", {}))
        return self.cutoff

    async def get_historical_fills(self, **kw):
        self.calls.append(("/historical/fills", kw))
        return {"fills": [{"ticker": "KXBTC15M-26DEC010000-00"}]}


def test_recent_lookback_never_calls_historical_fills():
    # Cutoff 3 days ago; the 120-minute lookback is entirely live data.
    c = _Client({"trades_created_ts": int(time.time()) - 3 * 86400})
    r = KalshiReconciler(c, cursor_store=_Cursor())
    out = asyncio.run(r.fetch_fills(ticker="KXBTC15M"))
    paths = [p for p, _ in c.calls]
    assert paths == ["/portfolio/fills", "/historical/cutoff"]
    assert c.calls[0][1]["ticker"] is None  # a SERIES is never sent as a market ticker
    assert [f["ticker"] for f in out] == ["KXBTC15M-26DEC120115-15"]  # series filter
    asyncio.run(r.fetch_fills(ticker="KXBTC15M"))
    assert [p for p, _ in c.calls].count("/historical/cutoff") == 1  # cached


def test_historical_only_when_lookback_crosses_cutoff():
    c = _Client({"trades_created_ts": time.time() + 60})  # cutoff in the "future"
    r = KalshiReconciler(c, cursor_store=_Cursor())
    out = asyncio.run(r.fetch_fills(ticker="KXBTC15M-26DEC120115-15"))
    assert "/historical/fills" in [p for p, _ in c.calls]
    assert c.calls[0][1]["ticker"] == "KXBTC15M-26DEC120115-15"
    assert len(out) == 3  # market ticker: no client-side series filter


def test_cutoff_404_disables_historical_path():
    class _NoCutoff(_Client):
        async def get_historical_cutoff(self):
            self.calls.append(("/historical/cutoff", {}))
            raise RuntimeError("Client error '404 Not Found'")

    c = _NoCutoff(None)
    r = KalshiReconciler(c, cursor_store=_Cursor())
    asyncio.run(r.fetch_fills())
    asyncio.run(r.fetch_fills())
    paths = [p for p, _ in c.calls]
    assert "/historical/fills" not in paths and paths.count("/historical/cutoff") == 1


def test_parse_cutoff_formats():
    assert parse_fills_cutoff({"trades_created_ts": 1_797_000_000}) == 1_797_000_000
    assert parse_fills_cutoff({"trades_created_ts": 1_797_000_000_000}) == 1_797_000_000
    assert parse_fills_cutoff({"market_settled_ts": "2026-12-01T00:00:00Z"}) is not None
    assert parse_fills_cutoff({}) is None and parse_fills_cutoff(None) is None
