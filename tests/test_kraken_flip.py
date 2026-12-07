"""Tests for Kraken sell & flip (EXIT_ONLY / SELL_AND_FLIP) across tenants."""

from __future__ import annotations

import asyncio

from btc_edge.squid import kraken_flip as kf


# --- pure planning ----------------------------------------------------------

def test_opposite_side_and_flip_group_id():
    assert kf.opposite_side("yes") == "no"
    assert kf.opposite_side("no") == "yes"
    assert kf.opposite_side("up") == "no"
    assert kf.flip_group_id("sig-1") == "flip-sig-1"


def test_plan_exit_only():
    plan = kf.plan_exit_only({"side": "no"}, held_contracts=50)
    assert plan["intent"] == kf.INTENT_EXIT_ONLY
    assert plan["action"] == "sell"
    assert plan["count"] == 50
    assert plan["reduce_only"] is True
    flat = kf.plan_exit_only({"side": "no"}, held_contracts=0)
    assert flat["action"] == "skip_flat"


def test_plan_sell_and_flip_full_lifecycle():
    plan = kf.plan_sell_and_flip(
        {"side": "no"}, held_contracts=50,
        seconds_to_settlement=300, alloc_pct=0.10, balance_usd=100.0, price=0.50,
    )
    assert plan["intent"] == kf.INTENT_SELL_AND_FLIP
    assert plan["steps"][0]["leg"] == "exit"
    assert plan["steps"][0]["action"] == "sell"
    assert plan["steps"][0]["count"] == 50
    assert plan["steps"][1]["leg"] == "flip_open"
    assert plan["steps"][1]["side"] == "yes"
    assert plan["steps"][1]["count"] == 20  # 100*0.10 / 0.50


def test_plan_sell_and_flip_already_flat():
    plan = kf.plan_sell_and_flip(
        {"side": "no"}, held_contracts=0,
        seconds_to_settlement=300, alloc_pct=0.10, balance_usd=100.0, price=0.50,
    )
    assert plan["steps"][0]["action"] == "skip_flat"
    assert plan["steps"][1]["leg"] == "flip_open"


def test_plan_sell_and_flip_near_expiry_blocks_flip():
    plan = kf.plan_sell_and_flip(
        {"side": "no"}, held_contracts=50,
        seconds_to_settlement=30, alloc_pct=0.10, balance_usd=100.0, price=0.50,
    )
    assert plan["steps"][0]["action"] == "sell"
    assert plan["steps"][1]["action"] == "skip_expiry"


# --- fanout ----------------------------------------------------------------

class _Cfg:
    def __init__(self, key, enabled, alloc, balance):
        self.account_key = key
        self.kraken_enabled = enabled
        self.kraken_alloc_pct = alloc
        self.balance_usd = balance


class _Store:
    def __init__(self, cfgs):
        self._cfgs = cfgs

    def list_all(self):
        return self._cfgs


def test_fanout_sell_and_flip_multi_tenant():
    store = _Store([
        _Cfg("USER_111", True, 0.10, 100.0),
        _Cfg("USER_222", True, 0.25, 200.0),
        _Cfg("USER_333", False, 0.10, 300.0),
        _Cfg("ADMIN", True, 0.10, 999.0),
    ])
    exits: list = []
    opens: list = []

    async def get_position(account, ticker, side):
        return {"USER_111": 50, "USER_222": 20}.get(account, 0)

    async def exit_fn(account, ticker, side, count, price):
        exits.append((account, count))
        return {"filled_count": count}

    async def open_fn(account, ticker, side, count, price):
        opens.append((account, side, count))

    async def run():
        return await kf.fanout_sell_and_flip(
            {"ticker": "KXBTC15M-26DEC050730-30", "side": "no", "price_cents": 50, "fill_id": "f1"},
            store=store, exit_fn=exit_fn, open_fn=open_fn,
            get_position=get_position, seconds_to_settlement=lambda: 300,
        )

    res = asyncio.run(run())
    assert len(res["results"]) == 2
    assert exits == [("USER_111", 50), ("USER_222", 20)]
    assert opens == [("USER_111", "yes", 20), ("USER_222", "yes", 100)]


def test_fanout_sell_and_flip_partial_fill_retries():
    store = _Store([_Cfg("USER_111", True, 0.10, 100.0)])
    exits: list = []

    async def get_position(account, ticker, side):
        return 10

    async def exit_fn(account, ticker, side, count, price):
        exits.append(count)
        return {"filled_count": 5}  # partial each call

    async def open_fn(account, ticker, side, count, price):
        pass

    async def run():
        return await kf.fanout_sell_and_flip(
            {"ticker": "T", "side": "no", "price_cents": 50, "fill_id": "f1"},
            store=store, exit_fn=exit_fn, open_fn=open_fn,
            get_position=get_position, seconds_to_settlement=lambda: 300,
        )

    res = asyncio.run(run())
    assert exits == [10, 5]  # partial -> retry remaining
    assert res["results"][0]["steps"][0]["filled"] == 10


