"""Exact fee models for Polymarket and Kalshi, plus slippage and depth caps.

* Polymarket taker fee: ``shares * 0.07 * price * (1 - price)``; maker fee 0.0.
* Kalshi taker fee: ``ceil(0.07 * contracts * price * (1 - price) * 100) / 100``;
  maker fee 0.0.
* Polymarket enforces a 5-share minimum order size.
* Taker orders incur 1 tick of latency slippage; fills are capped at the actual
  top-of-book depth.
"""

from __future__ import annotations

import math

POLYMARKET_TAKER_FEE_SCALE = 0.07
POLYMARKET_MIN_SHARES = 5.0
KALSHI_TAKER_FEE_SCALE = 0.07


def polymarket_taker_fee(shares: float, price: float) -> float:
    return shares * POLYMARKET_TAKER_FEE_SCALE * price * (1.0 - price)


def polymarket_maker_fee(shares: float, price: float) -> float:
    return 0.0


def kalshi_taker_fee(contracts: float, price: float) -> float:
    raw = KALSHI_TAKER_FEE_SCALE * contracts * price * (1.0 - price) * 100
    # ``- 1e-9`` keeps float noise (e.g. 2.0000000000000004) from rounding a whole
    # cent up to the next one.
    return max(0, math.ceil(raw - 1e-9)) / 100.0


def kalshi_taker_fee_per_contract(price: float, contracts: int = 1) -> float:
    """Kalshi's quadratic taker fee per contract, with the per-order cent round-up.

    ``ceil(0.07 * C * P * (1 - P) * 100) / 100 / C`` — e.g. 2c on a single 50c
    contract (1.75c rounded up). Defaults to ``C=1``: the gate prices one contract,
    which is exact for the Shark's 1-few contract tickets and conservative above.
    """
    c = max(1, int(contracts))
    return kalshi_taker_fee(c, float(price)) / c


def taker_fee_per_contract(venue: str, price: float) -> float:
    """Per-contract taker fee for ``venue``: Kalshi quadratic (cent round-up on a
    1-contract ticket), Polymarket ``0.07 * p * (1 - p)``."""
    if is_kalshi_venue(venue):
        return kalshi_taker_fee_per_contract(price)
    return polymarket_taker_fee(1.0, float(price))


def two_sided_net_ev(
    venue: str, prob_up: float, up_ask: float, down_ask: float
) -> tuple[str, float, float, float]:
    """Pick the side with the better fee-adjusted net EV (never ``prob >= 0.5``).

    Returns ``(side, net_ev, entry_price, win_prob)`` for the better of
    ``up`` (YES at ``up_ask``) and ``down`` (NO at ``down_ask``). A +EV underdog
    beats a -EV favourite.
    """
    p = float(prob_up)
    cands = []
    for side, win, ask in (("up", p, float(up_ask)), ("down", 1.0 - p, float(down_ask))):
        if 0.0 < ask < 1.0:
            cands.append((win - ask - taker_fee_per_contract(venue, ask), side, ask, win))
    if not cands:
        return "up", float("-inf"), float(up_ask), p
    ev, side, ask, win = max(cands)
    return side, ev, ask, win


def is_kalshi_venue(venue: str) -> bool:
    """``kalshi`` plus the ``kalshi_eth`` / ``kalshi_sol`` / ``kalshi_gld`` engines."""
    return str(venue or "").strip().lower().startswith("kalshi")


def kalshi_maker_fee(contracts: float, price: float) -> float:
    return 0.0


def taker_fee(venue: str, size: float, price: float) -> float:
    """Taker fee for a given venue (``kalshi`` or ``polymarket``)."""
    if is_kalshi_venue(venue):
        return kalshi_taker_fee(size, price)
    return polymarket_taker_fee(size, price)


def maker_fee(venue: str, size: float, price: float) -> float:
    return 0.0


def fee(venue: str, size: float, price: float, is_maker: bool) -> float:
    return maker_fee(venue, size, price) if is_maker else taker_fee(venue, size, price)


def apply_min_order(venue: str, size: float) -> float:
    """Enforce the 5-share minimum on Polymarket (returns 0.0 if below min)."""
    if venue == "polymarket" and size < POLYMARKET_MIN_SHARES:
        return 0.0
    return size


def slippage_ticks(price: float, tick_size: float = 0.01) -> float:
    """One tick of adverse slippage for a taker order."""
    return tick_size


def cap_fill_size(size: float, available_depth: float) -> float:
    """Cap a fill at the actual top-of-book depth."""
    return min(size, max(0.0, available_depth))


def effective_fill_price(price: float, is_maker: bool, tick_size: float = 0.01) -> float:
    """Adjust the execution price: takers pay one tick of latency slippage."""
    if is_maker:
        return price
    return price + slippage_ticks(price, tick_size)
