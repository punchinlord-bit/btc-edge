"""Verification of the Telegram notification fixes (pause-vs-skip, dedup, settlement)."""

from __future__ import annotations

import asyncio

from btc_edge.config import load_settings
from btc_edge.execution.trading_loop import TradingLoop
from btc_edge.web.app import EngineState
from btc_edge.web.live_feed import LiveMarketFeed


def _make_loop_with_fake_alerter():
    state = EngineState()
    settings = load_settings()
    feed = LiveMarketFeed(state)
    loop = TradingLoop(state, settings, feed)

    class _FakeAlerter:
        enabled = True

        def __init__(self):
            self.sent: list[str] = []

        async def send(self, text: str):
            self.sent.append(text)
            return True

    fake = _FakeAlerter()
    loop._alerter = fake
    return loop, fake


def test_1_entry_pause_vs_round_skipped() -> None:
    loop, fake = _make_loop_with_fake_alerter()

    async def _run():
        # Warmup -> ENTRY PAUSE (not a misleading "ROUND SKIPPED").
        loop._current_skip_reason = "entry warmup"
        loop._maybe_notify_round_skip("kalshi", "KXBTC15M", 1000)
        # Real sit-out reason -> ROUND SKIPPED.
        loop._current_skip_reason = "settlement freeze (late window)"
        loop._maybe_notify_round_skip("kalshi", "KXBTC15M", 1000)
        await asyncio.sleep(0.02)

    asyncio.run(_run())
    assert any("ENTRY PAUSE" in m and "Evaluating market" in m for m in fake.sent)
    assert any("ROUND SKIPPED" in m and "settlement freeze" in m for m in fake.sent)
    # No message claims "too volatile / entry warmup".
    assert not any("too volatile" in m for m in fake.sent)


def test_2_notification_deduplication() -> None:
    loop, fake = _make_loop_with_fake_alerter()

    async def _run():
        loop._deduped_send("identical alert")
        loop._deduped_send("identical alert")  # suppressed (same content within TTL)
        loop._deduped_send("different alert")
        await asyncio.sleep(0.02)

    asyncio.run(_run())
    assert fake.sent == ["identical alert", "different alert"]


def test_3_window_settlement_notification() -> None:
    loop, fake = _make_loop_with_fake_alerter()
    loop._total_pnl = -5.00

    async def _run():
        loop._notify_window_settlement("kalshi", 1.0, 0.28)
        await asyncio.sleep(0.02)

    asyncio.run(_run())
    assert any("WINDOW SETTLED" in m and "UP" in m and "Session PnL -5.00" in m for m in fake.sent)


if __name__ == "__main__":
    import sys

    failures = 0
    tests = sorted((n, f) for n, f in globals().items() if n.startswith("test_") and callable(f))
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except AssertionError as exc:  # noqa: PERF203
            failures += 1
            print(f"FAIL {name}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"ERROR {name}: {exc!r}")
    print(f"\n{len(tests) - failures} passed, {failures} failed")
    sys.exit(1 if failures else 0)
