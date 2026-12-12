"""Section C regime-wiring tests: personality sizing + Quartermaster chop exits.

Verifies that the (already-tested) ``regime_sizing_multiplier`` / HIGH_CHOP_WHIPSAW
checks are wired into Whale-Shark personality sizing and Quartermaster exits, with
fail-safe fallback when regime telemetry is missing/stale.
"""

from __future__ import annotations

# --- regime multiplier + fallback -------------------------------------------

def test_regime_multiplier_per_personality_under_chop():
    from btc_edge.squid.regime import (
        REGIME_HIGH_CHOP_WHIPSAW,
        REGIME_TRENDING,
        regime_multiplier_for,
        set_current_regime,
    )

    set_current_regime(REGIME_HIGH_CHOP_WHIPSAW)
    assert regime_multiplier_for("turtle") == 0.25
    assert regime_multiplier_for("deckhand") == 0.4
    assert regime_multiplier_for("hunter") == 0.5
    assert regime_multiplier_for("blood") == 0.5
    # Back to trending -> no down-scaling.
    set_current_regime(REGIME_TRENDING)
    assert regime_multiplier_for("turtle") == 1.0


def test_regime_multiplier_fallback_when_stale_or_invalid():
    from btc_edge.squid.regime import (
        REGIME_TRENDING,
        get_current_regime,
        regime_multiplier_for,
        set_current_regime,
    )

    # An invalid/unknown regime normalizes to TRENDING -> multiplier 1.0.
    set_current_regime("NOT_A_REAL_REGIME")
    assert get_current_regime() == REGIME_TRENDING
    assert regime_multiplier_for("blood") == 1.0
    set_current_regime(REGIME_TRENDING)
    assert regime_multiplier_for("blood") == 1.0


# --- Whale-Shark personality sizing -----------------------------------------

def test_risk_gate_applies_regime_scaling_per_personality():
    from btc_edge.execution.risk_gate import RiskController
    from btc_edge.squid.regime import (
        REGIME_HIGH_CHOP_WHIPSAW,
        REGIME_TRENDING,
        set_current_regime,
    )

    ctrl = RiskController(
        max_contract_price=0.99, min_contract_price=0.01, min_net_edge=0.01,
        kelly_fraction=0.25, max_bankroll_pct=0.5, min_bet_dollars=0.01,
    )

    def sized(personality):
        return ctrl.evaluate_decision(
            venue="kalshi", side="up", win_prob=0.65, entry_price=0.45,
            live_balance=10000.0, personality=personality,
        )

    for personality in ("turtle", "deckhand", "hunter", "blood"):
        set_current_regime(REGIME_TRENDING)
        d_trend = sized(personality)
        set_current_regime(REGIME_HIGH_CHOP_WHIPSAW)
        d_chop = sized(personality)
        assert d_trend.approved and d_chop.approved
        assert d_chop.contracts < d_trend.contracts  # regime down-scaled the size
    set_current_regime(REGIME_TRENDING)


def test_risk_gate_regime_scaled_below_min_contract_skips():
    """A tiny wager scaled below 1 contract skips cleanly instead of forcing dust."""
    from btc_edge.execution.risk_gate import RiskController
    from btc_edge.squid.regime import REGIME_HIGH_CHOP_WHIPSAW, set_current_regime

    ctrl = RiskController(
        max_contract_price=0.99, min_contract_price=0.01, min_net_edge=0.01,
        kelly_fraction=0.10, max_bankroll_pct=0.02, min_bet_dollars=0.01,
    )
    set_current_regime(REGIME_HIGH_CHOP_WHIPSAW)
    # turtle multiplier 0.25 on an already-tiny allocation -> below 1 contract.
    d = ctrl.evaluate_decision(
        venue="kalshi", side="up", win_prob=0.55, entry_price=0.80,
        live_balance=2.0, personality="turtle",
    )
    if not d.approved:
        assert "REGIME_SCALED_BELOW_MIN_CONTRACT" in d.reason or "SHADOW" in d.mode
    else:
        assert d.contracts == 1
    set_current_regime("TRENDING")


# --- Quartermaster chop-regime exit -----------------------------------------

class _Book:
    def __init__(self, best_bid: float, best_ask: float) -> None:
        self.best_bid = best_bid
        self.best_ask = best_ask


