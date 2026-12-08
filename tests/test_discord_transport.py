"""Tests for the self-healing Discord transport (``discord_transport``)."""

from __future__ import annotations

import pytest

from btc_edge.discord_transport import (
    BreakerState,
    CircuitBreaker,
    DiscordTransport,
    backoff_delay,
    mask_url,
)

WEBHOOK = "https://discord.com/api/webhooks/123/tok"
CHANNEL = "999888777"


# --------------------------------------------------------------------------- #
# Exponential backoff + jitter
# --------------------------------------------------------------------------- #
def test_backoff_is_exponential():
    assert backoff_delay(1, base=0.5, jitter=False) == 0.5
    assert backoff_delay(2, base=0.5, jitter=False) == 1.0
    assert backoff_delay(3, base=0.5, jitter=False) == 2.0


def test_backoff_is_capped():
    assert backoff_delay(50, base=0.5, cap=30, jitter=False) == 30


def test_backoff_jitter_stays_within_bounds():
    for attempt in (1, 2, 3, 8):
        lo = backoff_delay(attempt, base=1.0, cap=60, jitter=True, rand=lambda: 0.0)
        hi = backoff_delay(attempt, base=1.0, cap=60, jitter=True, rand=lambda: 0.999)
        raw = backoff_delay(attempt, base=1.0, cap=60, jitter=False)
        assert 0.5 * raw <= lo <= raw
        assert 0.5 * raw <= hi <= raw
        assert lo < hi


# --------------------------------------------------------------------------- #
# Circuit breaker
# --------------------------------------------------------------------------- #
class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def test_breaker_opens_after_threshold_and_fast_fails():
    cb = CircuitBreaker(threshold=3, reset_sec=60)
    key = "dest"
    assert cb.state(key) is BreakerState.CLOSED
    for _ in range(2):
        cb.record_failure(key)
    assert cb.allow(key) is True  # still closed
    cb.record_failure(key)
    assert cb.state(key) is BreakerState.OPEN
    assert cb.allow(key) is False  # fast-fail while open
    assert cb.trips == 1


def test_breaker_half_opens_after_reset_and_recovers():
    clock = _Clock()
    cb = CircuitBreaker(threshold=1, reset_sec=30, now_fn=clock)
    cb.record_failure("d")
    assert cb.allow("d") is False
    clock.t = 31.0
    assert cb.state("d") is BreakerState.HALF_OPEN
    assert cb.allow("d") is True          # one probe allowed
    assert cb.allow("d") is False         # probe already in flight
    cb.record_success("d")
    assert cb.state("d") is BreakerState.CLOSED
    assert cb.allow("d") is True


def test_breaker_success_clears_failure_count():
    cb = CircuitBreaker(threshold=3)
    cb.record_failure("d")
    cb.record_failure("d")
    cb.record_success("d")
    cb.record_failure("d")
    assert cb.state("d") is BreakerState.CLOSED


def test_breaker_snapshot_reports_trips():
    cb = CircuitBreaker(threshold=1)
    cb.record_failure("a")
    snap = cb.snapshot()
    assert snap["trips"] == 1 and "a" in snap["open"]


# --------------------------------------------------------------------------- #
# Transport: 429 backoff
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_429_honours_retry_after_then_succeeds():
    calls: list[tuple] = []
    slept: list[float] = []

    async def send(url, data, files=None):
        calls.append((url, data))
        if len(calls) == 1:
            return 429, {"retry-after": "0.25"}, "{}"
        return 200, {}, '{"id": "555"}'

    async def sleep(sec):
        slept.append(sec)

    t = DiscordTransport(bot_token="", send=send, sleep=sleep, max_attempts=3)
    res = await t.send(data={"content": "hi"}, url=WEBHOOK, key="live_calls")
    assert res.ok and res.status == 200 and res.attempts == 2
    assert res.message_id == "555"
    assert slept == [0.25]  # honoured retry-after exactly


