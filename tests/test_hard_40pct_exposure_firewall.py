"""Regression tests for the HARD 40% total-account exposure firewall.

Production incident: the Hourly BTC lane wagered ~90% of a small live bankroll
because every "cap" in the system was a STATIC DOLLAR figure (``MAX_1H_DOLLAR_RISK
= 3.50``, ``MAX_TOTAL_DIRECTIONAL_EXPOSURE = 12.00``). On a $3 account, $12 of
directional exposure is 400% of equity — the caps never bound. Three independent
defects stacked the wager:

1. ``KalshiClient.place_order`` had no total-exposure check at all.
2. ``exposure_lock`` keyed leases on ``(account, ticker)`` only, so the hourly
   sniper could buy T94750 + T95000 + T95250 in the SAME hour.
3. ``HourlySniperEngine._apply_sizing`` clamped to dollar figures, never to a
   fraction of real equity.

These tests pin all three fixes. Acceptance criteria come from the incident
report: a 90% order must be clamped to <=40%, three 30% orders must not stack to
90%, and concurrent submissions must not race past 40%.
"""

from __future__ import annotations

import asyncio
import math

import pytest

from btc_edge.connectors.kalshi_client import (
    KALSHI_TAKER_FEE_RATE,
    MAX_SINGLE_ORDER_PCT,
    MAX_TOTAL_ACCOUNT_EXPOSURE_PCT,
    ExposureCapExceededError,
    KalshiClient,
)

EQUITY_CENTS = 100_000  # $1,000.00 of real equity
PRICE = 0.50  # 50c contract
PRICE_CENTS = 50


def _fee_cents(price_cents: int = PRICE_CENTS) -> int:
    """Kalshi taker fee in whole cents: ceil(0.07 * count * p * (1-p) * 100)."""
    p = price_cents / 100.0
    return math.ceil(KALSHI_TAKER_FEE_RATE * p * (1 - p) * 100)


def _unit_cost_cents() -> int:
    """One contract's fully-loaded cost (price + estimated taker fee)."""
    return PRICE_CENTS + _fee_cents()


def _max_total_cents() -> int:
    return int(EQUITY_CENTS * MAX_TOTAL_ACCOUNT_EXPOSURE_PCT)


class _NoopBucket:
    """Rate-limit bucket stub so the firewall tests never sleep."""

    async def acquire(self, _tokens: float = 1.0) -> None:
        return None


class _FakeExchange:
    """Canned Kalshi REST surface whose balance tracks fills in real time.

    ``committed_cents`` grows by the FULLY-LOADED cost of every filled order, so
    the next gate check sees the position the way the exchange would report it.
    Equity is held constant: cash shrinks exactly as positions grow.
    """

    def __init__(
        self, equity_cents: int = EQUITY_CENTS, resting: list[dict] | None = None
    ) -> None:
        self.equity_cents = equity_cents
        # Filled positions are reported as ``portfolio_value``; unfilled resting
        # orders are reported as separate order rows. ``balance`` is the cash left
        # after BOTH, so ``cash + positions + resting`` always equals equity.
        self.open_cents = 0
        self.resting: list[dict] = list(resting or [])
        self.resting_cents = sum(
            int(row["remaining_count"]) * int(round(float(row["yes_price_dollars"]) * 100))
            for row in self.resting
        )
        self.posted: list[dict] = []
        self.balance_reads = 0
        self._seq = 0
        # Force the concurrent test to actually overlap its two submissions.
        self.post_delay = 0.0

    @property
    def committed_cents(self) -> int:
        """Total exposure the exchange reports: filled + resting collateral."""
        return self.open_cents + self.resting_cents

    async def _request(self, method: str, path: str, **kwargs):
        if method == "GET" and path == "/portfolio/balance":
            self.balance_reads += 1
            return {
                "balance": self.equity_cents - self.committed_cents,
                "portfolio_value": self.open_cents,
            }
        if method == "GET" and path == "/portfolio/orders":
            return {"orders": list(self.resting)}
        if method == "POST" and path == "/portfolio/events/orders":
            body = kwargs.get("json_body") or {}
            if self.post_delay:
                await asyncio.sleep(self.post_delay)
            count = int(float(body["count"]))
            price = float(body["price"])
            self._seq += 1
            # A fill moves the FULLY-LOADED cost into open positions.
            self.open_cents += count * _unit_cost_cents()
            self.posted.append({"count": count, "price": price, "body": body})
            return {
                "order": {
                    "order_id": f"o{self._seq}",
                    "status": "executed",
                    "filled_count": count,
                    "remaining_count": 0,
                    "price": price,
                }
            }
        raise AssertionError(f"unexpected request {method} {path}")


