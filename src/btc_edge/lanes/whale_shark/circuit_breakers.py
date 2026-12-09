"""Pre-trade + runtime circuit breakers for the Whale Shark order engine.

Every check here is PURE boolean-returning logic (no network I/O of its own —
it reads injected state) so it is cheap to run on every cycle and trivial to
unit test exhaustively. :class:`WhaleSharkCircuitBreakers` is the single place
:mod:`order_engine` consults before EVERY order decision; a breaker trip is
always reported with an explicit, machine-readable reason code so the JSONL
audit trail (:mod:`audit_jsonl`) and the Telegram/Discord alert surface never
have to guess why a cycle was blocked.

FAIL-CLOSED CONTRACT: every method here returns ``(False, reason)`` on ANY
unexpected input (missing feed, malformed anchor, exception from a wrapped
dependency) — never ``(True, "")`` by default. An exception escaping a breaker
check is treated as a hard trip (HALTED), never swallowed into a silent pass.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from btc_edge.features.strike_anchor import StrikeAnchor
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig
from btc_edge.lanes.whale_shark.guards import WhaleSharkGuards
from btc_edge.lanes.whale_shark.state_machine import PositionStateStore

logger = logging.getLogger(__name__)

#: Reason codes — stable strings so the audit log / dashboards can group on them.
REASON_OK = "ok"
REASON_STALE_FEED = "stale_feed_timeout"
REASON_ANCHOR_UNVERIFIED = "strike_anchor_unverified"
REASON_ANCHOR_MISMATCH = "strike_anchor_mismatch"
REASON_MAX_POSITION_SIZE = "max_position_size_per_window"
REASON_MAX_CONCURRENT_EXPOSURE = "max_concurrent_exposure"
REASON_DAILY_DRAWDOWN = "daily_drawdown_kill_switch"
REASON_RATE_LIMITED = "api_rate_limit_backoff"
REASON_WALLET_DESYNC = "wallet_desync"
REASON_HALTED = "lane_halted"
REASON_BREAKER_EXCEPTION = "breaker_exception_fail_closed"

#: Max dollar price (per-contract, 1..99c mapped to dollars) tolerated between the
#: window's verified strike anchor and the live Kalshi mid before refusing entry —
#: a mismatch this large means the chart/engine strike disagrees with the feed
#: actually used to decide, which is EXACTLY the anchor bug this breaker exists to
#: catch (see ``features/strike_anchor.py`` root-cause notes).
DEFAULT_ANCHOR_MISMATCH_TOLERANCE_USD = 25.0


@dataclass(slots=True)
class BreakerResult:
    """One breaker's verdict — always has an explicit, stable reason code."""

    ok: bool
    reason: str = REASON_OK
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "reason": self.reason, "detail": self.detail}


@dataclass(slots=True)
class RateLimitTracker:
    """Tracks consecutive API failures/429s and enforces an exponential backoff.

    Pure, injectable-clock state — no network calls. The caller (the order
    engine / Kalshi client wrapper) reports every attempt via :meth:`record` and
    consults :meth:`should_block` before the NEXT attempt.
    """

    max_consecutive_failures: int = 5
    base_backoff_sec: float = 1.0
    max_backoff_sec: float = 300.0
    _consecutive_failures: int = field(default=0, init=False)
    _blocked_until: float = field(default=0.0, init=False)

    def record_success(self) -> None:
        self._consecutive_failures = 0
        self._blocked_until = 0.0

    def record_failure(self, *, now: float | None = None, retry_after: float | None = None) -> float:
        """Record a failed/rate-limited attempt; returns the computed backoff seconds."""
        ts = float(now if now is not None else time.time())
        self._consecutive_failures += 1
        if retry_after is not None and retry_after > 0:
            backoff = float(retry_after)
        else:
            backoff = min(
                self.max_backoff_sec,
                self.base_backoff_sec * (2 ** (self._consecutive_failures - 1)),
            )
        self._blocked_until = ts + backoff
        return backoff

    def should_block(self, *, now: float | None = None) -> bool:
        ts = float(now if now is not None else time.time())
        return ts < self._blocked_until

    def seconds_remaining(self, *, now: float | None = None) -> float:
        ts = float(now if now is not None else time.time())
        return max(0.0, self._blocked_until - ts)

    def tripped_open(self) -> bool:
        """True once consecutive failures exceed the hard cap (needs manual reset)."""
        return self._consecutive_failures >= self.max_consecutive_failures


