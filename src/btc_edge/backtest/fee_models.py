"""Exact fee models for Polymarket and Kalshi, plus slippage and depth caps.

* Polymarket taker fee: ``shares * 0.07 * price * (1 - price)``; maker fee 0.0.
* Kalshi taker fee: ``round_up_centicent(M * 0.07 * C * P * (1 - P))`` dollars —
  verified against 2,700+ real ADMIN fills (``/portfolio/fills`` ``fee_cost``),
  which bill to the $0.0001, NOT the whole cent. Maker fee: ``0`` except on
  maker-fee series (``round_up_centicent(M * 0.0175 * C * P * (1 - P))``).
* Polymarket enforces a 5-share minimum order size.
* Taker orders incur 1 tick of latency slippage; fills are capped at the actual
  top-of-book depth.
"""

from __future__ import annotations

import math

POLYMARKET_TAKER_FEE_SCALE = 0.07
POLYMARKET_MIN_SHARES = 5.0
KALSHI_TAKER_FEE_SCALE = 0.07
KALSHI_MAKER_FEE_SCALE = 0.0175
#: Series that charge MAKER fees. Empty: real maker fills on KXBTC15M / KXETH15M /
#: KXSOL15M / KXBTCD all billed $0 (verified Dec 11 2026).
KALSHI_MAKER_FEE_SERIES: frozenset[str] = frozenset()


def _round_up_centicent(dollars: float) -> float:
    """Ceil to $0.0001; ``- 1e-9`` keeps float noise from adding a centicent."""
    return max(0, math.ceil(dollars * 10_000 - 1e-9)) / 10_000


def is_maker_fee_series(ticker_or_series: str) -> bool:
    series = str(ticker_or_series or "").split("-", 1)[0].upper()
    return series in KALSHI_MAKER_FEE_SERIES


def polymarket_taker_fee(shares: float, price: float) -> float:
    return shares * POLYMARKET_TAKER_FEE_SCALE * price * (1.0 - price)


def polymarket_maker_fee(shares: float, price: float) -> float:
    return 0.0


def kalshi_taker_fee(contracts: float, price: float, multiplier: float = 1.0) -> float:
    """Kalshi taker fee in dollars: ``round_up_centicent(M * 0.07 * C * P * (1-P))``."""
    p = float(price)
    return _round_up_centicent(
        float(multiplier) * KALSHI_TAKER_FEE_SCALE * float(contracts) * p * (1.0 - p)
    )


def kalshi_taker_fee_display_cents(contracts: float, price: float) -> int:
    """Conservative WHOLE-CENT taker fee (display / cash-affordability only)."""
    return max(0, math.ceil(kalshi_taker_fee(contracts, price) * 100 - 1e-9))


def kalshi_taker_fee_per_contract(price: float, contracts: int = 1) -> float:
    """Kalshi's quadratic taker fee per contract (centicent round-up per order).

    ``round_up_centicent(0.07 * C * P * (1 - P)) / C`` — e.g. $0.0175 on a single
    50c contract. Defaults to ``C=1``: the gate prices one contract.
    """
    c = max(1, int(contracts))
    return kalshi_taker_fee(c, float(price)) / c


def taker_fee_per_contract(venue: str, price: float) -> float:
    """Per-contract taker fee for ``venue``: Kalshi quadratic (centicent round-up
    on a 1-contract ticket), Polymarket ``0.07 * p * (1 - p)``."""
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


def kalshi_maker_fee(
    contracts: float, price: float, *, maker_fee_series: bool = False,
    multiplier: float = 1.0,
) -> float:
    """``0`` unless the series charges makers: then centicent-rounded 0.0175 quadratic."""
    if not maker_fee_series:
        return 0.0
    p = float(price)
    return _round_up_centicent(
        float(multiplier) * KALSHI_MAKER_FEE_SCALE * float(contracts) * p * (1.0 - p)
    )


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
