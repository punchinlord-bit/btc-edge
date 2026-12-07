"""Tests for the King early-entry DeepSeek gate + Quartermaster wiring.

Covers the deterministic early-entry detector, the fail-closed verdict parser,
the supervision classification, and the Quartermaster supervisor integration
(a PREMATURE_FADE vetoes; a non-early entry passes; a hung gate fails closed).
"""

from __future__ import annotations

import asyncio
import json

import pytest


def test_is_early_detection():
    from btc_edge.quartermaster.early_entry import is_early_king_entry

    early, reasons = is_early_king_entry(
        ticker="KXBTC15M-25DEC241200-30", entry_cents=60,
        seconds_elapsed_in_window=120,
    )
    assert early and "15m_first_5min" in reasons

    early, reasons = is_early_king_entry(
        ticker="KXBTCD-25DEC2413-T100000", entry_cents=60, minutes_remaining=55,
    )
    assert early and "hourly_>40min_left" in reasons

    early, reasons = is_early_king_entry(
        ticker="KXBTC15M-25DEC241200-30", entry_cents=48,
    )
    assert early and any("coinflip" in r for r in reasons)

    early, reasons = is_early_king_entry(
        ticker="KXBTCD-25DEC2413-T100000", entry_cents=90,
    )
    assert early and any("premium" in r for r in reasons)

    early, _ = is_early_king_entry(
        ticker="KXBTCD-25DEC2413-T100000", entry_cents=60, minutes_remaining=10,
    )
    assert not early


def test_parse_and_classify():
    from btc_edge.quartermaster.early_entry import (
        EarlyEntryVerdict,
        classify_early_entry,
        parse_early_entry_verdict,
    )

    v = parse_early_entry_verdict(
        '{"verdict":"VALID","confidence":0.8,"max_safe_entry_cents":70,"reason":"momentum"}'
    )
    assert v.verdict == "VALID" and v.source == "deepseek" and v.confidence == 0.8
    d = classify_early_entry(v)
    assert d.action == "copy_enter" and d.max_safe_entry_cents == 70

    # Low-confidence VALID -> block (never chase on a weak read).
    weak = EarlyEntryVerdict(verdict="VALID", confidence=0.5)
    assert classify_early_entry(weak).action == "block"
    wait = EarlyEntryVerdict(verdict="WAIT_CONFIRMATION", confidence=0.9)
    assert classify_early_entry(wait).action == "hold_watch"
    assert classify_early_entry(EarlyEntryVerdict(verdict="PREMATURE_FADE")).action == "block"
    # Garbage reply -> fail-closed to PREMATURE_FADE.
    assert parse_early_entry_verdict("not json at all").verdict == "PREMATURE_FADE"
    # Markdown-fenced JSON is tolerated.
    fenced = parse_early_entry_verdict('```json\n{"verdict":"VALID","confidence":0.9}\n```')
    assert fenced.verdict == "VALID"


def test_should_mitigate():
    from btc_edge.quartermaster.early_entry import should_mitigate_early_call

    assert should_mitigate_early_call(0.30, 2.0) is True
    assert should_mitigate_early_call(0.60, 2.0) is False
    assert should_mitigate_early_call(0.30, 8.0) is False
    assert should_mitigate_early_call(None, None) is True


def _transport_returning(payload: dict):
    async def _t(url, headers, body, timeout_s):  # noqa: ANN001 - Transport signature
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]})

    return _t


@pytest.mark.asyncio
async def test_gate_intercept_valid_registers_active_call():
    from btc_edge.quartermaster.early_entry import KingEarlyEntryGate

    gate = KingEarlyEntryGate(
        api_key="k",
        transport=_transport_returning(
            {"verdict": "VALID", "confidence": 0.8, "max_safe_entry_cents": 70, "reason": "ok"}
        ),
    )
    assert gate.configured is True
    decision = await gate.intercept(
        ticker="KXBTC15M-25DEC241200-30", side="yes", entry_cents=48
    )
    assert decision is not None and decision.action == "copy_enter"
    assert "KXBTC15M-25DEC241200-30" in gate.active_calls


@pytest.mark.asyncio
async def test_gate_intercept_premature_blocks():
    from btc_edge.quartermaster.early_entry import KingEarlyEntryGate

    gate = KingEarlyEntryGate(
        api_key="k",
        transport=_transport_returning(
            {"verdict": "PREMATURE_FADE", "confidence": 0.9, "reason": "far from strike"}
        ),
    )
    decision = await gate.intercept(
        ticker="KXBTC15M-25DEC241200-30", side="yes", entry_cents=48
    )
    assert decision is not None and decision.action == "block"


@pytest.mark.asyncio
async def test_gate_fail_closed_on_transport_error():
    from btc_edge.quartermaster.early_entry import KingEarlyEntryGate

    async def boom(url, headers, body, timeout_s):  # noqa: ANN001
        raise RuntimeError("network down")

    gate = KingEarlyEntryGate(api_key="k", transport=boom)
    decision = await gate.intercept(
        ticker="KXBTC15M-25DEC241200-30", side="yes", entry_cents=48
    )
    assert decision is not None and decision.action == "block"


