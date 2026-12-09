"""Deterministic order-lifecycle state machine + crash-safe store."""
from __future__ import annotations

import itertools

import pytest

from btc_edge.lanes.whale_shark.state_machine import (
    TERMINAL_STATES,
    IllegalTransitionError,
    OrderState,
    OrderStateMachine,
    PositionRecord,
    PositionStateStore,
    can_transition,
)


def _rec(coid: str = "c1") -> PositionRecord:
    return PositionRecord(client_order_id=coid, window_id="W1", asset="BTC", side="yes",
                          requested_qty=10, created_at=1.0, updated_at=1.0)


def test_happy_path_full_lifecycle():
    sm = OrderStateMachine(_rec())
    for dst in (OrderState.SIGNAL_VALIDATED, OrderState.RISK_APPROVED, OrderState.ORDER_SUBMITTED,
                OrderState.PARTIAL_FILL, OrderState.PARTIAL_FILL, OrderState.FILLED,
                OrderState.POSITION_OPEN, OrderState.EXIT_PENDING, OrderState.CLOSED,
                OrderState.RECONCILED):
        sm.transition(dst, now=2.0)
    assert sm.state is OrderState.RECONCILED and sm.record.is_terminal


def test_illegal_transitions_raise_and_leave_state_untouched():
    sm = OrderStateMachine(_rec())
    with pytest.raises(IllegalTransitionError):
        sm.transition(OrderState.FILLED)  # cannot skip straight from IDLE
    assert sm.state is OrderState.IDLE
    sm.transition(OrderState.REJECTED)
    with pytest.raises(IllegalTransitionError):
        sm.transition(OrderState.SIGNAL_VALIDATED)


def test_terminal_states_other_than_closed_have_no_exits():
    for src, dst in itertools.product(TERMINAL_STATES, OrderState):
        if src is OrderState.CLOSED and dst is OrderState.RECONCILED:
            assert can_transition(src, dst)
        else:
            assert not can_transition(src, dst)


def test_unknown_field_is_rejected_atomically():
    sm = OrderStateMachine(_rec())
    with pytest.raises(AttributeError):
        sm.transition(OrderState.SIGNAL_VALIDATED, bogus=1)
    assert sm.state is OrderState.IDLE


def test_store_resume_after_restart_and_transition_log(tmp_path):
    path = tmp_path / "state.db"
    store = PositionStateStore(path)
    rec = _rec()
    store.upsert(rec)
    sm = OrderStateMachine(rec)
    src = sm.state
    sm.transition(OrderState.SIGNAL_VALIDATED, now=2.0)
    store.upsert(sm.record, src_state=src)
    store.close()

    reopened = PositionStateStore(path)
    resumed = reopened.resume("c1")
    assert resumed is not None and resumed.state is OrderState.SIGNAL_VALIDATED
    assert reopened.resume("nope") is None
    log = reopened.transitions_for("c1")
    assert [t["dst_state"] for t in log] == ["IDLE", "SIGNAL_VALIDATED"]
    reopened.close()


def test_window_and_open_position_queries(tmp_path):
    store = PositionStateStore(tmp_path / "state.db")
    a, b = _rec("a"), _rec("b")
    b.state = OrderState.POSITION_OPEN
    done = _rec("c")
    done.state = OrderState.CLOSED
    for r in (a, b, done):
        store.upsert(r)
    assert {r.client_order_id for r in store.non_terminal_in_window("W1")} == {"a", "b"}
    assert [r.client_order_id for r in store.open_positions()] == ["b"]
    stale = store.stale_in_states((OrderState.IDLE,), 10.0, now=100.0)
    assert [r.client_order_id for r in stale] == ["a"]
    store.close()
