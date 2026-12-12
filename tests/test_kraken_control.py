"""Tests for Kraken control — rebrand, cross-bot wallet math, wager bounds,
atomic reservation, premium desk formatting, and dual-channel broadcast."""

from __future__ import annotations

import threading

from btc_edge.squid.kraken_control import (
    CLAMP_ABOVE_CEILING,
    PLACE,
    SKIP_BELOW_FLOOR,
    SKIP_DISABLED,
    SKIP_NO_BUDGET,
    KrakenBroadcaster,
    KrakenConfig,
    KrakenControl,
    clamp_wager_bounds,
    compute_kraken_budget,
    decide_wager,
    format_premium_entry,
    format_premium_settlement,
    normalize_alloc_pct,
)


# --- normalize_alloc_pct ---------------------------------------------------

def test_normalize_alloc_pct():
    assert normalize_alloc_pct(10) == 0.10
    assert normalize_alloc_pct("25%") == 0.25
    assert normalize_alloc_pct(0.30) == 0.30
    assert normalize_alloc_pct(150) == 1.0  # clamped to 1.0
    assert normalize_alloc_pct(None) == 0.0
    assert normalize_alloc_pct("junk") == 0.0


# --- clamp_wager_bounds ----------------------------------------------------

def test_clamp_wager_bounds():
    assert clamp_wager_bounds(150, 500) == (150.0, 500.0)
    assert clamp_wager_bounds(500, 150) == (500.0, 500.0)  # ceiling raised to floor
    assert clamp_wager_bounds(None, None) == (150.0, 500.0)
    assert clamp_wager_bounds(-5, 99999) == (0.0, 5000.0)


# --- compute_kraken_budget (cross-bot math) --------------------------------

def test_compute_kraken_budget_alone():
    assert compute_kraken_budget(tradable_usd=1000, kraken_alloc_pct=0.10) == 100.0


def test_compute_kraken_budget_within_budget():
    # Kraken 10% + Shark 50% + Whale 30% = 90% <= 100% -> no scaling.
    budget = compute_kraken_budget(
        tradable_usd=1000,
        kraken_alloc_pct=0.10,
        other_active_alloc_pcts={"shark": 0.50, "whale": 0.30},
    )
    assert budget == 100.0


def test_compute_kraken_budget_scaled_down_no_double_spend():
    # Kraken 10% + 100% of other bots = 110% > 100% -> every slice scales by 1/1.1.
    budget = compute_kraken_budget(
        tradable_usd=1000,
        kraken_alloc_pct=0.10,
        other_active_alloc_pcts={"shark": 0.60, "whale": 0.40},
    )
    assert budget == round(1000 * 0.10 / 1.1, 2)


def test_compute_kraken_budget_zero():
    assert compute_kraken_budget(tradable_usd=0, kraken_alloc_pct=0.10) == 0.0
    assert compute_kraken_budget(tradable_usd=1000, kraken_alloc_pct=0.0) == 0.0


# --- decide_wager ($150-$500 enforcement) -----------------------------------

def test_decide_wager_place():
    d = decide_wager(300, KrakenConfig())
    assert d.disposition == PLACE
    assert d.amount_usd == 300.0
    assert not d.skipped


def test_decide_wager_below_floor_skips():
    d = decide_wager(100, KrakenConfig())
    assert d.disposition == SKIP_BELOW_FLOOR
    assert d.skipped
    assert d.amount_usd == 0.0


def test_decide_wager_above_ceiling_clamps():
    d = decide_wager(800, KrakenConfig())
    assert d.disposition == CLAMP_ABOVE_CEILING
    assert d.clamped
    assert d.amount_usd == 500.0


def test_decide_wager_disabled():
    d = decide_wager(300, KrakenConfig(enabled=False))
    assert d.disposition == SKIP_DISABLED


def test_decide_wager_no_budget():
    d = decide_wager(0, KrakenConfig())
    assert d.disposition == SKIP_NO_BUDGET