class WhaleSharkCircuitBreakers:
    """The single pre-trade + runtime safety gate the order engine consults.

    Wraps the lane's EXISTING guards (``WhaleSharkGuards`` -> drawdown + open
    exposure) rather than duplicating them, and adds the breakers the task spec
    requires that did not previously exist in this lane: stale-feed timeout as an
    explicit breaker result (not just a loop early-return), strike-anchor
    verification, a hard max-position-size-per-window cap, API rate-limit
    backoff, and a manual HALT switch that fails every subsequent check closed
    until explicitly cleared.
    """

    def __init__(
        self,
        config: WhaleSharkConfig,
        guards: WhaleSharkGuards,
        *,
        state_store: PositionStateStore | None = None,
        rate_limiter: RateLimitTracker | None = None,
        max_contracts_per_window: int = 500,
        anchor_mismatch_tolerance_usd: float = DEFAULT_ANCHOR_MISMATCH_TOLERANCE_USD,
    ) -> None:
        self.config = config
        self.guards = guards
        self.state_store = state_store
        self.rate_limiter = rate_limiter or RateLimitTracker()
        self.max_contracts_per_window = max(1, int(max_contracts_per_window))
        self.anchor_mismatch_tolerance_usd = max(0.0, float(anchor_mismatch_tolerance_usd))
        self._halted = False
        self._halt_reason = ""

    # -- manual halt --------------------------------------------------------
    def halt(self, reason: str) -> None:
        """Manually trip the lane closed (unhandled exception, operator action)."""
        self._halted = True
        self._halt_reason = str(reason)
        logger.error("whale_shark circuit breakers: HALTED (%s)", reason)

    def clear_halt(self) -> None:
        self._halted = False
        self._halt_reason = ""

    @property
    def is_halted(self) -> bool:
        return self._halted

    # -- individual breakers --------------------------------------------------
    def check_halted(self) -> BreakerResult:
        if self._halted:
            return BreakerResult(False, REASON_HALTED, self._halt_reason)
        return BreakerResult(True)

    def check_stale_feed(self, live_feeds: Any, *, now: float | None = None) -> BreakerResult:
        """Stale-feed timeout: fails closed if ANY configured feed is too old.

        Delegates to the EXISTING ``WhaleSharkLiveFeeds.feeds_fresh`` (the single
        source of truth for feed staleness) but always returns an explicit
        :class:`BreakerResult` instead of a bare bool, so the audit log always
        records why a cycle was blocked.
        """
        if live_feeds is None:
            return BreakerResult(False, REASON_STALE_FEED, "no live_feeds configured")
        try:
            fresh = bool(live_feeds.feeds_fresh(now))
        except Exception as exc:  # noqa: BLE001 - a feed-health check must fail closed
            logger.warning("whale_shark circuit breakers: feed check raised: %s", exc)
            return BreakerResult(False, REASON_BREAKER_EXCEPTION, str(exc))
        if not fresh:
            return BreakerResult(False, REASON_STALE_FEED, "one or more feeds exceeded staleness cap")
        return BreakerResult(True)

    def check_strike_anchor(
        self, anchor: StrikeAnchor | None, *, live_mid_usd: float | None = None
    ) -> BreakerResult:
        """Strike-anchor mismatch / unverified-strike block.

        An order may ONLY proceed against a strike anchor that is ``usable``
        (``AUTHORITATIVE`` or ``LOCKED`` — see ``features/strike_anchor.py``); a
        ``PENDING``/``STALE`` anchor means the window's TRUE open price is not yet
        known and entering now risks sizing/strike bugs exactly like the
        ``47592.13`` vs ``47575.74`` incident.

        ``live_mid_usd`` is an INDEPENDENT REFERENCE STRIKE for the SAME window
        (e.g. the venue's ``floor_strike``), cross-checked against the anchor
        within ``anchor_mismatch_tolerance_usd``. It must NOT be live spot: spot
        legitimately drifts away from the window-open strike, so passing it would
        block most mid-window entries. Leave it ``None`` when no independent
        reference exists.
        """
        if anchor is None:
            return BreakerResult(False, REASON_ANCHOR_UNVERIFIED, "no strike anchor resolved")
        if not anchor.usable:
            return BreakerResult(
                False, REASON_ANCHOR_UNVERIFIED,
                f"resolution_mode={anchor.resolution_mode.value}",
            )
        if live_mid_usd is not None and anchor.anchor_price is not None:
            drift = abs(float(live_mid_usd) - float(anchor.anchor_price))
            if drift > self.anchor_mismatch_tolerance_usd:
                return BreakerResult(
                    False, REASON_ANCHOR_MISMATCH,
                    f"anchor={anchor.anchor_price:.2f} live_mid={live_mid_usd:.2f} "
                    f"drift={drift:.2f} > tol={self.anchor_mismatch_tolerance_usd:.2f}",
                )
        return BreakerResult(True)

    def check_max_position_size(self, window_id: Any, additional_contracts: int) -> BreakerResult:
        """Hard cap on TOTAL contracts committed to one window, across all orders."""
        existing = 0
        if self.state_store is not None:
            try:
                existing = sum(
                    r.requested_qty for r in self.state_store.non_terminal_in_window(window_id)
                )
            except Exception as exc:  # noqa: BLE001 - a store failure must fail closed
                logger.warning("whale_shark circuit breakers: position-size check raised: %s", exc)
                return BreakerResult(False, REASON_BREAKER_EXCEPTION, str(exc))
        total = existing + max(0, int(additional_contracts))
        if total > self.max_contracts_per_window:
            return BreakerResult(
                False, REASON_MAX_POSITION_SIZE,
                f"existing={existing} + new={additional_contracts} = {total} "
                f"> cap={self.max_contracts_per_window}",
            )
        return BreakerResult(True)

    def check_exposure_and_drawdown(
        self, *, venue: str, asset: str, wallet_balance: float, order_cost_usd: float,
        now: int | None = None,
    ) -> BreakerResult:
        """Delegates to ``WhaleSharkGuards`` (daily drawdown + open-exposure cap)."""
        try:
            ok, reason = self.guards.can_open(
                venue=venue, asset=asset, wallet_balance=wallet_balance,
                order_cost_usd=order_cost_usd, now=now,
            )
        except Exception as exc:  # noqa: BLE001 - guard failure must fail closed
            logger.warning("whale_shark circuit breakers: exposure/drawdown check raised: %s", exc)
            return BreakerResult(False, REASON_BREAKER_EXCEPTION, str(exc))
        if ok:
            return BreakerResult(True)
        reason_code = REASON_DAILY_DRAWDOWN if reason == "daily_drawdown_breached" else (
            REASON_MAX_CONCURRENT_EXPOSURE if reason == "max_open_exposure_pct" else reason
        )
        return BreakerResult(False, reason_code, reason)

    def check_rate_limit(self, *, now: float | None = None) -> BreakerResult:
        """API rate-limit backoff: blocks a new submission during a cooldown."""
        if self.rate_limiter.should_block(now=now):
            remaining = self.rate_limiter.seconds_remaining(now=now)
            return BreakerResult(False, REASON_RATE_LIMITED, f"backoff {remaining:.1f}s remaining")
        return BreakerResult(True)

    def check_wallet_sync(
        self, *, expected_balance: float, observed_balance: float | None,
        tolerance_usd: float = 0.01,
    ) -> BreakerResult:
        """Wallet desync guard: a missing or wildly-divergent balance read fails closed."""
        if observed_balance is None:
            return BreakerResult(False, REASON_WALLET_DESYNC, "wallet balance source returned None")
        drift = abs(float(expected_balance) - float(observed_balance))
        if drift > float(tolerance_usd):
            return BreakerResult(
                False, REASON_WALLET_DESYNC,
                f"expected={expected_balance:.4f} observed={observed_balance:.4f} drift={drift:.4f}",
            )
        return BreakerResult(True)

    def run_pretrade(
        self,
        *,
        live_feeds: Any,
        anchor: StrikeAnchor | None,
        window_id: Any,
        additional_contracts: int,
        venue: str,
        asset: str,
        wallet_balance: float,
        order_cost_usd: float,
        live_mid_usd: float | None = None,
        now: float | None = None,
    ) -> BreakerResult:
        """Run EVERY pre-trade breaker in a fixed order; short-circuits on first trip.

        Order: halted / rate-limit / stale-feed (infra), strike-anchor (data
        quality), then position-size and drawdown/exposure (economic) so the
        reason code tells an operator which LAYER failed. Any unexpected
        exception HALTS the lane (fail closed).
        """
        checks = (
            self.check_halted,
            lambda: self.check_rate_limit(now=now),
            lambda: self.check_stale_feed(live_feeds, now=now),
            lambda: self.check_strike_anchor(anchor, live_mid_usd=live_mid_usd),
            lambda: self.check_max_position_size(window_id, additional_contracts),
            lambda: self.check_exposure_and_drawdown(
                venue=venue, asset=asset, wallet_balance=wallet_balance,
                order_cost_usd=order_cost_usd, now=int(now) if now is not None else None,
            ),
        )
        for check in checks:
            try:
                result = check()
            except Exception as exc:  # noqa: BLE001 - never let a breaker crash the engine
                logger.error("whale_shark circuit breakers: pretrade check raised: %s", exc)
                self.halt(f"unhandled breaker exception: {exc}")
                return BreakerResult(False, REASON_BREAKER_EXCEPTION, str(exc))
            if not result.ok:
                return result
        return BreakerResult(True)


__all__ = [
    "DEFAULT_ANCHOR_MISMATCH_TOLERANCE_USD",
    "REASON_ANCHOR_MISMATCH",
    "REASON_ANCHOR_UNVERIFIED",
    "REASON_BREAKER_EXCEPTION",
    "REASON_DAILY_DRAWDOWN",
    "REASON_HALTED",
    "REASON_MAX_CONCURRENT_EXPOSURE",
    "REASON_MAX_POSITION_SIZE",
    "REASON_OK",
    "REASON_RATE_LIMITED",
    "REASON_STALE_FEED",
    "REASON_WALLET_DESYNC",
    "BreakerResult",
    "RateLimitTracker",
    "WhaleSharkCircuitBreakers",
]
