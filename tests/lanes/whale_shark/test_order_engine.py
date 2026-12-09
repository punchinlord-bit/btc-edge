"""Order engine: idempotency, state machine, breakers and EV gating."""
from __future__ import annotations

from btc_edge.execution.execution_guards import exact_taker_fee_cents
from btc_edge.lanes.whale_shark.state_machine import OrderState

from ._engine_helpers import FakeFeeds, Rig, StubEdge, pending_anchor


async def test_happy_path_paper_fill_persists_state_ledger_and_audit(tmp_path):
    rig = Rig(tmp_path)
    res = await rig.go()
    assert res["action"] == "submitted" and res["submitted"]
    coid = res["idempotency_key"]
    rec = rig.state.resume(coid)
    assert rec is not None and rec.state is OrderState.POSITION_OPEN
    assert rec.filled_qty == res["filled_contracts"]
    assert rec.fee_cents == exact_taker_fee_cents(rec.filled_qty, 0.51)
    log = [t["dst_state"] for t in rig.state.transitions_for(coid)]
    assert log == ["IDLE", "SIGNAL_VALIDATED", "RISK_APPROVED", "ORDER_SUBMITTED",
                   "FILLED", "POSITION_OPEN"]
    assert rig.ledger.paper_stats()["n"] == 1 and rig.ledger.live_stats()["n"] == 0
    receipt = rig.audit.for_key(coid)[-1]
    assert receipt["event"] == "filled" and receipt["fill_price_cents"] == 51
    assert receipt["raw_input_hash"] and receipt["scan_scores"]["side"] == "yes"
    assert receipt["slippage_cents"] == 1.0 and receipt["ev_net_cents"] > 0
    rig.close()


async def test_duplicate_decision_is_suppressed_after_guard_state_is_lost(tmp_path):
    """A restart wipes the in-memory guards; the durable claim must still stop a re-fire."""
    rig = Rig(tmp_path)
    first = await rig.go()
    rig.guards.drawdown.close("kalshi", "BTC")  # simulate a fresh process
    second = await rig.go()
    assert second["action"] == "duplicate" and not second["submitted"]
    assert second["idempotency_key"] == first["idempotency_key"]
    assert rig.ledger.paper_stats()["n"] == 1  # exactly one economic fill
    assert "duplicate_suppressed" in rig.events()
    rig.close()


async def test_per_window_position_cap_blocks_second_order(tmp_path):
    rig = Rig(tmp_path)
    await rig.go(1)
    res = await rig.go(2)  # same asset/day while the first is still open
    assert res["action"] == "blocked" and res["reason"] == "max_positions_per_window"
    rig.close()


async def test_stale_feed_blocks_and_places_nothing(tmp_path):
    rig = Rig(tmp_path, feeds=FakeFeeds(False))
    res = await rig.go()
    assert res["action"] == "blocked" and res["reason"] == "stale_feed_timeout"
    assert rig.ledger.paper_stats()["n"] == 0
    assert rig.audit.read_all()[-1]["gate_reasons"] == ["stale_feed_timeout"]
    rig.close()


async def test_unverified_strike_anchor_blocks(tmp_path):
    rig = Rig(tmp_path)
    for anchor in (None, pending_anchor()):
        res = await rig.go(anchor=anchor)
        assert res["reason"] == "strike_anchor_unverified"
    assert rig.ledger.paper_stats()["n"] == 0
    rig.close()


async def test_fee_and_slippage_gate_skips_negative_ev(tmp_path):
    rig = Rig(tmp_path)
    # 1c gross edge - 1c taker slippage = 0 -> the exact fee makes net EV negative.
    res = await rig.go(gross=1.0)
    assert res["action"] == "size_skip" and res["reason"] == "fee_rounding_erodes_edge"
    assert rig.ledger.paper_stats()["n"] == 0
    rig.close()


async def test_ev_floor_gate(tmp_path):
    rig = Rig(tmp_path, min_net_edge_cents=50.0)
    res = await rig.go(gross=10.0)
    assert res["action"] == "ev_gate" and res["reason"] == "ev_below_floor"
    rig.close()


async def test_abstain_is_audited_without_claim(tmp_path):
    rig = Rig(tmp_path, edge=StubEdge(side=None))
    assert (await rig.go())["action"] == "abstain"
    assert rig.events() == ["abstain"]
    rig.close()


async def test_no_side_prices_in_no_contract_terms(tmp_path):
    rig = Rig(tmp_path, edge=StubEdge(side="no"))
    res = await rig.go(mid=0.60)  # YES mid 60c -> NO costs 40c, taker lifts to 41c
    assert res["submitted"] and res["fill_price_cents"] == 41
    rig.close()