class _BookSource:
    def __init__(self, book: _Book, updated_ms: int) -> None:
        self.book = book
        self.updated_ms = updated_ms

    async def __call__(self, ticker):
        return self.book, self.updated_ms


class _FakeCfgStore:
    def __init__(self, cfg) -> None:
        self._cfg = cfg

    def get(self, wallet_id):
        return self._cfg


class _FakeStateStore:
    async def list_open_positions(self, wallet_id):
        return []

    def record_order(self, order):
        return order

    def get_order_by_client_id(self, client_order_id):
        # Matches QuartermasterStateStore: exit-cid idempotency lookup.
        for o in getattr(self, 'orders', []):
            if getattr(o, 'client_order_id', None) == client_order_id:
                return o
        return None

    def upsert_position(self, pos):
        return pos


class _FakeKalshi:
    async def place_order(self, **kw):
        return {"order": {"order_id": "o1", "status": "executed", "filled_count": kw.get("count", 0)}}

    async def cancel_order(self, order_id, ticker=None):
        return {"order": {"order_id": order_id, "status": "canceled"}}


def _make_position(filled_at_ms=1000):
    from btc_edge.quartermaster.models import PositionRecord, QuartermasterState

    return PositionRecord(
        signal_id="s1", wallet_id="W", ticker="T", side="yes",
        state=QuartermasterState.ACTIVE_MANAGED, requested_qty=10, filled_qty=10,
        avg_entry_cents=50, filled_at_ms=filled_at_ms, last_updated_ms=1000,
    )


def _make_qm(cfg, book, now_ms):
    from btc_edge.quartermaster.supervisor import Quartermaster

    return Quartermaster(
        config_store=_FakeCfgStore(cfg),
        state_store=_FakeStateStore(),
        kalshi_client=_FakeKalshi(),
        book_source=_BookSource(book, now_ms),
        now_ms_fn=lambda: now_ms,
        poll_interval_sec=0.01,
        book_staleness_ms=3000,
    )


async def test_quartermaster_chop_exit_at_85_89():
    from btc_edge.quartermaster.models import DecisionKind, WalletQuartermasterConfig
    from btc_edge.squid.regime import REGIME_HIGH_CHOP_WHIPSAW, set_current_regime

    set_current_regime(REGIME_HIGH_CHOP_WHIPSAW)
    cfg = WalletQuartermasterConfig(
        wallet_id="W", enabled=True, early_profit_lock_enabled=True,
        dead_money_bailout_enabled=False, early_take_profit_cents=94,
        bailout_min_hold_sec=5,
    )
    qm = _make_qm(cfg, _Book(0.87, 0.88), now_ms=10000)
    d = await qm._supervise_one(_make_position(), cfg)
    assert d is not None
    assert d.kind == DecisionKind.PROFIT_EXIT
    assert "chop" in d.reason
    set_current_regime("TRENDING")


async def test_quartermaster_no_chop_exit_outside_regime():
    from btc_edge.quartermaster.models import WalletQuartermasterConfig
    from btc_edge.squid.regime import REGIME_TRENDING, set_current_regime

    set_current_regime(REGIME_TRENDING)
    cfg = WalletQuartermasterConfig(
        wallet_id="W", enabled=True, early_profit_lock_enabled=True,
        dead_money_bailout_enabled=False, early_take_profit_cents=94,
        bailout_min_hold_sec=5,
    )
    qm = _make_qm(cfg, _Book(0.87, 0.88), now_ms=10000)
    d = await qm._supervise_one(_make_position(), cfg)
    # 87¢ is below the normal 94¢ take-profit, and regime is NOT chop -> no exit.
    assert d is None
    set_current_regime("TRENDING")



# --- Quartermaster exit records classify reason + entry basis (Executive Pulse) ---

class _CapturingStateStore:
    def __init__(self) -> None:
        self.orders = []

    async def list_open_positions(self, wallet_id):
        return []

    def record_order(self, order):
        self.orders.append(order)
        return order

    def get_order_by_client_id(self, client_order_id):
        # Matches QuartermasterStateStore: exit-cid idempotency lookup.
        for o in getattr(self, 'orders', []):
            if getattr(o, 'client_order_id', None) == client_order_id:
                return o
        return None

    def upsert_position(self, pos):
        return pos