def test_decide_wager_custom_bounds():
    cfg = KrakenConfig(wager_floor_usd=200, wager_ceiling_usd=400)
    assert decide_wager(150, cfg).disposition == SKIP_BELOW_FLOOR
    assert decide_wager(250, cfg).disposition == PLACE
    assert decide_wager(600, cfg).amount_usd == 400.0


# --- KrakenControl atomic reservation --------------------------------------

def test_reserve_and_release():
    c = KrakenControl()
    assert c.reserve("ADMIN", 100, 500) is True
    assert c.pending_exposure("ADMIN") == 100.0
    assert c.reserve("ADMIN", 400, 500) is True
    assert c.pending_exposure("ADMIN") == 500.0
    assert c.reserve("ADMIN", 1, 500) is False  # over-commit
    c.release("ADMIN", 100)
    assert c.pending_exposure("ADMIN") == 400.0


def test_concurrent_reservation_no_double_spend():
    c = KrakenControl()
    results: list[bool] = []

    def worker() -> None:
        results.append(c.reserve("ADMIN", 300, 500))

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # 300+300 = 600 > 500, so exactly one of the three succeeds.
    assert results.count(True) == 1
    assert results.count(False) == 2


def test_toggle():
    c = KrakenControl()
    assert c.get_config("ADMIN").enabled is True
    c.toggle("ADMIN")
    assert c.get_config("ADMIN").enabled is False


def test_plan_wager_auto_reserve():
    c = KrakenControl()
    d = c.plan_wager("ADMIN", tradable_usd=3000, auto_reserve=True)
    # 10% of 3000 = 300 within [150, 500] -> place + reserve.
    assert d.disposition == PLACE
    assert d.amount_usd == 300.0
    assert c.pending_exposure("ADMIN") == 300.0


def test_plan_wager_disabled():
    c = KrakenControl(configs={"ADMIN": KrakenConfig(enabled=False)})
    d = c.plan_wager("ADMIN", tradable_usd=3000)
    assert d.disposition == SKIP_DISABLED


# --- premium desk formatters ------------------------------------------------

def test_format_premium_entry():
    text = format_premium_entry(
        ticker="KXBTC15M-26DEC040000-00", side="yes", entry_cents=50,
        tier="1U", wager_usd=150, contracts=300, ts=0,
    )
    assert "PRIVATE TRADING DESK" in text
    assert "HIGH-VALUE LIVE WHALE CALL" in text
    assert "YES" in text
    assert "150" in text


def test_format_premium_settlement():
    text = format_premium_settlement(
        ticker="X", side="no", entry_cents=50, exit_cents=90, net_pnl_usd=100,
        won=True, record={"wins": 3, "losses": 1, "net_pnl": 250}, ts=0,
    )
    assert "SETTLEMENT" in text
    assert "WIN" in text
    assert "3W / 1L" in text


# --- dual-channel broadcaster (mocked, failure-isolated) --------------------

async def test_broadcaster_isolates_failures():
    calls: list[str] = []

    async def send_fn(text, *, chat_id, thread_id, reply_to):
        calls.append(chat_id)
        if chat_id == "@btcpearlblk":
            raise RuntimeError("boom")
        return {"ok": True}

    b = KrakenBroadcaster(
        destinations=[
            {"chat_id": "@btcpearlblk", "thread_id": ""},
            {"chat_id": "-1004487238478", "thread_id": "849"},
        ],
        send_fn=send_fn,
    )
    results = await b.broadcast("hello")
    assert len(results) == 2
    assert results[0].startswith("failed:@btcpearlblk")
    assert results[1] == "ok:-1004487238478"
    assert calls == ["@btcpearlblk", "-1004487238478"]


def test_broadcaster_default_destinations(monkeypatch):
    for k in ("KRAKEN_CHANNEL", "KRAKEN_TOPIC_CHAT_ID", "KRAKEN_TOPIC_THREAD_ID"):
        monkeypatch.delenv(k, raising=False)
    b = KrakenBroadcaster(bot_token="")
    chats = [d["chat_id"] for d in b.destinations]
    assert "@btcpearlblk" in chats
    assert "-1004487238478" in chats
    topic = [d for d in b.destinations if d["chat_id"] == "-1004487238478"][0]
    assert topic["thread_id"] == "849"