def _client(monkeypatch, exchange: _FakeExchange) -> KalshiClient:
    """A KalshiClient wired to the fake exchange with no real network."""
    client = KalshiClient(signer=None, base_url="http://localhost")
    monkeypatch.setattr(client, "_request", exchange._request)
    client._bucket = _NoopBucket()
    return client


# ---------------------------------------------------------------------------
# 1. A single 90% order is physically clamped to <= 40%.
# ---------------------------------------------------------------------------


def test_90pct_order_is_clamped_to_40pct_ceiling(monkeypatch):
    """$900 requested on $1,000 equity must be clamped to <= $400, not sent."""
    exchange = _FakeExchange()
    client = _client(monkeypatch, exchange)

    # 900 contracts @ 50c == $450 of principal (45% of equity) and 900 * 52c ==
    # $468 fully loaded — well past the 40% ($400) ceiling. The old code POSTed
    # this verbatim; the firewall must clamp it.
    asyncio.run(
        client.create_order("KXBTCD-26NOV0810-T95000", "yes", "buy", 900, PRICE)
    )

    assert exchange.posted, "the clamped order never reached the exchange"
    sent = exchange.posted[0]
    assert sent["count"] < 900, f"90% order was NOT clamped (sent {sent['count']})"

    cost = sent["count"] * _unit_cost_cents()
    assert cost <= _max_total_cents(), (
        f"clamped order still exceeded 40%: {cost}c > {_max_total_cents()}c"
    )
    # The per-order cap also binds, so one call can never consume the ceiling
    # twice over on a larger account.
    assert cost <= int(EQUITY_CENTS * MAX_SINGLE_ORDER_PCT)
    assert exchange.committed_cents <= _max_total_cents()


def test_90pct_order_never_transmits_more_than_the_ceiling(monkeypatch):
    """The clamp is arithmetic: floor(allowance / unit_cost), never a guess."""
    exchange = _FakeExchange()
    client = _client(monkeypatch, exchange)
    asyncio.run(
        client.create_order("KXBTCD-26NOV0810-T95000", "yes", "buy", 900, PRICE)
    )
    expected = _max_total_cents() // _unit_cost_cents()
    assert exchange.posted[0]["count"] == expected


# ---------------------------------------------------------------------------
# 2a. The EVENT-WINDOW lock blocks a second strike in the same hourly event.
# ---------------------------------------------------------------------------