def test_fanout_sell_and_flip_idempotent_claim():
    store = _Store([_Cfg("USER_111", True, 0.10, 100.0)])
    claimed: set = set()
    exits: list = []

    async def get_position(account, ticker, side):
        return 5

    async def exit_fn(account, ticker, side, count, price):
        exits.append(count)
        return {"filled_count": count}

    async def open_fn(account, ticker, side, count, price):
        pass

    def claim(key):
        if key in claimed:
            return False
        claimed.add(key)
        return True

    async def run():
        return await kf.fanout_sell_and_flip(
            {"ticker": "T", "side": "no", "price_cents": 50, "fill_id": "f1"},
            store=store, exit_fn=exit_fn, open_fn=open_fn,
            get_position=get_position, seconds_to_settlement=lambda: 300,
            claim=claim,
        )

    asyncio.run(run())
    asyncio.run(run())  # duplicate signal -> suppressed by claim()
    assert exits == [5]


# --- tenant_exit (reduce-only IOC sell leg) + flip-column persistence ---------

def test_tenant_exit_sends_reduce_only_ioc(monkeypatch):
    from btc_edge.execution import tenant_fanout

    calls: list = []

    class FakeClient:
        async def create_order(self, **kw):
            calls.append(kw)
            return {"order": {"order_id": "o1", "status": "executed", "filled_count": 5}}

    monkeypatch.setattr(tenant_fanout, "tenant_user_id", lambda k: 111)
    monkeypatch.setattr(tenant_fanout, "tenant_client", lambda uid: (FakeClient(), ""))

    r = asyncio.run(tenant_fanout.tenant_exit("USER_111", "T", "no", 5, 0.50))
    assert calls[0]["action"] == "sell"
    assert calls[0]["reduce_only"] is True
    assert calls[0]["order_type"] == "ioc"
    assert calls[0]["side"] == "no"
    assert calls[0]["count"] == 5
    assert r["status"] == "executed"
    assert r["filled_count"] == 5


def test_tenant_exit_skips_non_tenant(monkeypatch):
    from btc_edge.execution import tenant_fanout

    monkeypatch.setattr(tenant_fanout, "tenant_user_id", lambda k: None)
    r = asyncio.run(tenant_fanout.tenant_exit("ADMIN", "T", "no", 5, 0.50))
    assert r["status"] == "skipped"
    assert r["reason"] == "not_tenant"


def test_squid_trade_flip_columns(tmp_path):
    from btc_edge.squid.squid_db import SquidDB

    async def run():
        db = SquidDB(str(tmp_path / "s.db"))
        await db.init()
        await db.insert_trade(
            ticker="T", side="no", flip_group_id="flip-sig1", parent_trade_id=7,
        )
        trade = await db.get_open_trade("T", "no")
        await db.close()
        return trade

    trade = asyncio.run(run())
    assert trade["flip_group_id"] == "flip-sig1"
    assert trade["parent_trade_id"] == 7


# --- verified two-step fanout (Step A verify → Step B) ------------------------

def test_fanout_held_zero_skips_step_a_then_opens():
    store = _Store([_Cfg("USER_111", True, 0.10, 100.0)])
    exits: list = []
    opens: list = []

    async def get_position(account, ticker, side):
        return 0

    async def exit_fn(account, ticker, side, count, price):
        exits.append(count)

    async def open_fn(account, ticker, side, count, price):
        opens.append((side, count))

    async def run():
        return await kf.fanout_sell_and_flip(
            {"ticker": "T", "side": "no", "price_cents": 50, "fill_id": "f1"},
            store=store, exit_fn=exit_fn, open_fn=open_fn,
            get_position=get_position, seconds_to_settlement=lambda: 300,
        )

    res = asyncio.run(run())
    steps = res["results"][0]["steps"]
    assert steps[0]["status"] == "skipped"  # Step A skipped (already flat)
    assert steps[1]["status"] == "done"     # Step B still opens the opposite side
    assert exits == []                       # no sell submitted
    assert opens == [("yes", 20)]            # 100 * 0.10 / 0.50


