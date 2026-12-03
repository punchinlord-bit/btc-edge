"""Verification of the Kalshi pre-flight fix: integer payload, 3-stage fallback,
ghost-position purge, and verified-fill gating."""

from __future__ import annotations

import asyncio

from btc_edge.connectors.kalshi_client import (
    KalshiClient,
    build_kalshi_order_body,
)
from btc_edge.execution.trading_loop import TradingLoop


class _Fake400(Exception):
    """Simulated Kalshi HTTP 400 (post_only would cross the book)."""

    def __init__(self) -> None:
        super().__init__("400 Bad Request")
        self.response = type("R", (), {"status_code": 400, "text": "post_only crosses book"})()


def test_1_v2_payload_mapping() -> None:
    """V2 single-book bid/ask side + fixed-point STRING count/price mapping."""
    # yes + buy  -> bid @ YES price
    b = build_kalshi_order_body("KXBTC15M", "yes", "buy", 2.4, 0.58)
    assert b["side"] == "bid", b
    assert b["count"] == "2.00", b
    assert b["price"] == "0.5800", b

    # yes + sell -> ask @ YES price
    b = build_kalshi_order_body("KXBTC15M", "yes", "sell", 3.2, 0.47)
    assert b["side"] == "ask", b
    assert b["price"] == "0.4700", b

    # no + buy  -> ask @ (1 - NO price)  == buying NO == selling YES
    b = build_kalshi_order_body("KXBTC15M", "no", "buy", 1, 0.44)
    assert b["side"] == "ask", b
    assert b["price"] == "0.5600", b  # 1.0 - 0.44

    # no + sell -> bid @ (1 - NO price)  == selling NO == buying YES
    b = build_kalshi_order_body("KXBTC15M", "no", "sell", 1, 0.44)
    assert b["side"] == "bid", b
    assert b["price"] == "0.5600", b

    # count/price are STRING (V2 fixed-point), not int; legacy fields are gone.
    assert isinstance(b["count"], str), type(b["count"])
    assert isinstance(b["price"], str), type(b["price"])
    assert "yes_price" not in b and "no_price" not in b and "action" not in b, b


def test_2_three_stage_fallback() -> None:
    """400 post_only -> instant Attempt 2 (post_only:False, +1c) -> order_id first."""

    class _Fake:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        async def place_order(self, ticker, side, action, count, price, order_type, post_only):
            self.calls.append({"post_only": post_only, "price": price})
            if post_only:
                raise _Fake400()
            return {"order": {"order_id": "ord-verified", "filled_count": count, "status": "executed"}}

    fake = _Fake()
    client = KalshiClient.__new__(KalshiClient)
    client.place_order = fake.place_order  # type: ignore[method-assign]

    async def _run():
        return await client.submit_guaranteed_order("KXBTC15M", "no", "buy", 2, 0.58)

    result = asyncio.run(_run())
    assert result["order_id"] == "ord-verified", result
    assert result["filled_count"] == 2, result
    # Attempt 1 was post_only=True (rejected), Attempt 2 stripped post_only and bumped +1c.
    assert fake.calls[0]["post_only"] is True, fake.calls
    assert fake.calls[1]["post_only"] is False, fake.calls
    assert abs(fake.calls[1]["price"] - 0.59) < 1e-9, fake.calls


def test_3_unfilled_blocked_from_win_loss() -> None:
    """Unfilled/rejected orders must never produce a verified fill or a win/loss."""
    # Rejected pre-flight -> no order_id -> no verified fill.
    assert TradingLoop._extract_verified_fill(None) is None
    assert TradingLoop._extract_verified_fill({"order": {"order_id": "x", "filled_count": 0}}) is None
    assert TradingLoop._extract_verified_fill({"order": {"filled_count": 0}}) is None
    # Filled -> order_id returned.
    assert TradingLoop._extract_verified_fill({"order": {"order_id": "o", "filled_count": 2}}) == "o"

    # Ghost position (verified_fill False) must be silenced in the settlement alert.
    loop = TradingLoop.__new__(TradingLoop)
    loop._alerter = type("A", (), {"enabled": True})()
    sent: list[str] = []
    loop._deduped_send = lambda text, ttl_seconds=60.0: sent.append(text)
    loop.state = type("S", (), {"sell_win_seq": 0})()
    # The ghost guard returns early, so no win/loss message and no win-sound bump.
    loop._maybe_alert_settlement({"side": "down", "verified_fill": False}, -0.37)
    assert not sent, sent
    assert loop.state.sell_win_seq == 0


def test_4_multi_engine_tickers() -> None:
    """KXBTC15M / KXETH15M / KXSOL15M all build valid V2 payloads."""
    for ticker in ("KXBTC15M", "KXETH15M", "KXSOL15M"):
        body = build_kalshi_order_body(ticker, "no", "buy", 1, 0.50)
        assert body["ticker"] == ticker
        assert body["count"] == "1.00"
        assert body["side"] == "ask"
        assert body["price"] == "0.5000"  # no + buy -> sell YES @ (1 - 0.50)


def test_5_resting_order_cancel_before_retry() -> None:
    """Stage-1 resting maker order is CANCELED before the Stage-2 taker retry."""

    class _FakeResting:
        def __init__(self) -> None:
            self.canceled: list[str] = []
            self.post_only_calls = 0

        async def place_order(self, ticker, side, action, count, price, order_type, post_only):
            if post_only:
                self.post_only_calls += 1
                # Resting maker order: 201 with order_id but filled_count == 0.
                return {"order": {"order_id": "resting-1", "filled_count": 0, "status": "resting"}}
            return {"order": {"order_id": "filled-2", "filled_count": count, "status": "executed"}}

        async def get_order(self, order_id):
            return {"order": {"order_id": order_id, "filled_count": 0, "status": "resting"}}

        async def cancel_order(self, order_id):
            self.canceled.append(order_id)
            return {}

    fake = _FakeResting()
    client = KalshiClient.__new__(KalshiClient)
    client.place_order = fake.place_order  # type: ignore[method-assign]
    client.get_order = fake.get_order  # type: ignore[method-assign]
    client.cancel_order = fake.cancel_order  # type: ignore[method-assign]

    async def _run():
        return await client.submit_guaranteed_order("KXBTC15M", "no", "buy", 2, 0.58)

    result = asyncio.run(_run())
    # The resting Stage-1 order was explicitly canceled before the taker retry.
    assert "resting-1" in fake.canceled, fake.canceled
    # The final verified fill is the Stage-2 order.
    assert result["order_id"] == "filled-2", result


if __name__ == "__main__":
    import sys

    failures = 0
    tests = sorted((n, f) for n, f in globals().items() if n.startswith("test_") and callable(f))
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except AssertionError as exc:  # noqa: PERF203
            failures += 1
            print(f"FAIL {name}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"ERROR {name}: {exc!r}")
    print(f"\n{len(tests) - failures} passed, {failures} failed")
    sys.exit(1 if failures else 0)