def test_broadcaster_env_override_numeric_ids(monkeypatch):
    monkeypatch.setenv("KRAKEN_CHANNEL", "-1005644795362")
    monkeypatch.setenv("KRAKEN_TOPIC_CHAT_ID", "-1004487238478")
    monkeypatch.setenv("KRAKEN_TOPIC_THREAD_ID", "849")
    b = KrakenBroadcaster(bot_token="")
    chats = [d["chat_id"] for d in b.destinations]
    assert chats[0] == "-1005644795362"
    assert chats[1] == "-1004487238478"
    assert b.destinations[1]["thread_id"] == "849"


# --- wallet store kraken fields (control-center wiring) --------------------

def test_wallet_store_kraken_fields(tmp_path):
    from btc_edge.kings_picks.wallet_store import WalletConfigStore

    store = WalletConfigStore(str(tmp_path / "w.db"))
    cfg = store.get_or_create("ADMIN")
    assert cfg.kraken_enabled is False  # default OFF
    assert cfg.kraken_wager_floor_usd == 150.0
    assert cfg.kraken_wager_ceiling_usd == 500.0
    assert cfg.kraken_alloc_pct == 0.10

    store.set_kraken_enabled("ADMIN", True)
    store.set_kraken_wager_floor_usd("ADMIN", 200)
    store.set_kraken_wager_ceiling_usd("ADMIN", 450)
    store.set_kraken_alloc_pct("ADMIN", 0.25)
    cfg = store.get("ADMIN")
    assert cfg.kraken_enabled is True
    assert cfg.kraken_wager_floor_usd == 200.0
    assert cfg.kraken_wager_ceiling_usd == 450.0
    assert cfg.kraken_alloc_pct == 0.25

    store.toggle_kraken_enabled("ADMIN")
    assert store.get("ADMIN").kraken_enabled is False
    store.close()


def test_apply_wallet_action_kraken():
    from btc_edge.kings_picks import wallet_panel
    from btc_edge.kings_picks.wallet_store import get_wallet_config_store

    receipt = wallet_panel._apply_wallet_action("kraken", "ADMIN", "on")
    assert "KRAKEN" in receipt
    assert get_wallet_config_store().get("ADMIN").kraken_enabled is True


def test_apply_wallet_action_kraken_bounds():
    from btc_edge.kings_picks import wallet_panel
    from btc_edge.kings_picks.wallet_store import get_wallet_config_store

    receipt = wallet_panel._apply_wallet_action("kraken_bounds", "ADMIN", "aggressive")
    assert "Kraken" in receipt
    assert "AGGRESSIVE" in receipt
    cfg = get_wallet_config_store().get("ADMIN")
    assert cfg.kraken_wager_floor_usd == 300.0
    assert cfg.kraken_wager_ceiling_usd == 500.0


def test_apply_wallet_action_kraken_bounds_invalid():
    from btc_edge.kings_picks import wallet_panel

    receipt = wallet_panel._apply_wallet_action("kraken_bounds", "ADMIN", "yolo")
    assert receipt.startswith("❌")
    assert "Unknown Kraken bounds preset" in receipt


def test_set_kraken_wager_bounds_rejects_inverted(tmp_path):
    import pytest

    from btc_edge.kings_picks.wallet_store import WalletConfigStore

    store = WalletConfigStore(str(tmp_path / "w.db"))
    with pytest.raises(ValueError):
        store.set_kraken_wager_bounds("ADMIN", 500, 150)  # floor > ceiling
    with pytest.raises(ValueError):
        store.set_kraken_wager_bounds("ADMIN", "junk", 400)
    # a valid write persists both bounds atomically
    store.set_kraken_wager_bounds("ADMIN", 150, 300)
    cfg = store.get("ADMIN")
    assert cfg.kraken_wager_floor_usd == 150.0
    assert cfg.kraken_wager_ceiling_usd == 300.0
    store.close()


# --- SquidListener manual-only filtering + admin ping ------------------------

