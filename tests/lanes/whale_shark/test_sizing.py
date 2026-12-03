"""Verification (c): wallet_risk_pct sizing respects fee-rounding on a ~$29 wallet."""
from __future__ import annotations

from btc_edge.execution.execution_guards import exact_taker_fee_cents
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig
from btc_edge.lanes.whale_shark.sizing import (
    SIZE_OK,
    SKIP_SIZE_OR_FEE_FLOOR,
    size_position,
)


def test_small_wallet_29_skips_cleanly():
    """$29 * 2% = $0.58; at 60c a contract -> C=0 -> SKIP, never a forced 1x."""
    cfg = WhaleSharkConfig(wallet_risk_pct=2.0)
    res = size_position(
        cfg, wallet_balance=29.0, contract_price=0.60, gross_edge_cents=5.0
    )
    assert res.status == SKIP_SIZE_OR_FEE_FLOOR
    assert res.contracts == 0
    assert res.reason == "contracts_below_one"
    assert not res.tradable


def test_fee_rounding_erodes_edge_skips():
    """C>=1 but the exact rounded fee eats the whole edge -> SKIP (no neg-EV trade)."""
    cfg = WhaleSharkConfig(wallet_risk_pct=5.0)
    # $100 * 5% = $5 -> at 50c, C=10. Gross edge tiny (0.1c/contract) vs the
    # quadratic taker fee at 50c (max adverse) -> net negative -> skip.
    res = size_position(
        cfg, wallet_balance=100.0, contract_price=0.50, gross_edge_cents=0.1
    )
    assert res.status == SKIP_SIZE_OR_FEE_FLOOR
    assert res.reason == "fee_rounding_erodes_edge"
    assert res.net_edge_cents <= 0.0


def test_healthy_trade_sizes_ok():
    cfg = WhaleSharkConfig(wallet_risk_pct=2.0)
    # $500 * 2% = $10 -> at 40c, C=25. A fat 8c/contract edge survives the fee.
    res = size_position(
        cfg, wallet_balance=500.0, contract_price=0.40, gross_edge_cents=8.0
    )
    assert res.status == SIZE_OK
    assert res.contracts == 25
    assert res.tradable
    assert res.net_edge_cents > 0.0


def test_wallet_risk_pct_clamped_to_ceiling():
    """A config asking for 9% risk is clamped to the 5% hard ceiling on load."""
    cfg = WhaleSharkConfig(wallet_risk_pct=9.0, max_wallet_risk_pct=5.0)
    assert cfg.wallet_risk_pct == 5.0
    res = size_position(
        cfg, wallet_balance=1000.0, contract_price=0.50, gross_edge_cents=10.0
    )
    # $1000 * 5% (clamped) = $50 -> at 50c, C=100 (not 180 from 9%).
    assert res.contracts == 100


def test_fee_matches_execution_guards_single_source_of_truth():
    """The lane's taker fee must equal execution_guards.exact_taker_fee_cents."""
    cfg = WhaleSharkConfig(wallet_risk_pct=2.0)
    res = size_position(
        cfg, wallet_balance=500.0, contract_price=0.40, gross_edge_cents=8.0
    )
    assert res.fee_cents == exact_taker_fee_cents(res.contracts, 0.40)


def test_maker_order_zero_fee_path():
    """A post-only maker at 0 fee keeps more edge than the equivalent taker."""
    cfg = WhaleSharkConfig(wallet_risk_pct=2.0, maker_fee_rate=0.0)
    res = size_position(
        cfg, wallet_balance=500.0, contract_price=0.40, gross_edge_cents=1.0,
        is_maker=True,
    )
    assert res.status == SIZE_OK
    assert res.fee_cents == 0
