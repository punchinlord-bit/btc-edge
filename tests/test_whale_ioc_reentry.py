"""Regression: whale entry IOC instant reentry (kills the ``cancel_status=none`` trap).

Covers the four reentry guarantees + the group-update generator:
  1. IOC full fill on attempt 1 -> no retry.
  2. IOC partial fill -> attempt 2 submits ONLY the remainder at ``max_dynamic_cents``.
  3. IOC fully unfilled -> exhausts ``max_attempts`` with zero resting orders left.
  4. Expiry cutoff guard blocks reentry when < 35s remain.
  5. Group-update generator strips UUIDs/jargon + never raises on LLM timeout.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from btc_edge.connectors.kalshi_client import KalshiClient


class _FakeIOC(KalshiClient):
    """Fake client that returns scripted ``place_order`` responses."""

    def __init__(self, responses: list[dict]) -> None:
        self._responses = list(responses)
        self.calls: list[dict] = []

    async def place_order(self, **kwargs) -> dict:
        self.calls.append(dict(kwargs))
        return self._responses.pop(0)


def _fill(filled: int, remaining: int, oid: str = "o1") -> dict:
    return {
        "order": {
            "order_id": oid,
            "filled_count": filled,
            "remaining_count": remaining,
            "status": "executed",
        }
    }


def _run(client: _FakeIOC, *, count: int = 10, **kw):
    return asyncio.run(
        KalshiClient.submit_instant_ioc_entry(
            client, "KXBTC15M-TEST", "yes", "buy", count, 0.66,
            max_dynamic_cents=70, base_delay_s=0.0, **kw,
        )
    )


def test_ioc_full_fill_on_attempt_one():
    client = _FakeIOC([_fill(10, 0)])
    result = _run(client)
    assert result["filled_count"] == 10
    assert result["remaining_count"] == 0
    assert len(client.calls) == 1  # no retry fired
    # Attempt 1 used IOC (never GTC/resting).
    assert client.calls[0]["order_type"] == "ioc"
    assert client.calls[0]["price"] == 0.66


def test_ioc_partial_fill_reentry_only_remainder():
    # Attempt 1 fills 5 of 10; attempt 2 must submit ONLY the remaining 5 at 70c.
    client = _FakeIOC([_fill(5, 5), _fill(5, 0, oid="o2")])
    result = _run(client)
    assert result["filled_count"] == 10
    assert result["remaining_count"] == 0
    assert len(client.calls) == 2
    assert client.calls[1]["count"] == 5  # zero double-fill risk
    assert client.calls[1]["price"] == 0.70  # re-sweep at max_dynamic_cents
    # Weighted avg fill price: (5*0.66 + 5*0.70) / 10 = 0.68
    assert abs(result["avg_price"] - 0.68) < 1e-6


def test_ioc_completely_unfilled_exhausts_attempts():
    # Every attempt returns 0 filled / full remainder -> 3 attempts, 0 resting.
    client = _FakeIOC([_fill(0, 10), _fill(0, 10), _fill(0, 10)])
    result = _run(client, max_attempts=3)
    assert result["filled_count"] == 0
    assert result["remaining_count"] == 10
    assert len(client.calls) == 3
    # Every attempt was IOC (never a resting GTC order).
    assert all(c["order_type"] == "ioc" for c in client.calls)


def test_ioc_unfilled_reports_unfilled_not_acknowledged():
    # A 0-filled IOC must surface an EXPLICIT "unfilled" — never a misleading
    # "partially_filled" / "placed" / "acknowledged" that reads as if a wager
    # was actually entered.
    client = _FakeIOC([_fill(0, 10), _fill(0, 10), _fill(0, 10)])
    result = _run(client, max_attempts=3)
    assert result["filled_count"] == 0
    assert result["order"]["status"] == "unfilled"
    assert result["order"]["status"] not in ("partially_filled", "placed", "acknowledged")


def test_ioc_expiry_cutoff_guard_blocks_reentry():
    # Contract has ~10s left (< 35s cutoff) -> abort immediately, zero attempts.
    client = _FakeIOC([])
    result = _run(client, close_ts=time.time() + 10.0)
    assert result["filled_count"] == 0
    assert result["remaining_count"] == 10
    assert len(client.calls) == 0  # no order placed at all


def test_ioc_weighted_avg_price_accurate():
    client = _FakeIOC([_fill(4, 6), _fill(6, 0, oid="o2")])
    result = _run(client)
    # (4*0.66 + 6*0.70) / 10 = (2.64 + 4.20) / 10 = 0.684
    assert abs(result["avg_price"] - 0.684) < 1e-6


# --- group update generator -------------------------------------------------
class _FakeLLM:
    def __init__(self, ok: bool = True, text: str = "", delay: float = 0.0):
        self.ok = ok
        self.text = text
        self.delay = delay

    async def chat(self, messages, **kwargs):
        await asyncio.sleep(self.delay)
        return type("R", (), {"ok": self.ok, "text": self.text})()


def test_group_update_sanitize_strips_uuid_and_jargon():
    from btc_edge.kings_picks.group_update import sanitize

    raw = "cancel of order 3f2504e0-4f89-41d3-9a0c-0305e82c3301 not confirmed (status=resting, cancel_status=none); refusing to retry"
    out = sanitize(raw)
    assert "3f2504e0" not in out
    assert "cancel_status" not in out
    assert "RuntimeError" not in out


def test_group_update_generator_uses_llm_text():
    from btc_edge.kings_picks.group_update import generate_group_update

    llm = _FakeLLM(ok=True, text="We missed the entry, retrying now within the ceiling.")
    receipt = {"ticker": "KXBTC15M-TEST", "filled": 5, "remaining": 5, "max_dynamic_cents": 70}
    text = asyncio.run(generate_group_update(receipt, llm=llm))
    assert "retrying" in text
    assert len(text.split()) <= 120


def test_group_update_generator_times_out_without_raising():
    from btc_edge.kings_picks.group_update import generate_group_update

    # LLM hangs; the hard timeout must fall back deterministically, never raise.
    llm = _FakeLLM(ok=True, text="late", delay=5.0)
    receipt = {"ticker": "KXBTC15M-TEST", "filled": 0, "remaining": 10, "max_dynamic_cents": 70}
    text = asyncio.run(generate_group_update(receipt, llm=llm, timeout=0.1))
    assert "retrying" in text or "missed" in text
    assert "cancel_status" not in text


def test_group_update_fallback_no_jargon():
    from btc_edge.kings_picks.group_update import deterministic_fallback

    text = deterministic_fallback({"ticker": "KXBTC15M-TEST", "remaining": 5, "max_dynamic_cents": 70})
    assert "cancel_status" not in text
    assert "3f2504e0" not in text
    assert len(text.split()) <= 120


def test_schedule_group_update_never_blocks_or_raises():
    from btc_edge.kings_picks.group_update import schedule_group_update

    async def main():
        sent = []

        async def send(text):
            sent.append(text)

        # Under pytest the live-send guard makes this a no-op, but scheduling
        # itself must never raise or block.
        schedule_group_update(
            {"ticker": "KXBTC15M-TEST", "remaining": 5, "max_dynamic_cents": 70}, send
        )
        await asyncio.sleep(0.01)
        return sent

    asyncio.run(main())  # must not raise