def test_lookup_bot_order_source_finds_order(tmp_path):
    import sqlite3

    from btc_edge.squid.squid_listener import lookup_bot_order_source

    db = str(tmp_path / "quartermaster.db")
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE qm_orders (client_order_id TEXT PRIMARY KEY, order_id TEXT)"
    )
    con.execute(
        "INSERT INTO qm_orders (client_order_id, order_id) VALUES ('cid-1', 'bot-order-uuid')"
    )
    con.commit()
    con.close()

    spec = (("quartermaster", db, "qm_orders", "order_id", "client_order_id"),)
    assert lookup_bot_order_source(order_id="bot-order-uuid", table_specs=spec) == "quartermaster"
    assert lookup_bot_order_source(client_order_id="cid-1", table_specs=spec) == "quartermaster"
    assert lookup_bot_order_source(order_id="manual-uuid", table_specs=spec) is None


class _FakeSquidDB:
    def __init__(self):
        self.inserted = []

    async def get_open_trade(self, ticker, side):
        return None

    async def insert_trade(self, **kw):
        self.inserted.append(kw)
        return 1

    async def update_trade(self, trade_id, **kw):
        return None

    async def list_open_trades(self):
        return []

    async def session_record(self):
        return {"wins": 0, "losses": 0, "net_pnl": 0.0}


def _run_fill(fill, *, bot_order_lookup=None):
    """Run one fill through a SquidListener; return (sent, premium, pings, db)."""
    import asyncio

    from btc_edge.squid.squid_listener import SquidListener

    sent: list[str] = []
    premium: list[str] = []
    pings: list[str] = []

    async def _send(text, **kw):
        sent.append(text)

    async def _premium(text):
        premium.append(text)

    async def _ping(text):
        pings.append(text)

    async def run():
        db = _FakeSquidDB()
        lst = SquidListener(
            db=db,
            send_telegram=_send,
            premium_send=_premium,
            admin_ping=_ping,
            bot_order_lookup=bot_order_lookup,
            buffer_sec=0.0,
        )
        await lst.handle_fill(fill)
        await lst.flush_buffer()
        if lst._flush_task is not None and not lst._flush_task.done():
            lst._flush_task.cancel()
        return db

    db = asyncio.run(run())
    return sent, premium, pings, db


def test_bot_fill_skipped_by_prefix():
    sent, premium, pings, db = _run_fill({
        "ticker": "KXBTC15M-26DEC040000-00", "side": "yes", "action": "buy",
        "count": 5, "price": 0.50,
        "client_order_id": "AI_v3_deadbeef", "order_id": "some-exchange-uuid",
    })
    assert sent == []
    assert premium == []
    assert pings == []
    assert db.inserted == []


def test_bot_fill_skipped_by_db_lookup():
    # Simulate the second defense layer: the fill's order_id is already in a bot table.
    sent, premium, pings, db = _run_fill(
        {
            "ticker": "KXBTC15M-26DEC040000-00", "side": "yes", "action": "buy",
            "count": 5, "price": 0.50,
            "client_order_id": "manual-looking-cid", "order_id": "kingspicks-order-uuid",
        },
        bot_order_lookup=lambda oid, cid: "kingspicks",
    )
    assert sent == []
    assert premium == []
    assert pings == []
    assert db.inserted == []


def test_manual_fill_broadcasts_and_pings():
    sent, premium, pings, db = _run_fill({
        "ticker": "KXBTC15M-26DEC040000-00", "side": "yes", "action": "buy",
        "count": 5, "price": 0.50,
        "client_order_id": None, "order_id": "manual-exchange-uuid",
    })
    assert len(sent) == 1          # topic 849 card
    assert len(premium) == 1       # @btcpearlblk premium card
    assert len(pings) == 1         # admin DM confirmation
    assert "Kraken manual entry" in pings[0]
    assert len(db.inserted) == 1


def test_normalize_kalshi_fill_yes():
    from btc_edge.squid.squid_listener import normalize_kalshi_fill

    norm = normalize_kalshi_fill({
        "ticker": "KXBTC15M-26DEC040000-00", "side": "yes", "action": "buy",
        "yes_price": 50, "count": 10, "client_order_id": None,
        "order_id": "manual-uuid", "trade_id": "trade-1",
    })
    assert norm["price"] == 0.50
    assert norm["count"] == 10
    assert norm["side"] == "yes"
    assert norm["action"] == "buy"
    assert norm["trade_id"] == "trade-1"