@pytest.mark.asyncio
async def test_429_without_retry_after_uses_backoff():
    calls = []
    slept: list[float] = []

    async def send(url, data, files=None):
        calls.append(url)
        if len(calls) == 1:
            return 429, {}, "{}"
        return 204, {}, ""

    async def sleep(sec):
        slept.append(sec)

    t = DiscordTransport(bot_token="", send=send, sleep=sleep, max_attempts=2)
    res = await t.send(data={}, url=WEBHOOK)
    assert res.ok
    assert len(slept) == 1 and slept[0] > 0


@pytest.mark.asyncio
async def test_5xx_is_retried_then_succeeds():
    calls = []

    async def send(url, data, files=None):
        calls.append(url)
        return (503, {}, "down") if len(calls) < 3 else (200, {}, '{"id":"1"}')

    async def sleep(_sec):
        return None

    t = DiscordTransport(bot_token="", send=send, sleep=sleep, max_attempts=3)
    res = await t.send(data={}, url=WEBHOOK)
    assert res.ok and res.attempts == 3 and len(calls) == 3


@pytest.mark.asyncio
async def test_non_retryable_status_is_not_retried():
    calls = []

    async def send(url, data, files=None):
        calls.append(url)
        return 400, {}, "bad request"

    async def sleep(_sec):
        return None

    t = DiscordTransport(bot_token="bot-token", send=send, sleep=sleep, max_attempts=3)
    res = await t.send(data={}, url=WEBHOOK)  # no channel_id -> no fallback candidate
    assert not res.ok and res.status == 400 and len(calls) == 1
    assert res.reason == "http_400"


# --------------------------------------------------------------------------- #
# Transport: dead-webhook -> bot fallback
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_dead_webhook_falls_back_to_bot():
    webhook_calls: list[str] = []
    bot_calls: list[str] = []

    async def send(url, data, files=None):
        webhook_calls.append(url)
        return 404, {}, "Unknown Webhook"

    async def bot_send(channel_id, data, files=None):
        bot_calls.append(channel_id)
        return 200, {}, '{"id": "777"}'

    async def sleep(_sec):
        return None

    t = DiscordTransport(bot_token="bot-token", send=send, bot_send=bot_send, sleep=sleep)
    res = await t.send(data={"content": "call"}, url=WEBHOOK, channel_id=CHANNEL, key="live_calls")
    assert res.ok and res.used_bot_fallback is True
    assert res.message_id == "777"
    assert len(webhook_calls) == 1 and bot_calls == [CHANNEL]


@pytest.mark.asyncio
async def test_403_webhook_falls_back_to_bot():
    async def send(url, data, files=None):
        return 403, {}, "Missing Permissions"

    async def bot_send(channel_id, data, files=None):
        return 200, {}, '{"id": "888"}'

    async def sleep(_sec):
        return None

    t = DiscordTransport(bot_token="tok", send=send, bot_send=bot_send, sleep=sleep)
    res = await t.send(data={}, url=WEBHOOK, channel_id=CHANNEL)
    assert res.ok and res.used_bot_fallback is True


@pytest.mark.asyncio
async def test_bot_only_when_no_webhook():
    async def bot_send(channel_id, data, files=None):
        return 200, {}, '{"id": "9"}'

    t = DiscordTransport(bot_token="tok", bot_send=bot_send)
    res = await t.send(data={}, channel_id=CHANNEL)
    assert res.ok and res.used_bot_fallback is False


@pytest.mark.asyncio
async def test_no_destination_reports_cleanly():
    t = DiscordTransport(bot_token="")
    res = await t.send(data={})
    assert res.ok is False and res.reason == "no_destination"


@pytest.mark.asyncio
async def test_breaker_fast_fails_without_calling_send():
    calls = []

    async def send(url, data, files=None):
        calls.append(url)
        return 500, {}, "boom"

    async def sleep(_sec):
        return None

    cb = CircuitBreaker(threshold=1, reset_sec=999)
    t = DiscordTransport(bot_token="", send=send, sleep=sleep, breaker=cb, max_attempts=1)
    first = await t.send(data={}, url=WEBHOOK)
    assert not first.ok and len(calls) == 1
    second = await t.send(data={}, url=WEBHOOK)
    assert second.reason == "circuit_open"
    assert len(calls) == 1  # never hit the network again


