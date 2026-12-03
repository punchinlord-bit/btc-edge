"""Token-bucket rate limiting for the Quartermaster's REST write calls."""

from __future__ import annotations

import threading
import time


class TokenBucket:
    """A simple thread-safe token bucket (refill rate + burst capacity)."""

    def __init__(self, rate_per_sec: float, capacity: float) -> None:
        self._rate = float(rate_per_sec)
        self._capacity = float(capacity)
        self._tokens = float(capacity)
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def try_acquire(self, tokens: float = 1.0) -> bool:
        """Consume ``tokens`` if available now; return False otherwise (never blocks)."""
        with self._lock:
            now = time.monotonic()
            elapsed = now - self._last
            self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
            self._last = now
            if self._tokens >= tokens:
                self._tokens -= tokens
                return True
            return False


class RestWriteRateLimiter:
    """Per-wallet + global guard so cancel/replace loops can't storm ``POST``/``DELETE``.

    ``global_bucket`` enforces an aggregate write rate across all wallets;
    ``_wallet_buckets`` enforces a per-wallet rate so one wallet can't starve the
    others. ``min_interval_sec`` adds a hard floor between consecutive writes per
    wallet.
    """

    def __init__(
        self,
        *,
        global_rate_per_sec: float = 5.0,
        global_capacity: float = 5.0,
        wallet_rate_per_sec: float = 2.0,
        wallet_capacity: float = 2.0,
        min_interval_sec: float = 0.2,
    ) -> None:
        self.global_bucket = TokenBucket(global_rate_per_sec, global_capacity)
        self._wallet_rate = wallet_rate_per_sec
        self._wallet_capacity = wallet_capacity
        self._min_interval = min_interval_sec
        self._lock = threading.Lock()
        self._wallet_buckets: dict[str, TokenBucket] = {}
        self._last_write_ms: dict[str, float] = {}

    def _wallet_bucket(self, wallet_id: str) -> TokenBucket:
        with self._lock:
            bucket = self._wallet_buckets.get(wallet_id)
            if bucket is None:
                bucket = TokenBucket(self._wallet_rate, self._wallet_capacity)
                self._wallet_buckets[wallet_id] = bucket
            return bucket

    def allow_write(self, wallet_id: str) -> bool:
        """True when a REST write is allowed now for ``wallet_id`` (all buckets ok)."""
        now = time.monotonic()
        with self._lock:
            last = self._last_write_ms.get(wallet_id, 0.0)
            if last > 0 and (now - last) < self._min_interval:
                return False
        if not self.global_bucket.try_acquire(1.0):
            return False
        if not self._wallet_bucket(wallet_id).try_acquire(1.0):
            return False
        with self._lock:
            self._last_write_ms[wallet_id] = now
        return True


__all__ = ["RestWriteRateLimiter", "TokenBucket"]
