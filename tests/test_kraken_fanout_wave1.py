"""Wave-1 regression tests for the Kraken copy-trade fan-out.

P0-2  fail-closed sizing: never force 1 contract above a wallet's allocation.
P1-7  bounded concurrent fan-out; per-wallet isolation; DMs never stall orders.
"""
from __future__ import annotations

import asyncio

import pytest

from btc_edge.squid.kraken_fanout import contracts_for_allocation, fanout_kraken_play


class _Cfg:
    def __init__(self, key, uid, alloc, enabled=True):
        self.account_key = key
        self.telegram_user_id = uid
        self.telegram_username = None
        self.kraken_enabled = enabled
        self.kraken_alloc_pct = alloc


class _Store:
    def __init__(self, cfgs):
        self._cfgs = cfgs

    def list_all(self):
        return self._cfgs


@pytest.fixture(autouse=True)
def _members_enrolled_in_tenant_tree(enroll_tenants):
    """Every synthetic ``USER_<n>`` here models an active, wallet-verified member."""
    enroll_tenants(*(f"USER_{i}" for i in range(1, 11)))


def _play(price_cents=90):
    return {"ticker": "KXBTC15M-T", "side": "yes", "price_cents": price_cents, "fill_id": "f1"}


# --- P0-2 ---------------------------------------------------------------------
def test_p02_small_wallet_below_one_contract_is_skipped_not_forced():
    submits = []

    async def submit(*a, **k):
        submits.append(a)
        return {"status": "placed", "order_id": "x"}

    async def get_balance(account):
        return 5.0  # $5 * 5% = $0.25 < one 90c contract

    summary = asyncio.run(fanout_kraken_play(
        _play(90), store=_Store([_Cfg("USER_1", 1, 0.05)]), submit=submit,
        get_balance=get_balance,
    ))
    assert submits == []  # ZERO orders placed
    (r,) = summary["results"]
    assert r["count"] == 0 and r["status"] == "skipped"
    assert r["reason"].startswith("SKIP:below_min_contract_allocation")
    assert summary["skipped"] == 1 and summary["succeeded"] == 0


def test_p02_fifty_dollar_wallet_buys_two_contracts():
    submits = []

    async def submit(account, ticker, side, count, price, signal_id=""):
        submits.append(count)
        return {"status": "placed", "order_id": "x"}

    async def get_balance(account):
        return 50.0  # $50 * 5% = $2.50 -> floor(2.50 / 0.90) = 2

    summary = asyncio.run(fanout_kraken_play(
        _play(90), store=_Store([_Cfg("USER_1", 1, 0.05)]), submit=submit,
        get_balance=get_balance,
    ))
    assert submits == [2]
    assert summary["results"][0]["count"] == 2
    assert 2 * 0.90 <= summary["results"][0]["wager_usd"]  # never above allocation


@pytest.mark.parametrize("wager,price,expected", [
    (0.25, 0.90, 0), (2.50, 0.90, 2), (2.70, 0.90, 3), (0.89, 0.90, 0),
    (0.90, 0.90, 1), (10.0, 0.86, 11), (0.0, 0.5, 0), (1.0, 0.0, 0),
])
def test_p02_contracts_for_allocation_floors(wager, price, expected):
    n = contracts_for_allocation(wager, price)
    assert n == expected
    assert n * price <= wager + 1e-9  # stake never exceeds the allocation


# --- P1-7 ---------------------------------------------------------------------
def test_p17_concurrent_and_bounded_by_semaphore():
    in_flight = 0
    peak = 0

    async def submit(account, ticker, side, count, price, signal_id=""):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1
        return {"status": "placed", "order_id": account}

    async def get_balance(account):
        return 100.0

    cfgs = [_Cfg(f"USER_{i}", i, 0.10) for i in range(1, 11)]
    summary = asyncio.run(fanout_kraken_play(
        _play(50), store=_Store(cfgs), submit=submit, get_balance=get_balance,
        concurrency=3,
    ))
    assert summary["succeeded"] == 10
    assert 1 < peak <= 3  # genuinely concurrent, never above the bound
    # Results stay in wallet order regardless of completion order.
    assert [r["account"] for r in summary["results"]] == [c.account_key for c in cfgs]


def test_p17_concurrency_env_default_and_clamp(monkeypatch):
    from btc_edge.squid.kraken_fanout import DEFAULT_FANOUT_CONCURRENCY, _fanout_concurrency

    monkeypatch.delenv("KRAKEN_FANOUT_CONCURRENCY", raising=False)
    assert _fanout_concurrency() == DEFAULT_FANOUT_CONCURRENCY
    monkeypatch.setenv("KRAKEN_FANOUT_CONCURRENCY", "8")
    assert _fanout_concurrency() == 8
    monkeypatch.setenv("KRAKEN_FANOUT_CONCURRENCY", "999")
    assert _fanout_concurrency() == 16
    monkeypatch.setenv("KRAKEN_FANOUT_CONCURRENCY", "junk")
    assert _fanout_concurrency() == DEFAULT_FANOUT_CONCURRENCY
    assert _fanout_concurrency(0) == 1


def test_p17_one_failing_wallet_is_isolated():
    async def submit(account, ticker, side, count, price, signal_id=""):
        if account == "USER_2":
            raise RuntimeError("429 rate limited")
        return {"status": "placed", "order_id": account}

    async def get_balance(account):
        if account == "USER_3":
            raise RuntimeError("balance down")
        return 100.0

    dms = []

    async def send_dm(uid, text):
        dms.append(uid)

    cfgs = [_Cfg(f"USER_{i}", i, 0.10) for i in range(1, 5)]
    summary = asyncio.run(fanout_kraken_play(
        _play(50), store=_Store(cfgs), submit=submit, get_balance=get_balance,
        send_dm=send_dm,
    ))
    by = {r["account"]: r for r in summary["results"]}
    assert by["USER_1"]["status"] == "placed" and by["USER_4"]["status"] == "placed"
    assert by["USER_2"]["status"] == "error" and "429" in by["USER_2"]["reason"]
    assert by["USER_3"]["status"] == "skipped" and by["USER_3"]["reason"] == "balance down"
    assert summary == {**summary, "attempted": 4, "succeeded": 2, "failed": 1, "skipped": 1}
    assert sorted(dms) == [1, 2, 3, 4]  # every wallet still gets its receipt


def test_p17_slow_dm_never_blocks_order_placement():
    events: list[str] = []

    async def submit(account, ticker, side, count, price, signal_id=""):
        events.append(f"order:{account}")
        return {"status": "placed", "order_id": account}

    async def get_balance(account):
        return 100.0

    async def send_dm(uid, text):
        events.append(f"dm_start:{uid}")
        await asyncio.sleep(0.05)  # slow Telegram
        events.append(f"dm_end:{uid}")

    async def notify_admin(text):
        raise RuntimeError("admin mirror down")  # must not break anything

    cfgs = [_Cfg(f"USER_{i}", i, 0.10) for i in range(1, 6)]
    summary = asyncio.run(fanout_kraken_play(
        _play(50), store=_Store(cfgs), submit=submit, get_balance=get_balance,
        send_dm=send_dm, notify_admin=notify_admin, concurrency=2,
    ))
    last_order = max(i for i, e in enumerate(events) if e.startswith("order:"))
    first_dm = min(i for i, e in enumerate(events) if e.startswith("dm_start:"))
    assert last_order < first_dm  # every order is out before any DM starts
    assert summary["succeeded"] == 5
    assert all(r["dm_status"] == "sent" for r in summary["results"])
    assert all("BARBOSSA" in r["receipt"] for r in summary["results"])
