"""Tests for the Sentinel anti-spam cooldown + autonomous-live + persistence."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from btc_edge.quartermaster.sentinel import (
    CooldownTracker,
    NormalizedPosition,
    PositionState,
    QuartermasterSentinel,
    SentinelDecision,
    alert_cooldown_sec,
    autonomous_live_enabled,
    dry_run_enabled,
    exec_cooldown_sec,
    ignore_manual_enabled,
    live_gate_open,
)


def test_cooldown_tracker_monotonic():
    clock = {"t": 0.0}
    tracker = CooldownTracker(5.0, now_fn=lambda: clock["t"])
    assert tracker.ready("k") is True
    clock["t"] = 2.0
    assert tracker.ready("k") is False  # within cooldown
    clock["t"] = 6.0
    assert tracker.ready("k") is True  # cooldown elapsed


def test_cooldown_tracker_keys_independent():
    clock = {"t": 0.0}
    tracker = CooldownTracker(10.0, now_fn=lambda: clock["t"])
    assert tracker.ready("a") is True
    assert tracker.ready("b") is True
    clock["t"] = 5.0
    assert tracker.ready("a") is False
    assert tracker.ready("b") is False


def test_config_flag_defaults():
    # Flags are read from env; the helpers must never raise and return bools.
    assert isinstance(dry_run_enabled(), bool)
    assert isinstance(autonomous_live_enabled(), bool)
    assert isinstance(ignore_manual_enabled(), bool)
    assert isinstance(live_gate_open(), bool)
    assert alert_cooldown_sec() >= 0.0
    assert exec_cooldown_sec() >= 0.0


class _FakeAlerter:
    def __init__(self):
        self.calls: list[str] = []

    async def send(self, text, *args, **kwargs):
        self.calls.append(text)


class _FakeClient:
    def __init__(self, positions):
        self._positions = positions
        self.sold = []

    async def get_positions(self, limit=200):
        return {"market_positions": self._positions}

    async def create_order(self, ticker, side, action, count, price, **kwargs):
        self.sold.append((ticker, side, action, count, price))
        # A real Kalshi IOC acknowledgement (fully filled).
        return {"order": {"order_id": "o1", "status": "executed",
                          "fill_count_fp": f"{count}.00"}}


def _pos(ticker="KXETH15M-26DEC040000-00", side="yes", count=10, entry=50):
    return {
        "ticker": ticker,
        "position_fp": str(count) if side == "yes" else str(-count),
        "yes_total_cost_dollars": f"{count * entry / 100:.2f}",
    }


def _d(side="yes", count=10):
    return SentinelDecision("sell", "PROFIT_LOCK_TP", side=side, sell_count=count,
                            sell_price_cents=90, state=PositionState(hwm_bid_cents=90))


def test_dry_run_never_sends_telegram():
    """[WOULD SELL] must go to the log, NEVER to Telegram."""
    alerter = _FakeAlerter()
    client = _FakeClient([_pos()])
    sentinel = QuartermasterSentinel(
        config_store=SimpleNamespace(get=lambda w: SimpleNamespace(
            enabled=True, dead_money_bailout_enabled=True,
            early_profit_lock_enabled=True,
        )),
        clients={"ADMIN": client},
        alerter=alerter,
        dry_run=True,
        autonomous_live=False,
        alert_cooldown=0.0,
        exec_cooldown=0.0,
        now_fn=lambda: 0.0,
    )
    pos = NormalizedPosition(ticker="KXETH15M-26DEC040000-00", side="yes",
                             count=10, entry_cents=50)
    for _ in range(5):
        asyncio.run(sentinel._execute_sell(
            "ADMIN", client, pos, _d(), spot=100.0, strike=99.0,
        ))
    assert alerter.calls == []  # zero Telegram spam


def test_live_executes_and_alerts_once(monkeypatch):
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "TRUE")
    alerter = _FakeAlerter()
    client = _FakeClient([_pos()])
    sentinel = QuartermasterSentinel(
        config_store=SimpleNamespace(get=lambda w: SimpleNamespace(enabled=True)),
        clients={"ADMIN": client},
        alerter=alerter,
        dry_run=False,
        autonomous_live=True,
        alert_cooldown=0.0,
        exec_cooldown=100.0,  # long cooldown -> only ONE execution
        now_fn=lambda: 0.0,
    )
    pos = NormalizedPosition(ticker="KXETH15M-26DEC040000-00", side="yes",
                             count=10, entry_cents=50)
    for _ in range(3):
        asyncio.run(sentinel._execute_sell(
            "ADMIN", client, pos, _d(), spot=100.0, strike=99.0,
        ))
    # The exec cooldown (100s) means only the FIRST call actually sells + alerts.
    assert len(client.sold) == 1
    assert len(alerter.calls) == 1


def test_persist_exit_writes_to_state_store(tmp_path):
    from btc_edge.quartermaster.stores import QuartermasterStateStore

    store = QuartermasterStateStore(str(tmp_path / "quartermaster.db"))
    sentinel = QuartermasterSentinel(
        config_store=SimpleNamespace(get=lambda w: SimpleNamespace(enabled=True)),
        clients={},
        dry_run=True,
        autonomous_live=False,
        now_fn=lambda: 0.0,
        state_store=store,
    )
    pos = NormalizedPosition(ticker="KXETH15M-26DEC040000-00", side="yes",
                             count=10, entry_cents=50)
    cid = "qm-sentinel:ADMIN:KXETH15M-26DEC040000-00:exit:0-1"
    sentinel._persist_exit("ADMIN", pos, _d(), sell_count=10, price=0.90,
                           filled_qty=10, status="executed", client_order_id=cid)
    # The order + settled position are persisted (real pulse numbers).
    order = store.get_order_by_client_id(cid)
    assert order is not None
    assert order.action == "sell"
    assert order.filled_qty == 10
    assert order.status == "executed"
    store.close()