class _SpyEngineClient:
    """Records hourly submits; every order fills."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def submit_guaranteed_order(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "order": {
                "order_id": "f1",
                "filled_count": int(kwargs["count"]),
                "remaining_count": 0,
            }
        }


class _SpyHeat:
    def __init__(self) -> None:
        self.registered = 0.0

    def register(self, _side: str, amount: float) -> None:
        self.registered += amount

    def release(self, _side: str, amount: float) -> None:
        self.registered -= amount

    def available(self, _side: str) -> float:
        return 1_000.0


class _SpyAlerter:
    enabled = True

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)


class _NoopSession:
    def log(self, _record: dict) -> None:
        return None


def _decision(ticker: str):
    from btc_edge.execution.hourly_sniper_engine import HourlyDecision

    return HourlyDecision(
        action="BUY",
        venue="kalshi",
        ticker=ticker,
        side="down",
        strike=95_000.0,
        strike_type="greater",
        contract_side="no",
        entry_price=PRICE,
        p_1h=0.62,
        edge=0.10,
        confidence=0.70,
        tier=1,
        multiplier=1.25,
        contracts=6.0,
        notional_dollars=3.0,
        order_type="maker",
    )


def test_event_lock_blocks_second_strike_in_same_hourly_event(tmp_path, monkeypatch):
    """ONE position per hourly event window: sibling strikes are hard-blocked.

    Previously the lease keyed on the exact strike, so T94750 + T95000 + T95250
    could all fire in the same hour and stack 3x exposure. The event lease keys
    on ``KXBTCD-26NOV0810`` so the first strike owns the whole hour.
    """
    from btc_edge.execution import hourly_sniper_engine as eng
    from btc_edge.execution.exposure_lock import StateCoordinator

    coordinator = StateCoordinator(tmp_path / "locks.db")
    for name in (
        "try_acquire_ticker_lock",
        "release_ticker_lock",
        "try_acquire_event_lock",
        "release_event_lock",
    ):
        monkeypatch.setattr(eng, name, getattr(coordinator, name))

    from btc_edge.execution.hourly_sniper_engine import HourlySniperEngine

    client = _SpyEngineClient()
    engine = HourlySniperEngine(
        kalshi_client=client, alerter=_SpyAlerter(), heat_gate=_SpyHeat(),
        session_logger=_NoopSession(),
    )

    # Three DIFFERENT strikes inside the SAME hourly event window.
    for ticker in (
        "KXBTCD-26NOV0810-T94750",
        "KXBTCD-26NOV0810-T95000",
        "KXBTCD-26NOV0810-T95250",
    ):
        asyncio.run(engine._execute_buy(_decision(ticker)))

    assert len(client.calls) == 1, (
        f"multi-strike stacking was NOT blocked: {[c['ticker'] for c in client.calls]}"
    )
    assert client.calls[0]["ticker"] == "KXBTCD-26NOV0810-T94750"
    assert engine.open_position is not None


# ---------------------------------------------------------------------------
# 2b. Across DIFFERENT events the CLIENT firewall still holds total <= 40%.
# ---------------------------------------------------------------------------


def test_three_30pct_orders_across_events_cannot_stack_to_90pct(monkeypatch):
    """Order #1 fits, #2 is clamped to the headroom, #3 is blocked at zero."""
    exchange = _FakeExchange()
    client = _client(monkeypatch, exchange)

    # #1 — 600 contracts @ 50c == $300 principal (30% of equity): allowed as-is.
    asyncio.run(
        client.create_order("KXBTCD-26NOV0810-T95000", "yes", "buy", 600, PRICE)
    )
    assert [p["count"] for p in exchange.posted] == [600], (
        "the first 30% order should have been sent unchanged"
    )

    # #2 — another $300 request in a DIFFERENT hourly event. Only the remaining
    # headroom (40% - 31.2% already committed) may be filled, so it is clamped.
    asyncio.run(
        client.create_order("KXBTCD-26NOV0811-T95000", "yes", "buy", 600, PRICE)
    )
    second = exchange.posted[1]
    assert second["count"] < 600, "the second 30% order was NOT clamped"
    assert second["count"] > 0

    # #3 — total open exposure is already at the 40% ceiling: hard-blocked at $0.
    with pytest.raises(ExposureCapExceededError) as blocked:
        asyncio.run(
            client.create_order("KXBTCD-26NOV0812-T95000", "yes", "buy", 600, PRICE)
        )
    assert len(exchange.posted) == 2, "the blocked order was still transmitted"
    # The error carries the exact numbers an operator needs in the Admin DM.
    assert blocked.value.max_allowed_cents == _max_total_cents()
    assert blocked.value.total_equity_cents == EQUITY_CENTS
    assert "HARD 40% GUARD BLOCKED ORDER" in str(blocked.value)

    # And the invariant holds across the whole run: total <= 40% of equity.
    total = sum(p["count"] * _unit_cost_cents() for p in exchange.posted)
    assert total <= _max_total_cents(), (
        f"three orders stacked to {total}c > {_max_total_cents()}c (40% of equity)"
    )
    assert exchange.committed_cents <= _max_total_cents()


# ---------------------------------------------------------------------------
# 3. Concurrent submissions serialize through the order gate lock.
# ---------------------------------------------------------------------------


