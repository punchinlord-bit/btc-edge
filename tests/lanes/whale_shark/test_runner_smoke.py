"""Verification: continuous background paper-loop smoke test (bounded, real asyncio).

Proves, over a ~60-second-equivalent run of the ACTUAL ``WhaleSharkRunner.run()``
background task (compressed to a fast poll interval so CI doesn't block for a
full minute, while still exercising the real ``asyncio.create_task`` / sleep /
tick path end-to-end):

1. Live tick ingestion — Coinbase + Kraken ticks are logged into
   ``whale_shark_ticks`` via the injected feed buffers.
2. Telemetry counters increment (``ticks`` advances every poll).
3. ZERO live Kalshi orders are ever sent (an exploding mock Kalshi client proves
   the paper guard holds inside the full background-task path, not just a
   single ``process_window`` call).
"""
from __future__ import annotations

import asyncio
import time

import pytest

from btc_edge.connectors.kraken_ws import KrakenTickBuffer
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig
from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger
from btc_edge.lanes.whale_shark.research.edges.edge5_late_window import (
    LateWindowConfluenceEdge,
)
from btc_edge.lanes.whale_shark.runner import WhaleSharkRunner


class _ExplodingKalshiClient:
    """Any call to place_order means the paper guard FAILED under the full
    background-task path — fail loudly, not silently."""

    def __init__(self) -> None:
        self.called = False

    async def place_order(self, **kwargs):  # noqa: ANN003
        self.called = True
        raise AssertionError("LIVE place_order reached from the background runner!")

    async def get_orderbook(self, ticker: str):
        return {"orderbook_fp": {"yes": [], "no": []}}


@pytest.mark.asyncio
async def test_background_runner_60s_smoke_zero_live_orders(tmp_path):
    kalshi = _ExplodingKalshiClient()
    kraken_buf = KrakenTickBuffer()
    coinbase_buf = KrakenTickBuffer()  # duck-typed: same age_ms/last_price API
    ledger = WhaleSharkLedger(path=tmp_path / "ws_smoke_ledger.db")

    window_counter = {"n": 0}

    def _window_source():
        # A fresh tick on every poll — simulates a continuously-ticking spot feed
        # and a whale-confluence window alternating win/skip deterministically.
        now = time.time()
        kraken_buf.add(now, 61000.0 + window_counter["n"])
        coinbase_buf.add(now, 61000.0 + window_counter["n"])
        window_counter["n"] += 1
        return {
            "window_id": window_counter["n"],
            "asset": "BTC",
            "ts": now,
            "market_mid": 0.45,
            "outcome": window_counter["n"] % 2,
            "whale_side": "yes",
            "whale_n": 1,
            "ticker": "KXBTC15M-SMOKE",
            "gross_edge_cents": 8.0,
        }

    runner = WhaleSharkRunner(
        config=WhaleSharkConfig(wallet_risk_pct=2.0, max_spot_staleness_ms=2000),
        ledger=ledger,
        kalshi_client=kalshi,
        coinbase_buffer=coinbase_buf,
        kraken_buffer=kraken_buf,
        edge=LateWindowConfluenceEdge(),
        window_source=_window_source,
        wallet_balance_source=lambda: 500.0,
        poll_interval_s=0.05,  # compressed; the real run() loop/sleep path is identical
    )

    # Run the ACTUAL background task (not a direct call) for a bounded window —
    # this exercises create_task + the sleep loop exactly as run_engine.py would.
    task = runner.start_background()
    await asyncio.sleep(1.0)  # >> enough polls at 0.05s to prove continuous operation
    runner.stop()
    await asyncio.sleep(0.1)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    telemetry = runner.telemetry()

    # (1) Live tick ingestion into the ledger.
    counts = ledger.tick_counts()
    assert counts.get("coinbase", 0) > 0, "no Coinbase ticks logged"
    assert counts.get("kraken", 0) > 0, "no Kraken ticks logged"

    # (2) Telemetry counters advanced.
    assert telemetry["ticks"] > 0

    # (3) ZERO live Kalshi orders, proven via the exploding mock never firing.
    assert kalshi.called is False
    assert telemetry["live_fills"] == 0
    # All fills (if any) are paper-tagged.
    assert ledger.live_stats()["n"] == 0


@pytest.mark.asyncio
async def test_runner_stop_halts_the_background_task(tmp_path):
    ledger = WhaleSharkLedger(path=tmp_path / "ws_smoke_ledger2.db")
    runner = WhaleSharkRunner(
        ledger=ledger, kalshi_client=_ExplodingKalshiClient(),
        window_source=lambda: None, poll_interval_s=0.02,
    )
    task = runner.start_background()
    await asyncio.sleep(0.1)
    runner.stop()
    await asyncio.sleep(0.1)
    ticks_at_stop = runner.telemetry()["ticks"]
    await asyncio.sleep(0.2)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    # No new ticks counted after stop() flips the running flag (loop exits
    # on its own without needing cancellation to halt new work).
    assert runner.telemetry()["ticks"] == ticks_at_stop