def test_fanout_step_a_fill_zero_aborts_step_b():
    store = _Store([_Cfg("USER_111", True, 0.10, 100.0)])
    opens: list = []

    async def get_position(account, ticker, side):
        return 10

    async def exit_fn(account, ticker, side, count, price):
        return {"filled_count": 0}  # IOC sell fails / fills nothing

    async def open_fn(account, ticker, side, count, price):
        opens.append((side, count))

    async def run():
        return await kf.fanout_sell_and_flip(
            {"ticker": "T", "side": "no", "price_cents": 50, "fill_id": "f1"},
            store=store, exit_fn=exit_fn, open_fn=open_fn,
            get_position=get_position, seconds_to_settlement=lambda: 300,
        )

    res = asyncio.run(run())
    steps = res["results"][0]["steps"]
    # Step A left unverified remaining contracts -> Step B is ABORTED.
    assert steps[1]["status"] == "aborted"
    assert steps[1]["reason"] == "unverified_exit"
    assert opens == []  # never opened a simultaneous opposite-side position


def test_fanout_flip_level_idempotency_skips_duplicate():
    store = _Store([_Cfg("USER_111", True, 0.10, 100.0)])
    claimed: set = set()
    exits: list = []

    async def get_position(account, ticker, side):
        return 5

    async def exit_fn(account, ticker, side, count, price):
        exits.append(count)
        return {"filled_count": count}

    async def open_fn(account, ticker, side, count, price):
        pass

    def claim(key):
        if key in claimed:
            return False
        claimed.add(key)
        return True

    async def run():
        return await kf.fanout_sell_and_flip(
            {"ticker": "T", "side": "no", "price_cents": 50, "fill_id": "f1",
             "flip_group_id": "flip-f1"},
            store=store, exit_fn=exit_fn, open_fn=open_fn,
            get_position=get_position, seconds_to_settlement=lambda: 300,
            claim=claim,
        )

    r1 = asyncio.run(run())
    r2 = asyncio.run(run())  # duplicate flip_group_id -> whole tenant skipped
    assert "status" not in r1["results"][0]  # executed normally
    assert r2["results"][0]["status"] == "duplicate"
    assert exits == [5]  # only the first run sold


def test_tenant_position_reads_position_fp(monkeypatch):
    from btc_edge.execution import tenant_fanout

    class FakeClient:
        async def get_positions(self, limit=200):
            return {
                "market_positions": [
                    {"ticker": "KXBTC15M-X", "position_fp": "+10.0"},
                    {"ticker": "KXBTC15M-X", "position_fp": "-4.0"},
                    {"ticker": "OTHER", "position_fp": "+99.0"},
                ]
            }

    monkeypatch.setattr(tenant_fanout, "tenant_user_id", lambda k: 111)
    monkeypatch.setattr(tenant_fanout, "tenant_client", lambda uid: (FakeClient(), ""))

    yes = asyncio.run(tenant_fanout.tenant_position("USER_111", "KXBTC15M-X", "yes"))
    no = asyncio.run(tenant_fanout.tenant_position("USER_111", "KXBTC15M-X", "no"))
    assert yes == 10
    assert no == 4


# --- idempotency vs failed-attempt retry safety -------------------------------

def test_fanout_failed_exit_releases_claim_for_retry():
    store = _Store([_Cfg("USER_111", True, 0.10, 100.0)])
    claimed: set = set()
    exits: list = []
    fail = {"on": True}

    async def get_position(account, ticker, side):
        return 10

    async def exit_fn(account, ticker, side, count, price):
        exits.append(count)
        if fail["on"]:
            return {"filled_count": 0}  # unconfirmed/failed IOC sell
        return {"filled_count": count}

    async def open_fn(account, ticker, side, count, price):
        pass

    def claim(key):
        if key in claimed:
            return False
        claimed.add(key)
        return True

    def release(key):
        claimed.discard(key)

    async def run():
        return await kf.fanout_sell_and_flip(
            {"ticker": "T", "side": "no", "price_cents": 50, "fill_id": "f1"},
            store=store, exit_fn=exit_fn, open_fn=open_fn,
            get_position=get_position, seconds_to_settlement=lambda: 300,
            claim=claim, release=release,
        )

    r1 = asyncio.run(run())
    assert r1["results"][0]["steps"][1]["status"] == "aborted"  # Step B aborted

    fail["on"] = False  # the exit now fills
    r2 = asyncio.run(run())
    # The leg claim was RELEASED after the failed exit, so the retry re-filed the
    # flatten instead of being suppressed as a duplicate.
    assert r2["results"][0]["steps"][0]["status"] == "done"
    assert exits == [10, 10]  # first failed attempt + successful retry


def test_tenant_fanout_store_claim_release(tmp_path):
    from btc_edge.execution.tenant_fanout import TenantFanoutStore

    store = TenantFanoutStore(str(tmp_path / "tf.db"))
    assert store.claim("flip:111:flip-f1") is True
    assert store.claim("flip:111:flip-f1") is False  # duplicate blocked
    assert store.release("flip:111:flip-f1") is True
    assert store.claim("flip:111:flip-f1") is True  # retry after release
    store.close()

