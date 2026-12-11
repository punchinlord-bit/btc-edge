"""Offline regressions for partner authorization, persistence and whale sizing."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from btc_edge.kings_picks.executor import KalshiExecutor
from btc_edge.kings_picks.partner_control_panel import is_partner_user
from btc_edge.kings_picks.partner_state import PartnerStateStore
from btc_edge.kings_picks.signal_parser import KingsSignal


def test_partner_name_must_match_exactly_and_have_sender_id():
    assert is_partner_user(123, "knowthyself777")
    assert is_partner_user(123, "@KnowThySelf777")
    assert not is_partner_user(123, "knowthyself777_imposter")
    assert not is_partner_user(None, "knowthyself777")


def test_state_atomic_updates_and_snapshot_isolation(tmp_path):
    path = tmp_path / "partner.json"
    store = PartnerStateStore(path)
    store.update(enabled=True, normal_alloc_pct=0.5)
    snapshot = store.get()
    snapshot.enabled = False
    assert store.get().enabled is True
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: store.update(brain_lane_enabled=True), range(25)))
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["brain_lane_enabled"] is True
    assert data["normal_alloc_pct"] == 0.5
    store.update(chat_id=42)
    store.clear_chat_id()
    assert store.get().chat_id is None
    assert store.get().brain_lane_enabled is True
    assert not list(tmp_path.glob("*.tmp"))


class _Client:
    def __init__(self, ask, bid, cash):
        self.ask, self.bid, self.cash = ask, bid, cash

    async def get_markets(self, ticker):
        return {"markets": [{"yes_ask_dollars": self.ask, "yes_bid_dollars": self.bid}]}

    async def get_balance(self):
        return {"balance": self.cash, "portfolio_value": 0}


def _signal(cap=0.50):
    return KingsSignal(ticker="KXBTC15M-TEST", side="yes", max_entry_price=cap)


def test_whale_slippage_above_posted_cap_is_rejected():
    # cap 0.50 + the 15c underdog allowance (50b8d38) = 0.65 ceiling: an ask one
    # cent past it is rejected, an ask exactly at it is still planned.
    plan = asyncio.run(KalshiExecutor(client=_Client(0.66, 0.65, 10000))._plan_order(_signal()))
    assert plan["status"] == "skipped"
    assert "slippage" in plan["error"]
    plan = asyncio.run(KalshiExecutor(client=_Client(0.65, 0.64, 10000))._plan_order(_signal()))
    assert plan["status"] == "planned", plan


def test_whale_cannot_buy_one_contract_when_budget_is_too_small():
    plan = asyncio.run(KalshiExecutor(client=_Client(0.50, 0.49, 1))._plan_order(_signal()))
    assert plan["status"] == "skipped"
    assert "afford" in plan["error"]


def test_hourly_failed_and_partial_exits_retain_position():
    from btc_edge.execution.hourly_sniper_engine import HourlySniperEngine, OpenPosition

    class Session:
        def log(self, record):
            pass

    class Heat:
        def __init__(self):
            self.released = 0.0

        def release(self, side, amount):
            self.released += amount

    class ExitClient:
        def __init__(self, result):
            self.result = result

        async def place_order(self, **kwargs):
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

    for result, remaining, released in [
        (RuntimeError("network"), 4, 0.0),
        ({"order": {"filled_count": 0}}, 4, 0.0),
        ({"order": {"filled_count": 2}}, 2, 1.0),
        ({"order": {"filled_count": 4}}, 0, 2.0),
    ]:
        heat = Heat()
        engine = HourlySniperEngine(kalshi_client=ExitClient(result), heat_gate=heat,
                                   session_logger=Session())
        engine.open_position = OpenPosition("T", "up", 1.0, "greater", 0.5, 50.0,
                                            4.0, 2.0, 1, 1.0, 0.0)
        asyncio.run(engine._execute_exit("test"))
        assert (engine.open_position.contracts if engine.open_position else 0) == remaining
        assert heat.released == released


def test_submitter_caps_price_and_stops_on_failed_cancel():
    from btc_edge.connectors.kalshi_client import KalshiClient, KalshiUnfilledError

    class Client(KalshiClient):
        def __init__(self, cancel_fails):
            self.submissions = []
            self.cancel_fails = cancel_fails

        async def place_order(self, **kwargs):
            self.submissions.append(kwargs)
            return {"order": {"order_id": "o", "filled_count": 0}}

        async def _poll_fill(self, order_id, timeout, interval):
            return 0

        async def cancel_order(self, order_id):
            if self.cancel_fails:
                raise RuntimeError("timeout")
            return {}

        async def get_order(self, order_id):
            # A cancel that FAILED must not be contradicted by the authoritative
            # read reporting "canceled" — that would clear the submitter to retry
            # an order that may still be resting (a duplicate-order risk).
            if self.cancel_fails:
                return {"order": {"status": "", "filled_count": 0}}
            return {"order": {"status": "canceled", "filled_count": 0}}

        async def get_orders(self, ticker=None, status=None):
            return {"orders": []}

        async def get_fills(self, **kwargs):
            return {"fills": []}

    failed = Client(True)
    try:
        asyncio.run(failed.submit_guaranteed_order("T", "yes", "buy", 2, 0.5))
        assert False, "cancel failure must block retries"
    except RuntimeError:
        assert len(failed.submissions) == 1

    capped = Client(False)
    try:
        asyncio.run(capped.submit_guaranteed_order("T", "yes", "buy", 2, 0.5,
                                                   hard_max_price_cents=51))
    except KalshiUnfilledError:
        pass
    assert all(o["price"] <= 0.51 + 1e-9 for o in capped.submissions)
    assert len(capped.submissions) == 2


def test_cross_process_ticker_lease(tmp_path):
    import os
    import subprocess
    import sys

    from btc_edge.execution.exposure_lock import StateCoordinator

    db = tmp_path / "locks.db"
    coordinator = StateCoordinator(db)
    owner = coordinator.try_acquire_ticker_lock("primary", "KXBTC-TEST")
    assert owner
    code = (
        "import sys; from btc_edge.execution.exposure_lock import StateCoordinator; "
        "print(StateCoordinator(sys.argv[1]).try_acquire_ticker_lock('primary','KXBTC-TEST') is None)"
    )
    result = subprocess.run([sys.executable, "-c", code, str(db)], capture_output=True,
                            text=True, env=os.environ.copy(), check=True)
    assert result.stdout.strip() == "True"
    assert not coordinator.release_ticker_lock("primary", "KXBTC-TEST", "wrong-owner")
    assert coordinator.release_ticker_lock("primary", "KXBTC-TEST", owner)
    assert coordinator.try_acquire_ticker_lock("primary", "KXBTC-TEST")


def test_partner_live_tier_sizing_and_fail_closed(tmp_path):
    from btc_edge.kings_picks.partner_executor import PartnerExecutor

    class CashClient:
        async def get_verified_liquid_cash(self):
            return 100.0

    executor = PartnerExecutor(client=CashClient())
    executor._state_store = PartnerStateStore(tmp_path / "partner.json")
    signal = _signal()
    for tier, allocation, contracts in [("STANDARD", 0.5, 100), ("BOMB", 0.5, 100),
                                         ("EXPERIMENTAL", 0.25, 50)]:
        plan = asyncio.run(executor.plan_dunecalls_signal(signal, "T", 0.5, tier))
        assert (plan["status"], plan["alloc_pct"], plan["contracts"]) == (
            "planned", allocation, contracts)
    executor._state_store.update(enabled=False)
    assert asyncio.run(executor.plan_dunecalls_signal(signal, "T", 0.5, "STANDARD"))["status"] == "disabled"
    executor._state_store.update(enabled=True)
    executor.client = object()
    assert asyncio.run(executor.plan_dunecalls_signal(signal, "T", 0.5, "STANDARD"))["status"] == "error"


def test_partner_panel_dm_pins_identity_and_routes_only_to_partner(tmp_path, monkeypatch):
    from btc_edge.kings_picks import partner_control_panel, partner_state
    from btc_edge.ml.ollama_telegram_agent import AutonomousDeskAgent

    store = PartnerStateStore(tmp_path / "partner.json")
    monkeypatch.setattr(partner_state, "_state_store", store)

    async def panel():
        return "partner panel", {"inline_keyboard": []}

    monkeypatch.setattr(partner_control_panel, "build_live_partner_panel", panel)
    agent = AutonomousDeskAgent(telegram_bot_token="test", telegram_chat_id="-1004487238478")
    sent = []

    async def dispatch(text, **kwargs):
        sent.append((text, kwargs.get("recipient_chat_id")))

    agent._dispatch_telegram = dispatch
    partner = {"from": {"id": 12345, "username": "knowthyself777"},
               "chat": {"id": 12345, "type": "private"}}
    asyncio.run(agent._handle_command("/panel", partner))
    assert sent == [("partner panel", "12345")]
    assert (store.get().user_id, store.get().chat_id) == (12345, 12345)
    impostor = {"from": {"id": 67890, "username": "knowthyself777"},
                "chat": {"id": 67890, "type": "private"}}
    asyncio.run(agent._handle_command("/panel", impostor))
    assert len(sent) == 1


def test_outbound_group_guard():
    from btc_edge.telegram_routing import guard_outbound_chat

    group = "-1004487238478"
    assert guard_outbound_chat(group, "15-minute narrator update") == "8462870321"
    assert guard_outbound_chat(group, "THE BLACK PEARL https://kalshi.com/markets/a/b") == group
    assert guard_outbound_chat(group, "DUNECALLS Kings https://kalshi.com/markets/a/b") == "8462870321"
    assert guard_outbound_chat(group, "THE BLACK PEARL https://kalshi.com.evil.test/markets/a") == "8462870321"


def test_king_pick_reaches_group():
    """A King's pick (raw or summary) always reaches the group — never the DM.

    Regression: the outbound firewall silently rerouted any un-branded tunnel
    signal (raw Discord message / summary card) to the admin DM, so the group
    never heard the pick. The "Market KXBTC…" contract line and the raw King
    phrasing must keep it in the group, while narrator chatter and bare-ticker
    diagnostics still stay off it.
    """
    from btc_edge.telegram_routing import guard_outbound_chat, king_pick_allowed

    group = "-1004487238478"
    admin = "8462870321"

    raw = (
        "Down\n15-minute market closes 9am EST\nOpen on Kalshi\n"
        "Potential profit on $1,000 at the King's 65-70¢ entry\n"
        "Market KXBTC15M-26NOV280900-00\nThe King's fill price. Not investment advice."
    )
    assert king_pick_allowed(raw)
    assert guard_outbound_chat(group, raw) == group
    assert guard_outbound_chat(group, "Market KXBTC15M-26NOV280900-00") == group
    assert guard_outbound_chat(group, "Open on Kalshi — tap in") == group

    # Internal chatter + bare-ticker diagnostics must NOT reach the group.
    assert guard_outbound_chat(group, "15-minute narrator update") == admin
    assert guard_outbound_chat(group, "15-minute KXBTC15M calls only") == admin


def test_wilson_and_fee_brain_assessment():
    from decimal import Decimal

    from btc_edge.brain.brain_lane import assess_bucket, estimated_fee, wilson_lower_bound

    assert wilson_lower_bound(0, 0) == 0.0
    assert 0.86 < wilson_lower_bound(25, 25) < 0.87
    assert estimated_fee(1, Decimal("0.50")) == Decimal("0.0175")
    assert estimated_fee(1, Decimal("0.50"), maker=True) == 0
    assert estimated_fee(1, Decimal("0.50"), maker=True, maker_fee_series=True) == Decimal("0.0044")
    assert not assess_bucket(24, 24, Decimal("0.50")).eligible
    assert assess_bucket(25, 25, Decimal("0.50")).eligible
    assert not assess_bucket(25, 25, Decimal("0.85")).eligible
    assert not assess_bucket(24, 24, Decimal("0.50")).eligible
    assert assess_bucket(25, 25, Decimal("0.50")).eligible
    assert not assess_bucket(25, 25, Decimal("0.85")).eligible


class _StoreStub:
    """Inert stand-in for ``TelegramRoutingStore`` (no DB writes in tests)."""

    def get(self, key, default=None):
        return default

    def set(self, key, value):
        return None


class _Resp:
    status_code = 200

    def raise_for_status(self):
        return None


def _patch_telegram(monkeypatch):
    """Patch httpx so Telegram sends are captured instead of transmitted."""
    import httpx

    captured: list = []

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None, data=None, files=None):
            captured.append({"url": url, "json": json or {}, "data": data or {}})
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    return captured


def test_whale_alert_reaches_main_group_via_button_url(monkeypatch):
    """The DUNECALLS market link lives on the inline button, not in the body.

    Regression: the guard only saw the body text, so every genuine whale alert was
    mistaken for unverified text and silently rerouted to the admin DM — the main
    group never received a single whale post.
    """
    from btc_edge.execution.alerts import TelegramAlerter
    from btc_edge.kings_picks.links import royal_buttons, royal_whale_alert

    captured = _patch_telegram(monkeypatch)
    group = "-1004487238478"
    alerter = TelegramAlerter(bot_token="offline", chat_id=group, store=_StoreStub())

    signal = KingsSignal(ticker="KXBTC15M-T", side="yes", max_entry_price=0.55,
                         raw_text="BTC 15m YES above 75,500")
    body = royal_whale_alert(signal, "KXBTC15M-T", 100.0, 200, 0.50, "executed", "o1")
    buttons = royal_buttons("KXBTC15M-T")

    asyncio.run(alerter.send(body, buttons, channel_type="knights_group"))
    assert len(captured) == 1
    assert str(captured[0]["json"]["chat_id"]) == group, "whale alert must reach the group"
    assert "THE BLACK PEARL" in captured[0]["json"]["text"]

    # A non-DUNECALLS message still gets firewalled to the admin DM.
    captured.clear()
    asyncio.run(alerter.send("15-minute narrator update", None,
                             channel_type="knights_group"))
    assert str(captured[0]["json"]["chat_id"]) == "8462870321"


def test_dual_executor_fires_both_wallets_on_standard_whale_call(tmp_path):
    """A plain STANDARD whale call must execute on BOTH accounts."""
    from btc_edge.kings_picks.dual_executor import (
        DualKalshiExecutor,
        PartnerConfig,
        _is_whale_signal,
        call_tier_of,
    )
    from btc_edge.kings_picks.partner_executor import PartnerExecutor

    class Primary:
        def __init__(self):
            self.submitted = []

        async def get_markets(self, ticker=None):
            return {"markets": [{"ticker": "KXBTC15M-T", "yes_ask_dollars": 0.50,
                                 "yes_bid_dollars": 0.49}]}

        async def get_balance(self):
            return {"balance": 50_000, "portfolio_value": 0}

        async def submit_guaranteed_order(self, **kw):
            self.submitted.append(kw)
            return {"order": {"order_id": "p1", "filled_count": kw["count"],
                              "remaining_count": 0, "avg_price": kw["price"]}}

    class Partner:
        def __init__(self):
            self.submitted = []

        async def get_verified_liquid_cash(self):
            return 500.0

        async def submit_guaranteed_order(self, **kw):
            self.submitted.append(kw)
            return {"order": {"order_id": "x1", "filled_count": kw["count"],
                              "remaining_count": 0, "avg_price": kw["price"]}}

    signal = _signal()
    assert call_tier_of(signal) == "STANDARD"
    assert _is_whale_signal(signal)

    primary, partner = Primary(), Partner()
    dual = DualKalshiExecutor(primary_client=primary,
                              partner_config=PartnerConfig(enabled=True))
    partner_exec = PartnerExecutor(client=partner)
    partner_exec._state_store = PartnerStateStore(tmp_path / "partner.json")
    partner_exec._state_store.update(enabled=True, normal_alloc_pct=0.50,
                                     experimental_alloc_pct=0.25, max_bet_usd=250.0)
    dual._partner_executor = partner_exec

    combo = asyncio.run(dual.execute_whale_signal(signal))
    assert combo["primary"]["status"] == "executed"
    assert combo["partner"]["status"] == "filled"
    assert len(primary.submitted) == 1 and len(partner.submitted) == 1
    assert primary.submitted[0]["ticker"] == partner.submitted[0]["ticker"]
    assert primary.submitted[0]["price"] == partner.submitted[0]["price"] == 0.50
    assert int(partner.submitted[0]["count"]) == 500  # 50% tier, $250 cap


def test_verified_liquid_cash_subtracts_resting_collateral():
    """Settled cash minus collateral on resting BUY orders only."""
    from btc_edge.connectors.kalshi_client import KalshiClient

    class Stub(KalshiClient):
        def __init__(self, balance, orders):
            self._balance, self._orders = balance, orders

        async def get_balance(self):
            return self._balance

        async def get_orders(self, ticker=None):
            return self._orders

    orders = {"orders": [
        {"action": "buy", "status": "resting", "remaining_count": 100, "price": 0.40},
        {"action": "buy", "status": "resting", "remaining_count": 50, "price": 0.20},
        {"action": "sell", "status": "resting", "remaining_count": 900, "price": 0.90},
        {"action": "buy", "status": "canceled", "remaining_count": 25, "price": 0.30},
    ]}
    stub = Stub({"balance": 100_000, "portfolio_value": 0}, orders)
    assert asyncio.run(stub.get_verified_liquid_cash()) == 950.0

    # Fails closed when the balance cannot be read.
    class Broken(KalshiClient):
        def __init__(self):
            super().__init__(signer=None, base_url="https://offline.invalid")

        async def get_balance(self):
            raise RuntimeError("no balance")

        async def get_orders(self, ticker=None):
            return {"orders": []}

    try:
        asyncio.run(Broken().get_verified_liquid_cash())
        assert False, "missing balance must fail closed"
    except RuntimeError:
        pass
    try:
        asyncio.run(Broken().get_verified_liquid_cash())
        assert False, "missing balance must fail closed"
    except RuntimeError:
        pass


# --- Passive Discord bridge (port 4555) --------------------------------------


class _ListenerLogStub:
    def log_signal(self, *a, **k):
        return None


class _ListenerGraderStub:
    def record(self, *a, **k):
        return None


def test_bridge_only_listener_is_passive_and_zero_discord_calls(tmp_path):
    """``use_direct_discord_token=false`` must make the listener fully bridge-only.

    Regression context: pinging ``discord.com/api`` directly got the previous account
    suspended, so in bridge mode the listener must never transmit a token, never open
    the gateway, never REST-poll, and must not report a false ``AUTH_FAILED``.
    """
    import time

    from btc_edge.kings_picks.discord_listener import (
        BRIDGE_STATUS,
        DiscordKingsListener,
        make_snowflake,
    )
    from btc_edge.kings_picks.state import KingsPicksConfig

    cfg = KingsPicksConfig(path=tmp_path / "cfg.json")
    cfg.data.update({
        "use_direct_discord_token": False,
        "discord_token": "never-used-token",
        "channel_id": 1561735559616012338,
        "guild_id": 1561726909103079455,
        "allowed_channel_ids": [1561735559616012338, 1561735555895656494],
        "bridge_max_age_seconds": 90.0,
    })
    listener = DiscordKingsListener(
        cfg,
        logger=_ListenerLogStub(),
        grader=_ListenerGraderStub(),
        send_telegram=lambda *a, **k: None,
        port=0,
        listener_start_epoch=time.time() - 120.0,
        last_seen_path=tmp_path / "last_seen.json",
    )

    assert listener.bridge_mode is True
    assert listener.direct_polling_enabled is False
    rep = listener.status_report()
    assert rep["status"] == BRIDGE_STATUS
    assert "SAFE PASSIVE MODE" in rep["status"]
    assert rep["auth_ok"] is True and rep["auth_error"] == ""
    assert "bridge-only" in rep["ingestion"]

    # Bridge mode performs ZERO Discord calls on every direct path.
    assert asyncio.run(listener.identify_auth()) is None
    assert asyncio.run(listener.fetch_messages(3)) == []
    assert asyncio.run(listener.test_ping()) == []

    # "New calls only" gate: stale DOM replay rejected, brand-new accepted.
    stale = make_snowflake(int((time.time() - 600) * 1000))
    fresh = make_snowflake(int(time.time() * 1000))
    assert listener._bridge_verdict({"message_id": stale})["action"] == "stale"
    assert listener._bridge_verdict({"message_id": fresh})["action"] == "fresh"
    # Re-delivery of the same message is deduped, not re-executed.
    listener._mark_seen(fresh)
    assert listener._bridge_verdict({"message_id": fresh})["action"] == "duplicate"
    # A message from a channel outside the allow-list is ignored.
    assert listener._bridge_verdict(
        {"message_id": fresh, "channel_id": "999999999"}
    )["action"] == "ignore"
    # The watermark is persisted so a restart cannot replay the whale book.
    assert (tmp_path / "last_seen.json").exists()


# --- Trading-loop settlement NameError regression ----------------------------


class _EnsStub:
    def __init__(self):
        self._history_y = [1, 0]
        self.updated = 0
        self.retrained = 0

    def update(self, features, outcome, tf):
        self.updated += 1

    def retrain_lgbm(self):
        self.retrained += 1

    def schedule_retrain(self):
        """Non-blocking retrain (matches the live ``ProbabilityEnsemble`` API)."""
        self.retrained += 1


class _RegistryStub:
    def __init__(self):
        self.windows = []

    def record_window(self, ev):
        self.windows.append(ev)


class _BrainStub:
    def __init__(self):
        self.outcomes = []

    def record_outcome(self, payload):
        self.outcomes.append(payload)


class _SwarmStub:
    def update(self, feats, outcome):
        return None


class _LoopSelf:
    def __init__(self):
        self.registry = _RegistryStub()
        self.brain = _BrainStub()
        self.swarm = _SwarmStub()
        self.persisted = 0
        self.beats = []

    def _persist_registry(self):
        self.persisted += 1

    def _ops_beat(self, *a, **k):
        self.beats.append(a)

    def _swarm_feats(self, features, tf):
        return {"x": 1.0}

    def _get_brain_dataset(self):
        return None

    def _persist_learning(self, tf, venue, features, outcome, ens, regime, open_price, spot, window):
        model_prob = float((window or {}).get("last_model_prob", 0.5) or 0.5)
        self.brain.record_outcome({"model_prob_up": model_prob})
        self._persist_registry()


def test_record_and_gate_never_raises_nameerror():
    """Regression: ``_record_and_gate`` referenced an undefined ``w`` on settlement.

    The live loop logged ``Trading loop error: name 'w' is not defined`` on every
    window close, so the brain ledger never received the outcome. The resolved-window
    dict is now passed explicitly and the ledger write must succeed.
    """
    from btc_edge.execution.trading_loop import TradingLoop

    fn = TradingLoop.__dict__["_record_and_gate"]
    stub = _LoopSelf()
    ens = _EnsStub()

    # With the window dict supplied -> no NameError, ledger records the real prob.
    fn(stub, ens, 900, "kalshi", {"x": 1.0}, 1.0, 100.0, 101.0,
       {"last_model_prob": 0.62, "last_features": {}})
    assert len(stub.registry.windows) == 1
    assert len(stub.brain.outcomes) == 1
    assert stub.brain.outcomes[0]["model_prob_up"] == 0.62
    assert stub.persisted == 1 and ens.updated == 1

    # Without a window dict -> still no NameError (falls back to 0.5).
    fn(stub, ens, 900, "kalshi", {"x": 1.0}, 0.0, 100.0, 99.0)
    assert len(stub.brain.outcomes) == 2
    assert stub.brain.outcomes[1]["model_prob_up"] == 0.5


# ===========================================================================
# Fix #1 — ``order acknowledgement missing order_id`` (kalshi_client.py)
# ===========================================================================
# Kalshi V2 wraps create-order acks in several envelopes. The old parser read
# only ``resp["order"]["order_id"]`` and raised "maker order acknowledgement
# missing order_id; reconcile before retry" whenever the ack was a list
# envelope, a flat dict, or a genuine post_only rejection. Every valid V2 shape
# must now normalize, and a truly-missing id must reconcile by client_order_id.


def test_order_envelope_extracts_order_id_from_every_v2_shape():
    """``_order_meta`` must normalize ALL Kalshi V2 order response envelopes."""
    from btc_edge.connectors.kalshi_client import _order_envelope, _order_meta

    cases = [
        ("{\"order\": {...}}", {"order": {"order_id": "o-1", "client_order_id": "c-1",
                                          "status": "executed", "filled_count": 2,
                                          "remaining_count": 0}}, "o-1", 2),
        ("{\"orders\": [...]}", {"orders": [{"order_id": "o-2", "status": "resting",
                                             "filled_count": 1, "remaining_count": 1}]},
         "o-2", 1),
        ("{\"order\": {\"orders\": [...]}}",
         {"order": {"orders": [{"order_id": "o-3", "filled_count": 3}]}}, "o-3", 3),
        ("flat dict", {"order_id": "o-4", "status": "executed", "filled_count": 4}, "o-4", 4),
        ("bare list", [{"order_id": "o-5", "filled_count": 5}], "o-5", 5),
        ("camelCase id", {"order": {"orderId": "o-6", "filled_count": 1}}, "o-6", 1),
    ]
    for label, envelope, want_id, want_filled in cases:
        meta = _order_meta(envelope)
        assert meta["order_id"] == want_id, f"{label}: got {meta['order_id']!r}"
        assert meta["filled_count"] == want_filled, f"{label}: fill count wrong"
        assert _order_envelope(envelope), f"{label}: envelope not resolved"

    # A genuine post_only rejection legitimately carries NO order id -> None, never a raise.
    rejection = {"order": {"status": "rejected", "reason": "post_only_cross"}}
    meta = _order_meta(rejection)
    assert meta["order_id"] is None
    assert meta["status"] == "rejected"

    # An empty/garbage body must degrade to a zeroed meta dict, never an exception.
    for junk in (None, {}, [], "boom", 7):
        meta = _order_meta(junk)
        assert meta["order_id"] is None and meta["filled_count"] == 0


def test_missing_order_id_auto_reconciles_via_client_order_id():
    """A V2 ack without ``order_id`` must be resolved by the client_order_id lookup.

    Regression: this used to raise ``order acknowledgement missing order_id;
    reconcile before retry`` and spam Telegram on every tick.
    """
    from btc_edge.connectors.kalshi_client import KalshiClient, OrderAckUnresolvedError

    class AckOnlyClient(KalshiClient):
        """Create-order ack carries NO order_id; the lookup recovers it."""

        def __init__(self) -> None:
            self.submissions: list[dict] = []
            self.lookups: list[tuple[str, str | None]] = []

        async def place_order(self, **kwargs):
            self.submissions.append(kwargs)
            return {"order": {"status": "executed", "filled_count": 0}}

        async def get_order_by_client_id(self, client_order_id, ticker=None):
            self.lookups.append((client_order_id, ticker))
            return {"order": {"order_id": "reconciled-1",
                              "client_order_id": client_order_id,
                              "status": "executed",
                              "filled_count": 2, "remaining_count": 0}}

        async def _poll_fill(self, order_id, timeout, interval):
            return 2

    client = AckOnlyClient()
    try:
        result = asyncio.run(
            client.submit_guaranteed_order("KXBTCD-T75500", "yes", "buy", 2, 0.55)
        )
    except OrderAckUnresolvedError as exc:  # pragma: no cover - regression guard
        raise AssertionError(f"raised on a recoverable ack: {exc}") from exc

    assert result["filled_count"] == 2, "reconciled fill count not surfaced"
    assert result["order_id"] == "reconciled-1"
    assert client.lookups, "client_order_id lookup was never attempted"
    cid, ticker = client.lookups[0]
    assert cid.startswith("AI_v3_"), f"lookup used the wrong key: {cid!r}"
    assert ticker == "KXBTCD-T75500", "lookup must carry the ticker filter"
    # The generated client_order_id is also what we submitted -> idempotent replay.
    assert client.submissions[0]["client_order_id"] == cid


def test_post_only_rejection_falls_back_to_next_tier_without_missing_order_id():
    """A ``post_only`` cross rejection is NOT an error: fall through to the taker."""
    from btc_edge.connectors.kalshi_client import (
        KalshiClient,
        KalshiUnfilledError,
        OrderAckUnresolvedError,
    )

    class RejectingClient(KalshiClient):
        def __init__(self) -> None:
            self.submissions: list[dict] = []
            self.lookups = 0

        async def place_order(self, **kwargs):
            self.submissions.append(kwargs)
            return {"order": {"status": "rejected", "reason": "post_only_cross"}}

        async def get_order_by_client_id(self, client_order_id, ticker=None):
            self.lookups += 1
            return None  # the order genuinely was never created

        async def get_fills(self, **kwargs):
            return {"fills": []}

    client = RejectingClient()
    try:
        asyncio.run(client.submit_guaranteed_order("T", "yes", "buy", 2, 0.55))
        raised: Exception | None = None
    except OrderAckUnresolvedError as exc:  # pragma: no cover - regression guard
        raised = exc
    except KalshiUnfilledError as exc:
        raised = exc

    assert not isinstance(raised, OrderAckUnresolvedError), (
        "post_only rejection must not surface as 'missing order_id'"
    )
    assert isinstance(raised, KalshiUnfilledError), (
        "an unfillable book must surface as KalshiUnfilledError, not an ack error"
    )
    # maker attempt + taker slippage tiers 1..3
    assert len(client.submissions) >= 2, "no taker fallback was attempted"
    assert client.lookups >= 1, "client_order_id reconciliation never ran"
    assert client.submissions[0]["post_only"] is True
    assert all(o["post_only"] is False for o in client.submissions[1:])


# ===========================================================================
# Fix #2 — hourly contract-type & ATM strike selection
# ===========================================================================
# Kalshi lists BOTH Range/Bracket (``-B`` / ``between``) and Above/Below
# Threshold (``-T`` / ``greater``|``less``) contracts per hour. A directional
# UP/DOWN trade must use a threshold contract only: a bracket's NO leg always
# trades near $0.98, which is exactly the "ENTER DOWN @ 0.98" bug.

_SPOT = 75_600.0


def _hourly_state() -> "object":
    from btc_edge.execution.hourly_sniper_engine import HourlyModelState

    # ~0.96% 1-sigma move over the hour; trending_up tilts p_up upward.
    return HourlyModelState(
        spot_price=_SPOT,
        hour_open_price=_SPOT,
        sigma_1h=1.6e-4,
        regime_5w="trending_up",
        t_rem_1h=3600.0,
    )


def _threshold(ticker: str, strike: float, ask_c: float, bid_c: float,
               stype: str = "greater") -> dict:
    market = {
        "ticker": ticker,
        "strike_type": stype,
        "yes_ask": ask_c,
        "yes_bid": bid_c,
    }
    if stype == "greater":
        market["floor_strike"] = strike
    else:
        market["cap_strike"] = strike
    return market


def _bracket(ticker: str, lo: float, hi: float, ask_c: float, bid_c: float) -> dict:
    return {
        "ticker": ticker,
        "strike_type": "between",
        "floor_strike": lo,
        "cap_strike": hi,
        "yes_ask": ask_c,
        "yes_bid": bid_c,
    }


def test_hourly_contract_type_filter_rejects_brackets():
    """``-B`` / ``between`` brackets must never be treated as threshold contracts."""
    from btc_edge.execution.hourly_sniper_engine import (
        contract_type_of,
        is_threshold_contract,
        ticker_strike_marker,
    )

    bracket = _bracket("KXBTCD-B75000/75100", 75_000.0, 75_100.0, 2, 1)
    assert ticker_strike_marker(bracket) == "B"
    assert contract_type_of(bracket) == "bracket"
    assert is_threshold_contract(bracket) is False

    # A threshold ticker suffix wins even without a strike_type field.
    thr = {"ticker": "KXBTCD-T75500"}
    assert ticker_strike_marker(thr) == "T"
    assert contract_type_of(thr) == "threshold"
    assert is_threshold_contract(thr) is True

    # ``-R`` range markers are brackets too.
    rng = _bracket("KXBTCD-R75000/75200", 75_000.0, 75_200.0, 3, 2)
    assert ticker_strike_marker(rng) == "R"
    assert contract_type_of(rng) == "bracket"

    # A plain ticker with no marker and no strike_type is unknown, never "threshold".
    assert contract_type_of({"ticker": "KXBTCD"}) == "unknown"
    # A ticker containing "BTC" must not be misread as a "B" marker.
    assert ticker_strike_marker({"ticker": "KXBTC"}) == ""


def test_hourly_market_discovery_filters_brackets():
    """``discover_hourly_markets`` / ``_series`` must never return a ``-B`` bracket."""
    import time as _time

    from btc_edge.connectors.kalshi_client import KalshiClient, _is_threshold_market

    def _stamp(offset: float) -> str:
        return _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(_time.time() + offset))

    class DiscoveryClient(KalshiClient):
        def __init__(self) -> None:
            self.markets = [
                # Bracket: NO leg ~0.98 -> must be dropped by discovery.
                {"ticker": "KXBTCD-B75000/75100", "strike_type": "between",
                 "floor_strike": 75_000.0, "cap_strike": 75_100.0,
                 "status": "open", "yes_ask": 2, "yes_bid": 1,
                 "close_time": _stamp(1800)},
                # Threshold: the only contract discovery may surface.
                {"ticker": "KXBTCD-T75500", "strike_type": "greater",
                 "floor_strike": 75_500.0, "status": "open",
                 "yes_ask": 55, "yes_bid": 54, "close_time": _stamp(1800)},
            ]

        async def get_series_markets(self, series_ticker):
            return [dict(m) for m in self.markets]

    client = DiscoveryClient()
    found = asyncio.run(client.discover_hourly_markets("KXBTCD", horizon_seconds=7200))
    assert [m["ticker"] for m in found] == ["KXBTCD-T75500"], (
        f"bracket leaked through discover_hourly_markets: {[m['ticker'] for m in found]}"
    )
    found = asyncio.run(client.discover_hourly_series(["KXBTCD"], horizon_seconds=7200))
    assert [m["ticker"] for m in found] == ["KXBTCD-T75500"], (
        f"bracket leaked through discover_hourly_series: {[m['ticker'] for m in found]}"
    )
    # The shared predicate is what the engine uses, so both agree by construction.
    assert _is_threshold_market({"ticker": "KXBTCD-T75500"}) is True
    assert _is_threshold_market(
        {"ticker": "KXBTCD-B75000/75100", "strike_type": "between"}
    ) is False


def test_hourly_selector_rejects_bracket_and_deep_itm_picks_atm_threshold():
    """The selector must skip brackets + 0.98 legs and pick the ATM ``-T`` strike."""
    from btc_edge.execution.hourly_sniper_engine import (
        SIDE_ASK_MAX,
        SIDE_ASK_MIN,
        select_atm_hourly_strike,
        select_optimal_hourly_strike,
    )

    markets = [
        # Bracket: its NO leg is ~0.98 — the ENTER DOWN @ 0.98 bug source.
        _bracket("KXBTCD-B75000/75100", 75_000.0, 75_100.0, 2, 1),
        # Deep-ITM threshold: YES 0.98 -> at most 2c of gross upside.
        _threshold("KXBTCD-T60000", 60_000.0, 98, 97),
        # Deep-OTM threshold: YES 0.02.
        _threshold("KXBTCD-T90000", 90_000.0, 2, 1),
        # ATM threshold: YES 0.60 / bid 0.59, 2c from spot -> the only valid pick.
        _threshold("KXBTCD-T75400", 75_400.0, 60, 59),
    ]

    pick = select_atm_hourly_strike(markets, _SPOT, "up")
    assert pick is not None, "no ATM threshold strike selected"
    assert pick["ticker"] == "KXBTCD-T75400", f"wrong ticker selected: {pick['ticker']}"
    assert SIDE_ASK_MIN <= pick["side_ask"] <= SIDE_ASK_MAX
    assert pick["side_ask"] == 0.60
    assert pick["contract_side"] == "yes"

    cand = select_optimal_hourly_strike(markets, _SPOT, _hourly_state())
    assert cand is not None, "no candidate produced by the EV selector"
    assert cand.ticker == "KXBTCD-T75400", f"wrong candidate: {cand.ticker}"
    assert cand.strike_type == "greater"
    assert SIDE_ASK_MIN <= cand.side_ask <= SIDE_ASK_MAX
    # The invariant the old code violated: price + edge can never exceed $1.00.
    assert cand.side_ask + cand.edge <= 1.0 + 1e-9
    # A >25c model/market disagreement is a data problem, never alpha.
    assert cand.edge <= 0.25 + 1e-9

    # Only brackets + 0.98 legs in the ladder -> NOTHING may be selected.
    poison = [
        _bracket("KXBTCD-B75000/75100", 75_000.0, 75_100.0, 2, 1),
        _threshold("KXBTCD-T75000", 75_000.0, 98, 97),
        _threshold("KXBTCD-T76000", 76_000.0, 2, 1),
    ]
    assert select_atm_hourly_strike(poison, _SPOT, "up") is None
    assert select_optimal_hourly_strike(poison, _SPOT, _hourly_state()) is None


# ===========================================================================
# Fix #3 — DOWN/NO edge math on the CHOSEN SIDE's price
# ===========================================================================
# The live log read ``[HOURLY] ENTER DOWN @ 0.98 stake=$0.00 (edge=0.750)``. At
# an entry price of 0.98 the maximum possible gross payout is 1.00, so the
# maximum possible edge is 0.02 — an edge of 0.750 proves the code subtracted
# the WRONG side's price (p_down - yes_price instead of p_down - no_ask - fee).


def test_hourly_down_edge_uses_no_ask_not_yes_price():
    """DOWN edge must be ``p_down - no_ask - fee``, and price+edge < 1.00."""
    from btc_edge.execution.hourly_sniper_engine import (
        _fee_per_contract,
        net_edge_for_side,
        side_ask_price,
    )

    # A "greater" strike DOWN trade buys the NO leg: no_ask = 1 - yes_bid.
    market = _threshold("KXBTCD-T75500", 75_500.0, 3, 2)  # YES 0.03 / bid 0.02
    no_ask, contract_side, _ = side_ask_price(market, "down")
    assert contract_side == "no"
    assert abs(no_ask - 0.98) < 1e-9, f"no_ask should be 0.98, got {no_ask}"

    # THE BUG: p_down=0.75 against a 0.98 NO ask must be NEGATIVE, never 0.750.
    edge = net_edge_for_side(0.75, 0.98)
    fee = _fee_per_contract(0.98)
    assert abs(edge - (0.75 - 0.98 - fee)) < 1e-12
    assert edge < 0.0, f"edge at 0.98 must be negative, got {edge:+.3f}"
    assert abs(edge - 0.750) > 0.5, "edge still computed against the wrong side"
    # Max gross upside at 0.98 is 0.02, so |edge| can never exceed 0.02 + fee.
    assert edge >= -(0.98 - 0.75) - fee - 1e-12
    # The invariant: price + edge can never exceed the $1.00 payout.
    assert 0.98 + edge < 1.0

    # A tradeable DOWN leg: p_down 0.7013 vs a 0.58 NO ask -> positive net edge.
    down_market = _threshold("KXBTCD-T76200", 76_200.0, 57, 42, stype="less")
    ask, contract_side, _ = side_ask_price(down_market, "down")
    # For a "less" strike the DOWN direction IS the YES leg.
    assert contract_side == "yes", "down on a 'less' strike must buy YES"
    assert abs(ask - 0.57) < 1e-9
    good = net_edge_for_side(0.7013, 0.57)
    assert good > 0.0, f"tradeable DOWN edge must be positive, got {good:+.4f}"
    assert 0.57 + good < 1.0

    # Every edge the module produces must satisfy the payout invariant.
    for p in (0.55, 0.62, 0.75, 0.90):
        for price in (0.30, 0.45, 0.60, 0.80, 0.98):
            e = net_edge_for_side(p, price)
            assert price + e <= 1.0 + 1e-9, f"invariant broken at p={p} price={price}"


def test_hourly_down_selector_never_returns_a_098_leg():
    """The EV selector must reject the ``ENTER DOWN @ 0.98`` leg outright."""
    from btc_edge.execution.hourly_sniper_engine import select_optimal_hourly_strike

    # Spot is ABOVE the bracket band, so its NO leg is priced at 0.98 — the
    # exact quote that produced the bug. The selector must return None.
    markets = [_bracket("KXBTCD-B75000/75100", 75_000.0, 75_100.0, 2, 1)]
    assert select_optimal_hourly_strike(markets, _SPOT, _hourly_state()) is None

    # A 0.98 threshold leg is equally unpickable.
    markets = [_threshold("KXBTCD-T75000", 75_000.0, 98, 97)]
    assert select_optimal_hourly_strike(markets, _SPOT, _hourly_state()) is None

    # A tradeable "less" strike (DOWN = YES at 0.58) IS selectable.
    markets = [_threshold("KXBTCD-T76200", 76_200.0, 58, 57, stype="less")]
    cand = select_optimal_hourly_strike(markets, _SPOT, _hourly_state())
    assert cand is not None
    assert cand.side == "down" and cand.contract_side == "yes"
    assert abs(cand.side_ask - 0.58) < 1e-9
    assert cand.side_ask + cand.edge <= 1.0 + 1e-9


# ===========================================================================
# Fix #4 — zero-stake phantoms, min-hold, and Telegram spam
# ===========================================================================
# ``[HOURLY] ENTER DOWN @ 0.98 stake=$0.00`` created an "open position" with no
# contract behind it, which the next tick "exited" -> the flip/exit spam loop.
# A zero-stake decision must never open a position or emit a message.


class _NoopSession:
    def __init__(self) -> None:
        self.records: list[dict] = []

    def log(self, record: dict) -> None:
        self.records.append(record)


class _SpyHeat:
    def __init__(self) -> None:
        self.registered = 0.0
        self.released = 0.0

    def register(self, side: str, amount: float) -> None:
        self.registered += amount

    def release(self, side: str, amount: float) -> None:
        self.released += amount

    def available(self, side: str) -> float:
        return 100.0


class _SpyAlerter:
    enabled = True

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)


class _SpyClient:
    """Records submitted orders; ``filled`` controls the acknowledged fill."""

    def __init__(self, filled: int = 1, result=None) -> None:
        self.filled = filled
        self.result = result
        self.calls: list[dict] = []

    async def submit_guaranteed_order(self, **kwargs):
        self.calls.append(kwargs)
        if self.result is not None:
            return self.result
        return {"order": {"order_id": "f1", "filled_count": self.filled,
                          "remaining_count": 0}}

    async def place_order(self, **kwargs):
        self.calls.append(kwargs)
        if self.result is not None:
            return self.result
        return {"order": {"order_id": "f1", "filled_count": self.filled,
                          "remaining_count": 0}}


def _buy_decision(**overrides):
    from btc_edge.execution.hourly_sniper_engine import HourlyDecision

    base = dict(
        action="BUY",
        venue="kalshi",
        ticker="KXBTCD-T75500",
        side="down",
        strike=75_500.0,
        strike_type="greater",
        contract_side="no",
        entry_price=0.55,
        p_1h=0.62,
        edge=0.10,
        confidence=0.70,
        tier=1,
        multiplier=1.25,
        contracts=2.0,
        notional_dollars=1.10,
        order_type="maker",
    )
    base.update(overrides)
    return HourlyDecision(**base)


def test_hourly_zero_stake_never_opens_position_or_alerts():
    """``stake <= 0`` / ``contracts < 1`` must never record a position or message."""
    from btc_edge.execution.hourly_sniper_engine import HourlySniperEngine

    for zero in (
        _buy_decision(contracts=0.0, notional_dollars=0.0),
        _buy_decision(contracts=0.0, notional_dollars=0.0, entry_price=0.98),
        _buy_decision(contracts=0.4, notional_dollars=0.0),
        _buy_decision(contracts=2.0, notional_dollars=0.0),
    ):
        heat = _SpyHeat()
        alerter = _SpyAlerter()
        client = _SpyClient()
        engine = HourlySniperEngine(
            kalshi_client=client, alerter=alerter, heat_gate=heat,
            session_logger=_NoopSession(),
        )
        asyncio.run(engine._execute_buy(zero))
        assert engine.open_position is None, "zero-stake phantom position recorded"
        assert client.calls == [], "zero-stake decision reached the exchange"
        assert heat.registered == 0.0, "heat registered for a phantom"
        assert alerter.sent == [], f"zero-stake emitted a Telegram message: {alerter.sent}"


def test_hourly_unfilled_order_never_opens_position_or_alerts(monkeypatch):
    """An acknowledged-but-unfilled order must release heat and stay flat."""
    from btc_edge.execution.hourly_sniper_engine import HourlySniperEngine

    # ``_alert`` is gated by the TELEGRAM SPAM PURGE policy: routine [HOURLY]
    # chatter is log-only unless verbose broadcast is explicitly enabled. This
    # test asserts the ENTER alert DOES fire on a real fill, so opt in.
    monkeypatch.setenv("TELEGRAM_VERBOSE_BROADCAST", "1")

    heat = _SpyHeat()
    alerter = _SpyAlerter()
    client = _SpyClient(filled=0)
    engine = HourlySniperEngine(
        kalshi_client=client, alerter=alerter, heat_gate=heat,
        session_logger=_NoopSession(),
    )
    asyncio.run(engine._execute_buy(_buy_decision()))
    assert len(client.calls) == 1, "the order should still have been attempted"
    assert engine.open_position is None, "unfilled order became a position"
    assert heat.released == heat.registered, "heat was not released after no fill"
    assert alerter.sent == [], f"unfilled order emitted a Telegram message: {alerter.sent}"

    # And a REAL fill does open the position with the real fill count.
    heat = _SpyHeat()
    alerter = _SpyAlerter()
    engine = HourlySniperEngine(
        kalshi_client=_SpyClient(filled=2), alerter=alerter, heat_gate=heat,
        session_logger=_NoopSession(),
    )
    asyncio.run(engine._execute_buy(_buy_decision()))
    assert engine.open_position is not None
    assert engine.open_position.contracts == 2.0
    assert engine.open_position.notional_dollars == round(2 * 0.55, 2)
    assert len(alerter.sent) == 1 and "[1H-SNIPER]" in alerter.sent[0]
    # The message must carry the accurate ticker/strike/side/contracts/stake/edge.
    msg = alerter.sent[0]
    for token in ("KXBTCD-T75500", "DOWN", "no", "@ 55c", "x2", "stake=$1.10", "edge=+0.100"):
        assert token in msg, f"{token!r} missing from ENTER message: {msg!r}"


def test_hourly_exit_never_fires_inside_min_hold_or_on_zero_stake():
    """MIN_HOLD_SECONDS blocks a single-tick flip; a phantom exit never messages."""
    import time as _time

    from btc_edge.execution.hourly_sniper_engine import (
        MIN_HOLD_SECONDS,
        HourlySniperEngine,
        OpenPosition,
    )

    # (a) Position younger than MIN_HOLD_SECONDS -> no order, no message.
    heat = _SpyHeat()
    alerter = _SpyAlerter()
    client = _SpyClient(filled=2)
    engine = HourlySniperEngine(
        kalshi_client=client, alerter=alerter, heat_gate=heat,
        session_logger=_NoopSession(),
    )
    engine.open_position = OpenPosition(
        "KXBTCD-T75500", "down", 75_500.0, "greater", 0.55, 55.0,
        2.0, 1.10, 1, 1.25, _time.time(),
    )
    asyncio.run(engine._execute_exit("signal flipped"))
    assert client.calls == [], "exit fired inside the min-hold window"
    assert engine.open_position is not None, "position dropped inside min hold"
    assert alerter.sent == [], f"min-hold exit emitted a message: {alerter.sent}"

    # (b) A zero-stake phantom is dropped silently: no order, no message.
    heat = _SpyHeat()
    alerter = _SpyAlerter()
    client = _SpyClient(filled=2)
    engine = HourlySniperEngine(
        kalshi_client=client, alerter=alerter, heat_gate=heat,
        session_logger=_NoopSession(),
    )
    engine.open_position = OpenPosition(
        "KXBTCD-T75500", "down", 75_500.0, "greater", 0.98, 98.0,
        0.0, 0.0, 1, 1.25, _time.time() - MIN_HOLD_SECONDS - 5.0,
    )
    asyncio.run(engine._execute_exit("signal flipped"))
    assert client.calls == [], "phantom exit reached the exchange"
    assert engine.open_position is None, "phantom position not dropped"
    assert alerter.sent == [], f"phantom exit emitted a message: {alerter.sent}"


def test_hourly_error_alerts_are_deduplicated_within_cooldown(monkeypatch):
    """A repeatedly-rejected order must alert ONCE per 300s, not on every tick."""
    import time as _time

    from btc_edge.execution.hourly_sniper_engine import (
        ERROR_ALERT_COOLDOWN_SECONDS,
        HourlySniperEngine,
    )

    assert ERROR_ALERT_COOLDOWN_SECONDS == 300.0
    # ``_alert`` is log-only unless verbose broadcast is enabled (spam purge).
    monkeypatch.setenv("TELEGRAM_VERBOSE_BROADCAST", "1")
    alerter = _SpyAlerter()
    engine = HourlySniperEngine(
        kalshi_client=_SpyClient(), alerter=alerter, heat_gate=_SpyHeat(),
        session_logger=_NoopSession(),
    )

    async def _fire(n: int, text: str, key: str) -> None:
        # ``_alert`` schedules via ``get_running_loop().create_task``, so the
        # calls must happen inside a live event loop.
        for _ in range(n):
            engine._alert_error(text, key=key)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    # 10 identical failures in one second -> exactly ONE Telegram message.
    asyncio.run(_fire(10, "[1H-SNIPER] buy failed", "buy-failed:KXBTCD-T75500"))
    assert len(alerter.sent) == 1, f"error alert not deduplicated: {alerter.sent}"

    # A different key alerts independently.
    asyncio.run(_fire(1, "[1H-SNIPER] other failure", "other"))
    assert len(alerter.sent) == 2

    # An expired cooldown allows a fresh alert for the same key.
    engine._error_alert_ts["buy-failed:KXBTCD-T75500"] = (
        _time.time() - ERROR_ALERT_COOLDOWN_SECONDS - 1.0
    )
    asyncio.run(_fire(1, "[1H-SNIPER] buy failed", "buy-failed:KXBTCD-T75500"))
    assert len(alerter.sent) == 3, "expired cooldown must allow a fresh alert"


# ---------------------------------------------------------------------------
# DUAL-HORIZON LOCK — next-day / distant-expiry hard block
# ---------------------------------------------------------------------------

def test_dual_horizon_lock_blocks_next_day_and_distant_expiry():
    """``YYMMMDDHH`` ticker token + ``close_time`` must hard-block distant contracts."""
    from datetime import datetime, timezone

    from btc_edge.execution.hourly_sniper_engine import (
        REJECT_NEXT_DAY,
        market_close_ts,
        validate_same_window_ticker,
    )

    # 2026-11-07 23:00 EST == 2026-11-08 04:00 UTC; "now" is 22:30 EST.
    now = datetime(2026, 11, 8, 3, 30, tzinfo=timezone.utc)

    # (a) The live same-window contract is allowed.
    ok, reason = validate_same_window_ticker("KXBTCD-26NOV0723-T75500", now, 3600.0)
    assert ok and reason == "same_window", f"{ok} {reason}"

    # (b) TOMORROW's 23:00 contract is blocked even though the clock hour matches.
    ok, reason = validate_same_window_ticker("KXBTCD-26NOV0823-T75500", now, 3600.0)
    assert not ok and reason == REJECT_NEXT_DAY

    # (c) Same day but 6 hours out is beyond the 60-minute horizon.
    ok, reason = validate_same_window_ticker("KXBTCD-26NOV0805-T75500", now, 3600.0)
    assert not ok and reason == REJECT_NEXT_DAY

    # (d) A pure up/down series (no date token) fails open — close_time covers it.
    ok, reason = validate_same_window_ticker("KXBTC15M", now, 3600.0)
    assert ok and reason == "no_ticker_date_token"

    # (e) ``close_time`` ALWAYS wins over ``expiration_time`` (delayed settlement).
    expected = datetime(2026, 11, 8, 4, 0, tzinfo=timezone.utc).timestamp()
    assert market_close_ts({
        "close_time": "2026-11-08T04:00:00Z",
        "expiration_time": "2026-11-10T04:00:00Z",
    }) == expected
    assert market_close_ts({"expiration_time": "2026-11-08T04:00:00Z"}) == expected
    assert market_close_ts({}) is None


def test_kalshi_discovery_helper_rejects_distant_tickers():
    """The connector's deferred helpers mirror the engine's dual-horizon lock."""
    from datetime import datetime, timezone

    from btc_edge.connectors.kalshi_client import _market_close_ts, _ticker_window_ok

    now = datetime(2026, 11, 8, 3, 30, tzinfo=timezone.utc).timestamp()
    assert _ticker_window_ok("KXBTCD-26NOV0723-T75500", now, 3600.0) is True
    assert _ticker_window_ok("KXBTCD-26NOV0823-T75500", now, 3600.0) is False
    assert _market_close_ts({
        "close_time": "2026-11-08T04:00:00Z",
        "expiration_time": "2026-11-10T04:00:00Z",
    }) == datetime(2026, 11, 8, 4, 0, tzinfo=timezone.utc).timestamp()


# ---------------------------------------------------------------------------
# 6-POINT SignalCriticGate — 1h and 15m lanes
# ---------------------------------------------------------------------------

def _clean_critic_kwargs(**overrides):
    """A structurally perfect setup that must score 100/100 and be allowed."""
    base = dict(
        ticker="KXBTC15M-TEST",
        side="up",
        side_ask=0.55,
        side_bid=0.53,
        spot=75_000.0,
        strike=75_000.0,
        sigma_1m=0.0002,
        t_rem=1800.0,
        p_side=0.62,
        net_edge=0.07,
        trend_1m=0.10,
        trend_5m=0.10,
        ofi=0.10,
        window_key="kalshi-1",
        asset="BTC",
    )
    base.update(overrides)
    return base


def test_signal_critic_gate_vetoes_each_structural_law():
    """Every one of the six laws must hard-veto when measurably violated."""
    from btc_edge.strategies.signal_critic import (
        VETO_CONSECUTIVE_LOSS_COOLDOWN,
        VETO_EDGE_BELOW_FLOOR,
        VETO_MTF_CHOP_CONFLICT,
        VETO_OTM_DISTANCE,
        VETO_PER_HOUR_CADENCE,
        VETO_PRICE_BAND,
        VETO_WIDE_SPREAD,
        SignalCriticGate,
    )

    # Law 1 — wide spread (10c > 5c max).
    gate = SignalCriticGate()
    assert gate.critique(**_clean_critic_kwargs(side_bid=0.45)).veto == VETO_WIDE_SPREAD

    # Law 2 — poor reward-to-risk price band (> 0.72).
    gate = SignalCriticGate()
    assert gate.critique(**_clean_critic_kwargs(side_ask=0.80, side_bid=0.78)).veto == (
        VETO_PRICE_BAND
    )

    # Law 3 — OTM strike further than 1.20 sigma_rem out.
    gate = SignalCriticGate()
    verdict = gate.critique(**_clean_critic_kwargs(strike=76_000.0))
    assert verdict.veto == VETO_OTM_DISTANCE
    assert verdict.dist_sigma > 1.20

    # Law 4 — 5m trend AND order-flow imbalance both oppose an UP entry.
    # ``strike`` sits 1.3% below spot so law 3 (fragile ITM) stays clear.
    gate = SignalCriticGate()
    assert gate.critique(
        **_clean_critic_kwargs(strike=74_000.0, trend_5m=-0.10, ofi=-0.10)
    ).veto == VETO_MTF_CHOP_CONFLICT

    # Law 6a — per-window cadence cap (one live entry per window).
    gate = SignalCriticGate()
    gate.record_entry("kalshi-1", asset="BTC")
    assert gate.critique(**_clean_critic_kwargs()).veto == VETO_PER_HOUR_CADENCE

    # Law 6b — two consecutive live losses -> 60-minute cooldown.
    gate = SignalCriticGate()
    gate.record_loss("BTC")
    gate.record_loss("BTC")
    assert gate.is_cooling_down("BTC")
    assert gate.critique(**_clean_critic_kwargs()).veto == VETO_CONSECUTIVE_LOSS_COOLDOWN

    # Calibrated edge floor — 3c net edge is below the 6.5c floor.
    gate = SignalCriticGate()
    assert gate.critique(**_clean_critic_kwargs(net_edge=0.03)).veto == VETO_EDGE_BELOW_FLOOR


def test_signal_critic_gate_allows_clean_setup_and_is_fail_open():
    """A clean setup scores 100/100; missing book/vol inputs award their points."""
    from btc_edge.strategies.signal_critic import SignalCriticGate, critic_summary_line

    gate = SignalCriticGate()
    verdict = gate.critique(**_clean_critic_kwargs())
    assert verdict.allow is True
    assert verdict.score == 100
    assert verdict.checks == ("spread", "price", "distance", "mtf", "brain", "cadence")
    assert "🧠 Critic: 100/100" in critic_summary_line(verdict)

    # Fail-open: no side_bid / strike / sigma -> laws 1 & 3 award full points.
    gate = SignalCriticGate()
    verdict = gate.critique(
        side="up", side_ask=0.55, t_rem=1800.0, net_edge=0.07, window_key="k2",
    )
    assert verdict.allow is True, verdict.reason
    assert verdict.score == 100


def _loop_critic_stub(gate):
    """Minimal stand-in for ``TradingLoop`` state used by ``_apply_critic_gate``."""
    from types import SimpleNamespace

    return SimpleNamespace(
        _critic=gate,
        _last_critic=None,
        _kalshi_ticker=lambda venue: "KXBTC15M-TEST",
        _asset_for_venue=lambda venue: "BTC",
        _realized_vol_per_sec=lambda ctx: 0.0002 / 60.0,
    )


def _critic_ctx(**overrides):
    from btc_edge.strategies.base import MarketContext

    base = dict(
        venue="kalshi",
        timeframe_seconds=900,
        window_ts=1_800_000_000,
        window_open_price=75_000.0,
        current_spot=75_050.0,
        time_remaining=780.0,
        contract_price=0.55,
        prob_estimate=0.62,
        window_delta_pct=0.10,
        option_implied_prob=0.55,
        book_imbalance=0.10,
        micro_acceleration=0.10,
        regime="DAMPENING",
    )
    base.update(overrides)
    return MarketContext(**base)


def _critic_decision(**overrides):
    from btc_edge.strategies.base import StrategyDecision

    base = dict(
        strategy="momentum",
        side="up",
        action="buy",
        price=0.55,
        size=2.0,
        order_type="maker",
        reason="unit-test",
        prob_estimate=0.62,
        ev_estimate=0.07,
    )
    base.update(overrides)
    return StrategyDecision(**base)


def test_15m_lane_critic_gate_vetoes_buys_and_never_gates_sells():
    """``_apply_critic_gate`` must drop vetoed BUYs but always pass SELLs through."""
    from btc_edge.execution.trading_loop import TradingLoop
    from btc_edge.strategies.signal_critic import (
        VETO_MTF_CHOP_CONFLICT,
        SignalCriticGate,
    )

    gate = SignalCriticGate()
    stub = _loop_critic_stub(gate)
    sell = _critic_decision(action="sell", side="down")
    clean_buy = _critic_decision()

    kept = TradingLoop._apply_critic_gate(stub, [sell, clean_buy], _critic_ctx(), 900, "kalshi")
    assert [d.action for d in kept] == ["sell", "buy"], kept
    assert stub._last_critic is not None and stub._last_critic.allow is True

    # A structurally conflicted BUY is vetoed; the SELL survives untouched.
    # ``_apply_critic_gate`` passes ``strike=None`` (law 3 fails open), so the
    # 5m trend + OFI conflict is the law that fires here.
    vetoing_ctx = _critic_ctx(micro_acceleration=-0.10, book_imbalance=-0.10)
    kept = TradingLoop._apply_critic_gate(stub, [sell, clean_buy], vetoing_ctx, 900, "kalshi")
    assert [d.action for d in kept] == ["sell"], kept
    assert stub._last_critic.veto == VETO_MTF_CHOP_CONFLICT

    # Empty input and a missing gate are both no-ops.
    assert TradingLoop._apply_critic_gate(stub, [], _critic_ctx(), 900, "kalshi") == []
    stub._critic = None
    assert TradingLoop._apply_critic_gate(stub, [clean_buy], _critic_ctx(), 900, "kalshi") == [
        clean_buy
    ]


# ---------------------------------------------------------------------------
# Zero-leakage ticker leases across the execution paths
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolate_engine_leases(tmp_path, monkeypatch):
    """Keep every lease test OFF the production ``data/state_locks.db``.

    ``HourlySniperEngine._execute_buy`` acquires its leases through the
    module-level ``try_acquire_*_lock`` helpers, which point at the PRODUCTION
    ``data/state_locks.db``. Any test that opens a real position therefore leaks a
    1-HOUR event lease into the live lock table; the dead pytest process's lease
    then blocks every later run — and the live engine — for the rest of the hour
    (observed: a leaked ``KXBTCD`` lease from PID 25584 blocked subsequent runs).
    Every test in this module is redirected to a throwaway database instead.
    """
    from btc_edge.execution import hourly_sniper_engine as eng
    from btc_edge.execution.exposure_lock import StateCoordinator

    coordinator = StateCoordinator(tmp_path / "leases.db")
    for name in (
        "try_acquire_ticker_lock",
        "release_ticker_lock",
        "try_acquire_event_lock",
        "release_event_lock",
    ):
        monkeypatch.setattr(eng, name, getattr(coordinator, name))
    return coordinator


def _patch_engine_locks(monkeypatch, tmp_path):
    """Point the engine's lease helpers at an isolated SQLite file.

    Patches BOTH the ticker lease and the event-window lease, because
    ``_execute_buy`` consults the event lease first; patching only the ticker
    lease leaves the event lease writing to the real production database.
    """
    from btc_edge.execution import hourly_sniper_engine as eng
    from btc_edge.execution.exposure_lock import StateCoordinator

    coordinator = StateCoordinator(tmp_path / "locks.db")
    monkeypatch.setattr(eng, "try_acquire_ticker_lock", coordinator.try_acquire_ticker_lock)
    monkeypatch.setattr(eng, "release_ticker_lock", coordinator.release_ticker_lock)
    monkeypatch.setattr(eng, "try_acquire_event_lock", coordinator.try_acquire_event_lock)
    monkeypatch.setattr(eng, "release_event_lock", coordinator.release_event_lock)
    return coordinator


def test_engine_buy_is_blocked_while_ticker_lease_is_held(tmp_path, monkeypatch):
    """A held lease must stop a second 1H submitter; release frees the contract."""
    from btc_edge.execution.exposure_lock import PRIMARY_ACCOUNT_ID
    from btc_edge.execution.hourly_sniper_engine import HourlySniperEngine

    coordinator = _patch_engine_locks(monkeypatch, tmp_path)
    alerter = _SpyAlerter()
    client = _SpyClient(filled=2)
    engine = HourlySniperEngine(
        kalshi_client=client, alerter=alerter, heat_gate=_SpyHeat(),
        session_logger=_NoopSession(),
    )
    decision = _buy_decision(contracts=2.0)

    held = coordinator.try_acquire_ticker_lock(PRIMARY_ACCOUNT_ID, decision.ticker)
    assert held
    asyncio.run(engine._execute_buy(decision))
    assert client.calls == [], "second submitter fired while the lease was held"
    assert engine.open_position is None, "blocked buy still opened a position"
    assert alerter.sent == [], f"blocked buy alerted: {alerter.sent}"

    # Releasing the lease lets the engine submit and open the position.
    assert coordinator.release_ticker_lock(PRIMARY_ACCOUNT_ID, decision.ticker, held)
    asyncio.run(engine._execute_buy(decision))
    assert len(client.calls) == 1, "released lease did not allow submission"
    assert engine.open_position is not None

    # The engine released its own lease in ``finally`` — no leak.
    assert coordinator.try_acquire_ticker_lock(PRIMARY_ACCOUNT_ID, decision.ticker)


def test_engine_exit_releases_lease_and_blocks_while_held(tmp_path, monkeypatch):
    """The 1H exit path takes the same lease and always releases it."""
    import time as _time

    from btc_edge.execution.exposure_lock import PRIMARY_ACCOUNT_ID
    from btc_edge.execution.hourly_sniper_engine import (
        MIN_HOLD_SECONDS,
        HourlySniperEngine,
        OpenPosition,
    )

    coordinator = _patch_engine_locks(monkeypatch, tmp_path)
    client = _SpyClient(filled=2)
    engine = HourlySniperEngine(
        kalshi_client=client, alerter=_SpyAlerter(), heat_gate=_SpyHeat(),
        session_logger=_NoopSession(),
    )
    engine.open_position = OpenPosition(
        "KXBTCD-T75500", "down", 75_500.0, "greater", 0.55, 55.0,
        2.0, 1.10, 1, 1.25, _time.time() - MIN_HOLD_SECONDS - 5.0,
    )

    held = coordinator.try_acquire_ticker_lock(PRIMARY_ACCOUNT_ID, "KXBTCD-T75500")
    assert held
    asyncio.run(engine._execute_exit("signal flipped"))
    assert client.calls == [], "exit fired while the lease was held"
    assert engine.open_position is not None, "blocked exit dropped the position"

    assert coordinator.release_ticker_lock(PRIMARY_ACCOUNT_ID, "KXBTCD-T75500", held)
    asyncio.run(engine._execute_exit("signal flipped"))
    assert len(client.calls) == 1, "released lease did not allow the exit"
    assert engine.open_position is None
    # Lease released in ``finally`` on the exit path too.
    assert coordinator.try_acquire_ticker_lock(PRIMARY_ACCOUNT_ID, "KXBTCD-T75500")


def test_dual_executor_uses_separate_account_leases(tmp_path, monkeypatch):
    """Primary and partner each hold their OWN lease on the same ticker."""
    from btc_edge.execution import exposure_lock
    from btc_edge.execution.exposure_lock import (
        PARTNER_ACCOUNT_ID,
        PRIMARY_ACCOUNT_ID,
        WHALE_PRIMARY_ACCOUNT_ID,
        StateCoordinator,
    )
    from btc_edge.kings_picks import dual_executor as de
    from btc_edge.kings_picks import partner_executor as pe

    coordinator = StateCoordinator(tmp_path / "locks.db")
    monkeypatch.setattr(de, "try_acquire_ticker_lock", coordinator.try_acquire_ticker_lock)
    monkeypatch.setattr(de, "release_ticker_lock", coordinator.release_ticker_lock)
    monkeypatch.setattr(pe, "try_acquire_ticker_lock", coordinator.try_acquire_ticker_lock)
    monkeypatch.setattr(pe, "release_ticker_lock", coordinator.release_ticker_lock)
    # Keep the module-level default DB out of the shared ``data/`` directory.
    monkeypatch.setattr(exposure_lock, "DEFAULT_LOCK_DB", tmp_path / "locks.db")

    # ``_submit_primary`` is an instance method (it may re-resolve the primary
    # client when a fallback plan carries no handle), so build a real executor.
    executor = de.DualKalshiExecutor(primary_client=_SpyClient(filled=1))

    # A lease held by the PARTNER account must NOT block the primary submitter.
    held = coordinator.try_acquire_ticker_lock(PARTNER_ACCOUNT_ID, "KXBTCD-T75500")
    assert held
    plan = {"_client": _SpyClient(filled=1), "ticker": "KXBTCD-T75500",
            "side": "yes", "contracts": 2, "price": 0.55}
    result = asyncio.run(executor._submit_primary(plan))
    assert result["status"] == "executed", result
    # Primary released its own WHALE lease; the partner lease is still held.
    primary_probe = coordinator.try_acquire_ticker_lock(
        WHALE_PRIMARY_ACCOUNT_ID, "KXBTCD-T75500"
    )
    assert primary_probe, "whale primary lease leaked after _submit_primary"
    assert coordinator.release_ticker_lock(
        WHALE_PRIMARY_ACCOUNT_ID, "KXBTCD-T75500", primary_probe
    )
    assert coordinator.try_acquire_ticker_lock(PARTNER_ACCOUNT_ID, "KXBTCD-T75500") is None
    assert coordinator.release_ticker_lock(PARTNER_ACCOUNT_ID, "KXBTCD-T75500", held)

    # The whale engine deliberately uses its OWN lease id: the baseline 15m
    # TradingLoop / 1H sniper hold ``PRIMARY_ACCOUNT_ID`` leases on the same
    # contract, and sharing that id made every whale call silently skip with
    # "ticker_lease_held". A baseline lease must therefore NOT block the whale.
    held = coordinator.try_acquire_ticker_lock(PRIMARY_ACCOUNT_ID, "KXBTCD-T75500")
    assert held
    client = _SpyClient(filled=1)
    plan = {"_client": client, "ticker": "KXBTCD-T75500", "side": "yes",
            "contracts": 2, "price": 0.55}
    result = asyncio.run(executor._submit_primary(plan))
    assert result["status"] == "executed", result
    assert len(client.calls) == 1, "whale primary blocked by the baseline lease"
    assert coordinator.release_ticker_lock(PRIMARY_ACCOUNT_ID, "KXBTCD-T75500", held)

    # A WHALE lease held elsewhere still blocks a duplicate whale submit.
    held = coordinator.try_acquire_ticker_lock(
        WHALE_PRIMARY_ACCOUNT_ID, "KXBTCD-T75500"
    )
    assert held
    dup = _SpyClient(filled=1)
    plan = {"_client": dup, "ticker": "KXBTCD-T75500", "side": "yes",
            "contracts": 2, "price": 0.55}
    result = asyncio.run(executor._submit_primary(plan))
    assert result["status"] == "skipped" and result["reason"] == "ticker_lease_held"
    assert dup.calls == [], "whale primary fired while its own lease was held"
    assert coordinator.release_ticker_lock(
        WHALE_PRIMARY_ACCOUNT_ID, "KXBTCD-T75500", held
    )


# ---------------------------------------------------------------------------
# Telegram outbound guard coverage
# ---------------------------------------------------------------------------

def test_health_checker_ops_alerts_are_routed_through_the_guard():
    """Standalone ops alerts must never bypass ``guard_outbound_chat``."""
    import importlib.util
    from pathlib import Path

    from btc_edge.telegram_routing import DEFAULT_ADMIN_USER_ID, DEFAULT_GROUP_CHAT_ID

    path = Path(__file__).resolve().parents[1] / "scripts" / "health_checker.py"
    spec = importlib.util.spec_from_file_location("_hc_probe", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    # Plain ops text aimed at the protected group is rerouted to the Admin DM.
    module.TELEGRAM_CHAT_ID = str(DEFAULT_GROUP_CHAT_ID)
    assert module._routed_chat_id("engine restarted OK") == str(DEFAULT_ADMIN_USER_ID)
    # An explicitly-addressed non-group chat id is honoured as-is.
    module.TELEGRAM_CHAT_ID = "-123456"
    assert module._routed_chat_id("anything at all") == "-123456"

