"""Whale Shark execution adapter — the HARD paper-mode guard (Option 2).

This adapter WRAPS the shared :meth:`KalshiClient.place_order` (confirmed pure
transport: it only mutates its own instance cache + the Kalshi HTTP endpoint and
writes to NO shared bot DB) while completely BYPASSING ``execution/router.py``.

The paper guard is physical, not cosmetic:

* While ``paper_mode=True`` OR ``lane_status != LIVE``, :meth:`submit` returns a
  simulated paper fill and the wrapped ``place_order`` is NEVER awaited.
* :meth:`_live_submit` is the ONLY method that can call Kalshi. It re-checks the
  guard with an explicit ``raise RuntimeError`` (NOT ``assert`` — so ``python -O``
  can never strip the tripwire).
* ``kalshi_client`` may be ``None`` while ``paper_mode=True``; a live submit then
  fails closed with a clear error instead of a ``NoneType`` crash.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from btc_edge.lanes.whale_shark.config import WhaleSharkConfig
from btc_edge.lanes.whale_shark.labels import log_prefix
from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger
from btc_edge.lanes.whale_shark.paper_fill_simulator import (
    PaperFill,
    PaperFillSimulator,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class WhaleSharkOrder:
    ticker: str
    asset: str
    side: str  # yes | no
    contracts: int
    limit_price_cents: int
    post_only: bool = True
    edge_name: str = ""
    book_snapshot: dict[str, Any] | None = None
    #: Deterministic idempotency key (see ``idempotency.client_order_id_for``).
    #: Empty keeps the legacy behaviour (Kalshi client generates its own id).
    client_order_id: str = ""
    #: Conviction tier (BRONZE/SILVER/GOLD/PLATINUM/UNKNOWN), persisted on the fill.
    tier: str = ""


#: A resting paper maker bid that is never touched is cancelled after this long.
PAPER_MAKER_TTL_S = 120.0


class LiveExecutionBlocked(RuntimeError):
    """Raised when a live submit is attempted while the lane is not LIVE+real."""


class WhaleSharkExecutionAdapter:
    """Routes a Whale Shark order to paper simulation or (only when LIVE) Kalshi."""

    def __init__(
        self,
        config: WhaleSharkConfig,
        *,
        ledger: WhaleSharkLedger | None = None,
        kalshi_client: Any | None = None,
        wallet_id: str = "ADMIN",
        lease_path: Any = None,
    ) -> None:
        self.config = config
        # Wallet the bound kalshi_client trades: keys the SHARED cross-lane
        # directional lease (Shark / Kings / Kraken / Whale Shark on one wallet).
        self.wallet_id = wallet_id
        self._lease_path = lease_path
        self.ledger = ledger or WhaleSharkLedger()
        # May be None while paper_mode=True — live submit fails closed if so.
        self.kalshi_client = kalshi_client
        self.paper_sim = PaperFillSimulator(config)
        #: Resting paper maker bids: (order, rested_at). Filled only on a later
        #: book touch (``poll_resting``), cancelled on TTL / window change.
        self._resting: list[tuple[WhaleSharkOrder, float]] = []

    async def submit(self, order: WhaleSharkOrder) -> dict[str, Any]:
        """Submit one order. Blocks live placement unless LIVE AND not paper."""
        if not self.config.live_execution_allowed:
            return await self._paper_submit(order, reason="paper_guard")
        return await self._live_submit(order)

    async def _paper_submit(self, order: WhaleSharkOrder, *, reason: str) -> dict[str, Any]:
        fill: PaperFill = self.paper_sim.simulate(
            side=order.side,
            contracts=order.contracts,
            limit_price_cents=order.limit_price_cents,
            book_snapshot=order.book_snapshot or {},
            post_only=order.post_only,
        )
        fill_id = -1
        if fill.status == "resting":
            self._resting.append((order, time.time()))
        if fill.status == "filled":
            fill_id = self._record_paper_fill(order, fill, reason)
        logger.info(
            "%s paper fill: %s %s %sx @ %sc (fee %sc) status=%s",
            log_prefix(self.config.lane_status, self.config.paper_mode),
            order.ticker,
            order.side,
            fill.filled_contracts,
            fill.fill_price_cents,
            fill.fee_cents,
            fill.status,
        )
        return {
            "mode": "paper",
            "is_paper": True,
            "status": fill.status,
            "filled_contracts": fill.filled_contracts,
            "fill_price_cents": fill.fill_price_cents,
            "fee_cents": fill.fee_cents,
            "ledger_id": fill_id,
            "reason": reason,
        }

    def _record_paper_fill(self, order: WhaleSharkOrder, fill: PaperFill, reason: str) -> int:
        return self.ledger.record_fill(
            ticker=order.ticker,
            asset=order.asset,
            side=order.side,
            contracts=fill.filled_contracts,
            entry_price_cents=fill.fill_price_cents,
            fee_cents=fill.fee_cents,
            is_paper=True,
            edge_name=order.edge_name,
            order_id=f"paper-{reason}" + ("-maker-touch" if fill.is_maker else ""),
            tier=order.tier,
        )

    def poll_resting(
        self, books: dict[tuple[str, str], dict[str, Any]], *, now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Fill resting paper maker bids the live book has touched; expire the rest.

        ``books`` maps ``(TICKER, side)`` -> a side-normalised snapshot. A resting
        bid whose ticker is absent (window rolled) or older than the TTL is
        cancelled unfilled.
        """
        now = time.time() if now is None else now
        filled: list[dict[str, Any]] = []
        keep: list[tuple[WhaleSharkOrder, float]] = []
        for order, rested_at in self._resting:
            book = books.get((str(order.ticker).upper(), str(order.side).lower()))
            if book is None or (now - rested_at) > PAPER_MAKER_TTL_S:
                logger.info("%s paper maker cancelled untouched: %s %s @ %sc",
                            log_prefix(self.config.lane_status, self.config.paper_mode),
                            order.ticker, order.side, order.limit_price_cents)
                continue
            fill = self.paper_sim.maker_touch_fill(
                contracts=order.contracts, limit_price_cents=order.limit_price_cents,
                book_snapshot=book,
            )
            if fill.status != "filled":
                keep.append((order, rested_at))
                continue
            fid = self._record_paper_fill(order, fill, "paper_guard")
            filled.append({"order": order, "ledger_id": fid, "fill_price_cents": fill.fill_price_cents,
                           "filled_contracts": fill.filled_contracts, "fee_cents": fill.fee_cents})
        self._resting = keep
        return filled

    @property
    def resting_count(self) -> int:
        return len(self._resting)

    async def _live_submit(self, order: WhaleSharkOrder) -> dict[str, Any]:
        # DEFENSE-IN-DEPTH TRIPWIRE. Explicit raise (not assert) so -O keeps it.
        if self.config.paper_mode or not self.config.lane_status.is_live:
            raise LiveExecutionBlocked(
                "Whale Shark live submit blocked: "
                f"lane_status={self.config.lane_status.value} paper_mode={self.config.paper_mode}"
            )
        if self.kalshi_client is None:
            raise LiveExecutionBlocked(
                "Whale Shark live submit blocked: no kalshi_client bound"
            )
        # Unified tenant tree: the bound wallet must be entitled to the Whale
        # Shark lane (ADMIN, or an active Tier-3 lifetime member with verified
        # wallet auth). Fails CLOSED — an unreadable tree never trades live.
        from btc_edge.accounts.tenant_tree import LANE_WHALE_SHARK as _TREE_LANE
        from btc_edge.accounts.tenant_tree import may_open_new_entry

        entitled, tree_reason = may_open_new_entry(self.wallet_id, _TREE_LANE)
        if not entitled:
            raise LiveExecutionBlocked(
                f"Whale Shark live submit blocked: wallet {self.wallet_id} not entitled "
                f"({tree_reason})"
            )
        # Shared cross-lane DIRECTIONAL lease (LIVE path only — the paper path
        # never reaches here, so paper fills can't block or be blocked by live
        # wallets). Whale Shark may never take the opposite side of another lane's
        # live leg on this wallet, nor stack on another lane's same-side leg.
        from btc_edge.execution.exposure_lock import (
            LANE_WHALE_SHARK,
            acquire_directional_lease,
            release_directional_lease_if_unfilled,
        )

        owner, skip_reason = acquire_directional_lease(
            self.wallet_id, order.ticker, order.side, LANE_WHALE_SHARK,
            path=self._lease_path,
        )
        if owner is None:
            logger.info(
                "%s LIVE submit skipped: %s (%s %s)",
                log_prefix(self.config.lane_status, self.config.paper_mode),
                skip_reason, order.ticker, order.side,
            )
            return {
                "mode": "live", "is_paper": False, "status": "skipped",
                "skip_reason": skip_reason, "filled_contracts": 0,
                "order_id": "", "ledger_id": -1,
            }
        try:
            resp = await self.kalshi_client.place_order(
                ticker=order.ticker,
                side=order.side,
                action="buy",
                count=int(order.contracts),
                price=order.limit_price_cents / 100.0,
                order_type="limit",
                post_only=order.post_only,
                client_order_id=order.client_order_id or None,
                lane="whale_shark",
            )
        except Exception as exc:
            # Only an explicit 4xx rejection proves nothing was placed.
            release_directional_lease_if_unfilled(
                self.wallet_id, order.ticker, owner, exc=exc, path=self._lease_path
            )
            raise
        # Held after any fill / resting order; dropped only on a CONFIRMED zero fill.
        release_directional_lease_if_unfilled(
            self.wallet_id, order.ticker, owner, resp=resp, path=self._lease_path
        )
        acked = (resp.get("order") or resp) if isinstance(resp, dict) else {}
        # Shared V2 fill helpers (1f65ac6): fill_count_fp-aware count and the
        # ACTUAL average fill price, never the limit we asked for.
        from btc_edge.connectors.kalshi_client import kalshi_taker_fee_cents, order_fill_snapshot

        snap = order_fill_snapshot(resp)
        order_id = str(snap.get("order_id") or acked.get("order_id") or "")
        filled = int(snap.get("filled") or 0) or int(acked.get("filled_contracts") or 0)
        avg = snap.get("avg_price")
        entry_cents = (
            int(round(float(avg) * 100)) if avg is not None and 0.0 < float(avg) < 1.0
            else int(order.limit_price_cents)
        )
        # Post-only fills rest as maker (no taker fee); otherwise the exact
        # $0.0001-rounded quadratic Kalshi taker fee (1febaae).
        fee_cents = 0 if order.post_only or filled <= 0 else int(
            kalshi_taker_fee_cents(filled, entry_cents / 100.0)
        )
        fill_id = -1
        if filled > 0:
            fill_id = self.ledger.record_fill(
                ticker=order.ticker,
                asset=order.asset,
                side=order.side,
                contracts=filled,
                entry_price_cents=entry_cents,
                fee_cents=fee_cents,
                is_paper=False,
                edge_name=order.edge_name,
                order_id=order_id,
                tier=order.tier,
            )
        logger.info(
            "%s LIVE fill: %s %s %sx status=%s order_id=%s",
            log_prefix(self.config.lane_status, self.config.paper_mode),
            order.ticker,
            order.side,
            filled,
            acked.get("status"),
            order_id,
        )
        return {
            "mode": "live",
            "is_paper": False,
            "status": str(acked.get("status") or ""),
            "filled_contracts": filled,
            "order_id": order_id,
            "ledger_id": fill_id,
        }


__all__ = [
    "LiveExecutionBlocked",
    "WhaleSharkExecutionAdapter",
    "WhaleSharkOrder",
]