@pytest.mark.asyncio
async def test_gate_not_early_returns_none():
    from btc_edge.quartermaster.early_entry import KingEarlyEntryGate

    gate = KingEarlyEntryGate(
        api_key="k", transport=_transport_returning({"verdict": "VALID", "confidence": 0.9})
    )
    decision = await gate.intercept(
        ticker="KXBTCD-25DEC2413-T100000", side="yes", entry_cents=60,
        minutes_remaining=5, time_remaining_sec=300,
    )
    assert decision is None


# --- Quartermaster supervisor integration -----------------------------------
class _Book:
    def __init__(self, best_bid: float, best_ask: float) -> None:
        self.best_bid = best_bid
        self.best_ask = best_ask


class _BookSource:
    def __init__(self, book: _Book, updated_ms: int) -> None:
        self.book = book
        self.updated_ms = updated_ms

    async def __call__(self, ticker):  # noqa: ANN001
        return self.book, self.updated_ms


class _FakeCfgStore:
    def __init__(self, cfg) -> None:  # noqa: ANN001
        self._cfg = cfg

    def get(self, wallet_id):  # noqa: ANN001
        return self._cfg


class _FakeStateStore:
    async def list_open_positions(self, wallet_id):  # noqa: ANN001
        return []

    def record_order(self, order):  # noqa: ANN001
        return order

    def upsert_position(self, pos):  # noqa: ANN001
        return pos


class _FakeKalshi:
    async def place_order(self, **kw):  # noqa: ANN003
        return {"order": {"order_id": "o1", "status": "executed", "filled_count": kw.get("count", 0)}}


def _make_qm(cfg, gate):
    from btc_edge.quartermaster.supervisor import Quartermaster

    return Quartermaster(
        config_store=_FakeCfgStore(cfg),
        state_store=_FakeStateStore(),
        kalshi_client=_FakeKalshi(),
        book_source=_BookSource(_Book(0.43, 0.45), 1000),
        early_entry_gate=gate,
        now_ms_fn=lambda: 1000,
    )


def _early_signal():
    from btc_edge.quartermaster.models import SignalEvent

    return SignalEvent(
        signal_id="s1", received_at_ms=0, ticker="KXBTC15M-25DEC241200-30",
        side="yes", reference_price_cents=45, contract_expires_at_ms=0,
    )


@pytest.mark.asyncio
async def test_supervisor_vetoes_premature_early_entry():
    from btc_edge.quartermaster.early_entry import KingEarlyEntryGate
    from btc_edge.quartermaster.models import DecisionKind, WalletQuartermasterConfig

    gate = KingEarlyEntryGate(
        api_key="k",
        transport=_transport_returning(
            {"verdict": "PREMATURE_FADE", "confidence": 0.95, "reason": "negative EV"}
        ),
    )
    cfg = WalletQuartermasterConfig(wallet_id="W", enabled=True, max_contracts_per_signal=10)
    qm = _make_qm(cfg, gate)
    # 45c coin-flip entry -> EARLY -> DeepSeek says PREMATURE -> AI_VETOED.
    d = await qm._run_early_entry_gate(_early_signal(), cfg, 45, 1000)
    assert d is not None and d.kind == DecisionKind.AI_VETOED


@pytest.mark.asyncio
async def test_supervisor_passes_non_early_entry():
    from btc_edge.quartermaster.early_entry import KingEarlyEntryGate
    from btc_edge.quartermaster.models import WalletQuartermasterConfig

    gate = KingEarlyEntryGate(
        api_key="k",
        transport=_transport_returning({"verdict": "PREMATURE_FADE", "confidence": 0.95}),
    )
    cfg = WalletQuartermasterConfig(wallet_id="W", enabled=True, max_contracts_per_signal=10)
    qm = _make_qm(cfg, gate)
    # 60c is neither a coin-flip nor a premium chase -> not early -> pass through.
    assert await qm._run_early_entry_gate(_early_signal(), cfg, 60, 1000) is None


@pytest.mark.asyncio
async def test_supervisor_gate_disabled_passes():
    from btc_edge.quartermaster.models import WalletQuartermasterConfig

    cfg = WalletQuartermasterConfig(wallet_id="W", enabled=True, max_contracts_per_signal=10)
    qm = _make_qm(cfg, None)
    assert await qm._run_early_entry_gate(_early_signal(), cfg, 45, 1000) is None


@pytest.mark.asyncio
async def test_supervisor_gate_timeout_fails_closed():
    from btc_edge.quartermaster.early_entry import KingEarlyEntryGate
    from btc_edge.quartermaster.models import DecisionKind, WalletQuartermasterConfig

    async def slow(url, headers, body, timeout_s):  # noqa: ANN001
        await asyncio.sleep(5)
        return 200, "{}"

    gate = KingEarlyEntryGate(api_key="k", transport=slow)
    cfg = WalletQuartermasterConfig(
        wallet_id="W", enabled=True, max_contracts_per_signal=10, ai_timeout_ms=10
    )
    qm = _make_qm(cfg, gate)
    d = await qm._run_early_entry_gate(_early_signal(), cfg, 45, 1000)
    assert d is not None and d.kind == DecisionKind.PREFLIGHT_REJECTED
