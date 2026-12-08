"""Self-healing Discord transport: circuit breaker, 429 backoff+jitter, bot fallback.

This is the single low-level egress used for every outbound Discord REST call in the
cockpit. It is deliberately framework-free (asyncio + ``httpx``) and fully injectable
so it can be unit tested without touching the network.

Guarantees
----------
* **Retryable faults** (429, 5xx, transport errors) are retried with *exponential
  backoff + full jitter*; a 429 always honours Discord's ``retry-after`` first.
* **Dead/unauthorised webhooks** (``403``/``404``) fall back immediately to a
  direct bot-token ``POST /channels/{id}/messages`` so a live call is never lost.
* **Circuit breaker** per destination trips open after N consecutive faults, fast
  fails while open, then probes half-open — so a sustained outage cannot pin the
  engine loop against a dead endpoint.
* **Webhook health probe** (``GET /webhooks/{id}/{token}``) for idempotent repair.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

logger = logging.getLogger(__name__)

API_BASE = "https://discord.com/api/v10"
USER_AGENT = "BlackPearlTransport/1.0 (+https://blackpearl-live.duckdns.org)"
TIMEOUT_SEC = 3.0

#: tunables (env-overridable; sane defaults for a 15M desk)
MAX_ATTEMPTS = int(os.getenv("DISCORD_HTTP_MAX_ATTEMPTS", "3"))
BACKOFF_BASE_SEC = float(os.getenv("DISCORD_BACKOFF_BASE_SEC", "0.5"))
BACKOFF_CAP_SEC = float(os.getenv("DISCORD_BACKOFF_CAP_SEC", "30"))
BREAKER_THRESHOLD = int(os.getenv("DISCORD_BREAKER_THRESHOLD", "5"))
BREAKER_RESET_SEC = float(os.getenv("DISCORD_BREAKER_RESET_SEC", "60"))

#: HTTP statuses worth another attempt (transient).
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
#: HTTP statuses that mean "this webhook is gone" -> use the bot sender instead.
FALLBACK_STATUS = frozenset({403, 404})

__all__ = [
    "API_BASE",
    "BACKOFF_BASE_SEC",
    "BACKOFF_CAP_SEC",
    "BREAKER_RESET_SEC",
    "BREAKER_THRESHOLD",
    "FALLBACK_STATUS",
    "RETRYABLE_STATUS",
    "BreakerState",
    "CircuitBreaker",
    "DiscordTransport",
    "TransportResult",
    "backoff_delay",
    "mask_url",
]


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


def mask_url(url: str) -> str:
    """Mask a webhook URL so its token is never logged (shared with the mirror)."""
    if not url:
        return "<empty>"
    parts = str(url).split("/")
    if len(parts) >= 6:
        return "/".join(parts[:5]) + "/<redacted>"
    return "<configured>"


def backoff_delay(
    attempt: int,
    *,
    base: float = BACKOFF_BASE_SEC,
    cap: float = BACKOFF_CAP_SEC,
    jitter: bool = True,
    rand: Callable[[], float] = random.random,
) -> float:
    """Exponential backoff with *full jitter*, clamped to ``cap``.

    ``attempt`` is 1-based: attempt 1 -> ``base``, attempt 2 -> ``2*base``, ...
    Jitter uses ``0.5 + 0.5*rand()`` so the delay is 50-100% of the capped value —
    enough spread to avoid a thundering herd while never collapsing to zero.
    """
    raw = min(float(cap), float(base) * (2 ** max(0, int(attempt) - 1)))
    if not jitter:
        return raw
    return min(float(cap), raw * (0.5 + 0.5 * float(rand())))


class CircuitBreaker:
    """Per-destination circuit breaker with an injectable clock (fully testable).

    States
    ------
    ``closed``     -> traffic flows; consecutive failures are counted.
    ``open``       -> fast-fail until ``reset_sec`` elapses (no HTTP attempted).
    ``half_open``  -> one probe is allowed; success closes, failure re-opens.
    """

    def __init__(
        self,
        *,
        threshold: int = BREAKER_THRESHOLD,
        reset_sec: float = BREAKER_RESET_SEC,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.threshold = max(1, int(threshold))
        self.reset_sec = max(0.0, float(reset_sec))
        self._now = now_fn or time.monotonic
        self._failures: dict[str, int] = {}
        self._opened_at: dict[str, float] = {}
        self._half_open: set[str] = set()
        self.trips = 0  # total open transitions (telemetry)

    def state(self, key: str) -> BreakerState:
        if key not in self._opened_at:
            return BreakerState.CLOSED
        if self._now() - self._opened_at[key] >= self.reset_sec:
            return BreakerState.HALF_OPEN
        return BreakerState.OPEN

    def allow(self, key: str) -> bool:
        """True when a request may proceed (flips OPEN -> HALF_OPEN on probe)."""
        st = self.state(key)
        if st is BreakerState.CLOSED:
            return True
        if st is BreakerState.HALF_OPEN:
            if key in self._half_open:
                # A probe is already in flight; keep fast-failing.
                return False
            self._half_open.add(key)
            logger.info("discord transport: breaker half-open probe on %s", key)
            return True
        return False

    def record_success(self, key: str) -> None:
        self._failures.pop(key, None)
        self._opened_at.pop(key, None)
        self._half_open.discard(key)

    def record_failure(self, key: str) -> None:
        self._half_open.discard(key)
        fails = self._failures.get(key, 0) + 1
        self._failures[key] = fails
        if fails >= self.threshold:
            if key not in self._opened_at:
                self.trips += 1
                logger.warning("discord transport: breaker OPEN on %s after %d failures",
                               key, fails)
            self._opened_at[key] = self._now()

    def reset(self, key: str | None = None) -> None:
        if key is None:
            self._failures.clear()
            self._opened_at.clear()
            self._half_open.clear()
            return
        self._failures.pop(key, None)
        self._opened_at.pop(key, None)
        self._half_open.discard(key)

    def snapshot(self) -> dict[str, Any]:
        return {
            "trips": self.trips,
            "open": sorted(self._opened_at),
            "failures": {k: v for k, v in self._failures.items() if v},
        }


async def _default_webhook_send(
    url: str, data: dict[str, Any], files: dict[str, Any] | None = None
) -> tuple[int, dict[str, str], str]:
    import httpx

    async with httpx.AsyncClient(timeout=TIMEOUT_SEC) as cli:
        if files:
            resp = await cli.post(url, data=data, files=files)
        else:
            resp = await cli.post(url, json=data)
        return resp.status_code, dict(resp.headers), resp.text


async def _default_bot_send(
    channel_id: str, data: dict[str, Any], files: dict[str, Any] | None = None
) -> tuple[int, dict[str, str], str]:
    import httpx

    url = f"{API_BASE}/channels/{channel_id}/messages"
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    headers = {"Authorization": f"Bot {token}", "User-Agent": USER_AGENT}
    async with httpx.AsyncClient(timeout=TIMEOUT_SEC) as cli:
        if files:
            resp = await cli.post(url, data=data, files=files, headers=headers)
        else:
            resp = await cli.post(url, json=data, headers=headers)
        return resp.status_code, dict(resp.headers), resp.text


def _retry_after(headers: dict[str, str]) -> float | None:
    for name in ("retry-after", "x-ratelimit-reset-after"):
        raw = headers.get(name)
        if raw:
            try:
                return max(0.0, float(raw))
            except (TypeError, ValueError):
                continue
    return None


def _extract_id(body: str) -> str:
    try:
        import json

        return str((json.loads(body or "{}") or {}).get("id") or "")
    except Exception:  # noqa: BLE001 - a malformed body must never raise
        return ""


class DiscordTransport:
    """Resilient Discord egress with a webhook -> bot fallback ladder.

    A single :meth:`send` walks the candidate ladder ``[webhook, bot]``: each
    candidate is independently breaker-guarded, retried on transient faults, and
    abandoned for the next candidate on a dead-endpoint status. Only when every
    candidate is open or exhausted is the message reported as failed (so the caller
    can dead-letter it) — a live call is never silently dropped.
    """

    def __init__(
        self,
        *,
        bot_token: str | None = None,
        send: Callable[..., Awaitable[tuple[int, dict[str, str], str]]] | None = None,
        bot_send: Callable[..., Awaitable[tuple[int, dict[str, str], str]]] | None = None,
        breaker: CircuitBreaker | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        now_fn: Callable[[], float] | None = None,
        max_attempts: int | None = None,
    ) -> None:
        self._bot_token = (
            bot_token if bot_token is not None else os.getenv("DISCORD_BOT_TOKEN", "")
        ).strip()
        self._send = send or _default_webhook_send
        self._bot_send = bot_send or _default_bot_send
        self._breaker = breaker or CircuitBreaker(now_fn=now_fn)
        self._sleep = sleep or asyncio.sleep
        self.max_attempts = max(1, int(max_attempts if max_attempts is not None else MAX_ATTEMPTS))
        #: Cumulative delivery counters (exposed as runtime telemetry).
        self.counters: dict[str, int] = {
            "sends": 0,
            "ok": 0,
            "failures": 0,
            "bot_fallbacks": 0,
            "retries_429": 0,
            "retries_5xx": 0,
            "circuit_open_skips": 0,
        }

    @property
    def breaker(self) -> CircuitBreaker:
        return self._breaker

    @property
    def has_bot(self) -> bool:
        return bool(self._bot_token)

    def stats(self) -> dict[str, Any]:
        """Snapshot of delivery counters + breaker state for health/status payloads."""
        return {
            "counters": dict(self.counters),
            "breaker": self._breaker.snapshot(),
            "bot_sender_available": self.has_bot,
            "max_attempts": self.max_attempts,
        }

    def _candidates(self, url: str, channel_id: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        if url:
            out.append(("webhook", url))
        if channel_id and self._bot_token:
            out.append(("bot", channel_id))
        return out

    async def send(
        self,
        *,
        data: dict[str, Any],
        files: dict[str, Any] | None = None,
        url: str = "",
        channel_id: str = "",
        key: str = "",
    ) -> TransportResult:
        """Deliver one payload, walking the fallback ladder. Never raises."""
        candidates = self._candidates(url, channel_id)
        if not candidates:
            return TransportResult(ok=False, status=0, reason="no_destination")
        self.counters["sends"] += 1

        result = TransportResult(ok=False, status=0)
        any_allowed = False
        last_status = 0
        total_attempts = 0

        for kind, target in candidates:
            dest = f"bot:{target}" if kind == "bot" else target
            if not self._breaker.allow(dest):
                self.counters["circuit_open_skips"] += 1
                result.breaker_state = self._breaker.state(dest).value
                continue
            any_allowed = True
            for attempt in range(1, self.max_attempts + 1):
                total_attempts += 1
                try:
                    if kind == "bot":
                        status, headers, body = await self._bot_send(target, data, files)
                    else:
                        status, headers, body = await self._send(target, data, files)
                except Exception as exc:  # noqa: BLE001 - transport faults are retryable
                    status, headers, body = 0, {}, f"transport_error: {exc}"

                last_status = status
                result.status = status
                result.headers = headers
                result.body = str(body)[:2000]
                result.attempts = total_attempts
                result.breaker_state = self._breaker.state(dest).value

                if status in (200, 201, 204):
                    self._breaker.record_success(dest)
                    result.ok = True
                    result.message_id = _extract_id(body)
                    result.used_bot_fallback = kind == "bot" and bool(url)
                    result.breaker_state = self._breaker.state(dest).value
                    self.counters["ok"] += 1
                    if result.used_bot_fallback:
                        self.counters["bot_fallbacks"] += 1
                    return result

                if status == 429:
                    self.counters["retries_429"] += 1
                    wait = _retry_after(headers)
                    if wait is None:
                        wait = backoff_delay(attempt)
                    logger.warning("discord transport: 429 on %s, backing off %.2fs (attempt %d)",
                                   dest if kind == "bot" else mask_url(target), wait, attempt)
                    await self._sleep(wait)
                    continue

                if status in RETRYABLE_STATUS or status == 0:
                    self.counters["retries_5xx"] += 1
                    await self._sleep(backoff_delay(attempt))
                    continue

                # Non-retryable (400/401/...) -> stop retrying this candidate.
                self._breaker.record_failure(dest)
                result.reason = f"http_{status}"
                break

            # Candidate exhausted: trip its breaker and fall through to the next one.
            self._breaker.record_failure(dest)
            if kind == "webhook" and len(candidates) > 1:
                logger.warning(
                    "discord transport: webhook HTTP %s on %s -> falling back to bot send",
                    last_status, key or mask_url(target),
                )
            result.reason = result.reason or f"http_{last_status}"

        if not any_allowed:
            result.reason = "circuit_open"
        elif not result.reason:
            result.reason = "exhausted"
        pick = f"bot:{channel_id}" if channel_id else url
        if pick:
            result.breaker_state = self._breaker.state(pick).value
        self.counters["failures"] += 1
        return result

    async def probe_webhook(self, url: str) -> tuple[bool, str]:
        """``GET /webhooks/{id}/{token}`` -> ``(alive, channel_id)``."""
        import re

        m = re.search(r"/webhooks/(\d+)/([\w-]+)", url or "")
        if not m:
            return False, ""
        import httpx

        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_SEC) as cli:
                resp = await cli.get(
                    f"{API_BASE}/webhooks/{m.group(1)}/{m.group(2)}",
                    headers={"User-Agent": USER_AGENT},
                )
            if resp.status_code != 200:
                return False, ""
            return True, str((resp.json() or {}).get("channel_id") or "")
        except Exception as exc:  # noqa: BLE001
            logger.debug("discord transport: probe failed for %s: %s", mask_url(url), exc)
            return False, ""




@dataclass(slots=True)
class TransportResult:
    """Outcome of one logical send (after retries/fallback)."""

    ok: bool
    status: int
    attempts: int = 0
    used_bot_fallback: bool = False
    breaker_state: str = BreakerState.CLOSED.value
    reason: str = ""
    body: str = ""
    message_id: str = ""
    headers: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "attempts": self.attempts,
            "used_bot_fallback": self.used_bot_fallback,
            "breaker_state": self.breaker_state,
            "reason": self.reason,
            "message_id": self.message_id,
        }

