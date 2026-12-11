"""Whale Shark wallet-% position sizer with exact fee-rounding + small-wallet guard.

``dollar_risk = wallet_balance * wallet_risk_pct`` -> integer contract count
``C = floor(dollar_risk / contract_price)``. The quadratic Kalshi taker fee is
computed with the SAME ``exact_taker_fee_cents`` the live order path uses. If
``C < 1`` or the fee/rounding consumes more than the expected edge, the trade is
SKIPPED cleanly (``SKIP_SIZE_OR_FEE_FLOOR``) — never forced into a 1-contract
negative-EV position.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from btc_edge.execution.execution_guards import exact_taker_fee_cents
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig

# Sizing outcomes.
SIZE_OK = "SIZE_OK"
SKIP_SIZE_OR_FEE_FLOOR = "SKIP_SIZE_OR_FEE_FLOOR"


@dataclass(slots=True)
class SizingResult:
    """Outcome of a sizing attempt (deterministic, no side effects)."""

    status: str
    contracts: int = 0
    dollar_risk: float = 0.0
    order_cost_usd: float = 0.0
    fee_cents: int = 0
    gross_edge_cents: float = 0.0
    net_edge_cents: float = 0.0
    reason: str = ""
    #: Risk % actually applied after the conviction multiplier + hard-cap clamp.
    effective_risk_pct: float = 0.0

    @property
    def tradable(self) -> bool:
        return self.status == SIZE_OK and self.contracts >= 1


def size_position(
    config: WhaleSharkConfig,
    *,
    wallet_balance: float,
    contract_price: float,
    gross_edge_cents: float,
    is_maker: bool = False,
    risk_multiplier: float = 1.0,
) -> SizingResult:
    """Compute an integer contract count honoring % risk, fees and the edge floor.

    ``contract_price`` is in dollars (0..1). ``gross_edge_cents`` is the expected
    pre-fee edge PER CONTRACT in cents (model fair value minus price). A maker
    order pays ``maker_fee_rate`` (``0`` for post-only); a taker pays the exact
    quadratic fee. The trade is skipped unless the NET edge (after the total fee
    spread back to per-contract) stays positive.

    ``risk_multiplier`` (the conviction-tier multiplier) scales ``wallet_risk_pct``
    and the product is ALWAYS clamped to ``max_wallet_risk_pct`` — a PLATINUM
    call can never exceed the lane's hard ceiling. ``1.0`` is the legacy path.
    """
    balance = float(wallet_balance)
    price = float(contract_price)
    if balance <= 0.0 or not (0.0 < price < 1.0):
        return SizingResult(
            status=SKIP_SIZE_OR_FEE_FLOOR,
            reason="invalid_balance_or_price",
            gross_edge_cents=float(gross_edge_cents),
        )

    try:
        mult = max(0.0, float(risk_multiplier))
    except (TypeError, ValueError):
        mult = 1.0
    risk_pct = min(config.wallet_risk_pct * mult, config.max_wallet_risk_pct)
    dollar_risk = balance * (risk_pct / 100.0)
    contracts = int(math.floor(dollar_risk / price))

    if contracts < 1:
        # Small-wallet guard: the % risk can't afford even one contract.
        return SizingResult(
            status=SKIP_SIZE_OR_FEE_FLOOR,
            contracts=0,
            dollar_risk=dollar_risk,
            gross_edge_cents=float(gross_edge_cents),
            reason="contracts_below_one",
            effective_risk_pct=risk_pct,
        )

    # Exact fee for the whole position (cents).
    if is_maker:
        fee_cents = int(math.ceil(config.maker_fee_rate * contracts * price * (1.0 - price) * 100.0))
    else:
        fee_cents = exact_taker_fee_cents(contracts, price)

    # Expected gross edge for the whole position, then subtract the real fee.
    total_gross_edge = float(gross_edge_cents) * contracts
    net_edge = total_gross_edge - fee_cents
    order_cost_usd = contracts * price + fee_cents / 100.0

    if net_edge <= 0.0:
        # Fee-rounding floor: fees/rounding eat the whole edge -> skip cleanly.
        return SizingResult(
            status=SKIP_SIZE_OR_FEE_FLOOR,
            contracts=contracts,
            dollar_risk=dollar_risk,
            order_cost_usd=order_cost_usd,
            fee_cents=fee_cents,
            gross_edge_cents=float(gross_edge_cents),
            net_edge_cents=net_edge,
            reason="fee_rounding_erodes_edge",
            effective_risk_pct=risk_pct,
        )

    return SizingResult(
        status=SIZE_OK,
        contracts=contracts,
        dollar_risk=dollar_risk,
        order_cost_usd=order_cost_usd,
        fee_cents=fee_cents,
        gross_edge_cents=float(gross_edge_cents),
        net_edge_cents=net_edge,
        effective_risk_pct=risk_pct,
    )


__all__ = [
    "SIZE_OK",
    "SKIP_SIZE_OR_FEE_FLOOR",
    "SizingResult",
    "size_position",
]
