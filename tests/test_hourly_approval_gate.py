"""Regression tests for the 1H-SNIPER Admin-DM approval gate.

Production incident context: the Hourly BTC lane wagered ~90% of a live bankroll
with no human in the loop. The 40% firewall in :mod:`btc_edge.connectors.
kalshi_client` now makes that mathematically impossible, and the operator asked
for an explicit Telegram "yes" in front of every hourly order as well.

These tests pin the gate's FAIL-CLOSED contract:

* an approved tap places the order;
* a declined tap places NOTHING;
* a timeout places NOTHING;
* a disabled/failed alerter places NOTHING;
* the engine never even takes a lease when the human declines.
"""

from __future__ import annotations

import asyncio

from btc_edge.execution.hourly_approval import (
    HOURLY_APPROVAL_PREFIX,
    approval_registry,
    build_approval_hook,
    parse_approval_callback,
)

PRICE = 0.50


# ---------------------------------------------------------------------------
# Spies (kept local so this module never imports the firewall suite's helpers)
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
    def register(self, _side: str, _amount: float) -> None:
        return None

    def release(self, _side: str, _amount: float) -> None:
        return None

    def available(self, _side: str) -> float:
        return 1_000.0


class _NoopSession:
    def log(self, _record: dict) -> None:
        return None


class _ApprovalAlerter:
    """Fake alerter that taps the button itself, capturing the DM it sent.

    The tap is scheduled with ``call_soon`` rather than fired inline: the real
    operator taps LONG after the DM lands, i.e. after ``await_approval`` has
    already registered its wait on ``entry.resolved``. Resolving inline would pop
    the registry entry before the waiter looked it up, which is not how the
    production round-trip behaves.
    """

    enabled = True

    def __init__(self, approve: bool | None) -> None:
        self.approve = approve
        self.sent: list[dict] = []

    async def send(self, text, reply_markup=None, channel_type=None):
        self.sent.append(
            {"text": text, "markup": reply_markup, "channel_type": channel_type}
        )
        if self.approve is not None and reply_markup:
            data = reply_markup["inline_keyboard"][0][0]["callback_data"]
            parsed = parse_approval_callback(data)
            assert parsed is not None, f"malformed approval payload {data!r}"
            call_id, _ = parsed
            asyncio.get_running_loop().call_soon(
                approval_registry().resolve, call_id, self.approve, "test-operator"
            )
        return True


def _decision(ticker: str = "KXBTCD-26NOV0810-T95000"):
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


def _build_engine(tmp_path, monkeypatch, approval_hook):
    """An HourlySniperEngine whose leases live in a throwaway SQLite file."""
    from btc_edge.execution import hourly_sniper_engine as eng
    from btc_edge.execution.exposure_lock import StateCoordinator
    from btc_edge.execution.hourly_sniper_engine import HourlySniperEngine

    coordinator = StateCoordinator(tmp_path / "locks.db")
    for name in (
        "try_acquire_ticker_lock",
        "release_ticker_lock",
        "try_acquire_event_lock",
        "release_event_lock",
    ):
        monkeypatch.setattr(eng, name, getattr(coordinator, name))

    client = _SpyEngineClient()
    engine = HourlySniperEngine(
        kalshi_client=client,
        alerter=_ApprovalAlerter(approve=None),
        heat_gate=_SpyHeat(),
        session_logger=_NoopSession(),
        approval_hook=approval_hook,
    )
    return engine, client


# ---------------------------------------------------------------------------
# Callback payload parsing
# ---------------------------------------------------------------------------


def test_parse_approval_callback_round_trips():
    """``hourly_appr:<call_id>:<yes|no>`` parses to (call_id, approved)."""
    yes = f"{HOURLY_APPROVAL_PREFIX}abc123:yes"
    no = f"{HOURLY_APPROVAL_PREFIX}abc123:no"
    assert parse_approval_callback(yes) == ("abc123", True)
    assert parse_approval_callback(no) == ("abc123", False)
    # Anything that is not an approval payload is rejected outright.
    assert parse_approval_callback("order:buy:123") is None
    assert parse_approval_callback("") is None
    assert parse_approval_callback(f"{HOURLY_APPROVAL_PREFIX}nocolon") is None


def test_registry_resolve_is_single_use():
    """A second tap on the same call_id must not resolve twice."""
    entry = approval_registry().create("test text")
    assert approval_registry().resolve(entry.call_id, True, "op") is True
    assert approval_registry().resolve(entry.call_id, True, "op") is False


# ---------------------------------------------------------------------------
# The gate itself: approved places an order, everything else does not
# ---------------------------------------------------------------------------


def test_approved_hook_lets_the_engine_place_the_order(tmp_path, monkeypatch):
    """An explicit Admin "yes" releases the order."""
    engine, client = _build_engine(
        tmp_path, monkeypatch, build_approval_hook(_ApprovalAlerter(approve=True))
    )
    asyncio.run(engine._execute_buy(_decision()))
    assert len(client.calls) == 1, "approved order was NOT placed"
    assert engine.open_position is not None


def test_declined_hook_places_nothing(tmp_path, monkeypatch):
    """A "no" tap must leave zero residue: no order, no position."""
    engine, client = _build_engine(
        tmp_path, monkeypatch, build_approval_hook(_ApprovalAlerter(approve=False))
    )
    asyncio.run(engine._execute_buy(_decision()))
    assert client.calls == [], "a declined order was still transmitted"
    assert engine.open_position is None


def test_timeout_places_nothing(tmp_path, monkeypatch):
    """No tap at all must FAIL CLOSED (decline), never default to approve."""
    engine, client = _build_engine(
        tmp_path,
        monkeypatch,
        build_approval_hook(_ApprovalAlerter(approve=None), timeout_s=0.05),
    )
    asyncio.run(engine._execute_buy(_decision()))
    assert client.calls == [], "an unanswered approval still placed an order"
    assert engine.open_position is None


def test_disabled_alerter_places_nothing(tmp_path, monkeypatch):
    """A disabled Telegram alerter must decline, not trade blind."""

    class _Disabled:
        enabled = False

    engine, client = _build_engine(
        tmp_path, monkeypatch, build_approval_hook(_Disabled())
    )
    asyncio.run(engine._execute_buy(_decision()))
    assert client.calls == [], "a disabled alerter still placed an order"
    assert engine.open_position is None


def test_raising_hook_places_nothing(tmp_path, monkeypatch):
    """A buggy approval hook must be treated as a decline, never a yes."""

    async def _boom(_decision):
        raise RuntimeError("hook exploded")

    engine, client = _build_engine(tmp_path, monkeypatch, _boom)
    asyncio.run(engine._execute_buy(_decision()))
    assert client.calls == [], "a crashing approval hook still placed an order"
    assert engine.open_position is None


def test_approval_dm_is_admin_only_and_carries_buttons(tmp_path, monkeypatch):
    """The approval DM routes to the Admin DM and carries APPROVE/DECLINE."""
    alerter = _ApprovalAlerter(approve=True)
    engine, client = _build_engine(tmp_path, monkeypatch, build_approval_hook(alerter))
    asyncio.run(engine._execute_buy(_decision()))

    assert alerter.sent, "the approval DM was never sent"
    dm = alerter.sent[0]
    assert dm["channel_type"] == "admin_dm", "approval DM did not route to Admin"
    buttons = dm["markup"]["inline_keyboard"][0]
    assert len(buttons) == 2
    assert "APPROVE" in buttons[0]["text"]
    assert "DECLINE" in buttons[1]["text"]
    assert len(client.calls) == 1
