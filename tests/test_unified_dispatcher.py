"""Verification test for the unified multi-lane Telegram dispatcher.

Mocks simultaneous signals from a 15-minute BTC trade, an hourly ETH contract, and
a $0.20 SOL DEX trade, and verifies they aggregate into ONE batched Telegram message
(with a consolidated layout + active action buttons) instead of per-signal spam.
"""

from __future__ import annotations

import asyncio

from btc_edge.execution.unified_dispatcher import (
    LaneStatus,
    SettledOutcome,
    UnifiedDispatcher,
    _lane_line,
    build_consolidated_message,
    with_timeout,
)


def _btc_15m() -> LaneStatus:
    return LaneStatus(
        "[BTC-15M]", "BTC", price=90_000.0, model_prob=0.52,
        bid=0.48, ask=0.50, ticker="KXBTC15M",
    )


def _eth_1h() -> LaneStatus:
    return LaneStatus(
        "[ETH-1H]", "ETH", price=2_450.0, spread=4.0, strike=2_460.0,
        ticker="KXETHD-26NOV051500",
    )


def _sol_dex() -> LaneStatus:
    return LaneStatus(
        "[SOL-DEX]", "SOL", price=150.0, ticker="SOL-USDC", rpc_status="ok",
    )


def test_consolidated_message_layout():
    active = [_btc_15m(), _eth_1h(), _sol_dex()]
    settled = [
        SettledOutcome("[BTC-15M]", "BTC", "WIN", 1.20),
        SettledOutcome("[ETH-1H]", "ETH", "LOSS", -0.80),
    ]
    text, markup = build_consolidated_message(active, settled)
    assert "--- ACTIVE LANES ---" in text
    assert "--- SETTLED ---" in text
    for lane in ("[BTC-15M]", "[ETH-1H]", "[SOL-DEX]"):
        assert lane in text
    assert "WIN +1.20" in text
    assert "LOSS -0.80" in text
    # All three lanes have tickers -> three button rows.
    assert markup is not None
    assert len(markup["inline_keyboard"]) == 3


def test_sol_dex_sizing_bounds_in_line():
    line = _lane_line(_sol_dex())
    assert "stake $0.10-$0.40" in line
    assert "rpc ok" in line


async def test_dispatcher_single_batch():
    sent: list[tuple[str, dict | None]] = []

    async def fake_send(text: str, reply_markup: dict | None = None) -> None:
        sent.append((text, reply_markup))

    d = UnifiedDispatcher(send=fake_send)
    d.submit_active(_btc_15m())
    d.submit_active(_eth_1h())
    d.submit_active(_sol_dex())
    d.submit_settled(SettledOutcome("[BTC-15M]", "BTC", "WIN", 1.20))
    d.submit_settled(SettledOutcome("[ETH-1H]", "ETH", "LOSS", -0.80))

    flushed = await d._flush()

    # ONE message, not three.
    assert flushed == 2
    assert len(sent) == 1
    text, markup = sent[0]
    for lane in ("[BTC-15M]", "[ETH-1H]", "[SOL-DEX]"):
        assert lane in text
    assert markup is not None and "inline_keyboard" in markup


async def test_with_timeout_returns_value_and_none():
    async def fast() -> LaneStatus:
        await asyncio.sleep(0.01)
        return LaneStatus("[BTC-15M]", "BTC", price=90_000.0)

    async def hang() -> LaneStatus:
        await asyncio.sleep(10.0)
        return LaneStatus("[SOL-DEX]", "SOL")

    assert (await with_timeout(fast(), timeout=1.0)) is not None
    # A hung poller returns None (logged, skipped) instead of raising.
    assert (await with_timeout(hang(), timeout=0.05)) is None


async def test_scan_once_skips_timed_out_poller():
    async def ok() -> LaneStatus:
        await asyncio.sleep(0.01)
        return LaneStatus("[BTC-15M]", "BTC", price=90_000.0)

    async def hang() -> LaneStatus:
        await asyncio.sleep(10.0)
        return LaneStatus("[SOL-DEX]", "SOL")

    d = UnifiedDispatcher(timeout=0.1, pollers=[ok, hang])
    scanned = await d._scan_once()
    assert [s.lane for s in scanned] == ["[BTC-15M]"]  # the hung lane was skipped
