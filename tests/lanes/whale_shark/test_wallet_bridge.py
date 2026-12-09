"""Wallet bridge (lives in scripts/, outside the isolated lane package)."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from whale_shark_wallet_bridge import (  # noqa: E402
    locked_reserve_fraction,
    make_order_lookup,
    make_wallet_balance_source,
)


class _Kalshi:
    def __init__(self, payload=None, exc=None, order=None):
        self.payload, self.exc, self.order = payload, exc, order

    async def get_balance(self, force=False, strict=False):
        if self.exc:
            raise self.exc
        return self.payload

    async def get_order_by_client_id(self, coid, ticker=None):
        if self.exc:
            raise self.exc
        return self.order


class _Store:
    def __init__(self, pct=None, raises=False):
        self.pct, self.raises = pct, raises

    def get(self, key):
        if self.raises:
            raise RuntimeError("db locked")
        return None if self.pct is None else SimpleNamespace(locked_reserve_pct=self.pct)


async def test_balance_in_cents_and_dollars_with_reserve():
    assert await make_wallet_balance_source(_Kalshi({"balance": 100000}))() == 1000.0
    assert await make_wallet_balance_source(_Kalshi({"balance_dollars": "250.5"}))() == 250.5
    src = make_wallet_balance_source(_Kalshi({"balance": 100000}), wallet_store=_Store(0.40),
                                     account_key="acct")
    assert await src() == 600.0


async def test_balance_fails_closed_to_zero():
    assert await make_wallet_balance_source(_Kalshi(exc=TimeoutError()))() == 0.0
    assert await make_wallet_balance_source(_Kalshi(payload={"junk": 1}))() == 0.0
    assert await make_wallet_balance_source(_Kalshi(payload="x"))() == 0.0


def test_reserve_fraction_edge_cases():
    assert locked_reserve_fraction(None, "a") == 0.0
    assert locked_reserve_fraction(_Store(None), "a") == 0.0
    assert locked_reserve_fraction(_Store(5.0), "a") == 0.95  # clamped
    assert locked_reserve_fraction(_Store(raises=True), "a") == 1.0  # unknown -> fully locked


async def test_order_lookup_distinguishes_missing_from_error():
    assert await make_order_lookup(_Kalshi(order=None))("c") is None
    assert (await make_order_lookup(_Kalshi(order={"order_id": "o"}))("c"))["order_id"] == "o"
    try:
        await make_order_lookup(_Kalshi(exc=ConnectionError()))("c")
    except ConnectionError:
        return
    raise AssertionError("lookup must re-raise so the engine sees 'indeterminate'")
