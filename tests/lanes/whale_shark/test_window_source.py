"""Paper-only live window source: join, abstention, runner telemetry + paper ledger."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

from btc_edge.connectors.kraken_ws import KrakenTickBuffer
from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger
from btc_edge.lanes.whale_shark.runner import WhaleSharkRunner
from btc_edge.lanes.whale_shark.window_source import (
    WINDOW_ROW_KEYS,
    WhaleSharkWindowSource,
    market_mid,
    window_open_ts,
)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _market(now: float, *, mid: float = 0.45, open_ts: float | None = None,
            close_ts: float | None = None, ticker: str = "KXBTC15M-TEST") -> dict:
    open_ts = open_ts if open_ts is not None else float(window_open_ts(now))
    close_ts = close_ts if close_ts is not None else open_ts + 900.0
    return {
        "ticker": ticker,
        "open_time": _iso(open_ts),
        "close_time": _iso(close_ts),
        "yes_bid_dollars": mid - 0.01,
        "yes_ask_dollars": mid + 0.01,
        "last_price_dollars": mid,
    }


def _source(**kwargs) -> WhaleSharkWindowSource:
    now = kwargs.pop("now", 1_800_000_000.0)

    async def kp(_now: float) -> dict | None:
        return _market(now)

    return WhaleSharkWindowSource(
        kalshi_provider=kwargs.pop("kalshi_provider", kp),
        spot_provider=kwargs.pop("spot_provider", lambda: 61_000.0),
        whale_provider=kwargs.pop("whale_provider", lambda wid: [{"side": "yes", "ts": now}]),
        now_fn=kwargs.pop("now_fn", lambda: now),
        **kwargs,
    )


# -- window_open_ts / market_mid helpers --------------------------------------
def test_window_open_ts_aligned_to_900s():
    assert window_open_ts(1_800_000_000.0) == 1_800_000_000  # already aligned
    assert window_open_ts(1_800_000_450.0) == 1_800_000_000  # floors to boundary
    assert window_open_ts(1_800_000_900.0) == 1_800_000_900


def test_market_mid_from_dollars_and_cents():
    assert market_mid({"yes_bid_dollars": 0.44, "yes_ask_dollars": 0.46}) == 0.45
    assert market_mid({"yes_bid": 44, "yes_ask": 46}) == 0.45  # cents -> fraction
    assert market_mid({"last_price_dollars": 0.5}) == 0.5
    assert market_mid({}) is None  # empty book -> None


# -- valid joined window assembly ---------------------------------------------
def test_valid_join_produces_complete_row():
    now = 1_800_000_000.0
    src = _source(now=now, gross_edge_cents=8.0)
    row = asyncio.run(src(now))
    assert row is not None
    for key in WINDOW_ROW_KEYS:
        assert key in row, f"missing key {key}"
    assert row["window_id"] == window_open_ts(now)
    assert row["asset"] == "BTC"
    assert row["market_mid"] == 0.45
    assert row["outcome"] == 0  # pending placeholder
    assert row["whale_side"] == "yes"
    assert row["whale_n"] == 1
    assert row["ticker"] == "KXBTC15M-TEST"
    assert row["spot"] == 61_000.0
    assert row["gross_edge_cents"] == 8.0
    assert src.status()["ready"] is True
    assert src.status()["reason"] == "ready"


def test_whale_side_is_most_recent_signal():
    now = 1_800_000_000.0
    src = _source(
        now=now,
        whale_provider=lambda wid: [
            {"side": "yes", "ts": now - 60},
            {"side": "no", "ts": now - 30},  # most recent wins
        ],
    )
    row = asyncio.run(src(now))
    assert row["whale_side"] == "no"
    assert row["whale_n"] == 2


# -- abstention: missing / empty / stale / mismatched -------------------------
def async_none():
    async def _fn(_now: float):
        return None
    return _fn


def test_abstain_when_kalshi_missing():
    src = _source(kalshi_provider=async_none())
    row = asyncio.run(src(1_800_000_000.0))
    assert row is None
    assert src.status()["reason"] == "kalshi_missing"
    assert src.last_reason == "kalshi_missing"


def test_abstain_when_kalshi_empty_book():
    now = 1_800_000_000.0

    async def kp(_now: float) -> dict | None:
        m = _market(now)
        for k in ("yes_bid_dollars", "yes_ask_dollars", "last_price_dollars"):
            m.pop(k)
        return m

    src = _source(kalshi_provider=kp)
    row = asyncio.run(src(now))
    assert row is None
    assert src.status()["reason"] == "kalshi_empty_book"


def test_abstain_on_window_mismatch():
    now = 1_800_000_000.0

    async def kp(_now: float) -> dict | None:
        return _market(now, open_ts=window_open_ts(now) + 900)

    src = _source(kalshi_provider=kp)
    row = asyncio.run(src(now))
    assert row is None
    assert src.status()["reason"] == "kalshi_window_mismatch"


def test_abstain_on_stale_window():
    now = 1_800_000_000.0

    async def kp(_now: float) -> dict | None:
        return _market(now, close_ts=now - 1.0)

    src = _source(kalshi_provider=kp)
    row = asyncio.run(src(now))
    assert row is None
    assert src.status()["reason"] == "kalshi_window_stale"


def test_abstain_when_no_ticker():
    now = 1_800_000_000.0

    async def kp(_now: float) -> dict | None:
        m = _market(now)
        m["ticker"] = ""
        return m

    src = _source(kalshi_provider=kp)
    row = asyncio.run(src(now))
    assert row is None
    assert src.status()["reason"] == "kalshi_no_ticker"


def test_abstain_when_kalshi_provider_raises():
    async def kp(_now: float) -> dict | None:
        raise RuntimeError("boom")

    src = _source(kalshi_provider=kp)
    row = asyncio.run(src(1_800_000_000.0))
    assert row is None
    assert src.status()["reason"] == "kalshi_missing"


def test_soft_features_when_spot_and_whale_down():
    now = 1_800_000_000.0
    src = _source(now=now, spot_provider=lambda: None, whale_provider=lambda wid: None)
    row = asyncio.run(src(now))
    # Kalshi is valid -> row still produced; spot/whale are soft features.
    assert row is not None
    assert row["spot"] is None
    assert row["whale_n"] == 0
    assert row["whale_side"] is None
    st = src.status()
    assert st["spot_ok"] is False
    assert st["whale_ok"] is False
    assert st["kalshi_ok"] is True


# -- runner telemetry + paper ledger ------------------------------------------
def _fresh_buffer() -> KrakenTickBuffer:
    buf = KrakenTickBuffer()
    buf.add(time.time(), 61_000.0)
    return buf


def test_runner_surfaces_window_source_abstain_reason(tmp_path):
    ledger = WhaleSharkLedger(path=tmp_path / "ws.db")
    src = _source(kalshi_provider=async_none())
    runner = WhaleSharkRunner(
        ledger=ledger, coinbase_buffer=_fresh_buffer(), window_source=src,
    )
    res = asyncio.run(runner._one_tick())
    assert res is None
    tele = runner.telemetry()
    assert tele["abstains"] == 1
    assert tele["last_reason"] == "kalshi_missing"


def test_runner_paper_fill_from_live_join(tmp_path):
    now = 1_800_000_000.0
    ledger = WhaleSharkLedger(path=tmp_path / "ws.db")
    src = _source(now=now, gross_edge_cents=8.0)
    runner = WhaleSharkRunner(
        ledger=ledger,
        coinbase_buffer=_fresh_buffer(),
        window_source=src,
        wallet_balance_source=lambda: 500.0,
    )
    res = asyncio.run(runner._one_tick())
    assert res is not None
    assert res["submitted"] is True
    tele = runner.telemetry()
    assert tele["paper_fills"] == 1
    assert tele["live_fills"] == 0
    assert ledger.paper_stats()["n"] == 1
    assert ledger.live_stats()["n"] == 0