@pytest.mark.asyncio
async def test_transport_exception_is_retried_then_fails():
    calls = []

    async def send(url, data, files=None):
        calls.append(url)
        raise RuntimeError("connection reset")

    async def sleep(_sec):
        return None

    t = DiscordTransport(bot_token="", send=send, sleep=sleep, max_attempts=2)
    res = await t.send(data={}, url=WEBHOOK)
    assert not res.ok and len(calls) == 2


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def test_mask_url_never_leaks_token():
    masked = mask_url(WEBHOOK)
    assert "tok" not in masked and "<redacted>" in masked
    assert mask_url("") == "<empty>"
    assert mask_url("not-a-url") == "<configured>"


@pytest.mark.asyncio
async def test_probe_webhook_rejects_malformed_url():
    t = DiscordTransport(bot_token="tok")
    alive, ch = await t.probe_webhook("https://example.com/not-a-webhook")
    assert alive is False and ch == ""


# --------------------------------------------------------------------------- #
# Telemetry counters (exposed at runtime via DiscordTransport.stats())
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_counters_track_success():
    async def send(url, data, files=None):
        return 200, {}, '{"id": "1"}'

    t = DiscordTransport(bot_token="", send=send)
    await t.send(data={}, url=WEBHOOK)
    assert t.counters["sends"] == 1
    assert t.counters["ok"] == 1
    assert t.counters["failures"] == 0


@pytest.mark.asyncio
async def test_counters_track_bot_fallback():
    async def send(url, data, files=None):
        return 404, {}, "gone"

    async def bot_send(channel_id, data, files=None):
        return 200, {}, '{"id": "2"}'

    async def sleep(_sec):
        return None

    t = DiscordTransport(bot_token="tok", send=send, bot_send=bot_send, sleep=sleep)
    await t.send(data={}, url=WEBHOOK, channel_id=CHANNEL)
    assert t.counters["bot_fallbacks"] == 1
    assert t.counters["ok"] == 1


@pytest.mark.asyncio
async def test_counters_track_429_retries():
    calls = []

    async def send(url, data, files=None):
        calls.append(url)
        if len(calls) == 1:
            return 429, {"retry-after": "0"}, "{}"
        return 200, {}, '{"id": "3"}'

    async def sleep(_sec):
        return None

    t = DiscordTransport(bot_token="", send=send, sleep=sleep, max_attempts=3)
    await t.send(data={}, url=WEBHOOK)
    assert t.counters["retries_429"] == 1
    assert t.counters["ok"] == 1


@pytest.mark.asyncio
async def test_counters_track_5xx_retries():
    calls = []

    async def send(url, data, files=None):
        calls.append(url)
        return (500, {}, "boom") if len(calls) == 1 else (200, {}, '{"id":"4"}')

    async def sleep(_sec):
        return None

    t = DiscordTransport(bot_token="", send=send, sleep=sleep, max_attempts=2)
    await t.send(data={}, url=WEBHOOK)
    assert t.counters["retries_5xx"] == 1


@pytest.mark.asyncio
async def test_counters_track_circuit_open_skips():
    async def send(url, data, files=None):
        return 500, {}, "boom"

    async def sleep(_sec):
        return None

    cb = CircuitBreaker(threshold=1, reset_sec=999)
    t = DiscordTransport(bot_token="", send=send, sleep=sleep, breaker=cb, max_attempts=1)
    await t.send(data={}, url=WEBHOOK)
    await t.send(data={}, url=WEBHOOK)  # breaker open -> skipped
    assert t.counters["circuit_open_skips"] == 1
    assert t.counters["failures"] == 2


def test_stats_exposes_counters_and_breaker():
    t = DiscordTransport(bot_token="tok")
    snap = t.stats()
    assert set(snap["counters"]) == {
        "sends", "ok", "failures", "bot_fallbacks",
        "retries_429", "retries_5xx", "circuit_open_skips",
    }
    assert snap["breaker"]["trips"] == 0
    assert snap["bot_sender_available"] is True
    assert snap["max_attempts"] >= 1