def test_normalize_kalshi_fill_no():
    from btc_edge.squid.squid_listener import normalize_kalshi_fill

    norm = normalize_kalshi_fill({
        "ticker": "KXBTC15M-26DEC040000-00", "side": "no", "action": "buy",
        "no_price": 30, "yes_price": 70, "count": 5, "trade_id": "trade-2",
    })
    assert norm["price"] == 0.30
    assert norm["side"] == "no"


def test_normalize_kalshi_fill_real_fields():
    from btc_edge.squid.squid_listener import normalize_kalshi_fill

    # The REAL /portfolio/fills payload: *_price_dollars strings + count_fp + fill_id.
    norm = normalize_kalshi_fill({
        "ticker": "KXBTC15M-26DEC050730-30", "side": "no", "action": "buy",
        "no_price_dollars": "0.8600", "yes_price_dollars": "0.1400",
        "count_fp": "160.60", "fill_id": "abc", "trade_id": "abc",
        "order_id": "uuid-123", "outcome_side": "no",
    })
    assert norm["price"] == 0.86
    assert norm["count"] == 160
    assert norm["side"] == "no"
    assert norm["trade_id"] == "abc"


# --- Kraken copy-trade fanout + Barbossa receipt ----------------------------

def test_format_barbossa_receipt():
    from btc_edge.squid.kraken_fanout import format_barbossa_receipt

    text = format_barbossa_receipt(
        ticker="KXBTC15M-26DEC050730-30", side="no", count=11,
        price_cents=86, wager_usd=10.0, alloc_pct=0.10, status="placed",
        order_id="order-xyz",
    )
    assert "BARBOSSA" in text
    assert "KRAKEN PICK" in text
    assert "GO DOWN" in text
    assert "$10.00" in text
    assert "11 cts" in text
    assert "10%" in text          # allocation %
    assert "order-xyz" in text    # order ID
    assert "PLACED" in text


class _FanoutCfg:
    def __init__(self, key, uid, enabled, alloc):
        self.account_key = key
        self.telegram_user_id = uid
        self.kraken_enabled = enabled
        self.kraken_alloc_pct = alloc


class _FanoutStore:
    def __init__(self, configs):
        self._configs = configs

    def list_all(self):
        return self._configs


def _run_fanout(store, submit, send_dm, get_balance, play=None, notify_admin=None):
    import asyncio

    from btc_edge.squid.kraken_fanout import fanout_kraken_play

    play = play or {
        "ticker": "KXBTC15M-26DEC050730-30", "side": "no",
        "price_cents": 86, "fill_id": "fill-1",
    }
    return asyncio.run(fanout_kraken_play(
        play, store=store, submit=submit, send_dm=send_dm, get_balance=get_balance,
        notify_admin=notify_admin,
    ))


def test_fanout_kraken_play_submits_and_dms(enroll_tenants):
    enroll_tenants("USER_111", "USER_222", "USER_333")
    store = _FanoutStore([
        _FanoutCfg("USER_111", 111, True, 0.10),
        _FanoutCfg("USER_222", 222, True, 0.25),
        _FanoutCfg("USER_333", 333, False, 0.10),  # disabled -> skipped
        _FanoutCfg("ADMIN", 0, True, 0.10),        # non-tenant -> skipped
    ])
    submits: list = []
    dms: list = []

    async def submit(account, ticker, side, count, price, signal_id=""):
        submits.append((account, count, round(price, 2), signal_id))
        return {"status": "placed", "order_id": "x"}

    async def send_dm(uid, text):
        dms.append((uid, text))

    async def get_balance(account):
        return {"USER_111": 100.0, "USER_222": 200.0, "USER_333": 300.0}[account]

    summary = _run_fanout(store, submit, send_dm, get_balance)

    assert summary["attempted"] == 2
    assert summary["succeeded"] == 2
    assert summary["skipped"] == 0
    assert summary["failed"] == 0
    # USER_111: 100 * 0.10 = $10 -> 10/0.86 = 11 cts
    # USER_222: 200 * 0.25 = $50 -> 50/0.86 = 58 cts
    assert submits[0][:3] == ("USER_111", 11, 0.86)
    assert submits[1][:3] == ("USER_222", 58, 0.86)
    assert submits[0][3] == "kraken-fill-1-111"  # idempotency key
    assert len(dms) == 2
    assert dms[0][0] == 111
    assert "BARBOSSA" in dms[0][1]


