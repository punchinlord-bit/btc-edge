"""Integration/unit tests for the autonomous whale-execution pipeline.

Covers ticker resolution (active hourly vs 15m windows), the Kalshi V2 order-body
mapping (outcome_side -> side/price/count/UUIDv4), quarantine + slippage-ceiling
rejection, and the full dry-run CLI.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from btc_edge.kings_picks.signal_parser import KingsSignal
from whale_watch.auto_executor import AutoExecutor, AutoOrder, compute_edge
from whale_watch.database import WhaleWatchDatabase
from whale_watch.ticker_resolver import resolve_kalshi_market

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _sig(
    side: str = "yes",
    contract_type: str = "15m",
    ticker: str = "KXBTC15M-26NOV051500",
    max_entry_price: float | None = None,
) -> KingsSignal:
    return KingsSignal(
        side=side,
        contract_type=contract_type,
        ticker=ticker,
        max_entry_price=max_entry_price,
    )


class _FakeKalshi:
    def __init__(self, *, balance_cents: int = 10_000, orderbook: dict | None = None, fill: bool = True):
        self.balance_cents = balance_cents
        self.orderbook = orderbook or {"yes_bid": 57, "yes_ask": 58, "no_bid": 39, "no_ask": 40}
        self.fill = fill
        self.sent_bodies: list[dict] = []
        self.order_counter = 0

    async def get_balance(self) -> dict:
        return {"balance": self.balance_cents, "portfolio_value": 0}

    async def get_orderbook(self, ticker: str) -> dict:
        return self.orderbook

    async def get_series_markets(self, series: str) -> list[dict]:
        return []

    async def _request(self, method: str, path: str, *, params=None, json_body=None) -> dict:
        self.sent_bodies.append(json_body)
        self.order_counter += 1
        if self.fill:
            count = int(float(json_body["count"]))
            return {
                "order": {
                    "order_id": f"ord-{self.order_counter}",
                    "filled_count": count,
                    "status": "executed",
                }
            }
        return {
            "order": {
                "order_id": f"ord-{self.order_counter}",
                "filled_count": 0,
                "status": "canceled",
            }
        }


# ---------------------------------------------------------------------------
# ticker resolution
# ---------------------------------------------------------------------------


def test_resolve_15m_active_window() -> None:
    now = datetime(2026, 11, 5, 15, 5, tzinfo=UTC)
    markets = [
        {
            "ticker": "KXBTC15M-26NOV051445", "series_ticker": "KXBTC15M", "status": "open",
            "open_time": "2026-11-05T14:45:00Z", "close_time": "2026-11-05T15:00:00Z",
        },
        {
            "ticker": "KXBTC15M-26NOV051500", "series_ticker": "KXBTC15M", "status": "open",
            "open_time": "2026-11-05T15:00:00Z", "close_time": "2026-11-05T15:15:00Z",
        },
    ]
    target = resolve_kalshi_market("15m", "yes", reference_time=now, markets=markets)
    assert target.ticker == "KXBTC15M-26NOV051500"
    assert target.is_15m
    assert target.side == "yes"
    assert target.is_open


def test_resolve_hourly_strike_match() -> None:
    now = datetime(2026, 11, 5, 15, 30, tzinfo=UTC)
    markets = [
        {
            "ticker": "KXBTCD-26NOV0515-T75000", "series_ticker": "KXBTCD", "status": "open",
            "strike_type": "greater", "floor_strike": 75_000.0,
            "open_time": "2026-11-05T15:00:00Z", "close_time": "2026-11-05T16:00:00Z",
        },
        {
            "ticker": "KXBTCD-26NOV0515-T76000", "series_ticker": "KXBTCD", "status": "open",
            "strike_type": "less", "cap_strike": 76_000.0,
            "open_time": "2026-11-05T15:00:00Z", "close_time": "2026-11-05T16:00:00Z",
        },
    ]
    target = resolve_kalshi_market("hourly", "no", reference_time=now, markets=markets, strike=76_000.0)
    assert target.ticker == "KXBTCD-26NOV0515-T76000"
    assert target.is_hourly
    assert target.side == "no"


def test_resolve_15m_fallback_ticker() -> None:
    now = datetime(2026, 11, 5, 15, 5, tzinfo=UTC)
    target = resolve_kalshi_market("15m", "yes", reference_time=now)
    assert target.ticker == "KXBTC15M-26NOV051500"  # floored to 15:00


# ---------------------------------------------------------------------------
# order body mapping
# ---------------------------------------------------------------------------


def test_auto_order_v2_body_yes() -> None:
    o = AutoOrder(ticker="KXBTC15M-26NOV051500", outcome_side="yes", count=2, price=0.58)
    b = o.to_v2_body()
    assert b["ticker"] == "KXBTC15M-26NOV051500"
    assert b["side"] == "bid"
    assert b["count"] == "2.00"
    assert b["price"] == "0.5800"
    assert b["time_in_force"] == "immediate_or_cancel"
    assert b["self_trade_prevention_type"] == "taker_at_cross"
    assert uuid.UUID(b["client_order_id"]).version == 4  # UUIDv4


def test_auto_order_v2_body_no() -> None:
    o = AutoOrder(ticker="KXBTCD-26NOV0515-T76000", outcome_side="no", count=1, price=0.44)
    b = o.to_v2_body()
    assert b["side"] == "ask"  # long NO == sell YES
    assert b["price"] == "0.5600"  # 1 - 0.44
    assert b["count"] == "1.00"


def test_compute_edge() -> None:
    assert compute_edge(0.60, 0.55) == pytest.approx(0.05)
    assert compute_edge(0.60, 0.58) < 0.045  # below a 4.5% floor

# ---------------------------------------------------------------------------
# autonomous execution (mock Kalshi V2 dispatch)
# ---------------------------------------------------------------------------


async def test_execute_signal_fills_and_records(tmp_path) -> None:
    db = WhaleWatchDatabase(tmp_path / "w.db")
    try:
        fake = _FakeKalshi(fill=True)
        executor = AutoExecutor(db, client=fake, mode="ACTIVE")
        receipt = await executor.execute_signal(_sig("yes"), channel="#knigts-calls")

        assert receipt.status == "FILLED"
        assert receipt.order_id == "ord-1"
        assert receipt.filled >= 1

        # Exactly one order dispatched with the correct V2 body.
        assert len(fake.sent_bodies) == 1
        body = fake.sent_bodies[0]
        assert body["side"] == "bid"
        assert body["ticker"] == "KXBTC15M-26NOV051500"
        assert body["time_in_force"] == "immediate_or_cancel"

        # Fill persisted to the executions ledger.
        execs = db.list_executions()
        assert len(execs) == 1
        assert execs[0]["status"] == "FILLED"
        assert execs[0]["order_id"] == "ord-1"
        assert execs[0]["side"] == "YES"
    finally:
        db.close()


async def test_execute_no_side_maps_to_ask(tmp_path) -> None:
    db = WhaleWatchDatabase(tmp_path / "w.db")
    try:
        fake = _FakeKalshi(fill=True)
        executor = AutoExecutor(db, client=fake, mode="ACTIVE")
        receipt = await executor.execute_signal(_sig("no"), channel="#knigts-calls")
        assert receipt.status == "FILLED"
        body = fake.sent_bodies[0]
        assert body["side"] == "ask"  # long NO
    finally:
        db.close()


async def test_shadow_mode_does_not_transmit(tmp_path) -> None:
    db = WhaleWatchDatabase(tmp_path / "w.db")
    try:
        fake = _FakeKalshi(fill=True)
        executor = AutoExecutor(db, client=fake, mode="SHADOW")
        receipt = await executor.execute_signal(_sig("yes"), channel="#knigts-calls")
        assert receipt.status == "SHADOW"
        assert len(fake.sent_bodies) == 0  # no order transmitted
        assert len(db.list_shadow_settlements()) == 1
    finally:
        db.close()


async def test_quarantine_rejection(tmp_path) -> None:
    db = WhaleWatchDatabase(tmp_path / "w.db")
    try:
        db.set_quarantine("whale_x", True, reason="3 consecutive losses")
        fake = _FakeKalshi(fill=True)
        executor = AutoExecutor(db, client=fake, mode="ACTIVE")
        receipt = await executor.execute_signal(_sig("yes"), channel="#knigts-calls", user_id="whale_x")
        assert receipt.status == "REJECTED"
        assert "quarantined" in receipt.reason
        assert len(fake.sent_bodies) == 0  # kill-switch blocked the order
    finally:
        db.close()


async def test_slippage_ceiling_rejection(tmp_path) -> None:
    db = WhaleWatchDatabase(tmp_path / "w.db")
    try:
        # YES ask at 95c > 0.90 ceiling.
        fake = _FakeKalshi(fill=True, orderbook={"yes_bid": 94, "yes_ask": 95})
        executor = AutoExecutor(db, client=fake, mode="ACTIVE")
        receipt = await executor.execute_signal(_sig("yes"), channel="#knigts-calls")
        assert receipt.status == "REJECTED"
        assert "ceiling" in receipt.reason
        assert len(fake.sent_bodies) == 0
    finally:
        db.close()


async def test_no_ceiling_rejection(tmp_path) -> None:
    db = WhaleWatchDatabase(tmp_path / "w.db")
    try:
        # NO ask at 80c > 0.75 ceiling (never buy NO above $0.75).
        fake = _FakeKalshi(fill=True, orderbook={"no_bid": 79, "no_ask": 80})
        executor = AutoExecutor(db, client=fake, mode="ACTIVE")
        receipt = await executor.execute_signal(_sig("no"), channel="#knigts-calls")
        assert receipt.status == "REJECTED"
        assert "ceiling" in receipt.reason
        assert len(fake.sent_bodies) == 0
    finally:
        db.close()


async def test_ioc_unfilled_retry(tmp_path) -> None:
    db = WhaleWatchDatabase(tmp_path / "w.db")
    try:
        # First order unfilled (fill=False) -> retry once at top-of-book.
        fake = _FakeKalshi(fill=False)
        executor = AutoExecutor(db, client=fake, mode="ACTIVE")
        receipt = await executor.execute_signal(_sig("yes"), channel="#knigts-calls")
        # The retry price (58c) still leaves edge >= 4.5% (confidence 0.60 - 0.58 = 0.02 < 0.045)
        # -> below floor, so it stops as UNFILLED without a second order.
        assert receipt.status == "UNFILLED"
        assert len(fake.sent_bodies) == 1
    finally:
        db.close()


# ---------------------------------------------------------------------------
# dry-run CLI
# ---------------------------------------------------------------------------


def test_dry_run_cli(tmp_path, capsys, monkeypatch) -> None:
    from whale_watch.cli import main

    # Isolate from real Kalshi credentials in .env: the dry-run CLI must resolve
    # locally (deterministic ticker + the --price fallback), never make a live
    # network call that could return a real (stale) book and spuriously reject.
    import btc_edge.connectors.kalshi_client as kc

    monkeypatch.setattr(kc, "build_kalshi_signer_from_env", lambda: None)

    rc = main([
        "--test-auto-exec", "--ticker", "KXBTCD", "--side", "no", "--dry-run",
        "--db", str(tmp_path / "w.db"),
    ])
    assert rc == 0
    out = capsys.readouterr().out
    assert "SHADOW" in out
    assert "KXBTCD" in out

