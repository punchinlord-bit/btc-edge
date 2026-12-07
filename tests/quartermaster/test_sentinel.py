"""Verification tests for the Quartermaster Sentinel.

Proves the 5 required behaviours plus the core decision math:
(a) 1-tick flash recovers -> no sell.
(b) 3-tick sustained fade + adverse spot -> sell (dry-run alert).
(c) 90c winner at T-10s safely past strike -> holds.
(d) Shark-owned ticker -> skipped.
(e) pending_exits lock -> no duplicate sell.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest

from btc_edge.quartermaster.models import WalletQuartermasterConfig
from btc_edge.quartermaster.sentinel import (
    PendingExitLock,
    PositionState,
    QuartermasterSentinel,
    evaluate_exit,
    normalize_position,
    normalize_wallet,
    spot_is_winning,
)


class _Lvl:
    def __init__(self, size: float):
        self.size = size


@dataclass
class _Book:
    best_bid: float
    best_ask: float
    depth: float = 20.0

    @property
    def bids(self):
        return [_Lvl(self.depth), _Lvl(self.depth), _Lvl(self.depth)]


class _FakeConfigStore:
    def __init__(self, cfg):
        self._cfg = cfg

    def get(self, wallet_id):
        return self._cfg


class _FakeClient:
    def __init__(self, positions=None, book=None):
        self.positions = positions or []
        self.book = book or _Book(0.5, 0.52)
        self.sells = []
        self.book_calls = 0

    async def get_positions(self, limit=200):
        return {"market_positions": list(self.positions)}

    async def get_orderbook(self, ticker):
        self.book_calls += 1
        return {"orderbook_fp": {"yes_dollars": [["0.50", "20"]], "no_dollars": [["0.48", "20"]]}}

    async def create_order(self, *args, **kwargs):
        self.sells.append(kwargs)
        return {"order": {"order_id": "o", "status": "executed", "filled_count": kwargs.get("count", 0)}}


class _FakeAlerter:
    def __init__(self):
        self.messages = []

    async def send(self, text, **kwargs):
        self.messages.append(text)


def _cfg(**kw):
    base = dict(
        wallet_id="ADMIN", enabled=True,
        dead_money_bailout_enabled=True, early_profit_lock_enabled=True,
    )
    base.update(kw)
    return WalletQuartermasterConfig(**base)


# --- (a) 1-tick flash recovers -> no sell ------------------------------------
def test_flash_recovery_no_sell():
    state = PositionState(hwm_bid_cents=60)
    d1 = evaluate_exit(
        side="yes", count=10, entry_cents=50, book=_Book(0.15, 0.20),
        ttc_sec=100.0, spot_winning=False, state=state,
    )
    assert d1.action == "hold"
    d2 = evaluate_exit(
        side="yes", count=10, entry_cents=50, book=_Book(0.55, 0.58),
        ttc_sec=100.0, spot_winning=False, state=state,
    )
    assert d2.action == "hold"


# --- (b) 3-tick sustained fade + adverse spot -> sell -------------------------
def test_sustained_fade_sells():
    state = PositionState(hwm_bid_cents=60)
    d = None
    for _ in range(3):
        d = evaluate_exit(
            side="yes", count=10, entry_cents=50, book=_Book(0.15, 0.22),
            ttc_sec=100.0, spot_winning=False, state=state,
        )
    assert d.action == "sell"
    assert d.reason_code == "BAILOUT_DRAWDOWN"


# --- (c) 90c winner at T-10s safely past strike -> holds ----------------------
def test_winner_holds_to_settlement():
    d = evaluate_exit(
        side="yes", count=10, entry_cents=50, book=_Book(0.90, 0.91),
        ttc_sec=10.0, spot_winning=True, spot_danger=False,
    )
    assert d.action == "hold"
    assert d.reason_code == "ENDGAME_HOLD_WIN"


# --- (d) Shark-owned ticker skipped -------------------------------------------
def test_shark_owned_ticker_skipped():
    client = _FakeClient(positions=[{"ticker": "KXBTC15M-X", "yes": 10, "no": 0,
                                     "yes_total_cost_dollars": "5.0"}])
    sentinel = QuartermasterSentinel(
        config_store=_FakeConfigStore(_cfg()),
        clients={"ADMIN": client},
        dry_run=True,
        shark_owned_fn=lambda pos: pos.ticker == "KXBTC15M-X",
        now_fn=lambda: 1000.0,
    )
    decisions = asyncio.run(sentinel.run_once())
    assert decisions == []
    assert client.sells == []


# --- (e) pending lock prevents duplicate sell ---------------------------------
def test_pending_lock_prevents_duplicate_sell(tmp_path):
    lock = PendingExitLock(str(tmp_path / "lock.db"))
    lock.acquire("ADMIN", "KXBTC15M-X", 1000.0)
    assert lock.is_locked("ADMIN", "KXBTC15M-X", 1001.0) is True

    client = _FakeClient(positions=[{"ticker": "KXBTC15M-X", "yes": 10, "no": 0,
                                     "yes_total_cost_dollars": "5.0"}])
    sentinel = QuartermasterSentinel(
        config_store=_FakeConfigStore(_cfg()),
        clients={"ADMIN": client},
        dry_run=True,
        lock=lock,
        now_fn=lambda: 1000.0,
    )
    decisions = asyncio.run(sentinel.run_once())
    assert decisions == []
    assert client.sells == []


# --- spot + wallet helpers ----------------------------------------------------
def test_spot_is_winning():
    assert spot_is_winning("yes", 110.0, 100.0) is True
    assert spot_is_winning("no", 110.0, 100.0) is False
    assert spot_is_winning("yes", None, 100.0) is None


def test_normalize_wallet_aliases():
    # The @l1lmanss handle (letter-l, digit-1, letter-l) and every transposition
    # normalize to the wallet_store canonical "SHIPMATE" so the Quartermaster
    # config (keyed "SHIPMATE") is found and the Tier-3 lane actually fires.
    assert normalize_wallet("@l1lmanss") == "SHIPMATE"
    assert normalize_wallet("1l1man") == "SHIPMATE"
    assert normalize_wallet("l1lmanss") == "SHIPMATE"
    assert normalize_wallet("1L1MAN") == "SHIPMATE"
    assert normalize_wallet("SHIPMATE") == "SHIPMATE"
    assert normalize_wallet("ADMIN") == "ADMIN"


def test_wallet_allowed_l1lmanss():
    from btc_edge.quartermaster.sentinel import wallet_allowed

    # Every @l1lmanss spelling is an allowed wallet (the Tier-3 lane must fire).
    assert wallet_allowed("l1lmanss") is True
    assert wallet_allowed("@l1lmanss") is True
    assert wallet_allowed("1L1MAN") is True
    assert wallet_allowed("SHIPMATE") is True
    assert wallet_allowed("ADMIN") is True
    assert wallet_allowed("stranger") is False


def test_normalize_position_entry_cents():
    pos = normalize_position({"ticker": "KXBTC15M-X", "yes": 10, "no": 0,
                              "yes_total_cost_dollars": "5.0"})
    assert pos is not None
    assert pos.side == "yes" and pos.count == 10 and pos.entry_cents == 50


def test_no_position_uses_no_bid_not_yes_bid():
    from btc_edge.quartermaster.sentinel import _bid_cents, _ask_cents, sell_price_capped

    # YES bid 0.20 / YES ask 0.22. A NO contract's own bid is the NO bid =
    # 100 - YES ask = 78c, NOT the YES bid (20c). The old code read the YES bid
    # for every side, so NO exits were mispriced by ~58c.
    book = _Book(0.20, 0.22)
    assert _bid_cents(book, "yes") == 20
    assert _bid_cents(book, "no") == 78
    assert _ask_cents(book, "yes") == 22
    assert _ask_cents(book, "no") == 80  # NO ask = 100 - YES bid
    # sell price = contract bid - vacuum cap (4c), floored at 1.
    assert sell_price_capped(book, "yes") == 16
    assert sell_price_capped(book, "no") == 74


def test_no_position_sell_price_flows_into_decision():
    from btc_edge.quartermaster.sentinel import evaluate_exit

    state = PositionState(hwm_bid_cents=80)
    # A NO position that fades: YES bid rises (0.78) -> NO bid falls to 22c.
    d = evaluate_exit(
        side="no", count=10, entry_cents=50, book=_Book(0.78, 0.80),
        ttc_sec=100.0, spot_winning=False, state=state,
    )
    assert d.action == "hold"
    # HWM tracks the NO side, not the YES bid (78c is a big drop from 80c NO HWM,
    # but one tick doesn't trigger the 3-tick bailout yet).
    assert state.hwm_bid_cents == 80