def test_fanout_kraken_play_fault_isolation(enroll_tenants):
    enroll_tenants("USER_111", "USER_222")
    store = _FanoutStore([
        _FanoutCfg("USER_111", 111, True, 0.10),
        _FanoutCfg("USER_222", 222, True, 0.10),
    ])
    submits: list = []
    dms: list = []

    async def submit(account, ticker, side, count, price, signal_id=""):
        if account == "USER_111":
            raise RuntimeError("429 rate limited")
        submits.append(account)
        return {"status": "placed", "order_id": "x"}

    async def send_dm(uid, text):
        dms.append(uid)

    async def get_balance(account):
        return 100.0

    summary = _run_fanout(store, submit, send_dm, get_balance)

    # USER_111 errored (isolated), USER_222 still succeeded + got its DM.
    assert summary["failed"] == 1
    assert summary["succeeded"] == 1
    assert submits == ["USER_222"]
    # EVERY wallet gets a receipt DM — including the errored one.
    assert dms == [111, 222]
    # The errored wallet's receipt carries the exact failure reason.
    assert summary["results"][0]["reason"] == "429 rate limited"
    assert "429 rate limited" in summary["results"][0]["receipt"]
    assert summary["results"][0]["dm_status"] == "sent"


def test_fanout_kraken_play_insufficient_balance(enroll_tenants):
    enroll_tenants("USER_111")
    store = _FanoutStore([
        _FanoutCfg("USER_111", 111, True, 0.10),
    ])
    submits: list = []
    dms: list = []

    async def submit(account, ticker, side, count, price, signal_id=""):
        submits.append(account)
        return {"status": "placed"}

    async def send_dm(uid, text):
        dms.append(uid)

    async def get_balance(account):
        return 0.50  # < price (0.86) -> insufficient

    summary = _run_fanout(store, submit, send_dm, get_balance)

    assert summary["skipped"] == 1
    assert summary["results"][0]["reason"] == "insufficient_balance (0.50 < 0.86)"
    assert submits == []   # never submitted
    # A receipt is STILL generated + DM'd even though the order was skipped.
    assert dms == [111]
    assert "insufficient_balance" in summary["results"][0]["receipt"]
    assert summary["results"][0]["dm_status"] == "sent"


def test_fanout_kraken_play_mirrors_receipts_to_admin(enroll_tenants):
    enroll_tenants("USER_444")
    store = _FanoutStore([
        _FanoutCfg("USER_444", 444, True, 0.50),
        _FanoutCfg("SHIPMATE", 6277884935, True, 0.10),
        _FanoutCfg("KAIDONNO", None, True, 0.10),  # no DM id -> still mirrors
    ])
    submits: list = []
    dms: list = []
    mirrors: list = []

    async def submit(account, ticker, side, count, price, signal_id=""):
        submits.append(account)
        return {"status": "placed", "order_id": f"o-{account}"}

    async def send_dm(uid, text):
        dms.append((uid, text))

    async def get_balance(account):
        return {"USER_444": 100.0, "SHIPMATE": 50.0, "KAIDONNO": 200.0}[account]

    async def notify_admin(text):
        mirrors.append(text)

    summary = _run_fanout(store, submit, send_dm, get_balance, notify_admin=notify_admin)

    assert summary["succeeded"] == 3
    # Every wallet got its personalized DM (KAIDONNO has no DM id -> skipped send).
    assert [d[0] for d in dms] == [444, 6277884935]
    # Every wallet's personalized receipt was mirrored to the admin.
    assert len(mirrors) == 3
    assert "444" in mirrors[0]
    assert "SHIPMATE" in mirrors[1]
    assert "KAIDONNO" in mirrors[2]
    assert "BARBOSSA" in mirrors[0]
    assert "dm_status" in summary["results"][0]


