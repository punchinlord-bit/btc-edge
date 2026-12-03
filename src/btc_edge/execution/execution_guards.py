"""Execution-layer safety + cost guards for the Shark Bot (ADMIN lane).

Concrete, testable pieces: exact rounded taker fee, a daily drawdown kill-switch +
per-window position cap, and a bounded confluence multiplier. All pure/deterministic.
"""

from __future__ import annotations

import math
import time
from typing import Any

TAKER_FEE_RATE = 0.07  # Kalshi V2: fee = rate * C * P * (1-P), rounded UP to the cent
DAILY_MAX_LOSS_PCT = 0.15
MAX_POSITIONS_PER_WINDOW = 1
CONFLUENCE_AGREE_MULT = 1.25
CONFLUENCE_CONFLICT_MULT = 0.5


def exact_taker_fee_cents(contracts: Any, price: Any) -> int:
    """Kalshi taker fee in WHOLE CENTS, rounded UP (never down).

    ``ceil(rate * n * p * (1-p) * 100)``. Rounding UP guarantees a 1-contract order
    at a 50c contract is charged 1c (the exchange minimum), never 0c.
    """
    n = int(contracts)
    p = float(price)
    if n <= 0 or p <= 0.0:
        return 0
    raw_cents = TAKER_FEE_RATE * n * p * (1.0 - p) * 100.0
    # epsilon guards float precision (1.7500000000000002 -> 175, not 176).
    return max(1 if raw_cents > 0 else 0, int(math.ceil(raw_cents - 1e-9)))


def net_edge_after_taker_fee(contracts: Any, price: Any, gross_edge_cents: float) -> float:
    """Net edge in CENTS after the exact rounded taker fee (never optimistic)."""
    return float(gross_edge_cents) - exact_taker_fee_cents(contracts, price)


class DailyDrawdownGuard:
    """Hard daily-loss kill-switch + per-window position cap."""

    def __init__(self, max_loss_pct: float = DAILY_MAX_LOSS_PCT) -> None:
        self.max_loss_pct = float(max_loss_pct)
        self._day = 0
        self._day_start_equity = 0.0
        self._realized_pnl = 0.0
        self._positions: dict[str, int] = {}

    def _roll_day(self, now: int) -> None:
        day = now // 86400
        if day != self._day:
            self._day = day
            self._day_start_equity = 0.0
            self._realized_pnl = 0.0
            self._positions = {}

    def record_equity(self, equity_usd: float, now: int | None = None) -> None:
        now = int(time.time()) if now is None else int(now)
        self._roll_day(now)
        if self._day_start_equity <= 0.0:
            self._day_start_equity = float(equity_usd)

    def record_pnl(self, pnl_usd: float, now: int | None = None) -> None:
        now = int(time.time()) if now is None else int(now)
        self._roll_day(now)
        self._realized_pnl += float(pnl_usd)

    def drawdown_breached(self, now: int | None = None) -> bool:
        now = int(time.time()) if now is None else int(now)
        self._roll_day(now)
        if self._day_start_equity <= 0.0:
            return False
        return -self._realized_pnl > self._day_start_equity * self.max_loss_pct

    def can_open(self, venue: str, asset: str, now: int | None = None) -> tuple[bool, str]:
        now = int(time.time()) if now is None else int(now)
        self._roll_day(now)
        if self.drawdown_breached(now):
            return False, "daily_drawdown_breached"
        key = f"{str(venue).upper()}:{str(asset).upper()}"
        if self._positions.get(key, 0) >= MAX_POSITIONS_PER_WINDOW:
            return False, "max_positions_per_window"
        return True, ""

    def open(self, venue: str, asset: str, now: int | None = None) -> None:
        now = int(time.time()) if now is None else int(now)
        self._roll_day(now)
        key = f"{str(venue).upper()}:{str(asset).upper()}"
        self._positions[key] = self._positions.get(key, 0) + 1

    def close(self, venue: str, asset: str) -> None:
        key = f"{str(venue).upper()}:{str(asset).upper()}"
        self._positions[key] = max(0, self._positions.get(key, 0) - 1)

    def snapshot(self) -> dict[str, Any]:
        return {
            "day": self._day,
            "day_start_equity": self._day_start_equity,
            "realized_pnl": self._realized_pnl,
            "drawdown_pct": (
                (-self._realized_pnl / self._day_start_equity)
                if self._day_start_equity > 0
                else 0.0
            ),
            "killed": self.drawdown_breached(),
        }


def confluence_multiplier(brain_prob: Any, whale_side: str | None) -> float:
    """Bounded sizing multiplier from brain + whale agreement.

    ``whale_side`` is "up"/"down"/"yes"/"no"/None. Agreement boosts, conflict
    penalises, no whale signal leaves sizing unchanged (1.0).
    """
    if whale_side is None:
        return 1.0
    side = str(whale_side).strip().lower()
    if side not in ("up", "down", "yes", "no"):
        return 1.0
    whale_up = side in ("up", "yes")
    brain_up = float(brain_prob) >= 0.5
    return CONFLUENCE_AGREE_MULT if whale_up == brain_up else CONFLUENCE_CONFLICT_MULT


__all__ = [
    "CONFLUENCE_AGREE_MULT",
    "CONFLUENCE_CONFLICT_MULT",
    "DAILY_MAX_LOSS_PCT",
    "MAX_POSITIONS_PER_WINDOW",
    "TAKER_FEE_RATE",
    "DailyDrawdownGuard",
    "confluence_multiplier",
    "exact_taker_fee_cents",
    "net_edge_after_taker_fee",
]
