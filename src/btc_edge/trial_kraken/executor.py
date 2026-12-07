"""Trial Kraken high-speed fan-out copy execution engine.

Fans whale signals (``new_pick`` / ``position_sold`` / ``full_reversal``) to every
ACTIVE, copy-enabled, verified trial user — isolated from the paid channel.
Guards: ``asyncio.Semaphore(25)`` pool, per-user token bucket + 429 backoff,
deterministic ``client_order_id`` idempotency, slippage-capped limits, and
sequential SELL-before-BUY on a FULL_REVERSAL.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

KALSHI_BASIC_WRITES_PER_SEC = 10.0
MAX_CONCURRENCY = 25
ORDER_TTL_SEC = 10


class TokenBucket:
    """Minimal thread-safe token bucket."""

    def __init__(self, rate_per_sec: float, capacity: float) -> None:
        self._rate = rate_per_sec
        self._capacity = capacity
        self._tokens = float(capacity)
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def try_acquire(self, tokens: float = 1.0) -> bool:
        with self._lock:
            now = time.monotonic()
            self._tokens = min(self._capacity, self._tokens + (now - self._last) * self._rate)
            self._last = now
            if self._tokens >= tokens:
                self._tokens -= tokens
                return True
            return False


@dataclass(slots=True)
class FanoutResult:
    attempted: int = 0
    submitted: int = 0
    skipped_risk: int = 0
    failed: int = 0
    duplicates: int = 0
    results: list[dict[str, Any]] = field(default_factory=list)


class TrialKrakenExecutor:
    """Fans a whale signal out to active trial users (isolated, rate-limited)."""

    def __init__(
        self,
        *,
        store: Any,
        submit_fn: Callable[..., Any],
        semaphore: asyncio.Semaphore | None = None,
        global_bucket: TokenBucket | None = None,
        webhook_fn: Callable[..., Any] | None = None,
    ) -> None:
        self.store = store
        self.submit_fn = submit_fn
        self.semaphore = semaphore or asyncio.Semaphore(MAX_CONCURRENCY)
        self.global_bucket = global_bucket or TokenBucket(KALSHI_BASIC_WRITES_PER_SEC, 10.0)
        self.webhook_fn = webhook_fn
        self._user_buckets: dict[str, TokenBucket] = {}

    def _user_bucket(self, user_id: str) -> TokenBucket:
        b = self._user_buckets.get(user_id)
        if b is None:
            b = TokenBucket(2.0, 2.0)
            self._user_buckets[user_id] = b
        return b

    def _client_order_id(self, whale_signal_id: str, user_id: str) -> str:
        return f"tk-{whale_signal_id}-{user_id[:8]}"

    def _size(self, user: dict[str, Any], price_cents: int) -> int:
        cfg = user
        if cfg.get("allocation_mode") == "PERCENT_BALANCE":
            balance_cents = int((cfg.get("wallet") or {}).get("cached_balance_cents", 0))
            wager = balance_cents * float(cfg.get("balance_percent", 5.0)) / 100.0
        else:
            wager = float(cfg.get("fixed_wager_cents", 1000))
        price = max(1, int(price_cents)) / 100.0
        return max(1, int(wager / price))

    def _limit_price(self, whale_price_cents: int, max_slippage_cents: int, *, sell: bool) -> int:
        if sell:
            return max(1, int(whale_price_cents) - int(max_slippage_cents))
        return min(99, int(whale_price_cents) + int(max_slippage_cents))

    async def _submit_with_backoff(self, ticker: str, side: str, action: str,
                                   contracts: int, limit_cents: int, cid: str) -> dict[str, Any]:
        for attempt in range(3):
            try:
                resp = await self.submit_fn(
                    ticker=ticker, side=side, action=action, count=contracts,
                    price=limit_cents / 100.0, client_order_id=cid,
                    expiration_ts=int(time.time()) + ORDER_TTL_SEC,
                )
                return {"status": "ok", "resp": resp}
            except Exception as exc:  # noqa: BLE001 - isolate one user's failure
                if "429" in str(exc):
                    await asyncio.sleep(2 ** attempt * 0.25)
                    continue
                return {"status": "failed", "error": str(exc)[:160]}
        return {"status": "failed", "error": "429 retry exhausted"}

    async def fanout(self, event_kind: str, ticker: str, side: str, whale_price_cents: int,
                     whale_signal_id: str, *, flip: bool = False) -> FanoutResult:
        # Admin Kraken Mode OFF -> skip trial fan-out entirely (no orders).
        from btc_edge.squid.kraken_mode import is_kraken_mode_enabled

        if not is_kraken_mode_enabled():
            logger.info("KRAKEN_MODE_OFF_SKIP trial fanout ticker=%s", ticker)
            return FanoutResult(attempted=0, skipped_risk=0)
        users = await self.store.list_active_copy_users()
        summary = FanoutResult(attempted=len(users))
        tasks = [self._fanout_one(u, event_kind, ticker, side, whale_price_cents,
                                  whale_signal_id, flip) for u in users]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for r in results:
            if isinstance(r, BaseException):
                summary.failed += 1
                summary.results.append({"status": "failed", "error": str(r)[:160]})
                continue
            summary.results.append(r)
            status = r.get("status")
            if status == "submitted":
                summary.submitted += 1
            elif status == "duplicate":
                summary.duplicates += 1
            elif status == "skipped_risk":
                summary.skipped_risk += 1
            elif status == "failed":
                summary.failed += 1
        if self.webhook_fn is not None:
            try:
                await self.webhook_fn(
                    f"⚔️ {summary.submitted} Trial Pirates tailed @ {int(whale_price_cents)}¢ avg "
                    f"({summary.skipped_risk} skipped, {summary.duplicates} dup, {summary.failed} failed)"
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("trial webhook failed: %s", exc)
        return summary

    async def _fanout_one(self, user: dict[str, Any], event_kind: str, ticker: str,
                          side: str, whale_price_cents: int, whale_signal_id: str,
                          flip: bool) -> dict[str, Any]:
        user_id = user["id"]
        # Idempotency: never double-buy the same signal for a user.
        if event_kind in ("new_pick", "full_reversal") and await self.store.has_execution(
            user_id, whale_signal_id
        ):
            return {"status": "duplicate", "user": user_id}
        async with self.semaphore:
            if not self.global_bucket.try_acquire(1.0) or not self._user_bucket(user_id).try_acquire(1.0):
                return {"status": "skipped_risk", "user": user_id, "reason": "rate_limited"}
            max_slip = int(user.get("max_slippage_cents", 4))

            # Sequential SELL-before-BUY on a FULL REVERSAL.
            if flip and event_kind == "full_reversal":
                old_side = "NO" if str(side).upper() == "YES" else "YES"
                sell_limit = self._limit_price(whale_price_cents, max_slip, sell=True)
                cid_sell = self._client_order_id(whale_signal_id + "-exit", user_id)
                await self._submit_with_backoff(ticker, old_side, "sell", 0, sell_limit, cid_sell)

            contracts = self._size(user, whale_price_cents)
            limit_cents = self._limit_price(whale_price_cents, max_slip, sell=False)
            cid = self._client_order_id(whale_signal_id, user_id)
            outcome = await self._submit_with_backoff(ticker, side, "buy", contracts, limit_cents, cid)
            if outcome["status"] != "ok":
                await self.store.record_execution(
                    user_id, whale_signal_id, ticker, "BUY", side.upper(), contracts,
                    limit_cents, status="FAILED", error=outcome.get("error"),
                )
                return {"status": "failed", "user": user_id, "error": outcome.get("error")}
            await self.store.record_execution(
                user_id, whale_signal_id, ticker, "BUY", side.upper(), contracts,
                limit_cents, status="SUBMITTED", order_id=cid,
            )
            return {"status": "submitted", "user": user_id, "contracts": contracts}


__all__ = [
    "FanoutResult",
    "MAX_CONCURRENCY",
    "TokenBucket",
    "TrialKrakenExecutor",
]

