"""PARTNER-lane override tests: 1-contract minimum + slippage-cap bypass.

Proves the PARTNER lane (and ONLY the PARTNER lane) forces a 1-contract minimum
when the percentage allocation rounds to zero (while his spendable cash can still
cover 1 contract + exact rounded taker fee) and bypasses the slippage cap up to
99c. ADMIN / SHIPMATE keep their existing guards — asserted separately via the
existing ``test_audit_safety_regressions`` slippage / min-bet tests.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from btc_edge.kings_picks import partner_executor as pe
from btc_edge.kings_picks.partner_executor import PartnerExecutor
from btc_edge.kings_picks.partner_state import PartnerStateStore
from btc_edge.kings_picks.signal_parser import KingsSignal


def _signal(cap: float = 0.80) -> KingsSignal:
    return KingsSignal(ticker="KXBTC15M-TEST", side="yes", max_entry_price=cap)


class _CashClient:
    """Minimal double: verified liquid cash + a recording submit path."""

    def __init__(self, cash: float) -> None:
        self.cash = float(cash)
        self.orders: list[dict] = []

    async def get_verified_liquid_cash(self) -> float:
        return self.cash

    async def submit_guaranteed_order(self, **kwargs):
        self.orders.append(dict(kwargs))
        count = int(kwargs.get("count") or 0)
        return {"order": {"order_id": "oid", "filled_count": count}}


def _executor(cash: float, tmp_path: Path) -> tuple[PartnerExecutor, _CashClient]:
    client = _CashClient(cash)
    executor = PartnerExecutor(client=client)
    executor._state_store = PartnerStateStore(tmp_path / "partner.json")
    return executor, client


def _bypass_ticker_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pe, "try_acquire_ticker_lock", lambda *a, **k: "owner")
    monkeypatch.setattr(pe, "release_ticker_lock", lambda *a, **k: True)


def test_partner_forces_one_contract_when_alloc_rounds_to_zero(tmp_path):
    # $4.18 spendable * 5% alloc = $0.209 -> 0 contracts at 80c; override to 1.
    executor, _ = _executor(4.18, tmp_path)
    plan = asyncio.run(
        executor.plan_dunecalls_signal(_signal(0.80), "T", 0.80, "STANDARD", alloc_pct=0.05)
    )
    assert plan["status"] == "planned"
    assert plan["contracts"] == 1
    assert plan["wager_usd"] == 0.80


def test_partner_still_skips_when_cannot_afford_one_contract_plus_fee(tmp_path):
    # 80c contract + 2c rounded fee = $0.82 minimum; $0.50 cannot cover it.
    executor, _ = _executor(0.50, tmp_path)
    plan = asyncio.run(
        executor.plan_dunecalls_signal(_signal(0.80), "T", 0.80, "STANDARD", alloc_pct=0.05)
    )
    assert plan["status"] == "skipped"
    assert plan["reason"] == "Insufficient balance for minimum bet"


def test_partner_bypasses_slippage_cap_to_99c(tmp_path, monkeypatch):
    _bypass_ticker_lock(monkeypatch)
    executor, client = _executor(4.18, tmp_path)
    res = asyncio.run(
        executor.execute_dunecalls_signal(_signal(0.80), "T", 0.80, "STANDARD", alloc_pct=0.05)
    )
    assert res["status"] == "filled"
    assert client.orders, "expected a submit_guaranteed_order call"
    order = client.orders[0]
    # Slippage cap bypassed: hard ceiling 99c and chase range up to 99c.
    assert order["hard_max_price_cents"] == 99
    assert order["max_slippage_cents"] == 99 - 80  # 19c of chase room, not 6c
    assert order["count"] == 1