def test_enabled_tenant_accounts_includes_static_wallets(enroll_tenants):
    from btc_edge.squid.kraken_fanout import enabled_tenant_accounts

    enroll_tenants("USER_111", "USER_222")
    store = _FanoutStore([
        _FanoutCfg("USER_111", 111, True, 0.10),
        _FanoutCfg("PARTNER", 8267716397, True, 0.50),  # retired slot -> never a target
        _FanoutCfg("USER_555", 555, True, 0.10),  # not in the tenant tree -> fails closed
        _FanoutCfg("SHIPMATE", 6277884935, True, 0.10),
        _FanoutCfg("KAIDONNO", None, True, 0.10),
        _FanoutCfg("ADMIN", None, True, 0.25),   # source -> never a target
        _FanoutCfg("USER_222", 222, False, 0.10),  # disabled -> skipped
    ])
    keys = sorted(cfg.account_key for cfg in enabled_tenant_accounts(store))
    assert keys == ["KAIDONNO", "SHIPMATE", "USER_111"]


def test_apply_wallet_action_kraken_alloc():
    from btc_edge.kings_picks import wallet_panel
    from btc_edge.kings_picks.wallet_store import get_wallet_config_store

    receipt = wallet_panel._apply_wallet_action("kraken_alloc", "ADMIN", "25")
    assert "Kraken copy wager" in receipt
    assert get_wallet_config_store().get("ADMIN").kraken_alloc_pct == 0.25


def test_apply_wallet_action_kraken_alloc_rejects_invalid():
    from btc_edge.kings_picks import wallet_panel

    receipt = wallet_panel._apply_wallet_action("kraken_alloc", "ADMIN", "junk")
    assert receipt.startswith("❌")


def test_keyboard_has_kraken_copy_bot():
    from btc_edge.kings_picks import personal_dm_console as console

    kb = console.console_keyboard("KAIDONNO")
    payloads = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
    # Toggle renders — payload is "on"/"off" depending on current state.
    assert any(
        p in ("w_cfg:kraken:KAIDONNO:on", "w_cfg:kraken:KAIDONNO:off") for p in payloads
    )
    assert "w_cfg:kraken_alloc:KAIDONNO:25" in payloads


def test_duplicate_manual_pick_broadcasts_once():
    import asyncio

    from btc_edge.squid.squid_listener import SquidListener

    class DedupDB:
        def __init__(self):
            self.broadcast_keys: set = set()
            self.inserted = 0

        async def get_open_trade(self, ticker, side):
            return None

        async def insert_trade(self, **kw):
            self.inserted += 1
            return self.inserted

        async def update_trade(self, trade_id, **kw):
            return None

        async def list_open_trades(self):
            return []

        async def session_record(self):
            return {"wins": 0, "losses": 0, "net_pnl": 0.0}

        async def mark_broadcast(self, trade_key):
            if trade_key in self.broadcast_keys:
                return False
            self.broadcast_keys.add(trade_key)
            return True

    sent: list = []
    premium: list = []
    pings: list = []

    async def _send(text, **kw):
        sent.append(text)

    async def _premium(text):
        premium.append(text)

    async def _ping(text):
        pings.append(text)

    async def run():
        db = DedupDB()
        lst = SquidListener(
            db=db, send_telegram=_send, premium_send=_premium, admin_ping=_ping
        )
        # Two duplicate triggers for the SAME pick (same fill_id).
        await lst._emit("KXBTC15M-26DEC050730-30", "no", "buy", 5, 80, fill_id="pick-1")
        await lst._emit("KXBTC15M-26DEC050730-30", "no", "buy", 5, 80, fill_id="pick-1")
        return db

    db = asyncio.run(run())
    assert len(sent) == 1       # topic card broadcast strictly once
    assert len(premium) == 1    # premium card broadcast strictly once
    assert len(pings) == 1      # admin ping strictly once
    assert db.inserted == 1     # trade inserted once (no duplicate row)







