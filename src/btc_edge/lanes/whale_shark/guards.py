"""Whale Shark isolated risk guards.

Wraps a DEDICATED :class:`DailyDrawdownGuard` instance (never the shark_bot one)
plus a cross-position open-exposure cap. The quadratic fee helper is IMPORTED
from :mod:`btc_edge.execution.execution_guards` because it is pure/stateless —
the single source of truth for Kalshi fee math — but every stateful object here
is owned exclusively by Whale Shark.
"""

from __future__ import annotations

from typing import Any

# Pure, stateless fee math — safe to share (no mutable state crosses lanes).
from btc_edge.execution.execution_guards import (
    DailyDrawdownGuard,
    exact_taker_fee_cents,
)
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig


class WhaleSharkGuards:
    """Isolated drawdown + exposure guards for one Whale Shark bankroll."""

    def __init__(self, config: WhaleSharkConfig) -> None:
        self.config = config
        # A FRESH, lane-private drawdown guard. Mutating this never touches any
        # other lane's guard or the execution_guards module constants.
        self.drawdown = DailyDrawdownGuard(max_loss_pct=config.daily_max_loss_pct)
        #: open exposure committed across live/paper positions, in dollars.
        self._open_exposure_usd = 0.0

    def record_equity(self, equity_usd: float, now: int | None = None) -> None:
        self.drawdown.record_equity(equity_usd, now)

    def record_pnl(self, pnl_usd: float, now: int | None = None) -> None:
        self.drawdown.record_pnl(pnl_usd, now)

    def can_open(
        self,
        *,
        venue: str,
        asset: str,
        wallet_balance: float,
        order_cost_usd: float,
        now: int | None = None,
    ) -> tuple[bool, str]:
        """Allow/deny opening a new position (drawdown + per-window + exposure)."""
        ok, reason = self.drawdown.can_open(venue, asset, now)
        if not ok:
            return False, reason
        cap_usd = float(wallet_balance) * self.config.max_open_exposure_pct / 100.0
        if self._open_exposure_usd + float(order_cost_usd) > cap_usd + 1e-9:
            return False, "max_open_exposure_pct"
        return True, ""

    def open(self, *, venue: str, asset: str, order_cost_usd: float, now: int | None = None) -> None:
        self.drawdown.open(venue, asset, now)
        self._open_exposure_usd += float(order_cost_usd)

    def close(self, *, venue: str, asset: str, order_cost_usd: float) -> None:
        self.drawdown.close(venue, asset)
        self._open_exposure_usd = max(0.0, self._open_exposure_usd - float(order_cost_usd))

    def snapshot(self) -> dict[str, Any]:
        snap = dict(self.drawdown.snapshot())
        snap["open_exposure_usd"] = self._open_exposure_usd
        return snap


__all__ = ["WhaleSharkGuards", "exact_taker_fee_cents"]