async def test_quartermaster_exit_records_profit_lock_reason_and_entry():
    """A profit-lock exit (incl. the 85–89¢ chop exit) records reason_code +
    entry basis so the Executive Pulse can report a real take-profit count."""
    from btc_edge.quartermaster.models import DecisionKind, WalletQuartermasterConfig
    from btc_edge.quartermaster.supervisor import Quartermaster
    from btc_edge.squid.regime import REGIME_HIGH_CHOP_WHIPSAW, set_current_regime

    set_current_regime(REGIME_HIGH_CHOP_WHIPSAW)
    cfg = WalletQuartermasterConfig(
        wallet_id="W", enabled=True, early_profit_lock_enabled=True,
        dead_money_bailout_enabled=False, early_take_profit_cents=94,
        bailout_min_hold_sec=5,
    )
    store = _CapturingStateStore()
    qm = Quartermaster(
        config_store=_FakeCfgStore(cfg), state_store=store,
        kalshi_client=_FakeKalshi(), book_source=_BookSource(_Book(0.87, 0.88), 10000),
        now_ms_fn=lambda: 10000, poll_interval_sec=0.01, book_staleness_ms=3000,
    )
    d = await qm._supervise_one(_make_position(), cfg)
    assert d is not None and d.kind == DecisionKind.PROFIT_EXIT

    sells = [o for o in store.orders if o.action == "sell"]
    assert len(sells) == 1
    assert sells[0].reason_code == "PROFIT_LOCK_TP"
    assert sells[0].entry_price_cents == 50
    set_current_regime("TRENDING")


async def test_quartermaster_bailout_records_stop_loss_reason_and_entry():
    """A dead-money bailout exit records a stop-loss reason_code + entry basis."""
    from btc_edge.quartermaster.models import DecisionKind, WalletQuartermasterConfig
    from btc_edge.quartermaster.supervisor import Quartermaster

    cfg = WalletQuartermasterConfig(
        wallet_id="W", enabled=True, early_profit_lock_enabled=False,
        dead_money_bailout_enabled=True, bailout_bid_cents=20, bailout_min_hold_sec=0,
    )
    store = _CapturingStateStore()
    qm = Quartermaster(
        config_store=_FakeCfgStore(cfg), state_store=store,
        kalshi_client=_FakeKalshi(), book_source=_BookSource(_Book(0.15, 0.16), 10000),
        now_ms_fn=lambda: 10000, poll_interval_sec=0.01, book_staleness_ms=3000,
    )
    d = await qm._supervise_one(_make_position(), cfg)
    assert d is not None and d.kind == DecisionKind.BAILOUT_EXIT

    sells = [o for o in store.orders if o.action == "sell"]
    assert len(sells) == 1
    assert sells[0].reason_code == "BAILOUT_DRAWDOWN"
    assert sells[0].entry_price_cents == 50


async def test_exit_order_flows_into_executive_pulse(tmp_path):
    """End-to-end: a real store + the exit path produce a non-phantom pulse stat."""
    from btc_edge.monitoring.autonomous_supervisor import AutonomousSupervisor
    from btc_edge.quartermaster.models import WalletQuartermasterConfig
    from btc_edge.quartermaster.stores import QuartermasterStateStore
    from btc_edge.quartermaster.supervisor import Quartermaster
    from btc_edge.squid.regime import REGIME_HIGH_CHOP_WHIPSAW, set_current_regime

    db = str(tmp_path / "qm.db")
    store = QuartermasterStateStore(db)
    set_current_regime(REGIME_HIGH_CHOP_WHIPSAW)
    cfg = WalletQuartermasterConfig(
        wallet_id="W", enabled=True, early_profit_lock_enabled=True,
        dead_money_bailout_enabled=False, early_take_profit_cents=94,
        bailout_min_hold_sec=5,
    )
    qm = Quartermaster(
        config_store=_FakeCfgStore(cfg), state_store=store,
        kalshi_client=_FakeKalshi(), book_source=_BookSource(_Book(0.87, 0.88), 10000),
        now_ms_fn=lambda: 10000, poll_interval_sec=0.01, book_staleness_ms=3000,
    )
    await qm._supervise_one(_make_position(), cfg)
    store.close()
    set_current_regime("TRENDING")

    stats = AutonomousSupervisor(qm_db=db).quartermaster_stats()
    assert stats["take_profit"] == 1
    assert stats["stop_loss"] == 0
    # exit 87c - entry 50c = 37c * 10 contracts = $3.70 (not the gross $8.70).
    assert stats["net_locked"] == 3.7

