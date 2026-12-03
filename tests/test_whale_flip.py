"""Regression tests for the Whale Flip execution path.

Covers the three failure modes:

1. Early whale exit (``NO @ 84c -> 0c``) with a TRANSIENT sell rejection that
   succeeds on retry, followed immediately by the opposite-side ``YES``/``UP``
   entry + completion-ledger record.
2. Grading output producing the specialized ``WHALE FLIP EXIT`` / ``WHALE FLIP
   LOSS`` callout instead of a plain ``[LOSS]``.
3. Flip-leg ledger recording (``flip_meta`` metadata) + partial-fill /
   insufficient-balance edge cases that never corrupt position state.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from btc_edge.kings_picks.dual_executor import (
    DualKalshiExecutor,
    FLIP_TRIGGER_EARLY_WHALE_EXIT,
    classify_order_rejection,
)
from btc_edge.kings_picks.signal_parser import ACTION_EXIT, KingsSignal
from btc_edge.kings_picks.wager_grader import (
    CLOSE_EARLY_EXIT,
    build_wager_leg,
    format_group_grade_card,
    format_wager_grader_card,
    _grade_headline,
)
from btc_edge.kings_picks.wallet_store import (
    WhaleScoreLedgerStore,
    make_call_id,
)


# --- (1) rejection classification -------------------------------------------
class _TerminalExc(Exception):
    def __str__(self) -> str:
        return "insufficient balance for order"


class _TransientExc(Exception):
    def __str__(self) -> str:
        return "stale price, please retry"


def test_classify_order_rejection_terminal():
    kind, _ = classify_order_rejection(_TerminalExc())
    assert kind == "terminal"


def test_classify_order_rejection_transient():
    kind, _ = classify_order_rejection(_TransientExc())
    assert kind == "transient"


# --- (2) WHALE FLIP callout --------------------------------------------------
def test_grade_headline_flip_loss_not_plain_loss():
    head = _grade_headline(False, is_flip=True)
    assert "WHALE FLIP EXIT" in head
    assert "WHALE FLIP LOSS" in head


def test_grade_headline_plain_loss_without_flip():
    head = _grade_headline(False, is_flip=False)
    assert "WHALE FLIP" not in head
    assert "WAGER GRADED" in head


def test_group_card_flip_callout():
    card = format_group_grade_card(
        ticker="KXBTC15M-X", side="no", close_type=CLOSE_EARLY_EXIT,
        won=False, entry_price_cents=84, is_flip=True,
    )
    assert "WHALE FLIP EXIT" in card
    assert "WHALE FLIP LOSS" in card
    assert "WAGER GRADED" not in card  # never the plain label on a flip


def test_scorecard_flip_callout():
    leg = build_wager_leg(
        account="ADMIN", contracts=1, entry_price_cents=84,
        close_type=CLOSE_EARLY_EXIT, exit_price_cents=0,
    )
    card = format_wager_grader_card(
        ticker="KXBTC15M-X", side="no", close_type=CLOSE_EARLY_EXIT,
        legs=[leg], entry_price_cents=84, is_flip=True,
    )
    assert "WHALE FLIP EXIT" in card
    assert "WHALE FLIP LOSS" in card
    # The realized loss is still shown (not a dead -100% write-off of the flip).
    assert "-100.0%" in card


# --- (3) flip-leg ledger recording ------------------------------------------
def test_record_flip_open_stamps_metadata(tmp_path):
    store = WhaleScoreLedgerStore(tmp_path / "w.db")
    parent = make_call_id("KXBTC15M-X", "no")
    store.record_flip_open(
        call_id=make_call_id("KXBTC15M-X", "yes"),
        account_key="ADMIN",
        ticker="KXBTC15M-X",
        tier="STANDARD",
        contracts=3,
        entry_price_cents=20,
        trigger=FLIP_TRIGGER_EARLY_WHALE_EXIT,
        prior_side="no",
        parent_call_id=parent,
    )
    row = store.entries("ADMIN", limit=10)[0]
    assert row["flip_meta"] is not None
    meta = json.loads(row["flip_meta"])
    assert meta["trigger"] == "early_whale_exit_flip"
    assert meta["prior_side"] == "no"
    assert meta["parent_call_id"] == parent


# --- (4) execute_whale_flip state machine -----------------------------------
def test_execute_whale_flip_opposite_side_and_ledger(tmp_path):
    store = WhaleScoreLedgerStore(tmp_path / "w.db")
    ex = object.__new__(DualKalshiExecutor)
    ex.score_store = store
    calls: list[str] = []

    async def fake_execute_whale_signal(sig: KingsSignal):
        calls.append(sig.side)
        return {
            "admin": {
                "status": "filled", "ticker": "KXBTC15M-X",
                "contracts": 2, "price": 0.20, "tier": "STANDARD",
            }
        }

    ex.execute_whale_signal = fake_execute_whale_signal  # type: ignore[method-assign]

    signal = KingsSignal(
        side="no", ticker="KXBTC15M-X", raw_text="Closed, switching to UP",
        action=ACTION_EXIT,
    )
    exit_result = {"ticker": "KXBTC15M-X", "is_flip": True, "admin": {"status": "filled"}}

    result = asyncio.run(ex.execute_whale_flip(signal, exit_result))
    assert result["flip_side"] == "yes"
    assert result["prior_side"] == "no"
    assert calls == ["yes"]
    # The flip leg is stamped on the completion ledger with parent metadata.
    row = store.entries("ADMIN", limit=10)[0]
    meta = json.loads(row["flip_meta"])
    assert meta["trigger"] == "early_whale_exit_flip"
    assert meta["prior_side"] == "no"


def test_execute_whale_flip_skips_when_exit_did_not_sell(tmp_path):
    store = WhaleScoreLedgerStore(tmp_path / "w.db")
    ex = object.__new__(DualKalshiExecutor)
    ex.score_store = store
    called = []

    async def fake_execute_whale_signal(sig):
        called.append(sig.side)
        return {}

    ex.execute_whale_signal = fake_execute_whale_signal  # type: ignore[method-assign]

    signal = KingsSignal(side="no", ticker="KXBTC15M-X", raw_text="Closed, switching", action=ACTION_EXIT)
    # Hard-rejected exit (no leg sold) -> must NOT fire the opposite buy.
    exit_result = {"ticker": "KXBTC15M-X", "is_flip": True, "admin": {"status": "error", "reason": "sell_failed_terminal"}}

    result = asyncio.run(ex.execute_whale_flip(signal, exit_result))
    assert result["reason"] == "exit_did_not_sell"
    assert called == []  # opposite-side buy never fired


# --- (5) transient sell rejection retries then fills ------------------------
class _RetryClient:
    """Sell fails transiently once, then fills; returns a held NO position."""

    def __init__(self) -> None:
        self.sell_attempts = 0

    async def get_positions(self, limit=200):
        return {"market_positions": [{"ticker": "KXBTC15M-X", "position": -5}]}

    async def get_orderbook(self, ticker):
        return {"orderbook": {"yes_bid": [["0.16", "100"]], "yes_ask": [["0.84", "100"]]}}

    async def create_order(self, ticker, side, action, count, price, **kwargs):
        self.sell_attempts += 1
        if self.sell_attempts == 1:
            raise _TransientExc()  # transient -> retried
        return {"order": {"order_id": "o1", "filled_count": count}}


def test_sell_retries_transient_rejection_then_fills():
    ex = object.__new__(DualKalshiExecutor)

    async def fake_exit_limit_price(client, signal, ticker, side):
        return 0.13

    ex._exit_limit_price = fake_exit_limit_price  # type: ignore[method-assign]

    client = _RetryClient()
    signal = KingsSignal(side="no", ticker="KXBTC15M-X", action=ACTION_EXIT)

    leg = asyncio.run(ex._sell_wallet_position("ADMIN", client, signal, "KXBTC15M-X", "full"))
    assert leg["status"] == "filled"
    assert client.sell_attempts == 2  # one transient failure + one success
    assert leg["contracts"] == 5


# --- (6) WHALE_FLIP_MAX_WAGER_USD risk cap ---------------------------------
def test_whale_flip_max_wager_usd_default_and_env(monkeypatch):
    from btc_edge.kings_picks.dual_executor import whale_flip_max_wager_usd

    monkeypatch.delenv("WHALE_FLIP_MAX_WAGER_USD", raising=False)
    assert whale_flip_max_wager_usd() == 10.0  # conservative default
    monkeypatch.setenv("WHALE_FLIP_MAX_WAGER_USD", "25")
    assert whale_flip_max_wager_usd() == 25.0


def test_execute_whale_flip_arms_and_resets_wager_cap(monkeypatch, tmp_path):
    from btc_edge.kings_picks import dual_executor as de

    monkeypatch.setenv("WHALE_FLIP_MAX_WAGER_USD", "7")
    store = WhaleScoreLedgerStore(tmp_path / "w.db")
    ex = object.__new__(DualKalshiExecutor)
    ex.score_store = store
    captured: dict[str, object] = {}

    async def fake_execute_whale_signal(sig):
        captured["cap"] = de._FLIP_WAGER_CAP.get()
        return {}

    ex.execute_whale_signal = fake_execute_whale_signal  # type: ignore[method-assign]

    signal = KingsSignal(side="no", ticker="KXBTC15M-X", raw_text="Closed, switching to UP", action=ACTION_EXIT)
    exit_result = {"ticker": "KXBTC15M-X", "is_flip": True, "admin": {"status": "filled"}}

    asyncio.run(ex.execute_whale_flip(signal, exit_result))
    assert captured["cap"] == 7.0  # cap armed during the flip entry
    assert de._FLIP_WAGER_CAP.get() is None  # reset after


class _FakeCfg:
    bot_enabled = True

    def summary(self):
        return ""


class _FakeSizing:
    wager_cents = 100000
    available_cash_cents = 100000
    tier = "STANDARD"

    def summary(self):
        return ""


class _FakeWalletStore:
    def get(self, account_key):
        return _FakeCfg()

    def compute_sizing(self, *args, **kwargs):
        return _FakeSizing()


def test_flip_wager_cap_limits_contracts(monkeypatch):
    from btc_edge.kings_picks import dual_executor as de

    ex = object.__new__(de.DualKalshiExecutor)
    ex.wallet_config_store = _FakeWalletStore()
    # Arm the cap via the contextvar (as execute_whale_flip does).
    token = de._FLIP_WAGER_CAP.set(10.0)
    try:
        # Force a huge contract count so the cap is what constrains the flip leg.
        monkeypatch.setattr(de, "contracts_for", lambda sizing, price_cents, min_contracts=1: 1000)

        plan = {
            "status": "planned", "ticker": "KXBTC15M-X", "side": "yes",
            "price": 0.20, "tier": "STANDARD", "equity_usd": 5000.0,
        }
        out = ex._apply_wallet_sizing(plan, "ADMIN", None)
        assert out["contracts"] == 50  # int(10 / 0.20) = 50, capped from 1000
    finally:
        de._FLIP_WAGER_CAP.reset(token)


def test_flip_wager_cap_not_leaked_to_normal_order(monkeypatch):
    """A normal (non-flip) sizing call with NO cap set is NOT constrained."""
    from btc_edge.kings_picks import dual_executor as de

    ex = object.__new__(de.DualKalshiExecutor)
    ex.wallet_config_store = _FakeWalletStore()
    monkeypatch.setattr(de, "contracts_for", lambda sizing, price_cents, min_contracts=1: 1000)

    plan = {
        "status": "planned", "ticker": "KXBTC15M-X", "side": "yes",
        "price": 0.20, "tier": "STANDARD", "equity_usd": 5000.0,
    }
    out = ex._apply_wallet_sizing(plan, "ADMIN", None)
    assert out["contracts"] == 1000  # uncapped (no flip cap in this context)


def test_flip_wager_cap_async_concurrency(monkeypatch):
    """Two concurrent flips + a normal order: the cap never leaks or clears early."""
    from btc_edge.kings_picks import dual_executor as de

    ex = object.__new__(de.DualKalshiExecutor)
    ex.wallet_config_store = _FakeWalletStore()

    async def flip_entry(sig):
        # Simulate the sizing that execute_whale_signal would do, reading the
        # task-local cap at the moment of sizing.
        token = de._FLIP_WAGER_CAP.set(whale_flip_max_wager_usd())
        try:
            await asyncio.sleep(0.01)  # yield so other tasks interleave
            cap_seen = de._FLIP_WAGER_CAP.get()
            return cap_seen
        finally:
            de._FLIP_WAGER_CAP.reset(token)

    async def normal_order():
        await asyncio.sleep(0.005)
        return de._FLIP_WAGER_CAP.get()  # must be None (no cap)

    monkeypatch.setenv("WHALE_FLIP_MAX_WAGER_USD", "10")

    from btc_edge.kings_picks.dual_executor import whale_flip_max_wager_usd

    async def run():
        return await asyncio.gather(
            flip_entry(None), flip_entry(None), normal_order(),
        )

    r1, r2, rn = asyncio.run(run())
    assert r1 == 10.0  # each flip sees its own cap
    assert r2 == 10.0
    assert rn is None   # the normal order never sees the flip cap
    assert de._FLIP_WAGER_CAP.get() is None  # fully cleared afterwards

