"""Phase-3 live paper-mode telemetry loop for Whale Shark.

Deterministic, LLM-free async loop. On each tick it:

1. Enforces the stale-feed kill-switch — if ANY spot anchor is >500ms stale, it
   cancels all quotes (returns ``stale_feed_halt``) and places nothing.
2. Runs the chosen edge on the live window snapshot to get a directional signal.
3. Applies the King's Conviction tier of the agreeing whale signal (Bronze may
   be skipped via ``conviction.skip_bronze``), then sizes the position via
   ``wallet_risk_pct x tier multiplier`` (clamped to ``max_wallet_risk_pct``)
   with exact fee-rounding (skips on ``SKIP_SIZE_OR_FEE_FLOOR``).
4. Checks the isolated drawdown + exposure guards.
5. Submits through the paper-guarded execution adapter (which, while
   ``paper_mode=True``/not LIVE, NEVER touches the network) and records telemetry.

The whole loop runs identically in paper and live; only the adapter decides
whether an order is simulated or real.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from btc_edge.kings_picks.conviction import parse_conviction
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig
from btc_edge.lanes.whale_shark.execution_adapter import (
    WhaleSharkExecutionAdapter,
    WhaleSharkOrder,
)
from btc_edge.lanes.whale_shark.guards import WhaleSharkGuards
from btc_edge.lanes.whale_shark.sizing import SIZE_OK, size_position

logger = logging.getLogger(__name__)


def side_book(window_row: dict[str, Any], side: str) -> dict[str, int] | None:
    """Top-of-book (cents) in ``side``'s own terms from the row's real YES quotes.

    YES: bid/ask as quoted. NO: bid = 100 - yes_ask, ask = 100 - yes_bid. Returns
    ``None`` when the row carries no usable two-sided book (never synthesised).
    """
    def _c(v: Any) -> int | None:
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        if f != f:  # NaN
            return None
        c = int(round(f * 100)) if f <= 1.0 else int(round(f))
        return c if 0 < c < 100 else None

    yb, ya = _c(window_row.get("yes_bid")), _c(window_row.get("yes_ask"))
    if yb is None or ya is None or yb >= ya:
        return None
    if str(side).lower() == "yes":
        return {"best_bid": yb, "best_ask": ya}
    return {"best_bid": 100 - ya, "best_ask": 100 - yb}


@dataclass(slots=True)
class LoopTelemetry:
    """Running health counters for the continuous paper-mode loop.

    Field names match the operational spec exactly so a status reader never
    has to translate: ``stale_feed_blocks``, ``size_skips``, ``guard_blocks``,
    ``paper_fills``.
    """

    ticks: int = 0
    stale_feed_blocks: int = 0
    abstains: int = 0
    size_skips: int = 0
    guard_blocks: int = 0
    paper_fills: int = 0
    live_fills: int = 0
    conviction_skips: int = 0
    last_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticks": self.ticks,
            "stale_feed_blocks": self.stale_feed_blocks,
            "abstains": self.abstains,
            "size_skips": self.size_skips,
            "guard_blocks": self.guard_blocks,
            "paper_fills": self.paper_fills,
            "live_fills": self.live_fills,
            "conviction_skips": self.conviction_skips,
            "last_reason": self.last_reason,
        }


class WhaleSharkStrategyLoop:
    """Live paper-mode loop wiring feeds -> edge -> sizing -> guards -> adapter."""

    def __init__(
        self,
        config: WhaleSharkConfig,
        *,
        adapter: WhaleSharkExecutionAdapter,
        guards: WhaleSharkGuards,
        edge: Any,
        live_feeds: Any | None = None,
    ) -> None:
        self.config = config
        self.adapter = adapter
        self.guards = guards
        self.edge = edge
        self.live_feeds = live_feeds
        self.telemetry = LoopTelemetry()

    def spot_feed_stale(self, age_ms: float) -> bool:
        """Stale-feed kill-switch: True if a spot tick exceeds the staleness cap."""
        return float(age_ms) > float(self.config.max_spot_staleness_ms)

    @staticmethod
    def signal_conviction(window_row: dict[str, Any], side: str | None) -> str | None:
        """Canonical tier for ``side``, or ``None``.

        The tier belongs to the whale call, so it only applies when the edge
        trades the SAME side as ``whale_side``. A disagreeing (or absent) whale
        side yields ``None`` -> the ``UNKNOWN`` multiplier.
        """
        whale_side = window_row.get("whale_side")
        if side is None or whale_side is None or str(whale_side) != str(side):
            return None
        return parse_conviction(window_row.get("conviction"))

    async def process_window(
        self,
        window_row: dict[str, Any],
        *,
        wallet_balance: float,
        gross_edge_cents: float,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Run one 15m window end-to-end. Returns a telemetry-tagged result."""
        self.telemetry.ticks += 1

        # 1) Stale-feed kill-switch — cancel all quotes, place nothing.
        if self.live_feeds is not None and not self.live_feeds.feeds_fresh(now):
            self.telemetry.stale_feed_blocks += 1
            self.telemetry.last_reason = "stale_feed_halt"
            return {"action": "stale_feed_halt", "submitted": False}

        # 2) Edge signal for this window.
        signals = self.edge.generate([window_row])
        sig = signals[0] if signals else None
        if sig is None or sig.side is None:
            self.telemetry.abstains += 1
            self.telemetry.last_reason = "abstain"
            return {"action": "abstain", "submitted": False}

        # 3) Conviction tier -> optional Bronze skip, then % sizing with the
        # tier multiplier (hard-capped at max_wallet_risk_pct) + exact fees.
        conviction = self.signal_conviction(window_row, sig.side)
        conviction_mult = self.config.conviction_multiplier_for(conviction)
        if self.config.conviction_skips(conviction):
            self.telemetry.conviction_skips += 1
            self.telemetry.last_reason = "conviction_skip_bronze"
            return {"action": "conviction_skip", "reason": "conviction_skip_bronze",
                    "conviction": conviction, "submitted": False}

        sizing = size_position(
            self.config,
            wallet_balance=wallet_balance,
            contract_price=sig.price,
            gross_edge_cents=gross_edge_cents,
            is_maker=sig.is_maker,
            risk_multiplier=conviction_mult,
        )
        if sizing.status != SIZE_OK:
            self.telemetry.size_skips += 1
            self.telemetry.last_reason = sizing.reason or "size_skip"
            return {"action": "size_skip", "reason": sizing.reason,
                    "conviction": conviction, "submitted": False}

        # 4) Isolated drawdown + exposure guards.
        asset = str(window_row.get("asset") or sig.asset).upper()
        ok, reason = self.guards.can_open(
            venue="kalshi", asset=asset,
            wallet_balance=wallet_balance, order_cost_usd=sizing.order_cost_usd, now=now,
        )
        if not ok:
            self.telemetry.guard_blocks += 1
            self.telemetry.last_reason = reason
            return {"action": "guard_block", "reason": reason,
                    "conviction": conviction, "submitted": False}

        # 5) Submit through the paper-guarded adapter against the REAL book in
        # the bought side's own terms (NO quotes are the YES complement). A
        # taker lifts the real ask; a maker rests one tick inside the spread.
        book = side_book(window_row, sig.side)
        if book is None:
            self.telemetry.abstains += 1
            self.telemetry.last_reason = "no_real_book"
            return {"action": "abstain", "reason": "no_real_book",
                    "conviction": conviction, "submitted": False}
        best_bid, best_ask = book["best_bid"], book["best_ask"]
        if sig.is_maker:
            limit_cents = min(best_bid + 1, best_ask - 1) if best_bid else best_ask - 1
        else:
            limit_cents = best_ask
        if not 1 <= limit_cents <= 99:
            self.telemetry.abstains += 1
            self.telemetry.last_reason = "price_out_of_band"
            return {"action": "abstain", "reason": "price_out_of_band",
                    "conviction": conviction, "submitted": False}
        order = WhaleSharkOrder(
            ticker=str(window_row.get("ticker") or f"KXBTC15M-{sig.window_id}"),
            asset=asset,
            side=sig.side,
            contracts=sizing.contracts,
            limit_price_cents=limit_cents,
            post_only=sig.is_maker,
            edge_name=self.edge.name,
            book_snapshot={"best_bid": best_bid, "best_ask": best_ask},
            tier=str(conviction or "UNKNOWN"),
        )
        result = dict(await self.adapter.submit(order))
        # Carried on the result so trade_alert renders the pirate badge.
        result["conviction"] = conviction
        result["conviction_multiplier"] = conviction_mult
        result["effective_risk_pct"] = sizing.effective_risk_pct
        if result.get("status") == "filled":
            self.guards.open(
                venue="kalshi", asset=asset,
                order_cost_usd=sizing.order_cost_usd, now=now,
            )
            if result.get("is_paper", True):
                self.telemetry.paper_fills += 1
            else:
                self.telemetry.live_fills += 1
            self.telemetry.last_reason = result.get("mode", "submitted")
        return {"action": "submitted", "submitted": True,
                "conviction": conviction, "result": result}


__all__ = ["LoopTelemetry", "WhaleSharkStrategyLoop"]
