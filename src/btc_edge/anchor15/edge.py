"""Net expected edge after modeled Kalshi fees + spread/slippage.

A signal is only "actionable" when the *post-fee* net edge clears a floor — never
on raw ``P(up) - price``. Kalshi's taker fee is QUADRATIC in price:
``fee = 0.07 * P * (1 - P)`` dollars per contract, rounded UP to the cent. This
means a 10c or 90c contract pays ~0.7c in fees while a 50c contract pays the
maximum ~1.75c — so cheap extremes and the 50c midpoint each reflect their TRUE
post-fee edge rather than a flat 7% of price.
"""

from __future__ import annotations

import math

#: Kalshi taker fee rate (``0.07``).
DEFAULT_TAKER_FEE_RATE = 0.07
#: Modeled spread/slippage in cents per contract.
DEFAULT_SLIPPAGE_CENTS = 1


def kalshi_taker_fee(price: float, *, fee_rate: float = DEFAULT_TAKER_FEE_RATE) -> float:
    """Kalshi's quadratic taker fee in DOLLARS per contract: ``0.07 * P * (1 - P)``.

    Rounded UP to the nearest cent (matching ``execution_guards.exact_taker_fee_cents``)
    so a 1-contract order never underpays. Returns ``0.0`` for a price outside (0, 1).
    """
    if not math.isfinite(float(price)):
        return 0.0
    p = max(0.0, min(1.0, float(price)))
    raw_cents = float(fee_rate) * p * (1.0 - p) * 100.0
    cents = max(1 if raw_cents > 0 else 0, int(math.ceil(raw_cents - 1e-9)))
    return cents / 100.0


def net_edge_after_fees(
    p_up: float,
    entry_price: float,
    *,
    fee_rate: float = DEFAULT_TAKER_FEE_RATE,
    slippage_cents: int = DEFAULT_SLIPPAGE_CENTS,
) -> float:
    """Return the fractional net expected edge for a YES buy, after fees + slippage.

    ``p_up`` is the model's P(up) in ``[0, 1]``; ``entry_price`` is the buy price in
    dollars (``0..1``). The result is *fractional* edge: ``+0.05`` means +5% expected
    return over the all-in cost. A negative value means the trade is -EV after costs.

    ``effective_cost = price + quadratic_taker_fee + slippage`` (all-in dollars to
    buy one contract that pays ``$1`` if it settles YES). ``net edge = P(up) - cost``
    expressed as a fraction of the all-in cost.
    """
    if not math.isfinite(float(p_up)) or not math.isfinite(float(entry_price)):
        return -1.0
    p = float(p_up)
    price = max(0.0, min(0.99, float(entry_price)))
    fee = kalshi_taker_fee(price, fee_rate=fee_rate)
    slippage = float(slippage_cents) / 100.0
    effective_cost = price + fee + slippage
    if effective_cost <= 0.0:
        return -1.0
    # Expected profit = P(up)*$1 payout - all-in cost; fractional edge = profit / cost.
    return (p - effective_cost) / effective_cost


def is_actionable(
    p_up: float,
    entry_price: float,
    *,
    min_edge: float = 0.01,
    fee_rate: float = DEFAULT_TAKER_FEE_RATE,
    slippage_cents: int = DEFAULT_SLIPPAGE_CENTS,
) -> bool:
    """True when the post-fee net edge clears ``min_edge``."""
    return net_edge_after_fees(
        p_up, entry_price, fee_rate=fee_rate, slippage_cents=slippage_cents
    ) >= float(min_edge)


__all__ = [
    "DEFAULT_SLIPPAGE_CENTS",
    "DEFAULT_TAKER_FEE_RATE",
    "is_actionable",
    "kalshi_taker_fee",
    "net_edge_after_fees",
]
