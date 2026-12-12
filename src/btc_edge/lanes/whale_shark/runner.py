"""Whale Shark continuous background runner (paper-mode telemetry daemon).

Wires :class:`WhaleSharkStrategyLoop` into a standalone ``asyncio`` task that
runs continuously in ``paper_mode=True`` ALONGSIDE existing bots, never
blocking their event loops. ``start_background()`` returns the created ``Task``
immediately — the caller's own ``run_engine.py``-style ``loop.create_task(...)``
pattern is reused by the caller, so this module never imports or touches the
legacy engine's task registry.

Zero LLM calls; pure deterministic async Python, matching the live 15m loop's
own execution constraints.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from btc_edge.lanes.whale_shark.config import WhaleSharkConfig, load_config
from btc_edge.lanes.whale_shark.execution_adapter import WhaleSharkExecutionAdapter
from btc_edge.lanes.whale_shark.guards import WhaleSharkGuards
from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger
from btc_edge.lanes.whale_shark.live_feeds import WhaleSharkLiveFeeds
from btc_edge.lanes.whale_shark.research.edges import LateWindowConfluenceEdge
from btc_edge.lanes.whale_shark.strategy_loop import WhaleSharkStrategyLoop

logger = logging.getLogger(__name__)

#: Default poll interval between window checks (seconds). Independent of the
#: engine's own 15m clock — this is a background telemetry loop, not a trader.
DEFAULT_POLL_INTERVAL_S = 15.0
#: Cadence of the on-disk runner heartbeat line (proves the lane is alive).
HEARTBEAT_EVERY_S = 900.0


class WhaleSharkRunner:
    """Owns the full isolated stack and runs the paper-mode loop continuously.

    ``window_source`` is an injectable zero-arg (or sync) callable returning the
    current window row dict (e.g. the latest Kalshi KXBTC15M snapshot joined
    with spot/whale features). It defaults to a conservative no-op so the
    runner is safe to start even before a real feed is wired — every tick
    simply abstains until a real ``window_source`` is supplied.
    """

    def __init__(
        self,
        *,
        config: WhaleSharkConfig | None = None,
        ledger: WhaleSharkLedger | None = None,
        kalshi_client: Any | None = None,
        coinbase_buffer: Any | None = None,
        kraken_buffer: Any | None = None,
        deribit_client: Any | None = None,
        gamma_client: Any | None = None,
        edge: Any | None = None,
        window_source: Any | None = None,
        wallet_balance_source: Any | None = None,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    ) -> None:
        self.config = config or load_config()
        self.ledger = ledger or WhaleSharkLedger()
        self.adapter = WhaleSharkExecutionAdapter(
            self.config, ledger=self.ledger, kalshi_client=kalshi_client
        )
        self.guards = WhaleSharkGuards(self.config)
        self.live_feeds = WhaleSharkLiveFeeds(
            self.config,
            coinbase_buffer=coinbase_buffer,
            kraken_buffer=kraken_buffer,
            deribit_client=deribit_client,
            gamma_client=gamma_client,
            kalshi_client=kalshi_client,
            ledger=self.ledger,
        )
        # Default edge: the fully leak-free whale-confluence edge (Phase 2's
        # genuinely-testable component). Swappable via ``edge=``.
        self.edge = edge or LateWindowConfluenceEdge()
        self.loop = WhaleSharkStrategyLoop(
            self.config, adapter=self.adapter, guards=self.guards,
            edge=self.edge, live_feeds=self.live_feeds,
        )
        self._window_source = window_source or (lambda: None)
        self._wallet_balance_source = wallet_balance_source or (lambda: 0.0)
        self.poll_interval_s = float(poll_interval_s)
        self._running = False
        self._task: asyncio.Task[Any] | None = None
        # Window-rollover settlement tracking: the current window's ticker + its
        # opening spot, so when the next window begins the runner can settle the
        # PREVIOUS window's open fills against the real close (spot vs open).
        self._current_ticker: str | None = None
        self._current_open_spot: float | None = None
        self._last_heartbeat = 0.0

    def settle_window(self, market_ticker: str, winning_side: str) -> int:
        """Settle a CLOSED window's open fills against the winning side.

        Scoped to ``market_ticker`` so a Window A fill is never settled when
        Window B closes. Returns the number of fills settled.
        """
        return self.ledger.settle_open_fills(market_ticker, winning_side)

    def reconcile_orphaned_open(self, *, current_ticker: str | None = None) -> int:
        """Expire OPEN fills whose window has passed (crash/restart orphans).

        Any ticker that still has OPEN fills but is NOT the active window has no
        resolvable outcome, so it is marked EXPIRED (excluded from W/L counts)
        instead of leaking into the next window's settlement.
        """
        expired = 0
        for ticker in self.ledger.open_tickers():
            if current_ticker and ticker == str(current_ticker).strip().upper():
                continue
            expired += self.ledger.expire_open_fills(ticker)
        return expired

    @staticmethod
    def _resolve_window_outcome(
        open_spot: float | None, close_spot: float | None
    ) -> str | None:
        """``yes`` when spot closed >= open (UP won), ``no`` otherwise."""
        if open_spot is None or close_spot is None:
            return None
        return "yes" if float(close_spot) >= float(open_spot) else "no"

    async def _one_tick(self) -> dict[str, Any] | None:
        """Run exactly one background iteration. Never raises."""
        try:
            window_row = self._window_source()
            if asyncio.iscoroutine(window_row):
                window_row = await window_row
            if not window_row:
                # A window source that abstained (missing/stale feed) surfaces its
                # reason here so the ADMIN card + telemetry are never silent.
                reason = getattr(self._window_source, "last_reason", None)
                if reason:
                    self.loop.telemetry.abstains += 1
                    self.loop.telemetry.last_reason = str(reason)
                self._count_reason(f"source:{reason or 'no_window'}", None, None)
                return None
            # Window-rollover settlement: when the window advances, settle the
            # PREVIOUS window's open fills (spot vs open) and expire any orphaned
            # OPEN rows from even older windows (crash/restart leftovers).
            ticker = str(window_row.get("ticker") or "").strip().upper()
            spot = window_row.get("spot")
            if ticker:
                if self._current_ticker is not None and ticker != self._current_ticker:
                    winning = self._resolve_window_outcome(self._current_open_spot, spot)
                    if winning is not None:
                        self.settle_window(self._current_ticker, winning)
                    self.reconcile_orphaned_open(current_ticker=ticker)
                    self._current_ticker = ticker
                    self._current_open_spot = spot
                elif self._current_ticker is None:
                    self._current_ticker = ticker
                    self._current_open_spot = spot
            # Resting paper maker bids fill only when the live book touches them.
            if ticker:
                from btc_edge.lanes.whale_shark.strategy_loop import side_book

                books = {}
                for s in ("yes", "no"):
                    b = side_book(window_row, s)
                    if b is not None:
                        books[(ticker, s)] = b
                for f in self.adapter.poll_resting(books):
                    self.loop.telemetry.paper_fills += 1
                    self._count_reason("paper_fill_maker_touch", window_row, f["order"].tier)
            balance = self._wallet_balance_source()
            if asyncio.iscoroutine(balance):
                balance = await balance
            gross_edge_cents = float(window_row.get("gross_edge_cents", 0.0))
            result = await self.loop.process_window(
                window_row, wallet_balance=float(balance or 0.0),
                gross_edge_cents=gross_edge_cents,
            )
            self._count_reason(self._reason_of(result), window_row,
                               (result or {}).get("conviction"))
            return result
        except Exception as exc:  # noqa: BLE001 - a background daemon must never die
            logger.warning("whale_shark runner: tick failed: %s", exc)
            self._count_reason("tick_error", None, None)
            return None
        finally:
            self._maybe_heartbeat()

    @staticmethod
    def _reason_of(result: dict[str, Any] | None) -> str:
        if not result:
            return "no_result"
        action = str(result.get("action") or "unknown")
        if action == "submitted":
            status = str((result.get("result") or {}).get("status") or "submitted")
            return f"submitted_{status}"
        reason = result.get("reason")
        return f"{action}:{reason}" if reason and reason != action else action

    def _count_reason(self, reason: str, row: dict[str, Any] | None, tier: Any) -> None:
        """Persist the funnel outcome (hourly counter) - telemetry never raises."""
        try:
            asset = str((row or {}).get("asset") or "")
            self.ledger.record_reason(reason, asset=asset, tier=str(tier or ""))
        except Exception as exc:  # noqa: BLE001
            logger.debug("whale_shark: reason persist failed: %s", exc)

    def _maybe_heartbeat(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        if now - self._last_heartbeat < HEARTBEAT_EVERY_S:
            return
        self._last_heartbeat = now
        t = self.loop.telemetry
        logger.info(
            "whale_shark runner: heartbeat ticks=%d stale=%d abstains=%d size_skips=%d "
            "guard_blocks=%d conviction_skips=%d paper_fills=%d resting=%d last_reason=%s",
            t.ticks, t.stale_feed_blocks, t.abstains, t.size_skips, t.guard_blocks,
            t.conviction_skips, t.paper_fills, self.adapter.resting_count, t.last_reason,
        )

    async def run(self) -> None:
        """The continuous loop body. Intended to be wrapped in a task by the
        caller (e.g. ``loop.create_task(runner.run())`` in ``run_engine.py``),
        exactly like every other background lane in this codebase."""
        self._running = True
        logger.info(
            "whale_shark runner: starting (lane_status=%s paper_mode=%s poll=%ss)",
            self.config.lane_status.value, self.config.paper_mode, self.poll_interval_s,
        )
        while self._running:
            await self._one_tick()
            await asyncio.sleep(self.poll_interval_s)

    def stop(self) -> None:
        self._running = False

    def start_background(self) -> "asyncio.Task[Any]":
        """Convenience helper: create and return the background task.

        Equivalent to ``loop.create_task(runner.run())`` — provided so a caller
        can start the runner in one line without importing ``asyncio`` just for
        this. The returned task is NEVER awaited here (non-blocking by design).
        """
        self._task = asyncio.ensure_future(self.run())
        return self._task

    def telemetry(self) -> dict[str, Any]:
        """The live health-counter snapshot (ticks, stale blocks, size skips,
        guard blocks, paper fills) — safe to poll from a status endpoint."""
        return self.loop.telemetry.to_dict()


__all__ = ["DEFAULT_POLL_INTERVAL_S", "WhaleSharkRunner"]

