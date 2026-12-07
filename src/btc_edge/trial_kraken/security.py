"""Trial Kraken AppSec helpers — per-IP rate limiting, session + CSRF tokens.

Lightweight and dependency-free so the public-trial lane can enforce authz and
throttle abuse without pulling in a full session framework. Sessions + CSRF
tokens are random (``secrets.token_urlsafe``) and compared in constant time.
"""

from __future__ import annotations

import hmac
import secrets
import time
from collections import defaultdict, deque
from typing import Any


class RateLimiter:
    """Per-key sliding-window rate limiter (in-memory)."""

    def __init__(self, *, max_requests: int = 5, window_sec: float = 60.0) -> None:
        self.max_requests = max_requests
        self.window_sec = window_sec
        self._hits: dict[str, deque] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        q = self._hits[key]
        while q and now - q[0] > self.window_sec:
            q.popleft()
        if len(q) >= self.max_requests:
            return False
        q.append(now)
        return True


class SessionStore:
    """In-memory session tokens -> user_id, with expiry."""

    def __init__(self, ttl_sec: float = 3600.0) -> None:
        self.ttl_sec = ttl_sec
        self._sessions: dict[str, dict[str, Any]] = {}

    def create(self, user_id: str) -> str:
        token = secrets.token_urlsafe(32)
        self._sessions[token] = {"user_id": user_id, "expires": time.time() + self.ttl_sec}
        return token

    def get(self, token: str) -> str | None:
        sess = self._sessions.get(token)
        if sess is None:
            return None
        if time.time() > sess["expires"]:
            self._sessions.pop(token, None)
            return None
        return sess["user_id"]

    def delete(self, token: str) -> None:
        self._sessions.pop(token, None)


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def csrf_valid(token: str, expected: str) -> bool:
    if not token or not expected:
        return False
    return hmac.compare_digest(token, expected)


__all__ = ["RateLimiter", "SessionStore", "csrf_valid", "new_csrf_token"]
