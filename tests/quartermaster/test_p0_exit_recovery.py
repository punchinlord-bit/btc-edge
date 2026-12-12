"""P0 regression: Quartermaster live-exit recovery (post-burn-in audit).

* every Sentinel/Whale-Shark/QM client_order_id is Kalshi V2-valid and <=40 chars;
* ``build_kalshi_order_body`` fails closed BEFORE the POST on an invalid id;
* non-crypto (boxing) positions are never touched, even with SENTINEL_IGNORE_MANUAL off;
* crypto positions without a bot-placed fill are never touched (owned-position lock);
* coverage is built dynamically from the tenant tree.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from btc_edge.connectors.kalshi_client import (
    build_kalshi_order_body,
    compact_client_order_id,
    is_valid_client_order_id,
)
from btc_edge.quartermaster.coverage import make_sentinel_clients_fn
from btc_edge.quartermaster.sentinel import (
    NormalizedPosition,
    PendingExitLock,
    QuartermasterSentinel,
    default_bot_owned,
    manual_non_crypto,
    sentinel_series_allowed,
)

# The exact production failure shapes from server_err.txt (66-86 chars, ``.``).
BAD_IDS = [
    "qm-sentinel:ADMIN:KXBTCD-26DEC1110-T45999.99:exit:1797035155538-12",
    "qm-sentinel:ADMIN:KXBOXINGMOV-26DEC13ABCDEFGHIJ-ABCDEFGH:exit:1797035155538-3",
    "x" * 65,
    "",
    "has space",
]


@pytest.mark.parametrize("cid", BAD_IDS)
def test_invalid_or_long_client_order_id_rejected_before_send(cid):
    assert not is_valid_client_order_id(cid)
    if cid:  # an empty id falls back to the auto-generated (valid) one
        with pytest.raises(ValueError):
            build_kalshi_order_body("KXBTC15M-X", "yes", "sell", 1, 0.5,
                                    order_type="ioc", client_order_id=cid)


def test_valid_ids_pass_and_compact_ids_fit():
    body = build_kalshi_order_body("KXBTC15M-X", "yes", "buy", 1, 0.5)
    assert is_valid_client_order_id(body["client_order_id"])
    cid = compact_client_order_id("qm-x", "USER_6141174343", "KXBTCD-26DEC1110-T45999.99", 1, 2)
    assert len(cid) <= 40 and is_valid_client_order_id(cid) and cid.startswith("qm-x:")


def test_sentinel_exit_ids_unique_valid_and_short(tmp_path):
    s = QuartermasterSentinel(
        config_store=SimpleNamespace(get=lambda w: SimpleNamespace(enabled=False)),
        clients={}, now_fn=lambda: 1000.0, lock=PendingExitLock(str(tmp_path / "l.db")),
    )
    ids = {s._exit_client_order_id("USER_6141174343", "KXBTCD-26DEC1110-T45999.99") for _ in range(50)}
    assert len(ids) == 50  # same clock ms, still fresh per attempt
    assert all(len(c) <= 40 and is_valid_client_order_id(c) for c in ids)


def test_whale_shark_and_qm_supervisor_ids_fit():
    from btc_edge.lanes.whale_shark.idempotency import client_order_id_for
    from btc_edge.quartermaster.supervisor import Quartermaster as QuartermasterSupervisor

    kw = dict(window_id=1797077700, asset="btc", side="yes", edge_name="edge5_late_window",
              price_cents=52, contracts=10)
    a = client_order_id_for(**kw)
    assert a == client_order_id_for(**kw) and len(a) <= 40 and is_valid_client_order_id(a)
    long_base = QuartermasterSupervisor._client_order_id(
        None, "USER_6141174343", "kings-KXBTCD-26DEC1110-T45999.99-abcdef", "exit")
    assert len(long_base) <= 34 and is_valid_client_order_id(long_base + ":12")
    assert QuartermasterSupervisor._client_order_id(None, "W", "sig-1", "exit") == "qm:W:sig-1:exit"


def test_series_allowlist():
    assert sentinel_series_allowed("KXBTC15M-26DEC120115-15")
    assert sentinel_series_allowed("KXBTCD-26DEC1110-T45999.99")
    assert sentinel_series_allowed("kxeth15m-x") and sentinel_series_allowed("KXXRP15M-X")
    for t in ("KXBOXING-26DEC13-A", "KXBOXINGMOV-26DEC13-A", "KXNFLGAME-X", "", None):
        assert not sentinel_series_allowed(t)
    assert manual_non_crypto(NormalizedPosition("KXBOXING-X", "yes", 1, 50))


class _Client:
    def __init__(self, tickers, bot_filled=()):
        self.tickers = tickers
        self.bot_filled = set(bot_filled)
        self.order_lookups: list[str] = []
        self.book_calls: list[str] = []
        self.created: list[dict] = []

    async def get_positions(self, limit=200):
        return {"market_positions": [
            {"ticker": t, "position_fp": "10.00", "market_exposure_dollars": "5.00",
             "total_traded_dollars": "5.00"} for t in self.tickers]}

    async def get_orders(self, ticker=None, status=None):
        self.order_lookups.append(ticker)
        if ticker in self.bot_filled:
            return {"orders": [{"order_id": "o1", "client_order_id": "AI_v3_abc",
                                "fill_count_fp": "10.00"}]}
        return {"orders": [{"order_id": "m1", "client_order_id": "", "fill_count_fp": "10.00"}]}

    async def get_orderbook(self, ticker):
        self.book_calls.append(ticker)
        return {"orderbook_fp": {"yes_dollars": [["0.05", "50"]], "no_dollars": [["0.94", "50"]]}}

    async def create_order(self, *a, **k):
        self.created.append({"args": a, **k})
        return {"order": {"order_id": "x", "fill_count_fp": "10.00"}}


def _sentinel(tmp_path, client, **kw):
    async def strike_fn(ticker):
        return {"close_ts": 10_000.0 + 600, "strike": 100.0, "strike_type": "greater"}

    return QuartermasterSentinel(
        config_store=SimpleNamespace(get=lambda w: SimpleNamespace(
            enabled=True, dead_money_bailout_enabled=True, early_profit_lock_enabled=True)),
        clients={"ADMIN": client}, dry_run=False, autonomous_live=True,
        alert_cooldown=0.0, exec_cooldown=0.0, now_fn=lambda: 10_000.0,
        lock=PendingExitLock(str(tmp_path / "lock.db")), shark_owned_fn=lambda p: False,
        strike_fn=strike_fn, **kw,
    )


def test_boxing_never_touched_even_with_ignore_manual_off(tmp_path, monkeypatch):
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "TRUE")
    client = _Client(["KXBOXING-26DEC13-A", "KXBOXINGMOV-26DEC13-B"],
                     bot_filled={"KXBOXING-26DEC13-A", "KXBOXINGMOV-26DEC13-B"})
    s = _sentinel(tmp_path, client, ignore_manual=False)
    for _ in range(3):
        asyncio.run(s.run_once())
    assert client.book_calls == [] and client.created == [] and client.order_lookups == []


def test_crypto_without_bot_fill_is_manual_and_untouched(tmp_path, monkeypatch):
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "TRUE")
    client = _Client(["KXBTCD-26DEC1110-T45999.99", "KXETH15M-26DEC120130-30"],
                     bot_filled={"KXETH15M-26DEC120130-30"})
    s = _sentinel(tmp_path, client, manual_owned_fn=manual_non_crypto)
    asyncio.run(s.run_once())
    assert set(client.order_lookups) == {"KXBTCD-26DEC1110-T45999.99", "KXETH15M-26DEC120130-30"}
    assert client.book_calls == ["KXETH15M-26DEC120130-30"]  # only the bot-owned one
    assert all(c["args"][0] == "KXETH15M-26DEC120130-30" for c in client.created)
    # ownership verdicts are cached (no lookup storm every 2s)
    asyncio.run(s.run_once())
    assert len(client.order_lookups) == 2


def test_default_bot_owned_fails_closed():
    pos = NormalizedPosition("KXBTC15M-X", "yes", 1, 50)

    class Boom:
        async def get_orders(self, **k):
            raise RuntimeError("429")

    assert asyncio.run(default_bot_owned("ADMIN", Boom(), pos)) is False
    assert asyncio.run(default_bot_owned("ADMIN", object(), pos)) is False


def test_dynamic_tenant_coverage(tmp_path):
    from btc_edge.accounts.tenant_tree import (
        CRED_NONE, CRED_TENANT_VAULT, STATUS_ACTIVE, STATUS_PAUSED, TIER_1_SIGNALS,
        TIER_2_AUTOMATION, TIER_3_LIFETIME,
    )

    def node(tid, tier, status=STATUS_ACTIVE, auth=True, cred=CRED_TENANT_VAULT, admin=False):
        return SimpleNamespace(tenant_id=tid, tier=tier, status=status, wallet_auth_ok=auth,
                               credential_source=cred, is_admin=admin,
                               capabilities=__import__("btc_edge.accounts.tenant_tree", fromlist=["x"])
                               .capabilities_for(tier))

    store = SimpleNamespace(list_all=lambda: [
        node("ADMIN", "admin_root", admin=True),
        node("SHIPMATE", TIER_2_AUTOMATION, cred="env_static"),
        node("USER_6141174343", TIER_2_AUTOMATION),
        node("USER_7769875447", TIER_3_LIFETIME, status=STATUS_PAUSED),  # exits never gated
        node("USER_6775276838", TIER_1_SIGNALS, auth=False, cred=CRED_NONE),  # signals only
        node("KAIDONNO", TIER_2_AUTOMATION, auth=False, cred=CRED_NONE),  # pending setup
    ])
    built: list[str] = []

    def builder(tid):
        built.append(tid)
        return f"client:{tid}"

    fn = make_sentinel_clients_fn("admin-client", store=store, builder=builder)
    out = fn()
    assert out == {"ADMIN": "admin-client", "SHIPMATE": "client:SHIPMATE",
                   "USER_6141174343": "client:USER_6141174343",
                   "USER_7769875447": "client:USER_7769875447"}
    fn()
    assert sorted(built) == ["SHIPMATE", "USER_6141174343", "USER_7769875447"]  # cached

    s = QuartermasterSentinel(
        config_store=SimpleNamespace(get=lambda w: SimpleNamespace(enabled=False)),
        clients={"ADMIN": "admin-client"}, clients_fn=fn, now_fn=lambda: 1.0,
        lock=PendingExitLock(str(tmp_path / "l.db")),
    )
    asyncio.run(s.run_once())
    assert set(s.clients) == set(out)
