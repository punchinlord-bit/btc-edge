"""Ledger <-> state store <-> wallet reconciliation."""
from __future__ import annotations

from btc_edge.lanes.whale_shark.reconciliation import reconcile

from ._engine_helpers import BALANCE, Rig


async def test_open_position_reconciles_against_wallet(tmp_path):
    rig = Rig(tmp_path)
    await rig.go()
    rep = reconcile(ledger=rig.ledger, state_store=rig.state, start_balance_usd=BALANCE,
                    current_balance_usd=BALANCE - 20.58)  # 39 x 51c + 69c fee locked
    assert rep.ok, rep.problems
    assert rep.state_open_cost_cents == rep.ledger_open_cost_cents == 2058
    assert rep.wallet_delta_cents == 0
    rig.close()


async def test_settled_win_reconciles_to_the_cent(tmp_path):
    rig = Rig(tmp_path)
    await rig.go()
    rig.engine.settle_window("1", "yes", ticker="KXBTC15M-T1", now=1_700_000_900.0)
    rep = reconcile(ledger=rig.ledger, state_store=rig.state, start_balance_usd=BALANCE,
                    current_balance_usd=BALANCE + 18.42)
    assert rep.ok and rep.ledger_net_pnl_cents == rep.state_net_pnl_cents == 1842
    rig.close()


async def test_wallet_mismatch_is_detected(tmp_path):
    rig = Rig(tmp_path)
    await rig.go()
    rig.engine.settle_window("1", "yes", ticker="KXBTC15M-T1", now=1_700_000_900.0)
    rep = reconcile(ledger=rig.ledger, state_store=rig.state, start_balance_usd=BALANCE,
                    current_balance_usd=BALANCE + 10.00)
    assert not rep.ok and rep.wallet_delta_cents == -842
    assert any(p.startswith("wallet_delta") for p in rep.problems)
    assert reconcile(ledger=rig.ledger, state_store=rig.state, start_balance_usd=BALANCE,
                     current_balance_usd=BALANCE + 10.00, tolerance_cents=1000).ok
    rig.close()


async def test_ledger_state_divergence_is_detected(tmp_path):
    rig = Rig(tmp_path)
    await rig.go()
    rig.engine.settle_window("1", "yes", now=1_700_000_900.0)  # state closed, ledger NOT settled
    rep = reconcile(ledger=rig.ledger, state_store=rig.state)
    assert not rep.ok
    assert rep.ledger_vs_state_delta_cents == -1842 and rep.open_cost_delta_cents == 2058
    assert rep.wallet_delta_cents is None
    rig.close()
