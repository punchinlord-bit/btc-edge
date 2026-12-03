"""Safe Cashout Engine ? locks asymmetric flips and prevents round-trips.

A pure, side-agnostic exit layer for the Shark bot that protects both Longshot
Flips and core 15m positions. Every trigger evaluates against the LIVE best bid
(never mid/last) and is guarded against empty-book 1-cent spoofs.

Features (all configurable via ``.env``):
  * Tiered free-roll  ? sell ~50% (rounded up to recover principal + fees) once
                        the bid reaches >=2.2x entry, leaving a risk-free runner.
  * Hard TP ceiling   ? flatten 100% at ``SHARK_HARD_TP_BID`` (0.86).
  * Trailing stop     ? arm at +35% (or after free-roll); trail 15-20% normally
                        and 8-10% in the final 120s, floored at breakeven+fees
                        once free-rolled.
  * Anti-ghost-stop   ? require 2 consecutive below-threshold ticks AND a sane
                        orderbook (bid > 0.02, reasonable spread) before firing a
                        marketable limit sell collared 2-3c below best bid.

The existing whale 100% dump overrides in the Discord/Telegram path remain the
highest-priority exit and are untouched.

All math is pure Python ? zero API calls, zero LLM latency.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from typing import Any

# --- config -------------------------------------------------------------------
_DEFAULTS = {
    "hard_tp_bid": 0.86,
    "free_roll_mult": 2.2,
    "free_roll_sell_pct": 0.5,
    "trail_arm_pct": 0.35,
    "trail_normal_pct": 0.18,
    "trail_late_pct": 0.09,
    "trail_late_secs": 120.0,
    "antighost_min_bid": 0.02,
    "antighost_spread": 0.10,
    "antighost_ticks": 2,
    "sell_collar": 0.02,
}


def _f(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _i(name: str, default: int) -> int:
    return int(_f(name, float(default)))


@dataclass(slots=True)
class CashoutConfig:
    hard_tp_bid: float = 0.86
    free_roll_mult: float = 2.2
    free_roll_sell_pct: float = 0.5
    trail_arm_pct: float = 0.35
    trail_normal_pct: float = 0.18
    trail_late_pct: float = 0.09
    trail_late_secs: float = 120.0
    antighost_min_bid: float = 0.02
    antighost_spread: float = 0.10
    antighost_ticks: int = 2
    sell_collar: float = 0.02

    @classmethod
    def from_env(cls) -> "CashoutConfig":
        return cls(
            hard_tp_bid=_f("SHARK_HARD_TP_BID", _DEFAULTS["hard_tp_bid"]),
            free_roll_mult=_f("SHARK_FREE_ROLL_MULT", _DEFAULTS["free_roll_mult"]),
            free_roll_sell_pct=_f("SHARK_FREE_ROLL_SELL_PCT", _DEFAULTS["free_roll_sell_pct"]),
            trail_arm_pct=_f("SHARK_TRAIL_ARM_PCT", _DEFAULTS["trail_arm_pct"]),
            trail_normal_pct=_f("SHARK_TRAIL_NORMAL_PCT", _DEFAULTS["trail_normal_pct"]),
            trail_late_pct=_f("SHARK_TRAIL_LATE_PCT", _DEFAULTS["trail_late_pct"]),
            trail_late_secs=_f("SHARK_TRAIL_LATE_SECS", _DEFAULTS["trail_late_secs"]),
            antighost_min_bid=_f("SHARK_ANTIGHOST_MIN_BID", _DEFAULTS["antighost_min_bid"]),
            antighost_spread=_f("SHARK_ANTIGHOST_SPREAD", _DEFAULTS["antighost_spread"]),
            antighost_ticks=_i("SHARK_ANTIGHOST_TICKS", _DEFAULTS["antighost_ticks"]),
            sell_collar=_f("SHARK_SELL_COLLAR", _DEFAULTS["sell_collar"]),
        )


@dataclass(slots=True)
class CashoutDecision:
    action: str  # free_roll | hard_tp | trailing_stop | none
    sell_contracts: int
    sell_price: float
    reason: str
    high_water_bid: float
    free_rolled: bool
    below_stop_ticks: int
    details: dict[str, Any] = field(default_factory=dict)


# --- pure helpers -------------------------------------------------------------


def free_roll_sell_contracts(
    contracts: int, entry_price: float, entry_fee: float, best_bid: float, sell_pct: float
) -> int:
    """Number of contracts to sell on a free-roll: max(50%, ceil(principal/bid)).

    Rounded UP so the sale recovers principal + fees, but always leaves at least
    one contract as the risk-free runner.
    """
    if contracts < 2 or best_bid <= 0:
        return 0
    principal = contracts * entry_price + entry_fee
    half = int(math.ceil(contracts * sell_pct))
    recover = int(math.ceil(principal / best_bid))
    sell_n = max(half, recover)
    return min(sell_n, contracts - 1)


def trail_stop_level(
    high_water_bid: float, entry_price: float, entry_fee: float, free_rolled: bool,
    time_remaining: float, cfg: CashoutConfig,
) -> float:
    """The trailing-stop trigger level below ``high_water_bid``.

    Normal window trails ``trail_normal_pct``; the final ``trail_late_secs``
    tighten to ``trail_late_pct``. Once free-rolled the floor is breakeven + fees
    so a locked runner can never round-trip into a loss.
    """
    pct = cfg.trail_late_pct if time_remaining <= cfg.trail_late_secs else cfg.trail_normal_pct
    level = high_water_bid * (1.0 - pct)
    if free_rolled:
        level = max(level, entry_price + entry_fee)
    return level


def collared_sell_price(best_bid: float, cfg: CashoutConfig) -> float:
    """Marketable limit sell collared ``sell_collar`` below best bid (floored 1c)."""
    return max(0.01, best_bid - cfg.sell_collar)


def evaluate_cashout(
    *,
    entry_price: float,
    entry_fee: float,
    contracts: int,
    best_bid: float,
    best_ask: float,
    time_remaining: float,
    high_water_bid: float | None = None,
    free_rolled: bool = False,
    below_stop_ticks: int = 0,
    config: CashoutConfig | None = None,
) -> CashoutDecision:
    """Evaluate one position's cashout state against the LIVE best bid.

    Returns a decision with an action and the number of contracts to sell (0 = none),
    plus the updated ``high_water_bid`` / ``free_rolled`` / ``below_stop_ticks`` so the
    caller can persist them onto the position dict. Purely deterministic.
    """
    cfg = config or CashoutConfig.from_env()
    hwb = float(high_water_bid) if high_water_bid is not None else entry_price
    spread = max(0.0, best_ask - best_bid)
    # Only ratchet the high-water mark on a sane (non-spoofed) book so a lone wide
    # quote can never lift the trailing stop to an illiquid level.
    if spread <= cfg.antighost_spread:
        hwb = max(hwb, best_bid)

    # 1) Hard TP ceiling: flatten 100% of the remaining position.
    if best_bid >= cfg.hard_tp_bid:
        return CashoutDecision(
            "hard_tp", contracts, collared_sell_price(best_bid, cfg),
            f"hard_tp_ceiling ({best_bid:.2f} >= {cfg.hard_tp_bid:.2f})",
            hwb, free_rolled, below_stop_ticks,
        )

    # 2) Tiered free-roll: sell ~50% (rounded up to recover principal + fees).
    roll_threshold = (entry_price + entry_fee) * cfg.free_roll_mult
    if (not free_rolled) and best_bid >= roll_threshold and contracts >= 2:
        sell_n = free_roll_sell_contracts(
            contracts, entry_price, entry_fee, best_bid, cfg.free_roll_sell_pct
        )
        if sell_n > 0:
            return CashoutDecision(
                "free_roll", sell_n, collared_sell_price(best_bid, cfg),
                f"free_roll_2.2x ({best_bid:.2f} >= {roll_threshold:.2f})",
                hwb, True, below_stop_ticks,
            )

    # 3) Dynamic spread-guarded trailing stop (armed at +35% or after free-roll).
    armed = free_rolled or best_bid >= entry_price * (1.0 + cfg.trail_arm_pct)
    if not armed:
        return CashoutDecision("none", 0, 0.0, "", hwb, free_rolled, 0)

    stop = trail_stop_level(hwb, entry_price, entry_fee, free_rolled, time_remaining, cfg)
    below = below_stop_ticks + 1 if best_bid <= stop else 0
    # Anti-ghost: require N consecutive below-threshold ticks AND a real book.
    book_ok = best_bid > cfg.antighost_min_bid and spread <= cfg.antighost_spread
    if below >= cfg.antighost_ticks and book_ok:
        return CashoutDecision(
            "trailing_stop", contracts, collared_sell_price(best_bid, cfg),
            f"trailing_stop (bid {best_bid:.2f} <= {stop:.2f})",
            hwb, free_rolled, below,
        )
    return CashoutDecision("none", 0, 0.0, "", hwb, free_rolled, below)


__all__ = [
    "CashoutConfig",
    "CashoutDecision",
    "evaluate_cashout",
    "free_roll_sell_contracts",
    "trail_stop_level",
    "collared_sell_price",
]