def test_concurrent_gather_cannot_race_past_40pct(monkeypatch):
    """Two simultaneous 30% orders must not both read the same cash figure."""
    exchange = _FakeExchange()
    # Make the POST slow so both tasks are genuinely in flight at once; without
    # the in-flight reservation the second task would read committed_cents == 0.
    exchange.post_delay = 0.02
    client = _client(monkeypatch, exchange)

    async def _run():
        return await asyncio.gather(
            client.create_order("KXBTCD-26NOV0810-T95000", "yes", "buy", 600, PRICE),
            client.create_order("KXBTCD-26NOV0810-T95250", "yes", "buy", 600, PRICE),
            return_exceptions=True,
        )

    results = asyncio.run(_run())
    assert len(results) == 2
    for result in results:
        assert not isinstance(result, BaseException), (
            f"concurrent order raised: {result!r}"
        )

    total = sum(p["count"] * _unit_cost_cents() for p in exchange.posted)
    assert total <= _max_total_cents(), (
        f"concurrent gather raced past 40%: {total}c > {_max_total_cents()}c"
    )
    # The serialization is real: the second submission was clamped, so the pair
    # can never reach the 2x30% = 60% a genuine race would have allowed.
    assert [p["count"] for p in exchange.posted] == [
        600,
        _max_total_cents() // _unit_cost_cents() - 600,
    ]
    assert client._in_flight_order_cents == 0, "in-flight reservation leaked"


# ---------------------------------------------------------------------------
# Supporting invariants.
# ---------------------------------------------------------------------------


def test_sell_orders_are_never_capped(monkeypatch):
    """Reducing exposure must always be permitted, even at the ceiling."""
    exchange = _FakeExchange()
    exchange.open_cents = _max_total_cents()  # already sitting at 40%
    client = _client(monkeypatch, exchange)
    asyncio.run(
        client.create_order("KXBTCD-26NOV0810-T95000", "yes", "sell", 600, PRICE)
    )
    assert exchange.posted[0]["count"] == 600, "a sell order was wrongly capped"


def test_zero_equity_fails_closed(monkeypatch):
    """An unreadable/zero equity must block the order, never approve it."""
    exchange = _FakeExchange(equity_cents=0)
    client = _client(monkeypatch, exchange)
    with pytest.raises(ExposureCapExceededError):
        asyncio.run(
            client.create_order("KXBTCD-26NOV0810-T95000", "yes", "buy", 10, PRICE)
        )
    assert exchange.posted == [], "an order was sent with zero verifiable equity"


def test_blocked_order_alerts_the_admin_dm(monkeypatch):
    """A block must never be SILENT — the operator has to see the guard fire.

    ``TradingLoop`` wires ``client.exposure_alert_hook = alerter.send_dm``. This
    test pins the client side of that contract: when the ceiling rejects an order,
    the hook is awaited with the "HARD 40% GUARD BLOCKED ORDER" text and nothing
    is transmitted.
    """
    exchange = _FakeExchange()
    # Sit the account exactly AT the 40% ceiling so there is no headroom left at
    # all: even one contract must be refused (clamping to 769 contracts would be
    # a CLAMP, not a BLOCK, and would not exercise the alert path).
    exchange.open_cents = _max_total_cents()
    client = _client(monkeypatch, exchange)
    sent: list[str] = []

    async def _hook(text: str) -> bool:
        sent.append(text)
        return True

    client.exposure_alert_hook = _hook
    with pytest.raises(ExposureCapExceededError):
        asyncio.run(
            client.create_order("KXBTCD-26NOV0810-T95000", "yes", "buy", 10_000, PRICE)
        )
    assert exchange.posted == [], "a blocked order was still transmitted"
    assert sent, "the Admin-DM exposure alert hook was never called"
    assert "HARD 40% GUARD BLOCKED ORDER" in sent[0], sent[0]


def test_resting_order_collateral_counts_toward_the_ceiling(monkeypatch):
    """Unfilled resting buy orders still hold collateral and must be counted."""
    # A resting order for 800 contracts at 50c holds 800 * 50c = 40,000c = exactly
    # the 40% ceiling. That collateral is NOT in ``portfolio_value`` (the order has
    # not filled), so a firewall that only read the balance would happily approve
    # another order and push the account to 80%.
    resting = [
        {
            "action": "buy",
            "status": "resting",
            "remaining_count": 800,
            "yes_price_dollars": "0.5000",
        }
    ]
    exchange = _FakeExchange(resting=resting)
    client = _client(monkeypatch, exchange)
    with pytest.raises(ExposureCapExceededError):
        asyncio.run(
            client.create_order("KXBTCD-26NOV0810-T95000", "yes", "buy", 600, PRICE)
        )
    assert exchange.posted == [], "resting collateral was ignored by the firewall"
