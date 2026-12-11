"""Quartermaster integration + unit tests.

Covers the 5 required scenarios plus market-math, idempotency, rate-limit, and
DeepSeek JSON-parsing edge cases. All Kalshi / DeepSeek I/O is faked.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Optional

import pytest

from btc_edge.quartermaster import (
    DecisionKind,
    Quartermaster,
    QuartermasterConfigStore,
    QuartermasterState,
    QuartermasterStateStore,
    SignalEvent,
    WalletQuartermasterConfig,
)
from btc_edge.quartermaster.ai_validator import (
    DeepSeekValidator,
    parse_validation_response,
)
from btc_edge.quartermaster.market import (
    effective_ask,
    effective_bid,
    has_valid_quote,
    side_quote,
)
from btc_edge.quartermaster.rate_limiter import RestWriteRateLimiter


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------
class _Book:
    """A minimal book shaped like KalshiOrderBook (dollars 0..1)."""

    def __init__(self, best_bid: float, best_ask: float) -> None:
        self.best_bid = best_bid
        self.best_ask = best_ask


@dataclass
class _BookFrame:
    book: _Book
    updated_ms: int


class _BookSource:
    """Scripted book source: a list of frames popped in order (or a fixed frame)."""

    def __init__(self, frames: list[_BookFrame] | None = None) -> None:
        self.frames = list(frames or [])
        self.calls: list[str] = []

    async def __call__(self, ticker: str) -> Optional[tuple[_Book, int]]:
        self.calls.append(ticker)
        if not self.frames:
            return None
        frame = self.frames.pop(0)
        return frame.book, frame.updated_ms


class _FakeKalshi:
    """Records placed orders and returns scripted fill counts by client_order_id."""

    def __init__(self, fills: dict[str, int] | None = None) -> None:
        self.fills = fills or {}
        self.orders: list[dict[str, Any]] = []
        self.cancels: list[tuple[str, str | None]] = []

    async def place_order(self, **kwargs: Any) -> dict[str, Any]:
        self.orders.append(kwargs)
        cid = str(kwargs.get("client_order_id") or "")
        filled = int(self.fills.get(cid, kwargs.get("count", 0)))
        status = "executed" if filled > 0 else "resting"
        return {
            "order": {
                "order_id": f"ord-{cid}",
                "client_order_id": cid,
                "status": status,
                "filled_count": filled,
            }
        }

    async def cancel_order(self, order_id: str, ticker: str | None = None) -> dict[str, Any]:
        self.cancels.append((order_id, ticker))
        return {"order": {"order_id": order_id, "status": "canceled"}}


class _StaticAI:
    def __init__(self, result: Any) -> None:
        self._result = result

    async def validate(self, context: dict[str, Any]) -> Any:
        return self._result


def _make_qm(tmp_path, *, kalshi=None, book_source=None, ai=None, limiter=None, now_ms_fn=None, position_check=None):
    cfg_store = QuartermasterConfigStore(tmp_path / "qm.db")
    state_store = QuartermasterStateStore(tmp_path / "qm.db")
    qm = Quartermaster(
        config_store=cfg_store,
        state_store=state_store,
        kalshi_client=kalshi or _FakeKalshi(),
        book_source=book_source or _BookSource(),
        ai_validator=ai,
        rate_limiter=limiter,
        now_ms_fn=now_ms_fn,
        poll_interval_sec=0.01,
        book_staleness_ms=3000,
        position_check=position_check,
    )
    return qm, cfg_store, state_store


def _signal(sig_id: str = "sig-1", **kw: Any) -> SignalEvent:
    base = dict(
        signal_id=sig_id, received_at_ms=1000, ticker="KXBTC15M-T", side="yes",
        reference_price_cents=50, contract_expires_at_ms=1000 + 600_000,
    )
    base.update(kw)
    return SignalEvent(**base)


class _Clock:
    def __init__(self, t: int = 1000) -> None:
        self.t = t

    def __call__(self) -> int:
        return self.t


# ---------------------------------------------------------------------------
# market math
# ---------------------------------------------------------------------------
def test_side_quote_yes_and_no():
    book = _Book(best_bid=0.38, best_ask=0.44)
    assert side_quote(book, "yes") == (38, 44)
    # NO bid = 1 - YES ask; NO ask = 1 - YES bid.
    assert side_quote(book, "no") == (56, 62)
    assert effective_ask(book, "yes") == 44
    assert effective_bid(book, "yes") == 38


def test_side_quote_empty_book():
    # Empty NO bids -> YES ask = 1.0 (100c) -> no valid quote.
    empty_yes = _Book(best_bid=0.0, best_ask=1.0)
    assert effective_ask(empty_yes, "yes") == 0  # 100c -> invalid -> 0
    assert has_valid_quote(empty_yes, "yes") is False
    # Empty YES bids -> NO ask = 1 - 0 = 100c -> no valid quote for NO.
    assert has_valid_quote(empty_yes, "no") is False


# ---------------------------------------------------------------------------
# 1. per-wallet toggle isolation
# ---------------------------------------------------------------------------
async def test_per_wallet_toggle_isolation(tmp_path):
    kalshi = _FakeKalshi()
    book_src = _BookSource([_BookFrame(_Book(0.43, 0.44), 1000)])

    qm, cfg_store, _state = _make_qm(
        tmp_path, kalshi=kalshi, book_source=book_src, now_ms_fn=lambda: 1000,
    )

    cfg_store.upsert(WalletQuartermasterConfig(wallet_id="A", enabled=False))
    cfg_store.upsert(
        WalletQuartermasterConfig(
            wallet_id="B", enabled=True, dip_stalking_enabled=True,
            dead_money_bailout_enabled=True, max_contracts_per_signal=5,
            max_slippage_cents=0,
        )
    )

    signal = _signal(reference_price_cents=50)

    dA = await qm.handle_signal(signal, "A")
    dB = await qm.handle_signal(signal, "B")

    assert dA.kind == DecisionKind.BYPASSED  # disabled -> no Quartermaster
    assert dB.kind != DecisionKind.BYPASSED
    placed_b = [o for o in kalshi.orders if o["client_order_id"].startswith("qm:B:")]
    assert placed_b, "wallet B should have placed an order"
    assert not any(o["client_order_id"].startswith("qm:A:") for o in kalshi.orders)


# ---------------------------------------------------------------------------
# 2. bids-only ask math + dip trigger
# ---------------------------------------------------------------------------
async def test_dip_stalk_triggers_entry(tmp_path):
    kalshi = _FakeKalshi()
    # ask 44 first (above ceiling), then ask 38 (dip reached).
    book_src = _BookSource([
        _BookFrame(_Book(0.43, 0.44), 1000),
        _BookFrame(_Book(0.37, 0.38), 1000),
    ])
    qm, cfg_store, _state = _make_qm(
        tmp_path, kalshi=kalshi, book_source=book_src, now_ms_fn=lambda: 1000,
    )
    cfg_store.upsert(
        WalletQuartermasterConfig(
            wallet_id="W", enabled=True, dip_stalking_enabled=True,
            max_slippage_cents=0, target_dip_discount_cents=6,
            invalidation_price_cents=90, bailout_bid_cents=5,
            max_contracts_per_signal=5,
        )
    )

    # reference 38, ceiling 38, ask 44 > ceiling -> stalk; target 44-6=38.
    d = await qm.handle_signal(_signal(reference_price_cents=38), "W")

    assert d.kind == DecisionKind.FILLED
    assert d.price_cents == 38
    assert kalshi.orders and kalshi.orders[0]["price"] == pytest.approx(0.38)
    assert kalshi.orders[0]["action"] == "buy"


# ---------------------------------------------------------------------------
# 3. adverse selection / invalidation abort
# ---------------------------------------------------------------------------
async def test_invalidation_abort_on_spike(tmp_path):
    kalshi = _FakeKalshi()
    book_src = _BookSource([
        _BookFrame(_Book(0.43, 0.44), 1000),
        _BookFrame(_Book(0.83, 0.85), 1000),
    ])
    qm, cfg_store, state = _make_qm(
        tmp_path, kalshi=kalshi, book_source=book_src, now_ms_fn=lambda: 1000,
    )
    cfg_store.upsert(
        WalletQuartermasterConfig(
            wallet_id="W", enabled=True, dip_stalking_enabled=True,
            max_slippage_cents=0, target_dip_discount_cents=6,
            invalidation_price_cents=80, bailout_bid_cents=5,
            max_contracts_per_signal=5,
        )
    )
    d = await qm.handle_signal(_signal(reference_price_cents=38), "W")
    assert d.kind == DecisionKind.INVALIDATION_ABORT
    assert "invalidation" in d.reason
    assert kalshi.orders == []
    pos = state.get_position("W", "sig-1")
    assert pos is not None and pos.state == QuartermasterState.REJECTED_SKIPPED


async def test_invalidation_abort_on_falling_knife(tmp_path):
    kalshi = _FakeKalshi()
    book_src = _BookSource([
        _BookFrame(_Book(0.43, 0.44), 1000),
        _BookFrame(_Book(0.10, 0.40), 1000),
    ])
    qm, cfg_store, _state = _make_qm(
        tmp_path, kalshi=kalshi, book_source=book_src, now_ms_fn=lambda: 1000,
    )
    cfg_store.upsert(
        WalletQuartermasterConfig(
            wallet_id="W", enabled=True, dip_stalking_enabled=True,
            max_slippage_cents=0, target_dip_discount_cents=6,
            invalidation_price_cents=90, bailout_bid_cents=20,
            max_contracts_per_signal=5,
        )
    )
    d = await qm.handle_signal(_signal(reference_price_cents=38), "W")
    assert d.kind == DecisionKind.INVALIDATION_ABORT
    assert kalshi.orders == []


# ---------------------------------------------------------------------------
# 4. DeepSeek validity gate + timeout fallback
# ---------------------------------------------------------------------------
async def test_ai_veto_blocks_entry(tmp_path):
    from btc_edge.quartermaster.models import AIValidationResult

    ai = _StaticAI(AIValidationResult(valid=False, confidence=0.2, reason="move already priced in", source="deepseek"))
    kalshi = _FakeKalshi()
    book_src = _BookSource([_BookFrame(_Book(0.43, 0.44), 1000)])
    qm, cfg_store, _state = _make_qm(
        tmp_path, kalshi=kalshi, book_source=book_src, ai=ai, now_ms_fn=lambda: 1000,
    )
    cfg_store.upsert(
        WalletQuartermasterConfig(
            wallet_id="W", enabled=True, ai_validation_enabled=True,
            max_slippage_cents=0, max_contracts_per_signal=5,
        )
    )
    d = await qm.handle_signal(_signal(reference_price_cents=50), "W")
    assert d.kind == DecisionKind.AI_VETOED
    assert kalshi.orders == []


async def test_ai_500_fail_open(tmp_path):
    async def err500(url, headers, body, timeout_s):
        return 500, "boom"

    ai = DeepSeekValidator(api_key="k", timeout_ms=200, transport=err500)
    kalshi = _FakeKalshi()
    book_src = _BookSource([_BookFrame(_Book(0.43, 0.44), 1000)])
    qm, cfg_store, _state = _make_qm(
        tmp_path, kalshi=kalshi, book_source=book_src, ai=ai, now_ms_fn=lambda: 1000,
    )
    cfg_store.upsert(
        WalletQuartermasterConfig(
            wallet_id="W", enabled=True, ai_validation_enabled=True, ai_fail_open=True,
            max_slippage_cents=0, max_contracts_per_signal=5,
        )
    )
    d = await qm.handle_signal(_signal(reference_price_cents=50), "W")
    # fail-open -> entry proceeds (not vetoed).
    assert d.kind == DecisionKind.FILLED
    assert kalshi.orders


async def test_ai_500_fail_closed(tmp_path):
    async def err500(url, headers, body, timeout_s):
        return 500, "boom"

    ai = DeepSeekValidator(api_key="k", timeout_ms=200, transport=err500)
    kalshi = _FakeKalshi()
    book_src = _BookSource([_BookFrame(_Book(0.43, 0.44), 1000)])
    qm, cfg_store, _state = _make_qm(
        tmp_path, kalshi=kalshi, book_source=book_src, ai=ai, now_ms_fn=lambda: 1000,
    )
    cfg_store.upsert(
        WalletQuartermasterConfig(
            wallet_id="W", enabled=True, ai_validation_enabled=True, ai_fail_open=False,
            max_slippage_cents=0, max_contracts_per_signal=5,
        )
    )
    d = await qm.handle_signal(_signal(reference_price_cents=50), "W")
    # fail-closed -> AI unavailable vetoes.
    assert d.kind == DecisionKind.AI_VETOED
    assert kalshi.orders == []


def test_ai_json_parsing_edge_cases():
    assert parse_validation_response('{"valid": true, "confidence": 1.5, "suggested_max_cents": 200}').confidence == 1.0
    assert parse_validation_response('{"valid": true, "confidence": 1.5, "suggested_max_cents": 200}').suggested_max_cents == 99
    assert parse_validation_response("```json\n{\"valid\": false, \"reason\": \"stale\"}\n```").valid is False
    assert parse_validation_response("garbage not json").source == "malformed"
    assert parse_validation_response('{"valid": true}').confidence == 0.0


# ---------------------------------------------------------------------------
# 5. dead-money bailout with partial fill
# ---------------------------------------------------------------------------
async def test_bailout_partial_fill(tmp_path):
    from btc_edge.quartermaster.models import PositionRecord

    clock = _Clock(7000)
    # bid 15c <= bailout floor 20c; the exit sell fills all 10 held contracts.
    kalshi = _FakeKalshi(fills={"qm:W:sig-1:exit": 10})
    book_src = _BookSource([_BookFrame(_Book(0.14, 0.16), 7000)])
    qm, cfg_store, state = _make_qm(
        tmp_path, kalshi=kalshi, book_source=book_src, now_ms_fn=clock,
    )
    cfg_store.upsert(
        WalletQuartermasterConfig(
            wallet_id="W", enabled=True, dead_money_bailout_enabled=True,
            bailout_bid_cents=20, bailout_min_hold_sec=5,
        )
    )
    # 20 requested, 10 filled, entry at 50c, filled 6s ago (grace elapsed).
    state.upsert_position(
        PositionRecord(
            signal_id="sig-1", wallet_id="W", ticker="KXBTC15M-T", side="yes",
            state=QuartermasterState.ACTIVE_MANAGED, requested_qty=20, filled_qty=10,
            avg_entry_cents=50, entry_client_order_id="qm:W:sig-1:entry",
            entry_order_id="ord-entry", filled_at_ms=1000, last_updated_ms=1000,
        )
    )

    decisions = await qm.supervise_positions("W")

    assert len(decisions) == 1
    d = decisions[0]
    assert d.kind == DecisionKind.BAILOUT_EXIT
    # The resting 10-contract buy was canceled first.
    assert ("ord-entry", "KXBTC15M-T") in kalshi.cancels
    # Then the 10 held contracts were sold.
    sells = [o for o in kalshi.orders if o["action"] == "sell"]
    assert sells and sells[0]["count"] == 10
    # Position is fully exited.
    pos = state.get_position("W", "sig-1")
    assert pos.filled_qty == 0
    assert pos.state == QuartermasterState.SETTLED


# ---------------------------------------------------------------------------
# idempotency + rate limiting
# ---------------------------------------------------------------------------
async def test_duplicate_signal_is_idempotent(tmp_path):
    kalshi = _FakeKalshi()
    book_src = _BookSource([_BookFrame(_Book(0.43, 0.44), 1000)])
    qm, cfg_store, _state = _make_qm(
        tmp_path, kalshi=kalshi, book_source=book_src, now_ms_fn=lambda: 1000,
    )
    cfg_store.upsert(
        WalletQuartermasterConfig(
            wallet_id="W", enabled=True, max_slippage_cents=0,
            max_contracts_per_signal=5,
        )
    )
    sig = _signal(reference_price_cents=50)
    d1 = await qm.handle_signal(sig, "W")
    d2 = await qm.handle_signal(sig, "W")

    assert d1.kind == DecisionKind.FILLED
    assert d2.kind == DecisionKind.BYPASSED  # dedup -> no second order
    assert len(kalshi.orders) == 1


def test_rate_limiter_blocks_excessive_writes(tmp_path):
    limiter = RestWriteRateLimiter(
        global_rate_per_sec=2.0, global_capacity=2.0,
        wallet_rate_per_sec=1.0, wallet_capacity=1.0, min_interval_sec=1.0,
    )
    assert limiter.allow_write("W") is True
    # min_interval_sec=1.0 -> immediate second write is blocked.
    assert limiter.allow_write("W") is False


# ---------------------------------------------------------------------------
# King's-pick intake guardrails
# ---------------------------------------------------------------------------
class _HangingAI:
    """An AI validator that never resolves (to exercise the supervisor timeout)."""

    async def validate(self, context: dict[str, Any]) -> Any:
        await asyncio.sleep(10.0)
        return AIValidationResult(valid=True, source="deepseek")


class _CountingAI:
    def __init__(self, result: Any) -> None:
        self._result = result
        self.calls = 0

    async def validate(self, context: dict[str, Any]) -> Any:
        self.calls += 1
        return self._result


async def test_disabled_master_exits_cleanly(tmp_path):
    # Master ``enabled=False`` -> BYPASSED with no order, no AI, no book.
    kalshi = _FakeKalshi()
    qm, cfg_store, _state = _make_qm(tmp_path, kalshi=kalshi, now_ms_fn=lambda: 1000)
    cfg_store.upsert(WalletQuartermasterConfig(
        wallet_id="W", enabled=False, dip_stalking_enabled=True,
        ai_validation_enabled=True,
    ))
    d = await qm.handle_signal(_signal(), "W")
    assert d.kind == DecisionKind.BYPASSED
    assert "disabled" in d.reason
    assert kalshi.orders == []


async def test_dip_stalking_disabled_rejects_above_ceiling(tmp_path):
    # dip_stalking_enabled=False and ask > ceiling -> clean reject, no order.
    kalshi = _FakeKalshi()
    book_src = _BookSource([_BookFrame(_Book(0.43, 0.44), 1000)])
    qm, cfg_store, _state = _make_qm(
        tmp_path, kalshi=kalshi, book_source=book_src, now_ms_fn=lambda: 1000,
    )
    cfg_store.upsert(WalletQuartermasterConfig(
        wallet_id="W", enabled=True, dip_stalking_enabled=False,
        max_slippage_cents=0, max_contracts_per_signal=5,
    ))
    # reference 30 -> ceiling 30; ask 44 > 30 and dip-stalking off -> reject.
    d = await qm.handle_signal(_signal(reference_price_cents=30), "W")
    assert d.kind == DecisionKind.PREFLIGHT_REJECTED
    assert "dip-stalking off" in d.reason
    assert kalshi.orders == []


async def test_ai_validation_disabled_skips_ai(tmp_path):
    from btc_edge.quartermaster.models import AIValidationResult

    ai = _CountingAI(AIValidationResult(valid=False, confidence=0.0, reason="veto", source="deepseek"))
    kalshi = _FakeKalshi()
    book_src = _BookSource([_BookFrame(_Book(0.43, 0.44), 1000)])
    qm, cfg_store, _state = _make_qm(
        tmp_path, kalshi=kalshi, book_source=book_src, ai=ai, now_ms_fn=lambda: 1000,
    )
    cfg_store.upsert(WalletQuartermasterConfig(
        wallet_id="W", enabled=True, ai_validation_enabled=False,
        max_slippage_cents=0, max_contracts_per_signal=5,
    ))
    d = await qm.handle_signal(_signal(reference_price_cents=50), "W")
    assert d.kind == DecisionKind.FILLED       # AI gate skipped entirely
    assert ai.calls == 0
    assert kalshi.orders


async def test_cross_lane_position_check_suppresses_duplicate(tmp_path):
    # A whale/shark/kraken lane already holds 5 contracts -> the Quartermaster
    # must NOT stack a second entry (BYPASSED, no order).
    kalshi = _FakeKalshi()
    book_src = _BookSource([_BookFrame(_Book(0.43, 0.44), 1000)])

    async def position_check(ticker: str, side: str) -> int:
        return 5

    qm, cfg_store, _state = _make_qm(
        tmp_path, kalshi=kalshi, book_source=book_src, now_ms_fn=lambda: 1000,
        position_check=position_check,
    )
    cfg_store.upsert(WalletQuartermasterConfig(
        wallet_id="W", enabled=True, max_slippage_cents=0, max_contracts_per_signal=5,
    ))
    d = await qm.handle_signal(_signal(reference_price_cents=50), "W")
    assert d.kind == DecisionKind.BYPASSED
    assert "already holding" in d.reason
    assert kalshi.orders == []


async def test_cross_lane_position_check_clear_allows_entry(tmp_path):
    # No existing position -> the entry proceeds normally.
    kalshi = _FakeKalshi()
    book_src = _BookSource([_BookFrame(_Book(0.43, 0.44), 1000)])

    async def position_check(ticker: str, side: str) -> int:
        return 0

    qm, cfg_store, _state = _make_qm(
        tmp_path, kalshi=kalshi, book_source=book_src, now_ms_fn=lambda: 1000,
        position_check=position_check,
    )
    cfg_store.upsert(WalletQuartermasterConfig(
        wallet_id="W", enabled=True, max_slippage_cents=0, max_contracts_per_signal=5,
    ))
    d = await qm.handle_signal(_signal(reference_price_cents=50), "W")
    assert d.kind == DecisionKind.FILLED
    assert kalshi.orders


async def test_ai_timeout_fail_open(tmp_path):
    # A hung AI validator -> supervisor wait_for times out -> fail-open (entry).
    ai = _HangingAI()
    kalshi = _FakeKalshi()
    book_src = _BookSource([_BookFrame(_Book(0.43, 0.44), 1000)])
    qm, cfg_store, _state = _make_qm(
        tmp_path, kalshi=kalshi, book_source=book_src, ai=ai, now_ms_fn=lambda: 1000,
    )
    cfg_store.upsert(WalletQuartermasterConfig(
        wallet_id="W", enabled=True, ai_validation_enabled=True, ai_fail_open=True,
        ai_timeout_ms=50, max_slippage_cents=0, max_contracts_per_signal=5,
    ))
    d = await qm.handle_signal(_signal(reference_price_cents=50), "W")
    assert d.kind == DecisionKind.FILLED
    assert kalshi.orders


async def test_ai_timeout_fail_closed(tmp_path):
    # A hung AI validator -> timeout -> fail-closed (veto, no order).
    ai = _HangingAI()
    kalshi = _FakeKalshi()
    book_src = _BookSource([_BookFrame(_Book(0.43, 0.44), 1000)])
    qm, cfg_store, _state = _make_qm(
        tmp_path, kalshi=kalshi, book_source=book_src, ai=ai, now_ms_fn=lambda: 1000,
    )
    cfg_store.upsert(WalletQuartermasterConfig(
        wallet_id="W", enabled=True, ai_validation_enabled=True, ai_fail_open=False,
        ai_timeout_ms=50, max_slippage_cents=0, max_contracts_per_signal=5,
    ))
    d = await qm.handle_signal(_signal(reference_price_cents=50), "W")
    assert d.kind == DecisionKind.AI_VETOED
    assert kalshi.orders == []






def test_resp_filled_reads_v2_fixed_point_fill_count():
    """Regression: a V2 exit ack (``fill_count_fp`` only) must not read as 0 sold."""
    from btc_edge.quartermaster.supervisor import _resp_filled

    assert _resp_filled({"order": {"order_id": "x", "fill_count_fp": "7.00"}}) == 7
    assert _resp_filled({"order": {"order_id": "x", "filled_count": 4}}) == 4
    assert _resp_filled({"orders": [{"fill_count_fp": "2.00"}]}) == 2
    assert _resp_filled({"order": {"order_id": "x"}}) == 0
    assert _resp_filled(None) == 0
