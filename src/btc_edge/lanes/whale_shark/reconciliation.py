"""Ledger <-> position-state <-> wallet reconciliation for Whale Shark.

Three independent records of the same money must agree:

1. the lane ledger (``whale_shark_fills``: entry, fee, settled PnL),
2. the position state store (``whale_shark_positions``: CLOSED ``pnl_cents``),
3. the wallet (observed balance now vs. the balance when the session started).

Expected wallet delta = net settled PnL - cost basis still locked in open
positions. Any non-zero delta beyond ``tolerance_cents`` is a MISMATCH and the
caller must halt (``WhaleSharkCircuitBreakers.halt``) - it means money moved that
the bot did not record (or vice-versa).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger
from btc_edge.lanes.whale_shark.state_machine import OrderState, PositionStateStore


@dataclass(slots=True)
class ReconciliationReport:
    ledger_net_pnl_cents: int
    state_net_pnl_cents: int
    ledger_open_cost_cents: int
    state_open_cost_cents: int
    ledger_vs_state_delta_cents: int
    open_cost_delta_cents: int
    expected_wallet_delta_cents: int
    observed_wallet_delta_cents: int | None
    wallet_delta_cents: int | None
    tolerance_cents: int
    ok: bool
    problems: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {f: getattr(self, f) for f in self.__slots__}


def reconcile(
    *,
    ledger: WhaleSharkLedger,
    state_store: PositionStateStore,
    is_paper: bool = True,
    start_balance_usd: float | None = None,
    current_balance_usd: float | None = None,
    tolerance_cents: int = 0,
) -> ReconciliationReport:
    """Compare ledger, state store and (optionally) wallet movement."""
    totals = ledger.reconciliation_totals(is_paper)
    closed_pnl = 0
    open_cost = 0
    with state_store._lock:  # noqa: SLF001 - same-package read-only aggregation
        rows = state_store._conn.execute(  # noqa: SLF001
            "SELECT state, filled_qty, avg_entry_cents, fee_cents, pnl_cents "
            "FROM whale_shark_positions"
        ).fetchall()
    for r in rows:
        state = OrderState(str(r["state"]))
        if state in (OrderState.CLOSED, OrderState.RECONCILED):
            closed_pnl += int(r["pnl_cents"])
        elif state in (OrderState.POSITION_OPEN, OrderState.EXIT_PENDING):
            open_cost += int(r["filled_qty"]) * int(r["avg_entry_cents"]) + int(r["fee_cents"])

    pnl_delta = totals["net_pnl_cents"] - closed_pnl
    cost_delta = totals["open_cost_cents"] - open_cost
    expected = closed_pnl - open_cost
    observed = wallet_delta = None
    problems: list[str] = []
    if abs(pnl_delta) > tolerance_cents:
        problems.append(f"ledger_vs_state_pnl_delta={pnl_delta}c")
    if abs(cost_delta) > tolerance_cents:
        problems.append(f"open_cost_delta={cost_delta}c")
    if start_balance_usd is not None and current_balance_usd is not None:
        observed = int(round((float(current_balance_usd) - float(start_balance_usd)) * 100))
        wallet_delta = observed - expected
        if abs(wallet_delta) > tolerance_cents:
            problems.append(f"wallet_delta={wallet_delta}c")
    return ReconciliationReport(
        ledger_net_pnl_cents=totals["net_pnl_cents"], state_net_pnl_cents=closed_pnl,
        ledger_open_cost_cents=totals["open_cost_cents"], state_open_cost_cents=open_cost,
        ledger_vs_state_delta_cents=pnl_delta, open_cost_delta_cents=cost_delta,
        expected_wallet_delta_cents=expected, observed_wallet_delta_cents=observed,
        wallet_delta_cents=wallet_delta, tolerance_cents=int(tolerance_cents),
        ok=not problems, problems=problems,
    )


__all__ = ["ReconciliationReport", "reconcile"]
