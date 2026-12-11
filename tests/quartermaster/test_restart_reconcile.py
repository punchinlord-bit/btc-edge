"""Quartermaster restart recovery: open / *_EXITING positions are reconciled
against the live exchange on the first supervisor cycle after a restart."""

from __future__ import annotations

import asyncio
from typing import Any

from btc_edge.quartermaster.models import (
    OrderRecord,
    PositionRecord,
    QuartermasterState,
    WalletQuartermasterConfig,
)
from btc_edge.quartermaster.stores import QuartermasterConfigStore, QuartermasterStateStore
from btc_edge.quartermaster.supervisor import Quartermaster

TICK = "KXBTC15M-26DEC111445-45"


class _Kalshi:
    def __init__(self, positions: list[dict] | Exception, order_status: str = "resting") -> None:
        self.positions = positions
        self.order_status = order_status
        self.cancels: list[tuple[str, Any]] = []
        self.orders: list[dict] = []

    async def get_positions(self, limit: int = 200) -> dict:
        if isinstance(self.positions, Exception):
            raise self.positions
        return {"market_positions": self.positions}

    async def get_order(self, order_id: str) -> dict:
        return {"order": {"order_id": order_id, "status": self.order_status}}

    async def cancel_order(self, order_id: str, ticker: str | None = None) -> dict:
        self.cancels.append((order_id, ticker))
        return {"order": {"order_id": order_id, "status": "canceled"}}

    async def place_order(self, **kw: Any) -> dict:
        self.orders.append(kw)
        return {"order": {"order_id": f"o-{kw['client_order_id']}", "status": "executed",
                          "fill_count_fp": f"{kw['count']}.00"}}


async def _no_book(_t: str):
    return None


def _qm(tmp_path, kalshi) -> tuple[Quartermaster, QuartermasterStateStore]:
    cfg = QuartermasterConfigStore(tmp_path / "qm.db")
    cfg.upsert(WalletQuartermasterConfig(wallet_id="A", enabled=True))
    st = QuartermasterStateStore(tmp_path / "qm.db")
    qm = Quartermaster(config_store=cfg, state_store=st, kalshi_client=kalshi,
                       book_source=_no_book, poll_interval_sec=0.01)
    return qm, st


def _pos(state: QuartermasterState, qty: int = 5, sig: str = "s1") -> PositionRecord:
    return PositionRecord(signal_id=sig, wallet_id="A", ticker=TICK, side="yes",
                          state=state, requested_qty=qty, filled_qty=qty,
                          avg_entry_cents=40, filled_at_ms=1)


def _exit_record(qm: Quartermaster, pos: PositionRecord, status: str = "resting") -> str:
    cid = qm._client_order_id(pos.wallet_id, pos.signal_id, "exit")
    qm.state_store.record_order(OrderRecord(
        order_id="ex-1", client_order_id=cid, signal_id=pos.signal_id, wallet_id="A",
        ticker=TICK, side="yes", action="sell", requested_qty=pos.filled_qty,
        filled_qty=0, price_cents=90, status=status, created_at_ms=1,
    ))
    return cid


def test_interrupted_exit_cancels_stale_order_and_reowns_live_qty(tmp_path):
    k = _Kalshi([{"ticker": TICK, "position_fp": "3.00"}])
    qm, st = _qm(tmp_path, k)
    pos = st.upsert_position(_pos(QuartermasterState.PROFIT_EXITING, qty=5))
    cid = _exit_record(qm, pos)

    changed = asyncio.run(qm.reconcile_after_restart("A"))
    assert changed == 1
    assert k.cancels == [("ex-1", TICK)]
    got = st.get_position("A", "s1")
    assert got.state is QuartermasterState.ACTIVE_MANAGED  # exit rules run again
    assert got.filled_qty == 3                              # live truth
    assert st.get_order_by_client_id(cid).status == "canceled"
    # The next exit gets a FRESH client_order_id (the old one is terminal).
    assert qm._next_exit_cid(got) == f"{cid}:1"


def test_position_gone_on_exchange_is_settled(tmp_path):
    k = _Kalshi([])
    qm, st = _qm(tmp_path, k)
    st.upsert_position(_pos(QuartermasterState.BAILOUT_EXITING, qty=4))
    asyncio.run(qm.reconcile_after_restart("A"))
    got = st.get_position("A", "s1")
    assert got.state is QuartermasterState.SETTLED and got.filled_qty == 0


def test_never_claims_another_lanes_contracts(tmp_path):
    k = _Kalshi([{"ticker": TICK, "position_fp": "50.00"}])  # whale lane holds more
    qm, st = _qm(tmp_path, k)
    st.upsert_position(_pos(QuartermasterState.ACTIVE_MANAGED, qty=5))
    assert asyncio.run(qm.reconcile_after_restart("A")) == 0
    assert st.get_position("A", "s1").filled_qty == 5


def test_live_read_failure_changes_nothing_and_retries(tmp_path):
    k = _Kalshi(RuntimeError("HTTP 401"))
    qm, st = _qm(tmp_path, k)
    st.upsert_position(_pos(QuartermasterState.PROFIT_EXITING, qty=5))
    assert asyncio.run(qm.reconcile_after_restart("A")) == 0
    got = st.get_position("A", "s1")
    assert got.state is QuartermasterState.PROFIT_EXITING and got.filled_qty == 5
    assert "A" not in qm._reconciled_wallets  # retried on the next cycle


def test_supervise_runs_reconcile_once_on_first_cycle(tmp_path):
    k = _Kalshi([])
    qm, st = _qm(tmp_path, k)
    st.upsert_position(_pos(QuartermasterState.ACTIVE_MANAGED, qty=2))
    asyncio.run(qm.supervise_positions("A"))
    assert "A" in qm._reconciled_wallets
    assert st.get_position("A", "s1").state is QuartermasterState.SETTLED


def test_exit_cid_reused_for_unknown_state_retry(tmp_path):
    qm, st = _qm(tmp_path, _Kalshi([]))
    pos = st.upsert_position(_pos(QuartermasterState.PROFIT_EXITING))
    base = qm._client_order_id("A", "s1", "exit")
    assert qm._next_exit_cid(pos) == base          # first exit
    _exit_record(qm, pos, status="resting")
    assert qm._next_exit_cid(pos) == base          # idempotent retry of a live leg


def test_restart_mid_exit_partial_fill_keeps_entry_price_and_fresh_cid(tmp_path):
    """Exit order partly filled before the crash: live qty is the truth, the entry
    price is NEVER reset to 0, the terminal exit id is never reused."""
    k = _Kalshi([{"ticker": TICK, "position_fp": "2.00"}], order_status="canceled")
    qm, st = _qm(tmp_path, k)
    pos = st.upsert_position(_pos(QuartermasterState.PROFIT_EXITING, qty=5))
    cid = _exit_record(qm, pos)

    asyncio.run(qm.reconcile_after_restart("A"))
    got = st.get_position("A", "s1")
    assert got.state is QuartermasterState.ACTIVE_MANAGED
    assert got.filled_qty == 2
    assert got.avg_entry_cents == 40                      # never reverted to 0
    assert k.cancels == []                                # already terminal: no cancel
    assert st.get_order_by_client_id(cid).status == "canceled"
    nxt = qm._next_exit_cid(got)
    assert nxt != cid and nxt.startswith(cid)
