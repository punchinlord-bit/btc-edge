"""Order engine failure modes: timeout, orphan recovery, partial fill, rejection, settlement."""
from __future__ import annotations

from btc_edge.execution.execution_guards import exact_taker_fee_cents
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig
from btc_edge.lanes.whale_shark.execution_adapter import LiveExecutionBlocked
from btc_edge.lanes.whale_shark.state_machine import OrderState

from ._engine_helpers import NOW, BoomEdge, Rig


async def _timeout(order):
    raise TimeoutError("kalshi timed out")


async def test_timeout_leaves_orphan_that_recovery_resolves_not_resubmits(tmp_path):
    rig = Rig(tmp_path)
    calls = {"n": 0}

    async def counting_timeout(order):
        calls["n"] += 1
        raise TimeoutError("kalshi timed out")

    rig.adapter.submit = counting_timeout  # type: ignore[method-assign]
    res = await rig.go()
    assert res["action"] == "submit_error" and res["backoff_sec"] == 1.0
    coid = res["idempotency_key"]
    assert rig.idem.get(coid)["status"] == "PENDING"
    assert rig.state.resume(coid).state is OrderState.ORDER_SUBMITTED
    # Backoff blocks an immediate retry, so the order is never re-sent.
    assert (await rig.go(now=NOW + 0.5))["reason"] == "api_rate_limit_backoff"
    assert calls["n"] == 1

    async def lookup(_coid):
        return None  # exchange has no such order

    rig.engine.order_lookup = lookup
    out = await rig.engine.recover_orphans(now=NOW + 500.0)
    assert out == [{"client_order_id": coid, "resolution": "failed"}]
    assert rig.idem.get(coid)["status"] == "FAILED"
    assert rig.state.resume(coid).state is OrderState.REJECTED
    assert calls["n"] == 1
    rig.close()


async def test_orphan_found_on_exchange_is_marked_submitted(tmp_path):
    async def lookup(_coid):
        return {"order_id": "ex-1", "filled_count": 3}

    rig = Rig(tmp_path, order_lookup=lookup)
    rig.adapter.submit = _timeout  # type: ignore[method-assign]
    coid = (await rig.go())["idempotency_key"]
    out = await rig.engine.recover_orphans(now=NOW + 500.0)
    assert out[0]["resolution"] == "submitted"
    row = rig.idem.get(coid)
    assert row["status"] == "SUBMITTED" and row["order_id"] == "ex-1"
    rig.close()


async def test_orphan_lookup_failure_stays_pending_and_never_resubmits(tmp_path):
    calls = {"n": 0}

    async def broken_lookup(_coid):
        raise ConnectionError("cannot reach exchange")

    rig = Rig(tmp_path, order_lookup=broken_lookup)

    async def counting_timeout(order):
        calls["n"] += 1
        raise TimeoutError

    rig.adapter.submit = counting_timeout  # type: ignore[method-assign]
    coid = (await rig.go())["idempotency_key"]
    out = await rig.engine.recover_orphans(now=NOW + 500.0)
    assert out == [{"client_order_id": coid, "resolution": "indeterminate"}]
    assert rig.idem.get(coid)["status"] == "PENDING"  # still unresolved, re-scanned next pass
    assert calls["n"] == 1 and "orphan_lookup_failed" in rig.events()
    rig.close()


async def test_orphan_without_lookup_halts_lane(tmp_path):
    rig = Rig(tmp_path)
    rig.adapter.submit = _timeout  # type: ignore[method-assign]
    await rig.go()
    out = await rig.engine.recover_orphans(now=NOW + 500.0)
    assert out[0]["resolution"] == "halted" and rig.breakers.is_halted
    rig.close()


async def test_repeated_api_failures_trip_halt(tmp_path):
    rig = Rig(tmp_path)
    rig.adapter.submit = _timeout  # type: ignore[method-assign]
    for i in range(5):
        await rig.go(i + 1, now=NOW + i * 1000)
    assert rig.breakers.is_halted
    rig.close()


async def test_partial_fill_is_recorded_with_partial_state(tmp_path):
    rig = Rig(tmp_path)

    async def partial(order):
        return {"mode": "paper", "is_paper": True, "status": "filled",
                "filled_contracts": 5, "fill_price_cents": 51, "fee_cents": 12}

    rig.adapter.submit = partial  # type: ignore[method-assign]
    res = await rig.go()
    rec = rig.state.resume(res["idempotency_key"])
    assert rec.filled_qty == 5 and rec.requested_qty > 5 and rec.fee_cents == 12
    states = [t["dst_state"] for t in rig.state.transitions_for(rec.client_order_id)]
    assert "PARTIAL_FILL" in states and states[-1] == "POSITION_OPEN"
    assert "partial_fill" in rig.events()
    rig.close()


async def test_rejections_are_terminal_and_audited(tmp_path):
    rig = Rig(tmp_path)

    async def unfilled(order):
        return {"mode": "paper", "is_paper": True, "status": "unfilled",
                "filled_contracts": 0, "fill_price_cents": 0, "fee_cents": 0}

    rig.adapter.submit = unfilled  # type: ignore[method-assign]
    res = await rig.go()
    assert res["action"] == "rejected" and res["reason"] == "unfilled"
    assert rig.state.resume(res["idempotency_key"]).state is OrderState.REJECTED

    async def blocked(order):
        raise LiveExecutionBlocked("nope")

    rig.adapter.submit = blocked  # type: ignore[method-assign]
    res2 = await rig.go(2)
    assert res2["reason"] == "live_blocked"
    assert rig.idem.get(res2["idempotency_key"])["status"] == "FAILED"
    rig.close()


async def test_unhandled_engine_exception_halts_and_stays_halted(tmp_path):
    rig = Rig(tmp_path, edge=BoomEdge())
    res = await rig.go()
    assert res["action"] == "halted" and rig.breakers.is_halted
    again = await rig.go(2)
    assert again["action"] == "blocked" and again["reason"] == "lane_halted"
    assert "engine_exception" in rig.events()
    rig.close()


async def test_settlement_closes_position_releases_guard_and_feeds_drawdown(tmp_path):
    rig = Rig(tmp_path)
    res = await rig.go()
    qty = res["filled_contracts"]
    closed = rig.engine.settle_window("1", "yes", ticker="KXBTC15M-T1", now=NOW + 900)
    fee = exact_taker_fee_cents(qty, 0.51)
    assert closed[0]["won"] and closed[0]["pnl_cents"] == qty * 100 - qty * 51 - fee
    assert rig.state.resume(res["idempotency_key"]).state is OrderState.CLOSED
    assert rig.ledger.paper_stats()["wins"] == 1
    assert rig.guards.snapshot()["realized_pnl"] > 0
    # Slot released -> the next window may trade again.
    assert (await rig.go(2, now=NOW + 901))["action"] == "submitted"
    rig.close()


async def test_losing_settlement_triggers_daily_drawdown_kill_switch(tmp_path):
    cfg = WhaleSharkConfig(daily_max_loss_pct=0.01, wallet_risk_pct=5.0, max_open_exposure_pct=50.0)
    rig = Rig(tmp_path, config=cfg)
    await rig.go()
    rig.engine.settle_window("1", "no", ticker="KXBTC15M-T1", now=NOW + 900)
    res = await rig.go(2, now=NOW + 901)
    assert res["action"] == "blocked" and res["reason"] == "daily_drawdown_kill_switch"
    rig.close()
