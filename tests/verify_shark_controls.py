"""Automated verification for the per-account Shark controls + Kalshi V2 hardening.

Runnable two ways:
    pytest tests/verify_shark_controls.py -v
    python tests/verify_shark_controls.py

Covers the four required checks:
1. Per-account asset isolation (persisted across reload, fan-out filters correctly).
2. Risk guardrails (78c strict band, 40% reserve floor).
3. Fault isolation (asyncio.gather return_exceptions=True).
4. Kalshi V2 math (Decimal orderbook_fp + ceil fee).
"""

from __future__ import annotations

import sys
from pathlib import Path

# Bootstrap ``src`` onto the path so this file also runs via plain ``python``.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import asyncio
import tempfile
from decimal import Decimal

from btc_edge.connectors.kalshi_client import (
    fp_count,
    fp_dollars,
    kalshi_taker_fee_cents,
    parse_orderbook_fp,
)
from btc_edge.kings_picks.account_guards import (
    evaluate_account,
    filter_accounts_for_asset,
    reserve_floor_ok,
    strict_price_band_ok,
)
from btc_edge.kings_picks.wallet_store import WalletConfigStore


def _store(tmp_path):
    return WalletConfigStore(str(tmp_path / "wallet_configs.db"))


# --- 1) per-account asset isolation ------------------------------------------


def test_per_account_asset_isolation_persists_across_reload(tmp_path):
    store = _store(tmp_path)
    for key in ("ACCOUNT_A", "ACCOUNT_B"):
        store.get_or_create(key, defaults={"bot_enabled": 1, "shark_bot_enabled": 1})
    # A: BTC only.
    store.set_trade_asset("ACCOUNT_A", "BTC", True)
    store.set_trade_asset("ACCOUNT_A", "ETH", False)
    store.set_trade_asset("ACCOUNT_A", "SOL", False)
    # B: ETH + SOL only.
    store.set_trade_asset("ACCOUNT_B", "BTC", False)
    store.set_trade_asset("ACCOUNT_B", "ETH", True)
    store.set_trade_asset("ACCOUNT_B", "SOL", True)
    store.close()

    # Restart / reload from SQLite.
    reloaded = _store(tmp_path)
    assert [c.account_key for c in filter_accounts_for_asset(reloaded, "BTC")] == ["ACCOUNT_A"]
    assert [c.account_key for c in filter_accounts_for_asset(reloaded, "ETH")] == ["ACCOUNT_B"]
    assert [c.account_key for c in filter_accounts_for_asset(reloaded, "SOL")] == ["ACCOUNT_B"]
    assert filter_accounts_for_asset(reloaded, "XRP") == []
    assert filter_accounts_for_asset(reloaded, "GOLD") == []
    reloaded.close()


# --- 2) risk guardrails -------------------------------------------------------


def test_strict_price_band_blocks_78c():
    assert strict_price_band_ok(0.78) == (False, "high_price_fee_erosion")
    assert strict_price_band_ok(78)[0] is False
    assert strict_price_band_ok(0.69)[0] is True
    assert strict_price_band_ok(0.91)[0] is True


def test_reserve_floor_blocks_below_40pct():
    assert reserve_floor_ok(1000.0, 400.0, 0.40) == (True, "")
    assert reserve_floor_ok(1000.0, 380.0, 0.40) == (False, "reserve_floor_breached")
    # A 0% floor (fully deployed account) never blocks on cash.
    assert reserve_floor_ok(1000.0, 1.0, 0.0) == (True, "")


def test_evaluate_account_applies_guards_independently(tmp_path):
    store = _store(tmp_path)
    store.get_or_create(
        "ACCOUNT_A", defaults={"shark_bot_enabled": 1, "locked_reserve_pct": 0.40}
    )
    store.set_strict_price_band("ACCOUNT_A", True)
    cfg = store.get("ACCOUNT_A")

    # 78c contract -> strict band blocks it.
    v = evaluate_account(cfg, asset="BTC", price_cents=78, equity_usd=1000, cash_usd=800)
    assert v["status"] == "skipped" and v["reason"] == "high_price_fee_erosion"
    # 50c contract but cash below the 40% floor -> reserve blocks it.
    v2 = evaluate_account(cfg, asset="BTC", price_cents=50, equity_usd=1000, cash_usd=380)
    assert v2["status"] == "skipped" and v2["reason"] == "reserve_floor_breached"
    # Good price + reserve -> allowed.
    v3 = evaluate_account(cfg, asset="BTC", price_cents=50, equity_usd=1000, cash_usd=800)
    assert v3["status"] == "allowed"
    store.close()


# --- 3) fault isolation -------------------------------------------------------


def test_fault_isolation_across_accounts():
    async def execute(account: str, *, fail: bool = False):
        if fail:
            raise RuntimeError("401 Unauthorized: bad Kalshi key")
        return {"account": account, "status": "filled"}

    async def run():
        return await asyncio.gather(
            execute("ACCOUNT_A", fail=True),
            execute("ACCOUNT_B"),
            return_exceptions=True,
        )

    results = asyncio.run(run())
    # A's 401 is captured as an exception, never propagated to the loop.
    assert isinstance(results[0], RuntimeError)
    assert "401" in str(results[0])
    # B still fills cleanly.
    assert results[1] == {"account": "ACCOUNT_B", "status": "filled"}


# --- 4) Kalshi V2 math --------------------------------------------------------


def test_decimal_orderbook_fp_parsing():
    assert fp_dollars("0.5350") == Decimal("0.5350")
    assert fp_count("10.00") == Decimal("10.00")

    payload = {
        "orderbook_fp": {
            "yes_dollars": [["0.5350", "10.00"], ["0.5300", "5.00"]],
            "no_dollars": [["0.4600", "8.00"]],
        }
    }
    book = parse_orderbook_fp(payload)
    assert book["best_bid"] == Decimal("0.5350")
    assert book["best_ask"] == Decimal("0.5400")  # 1 - 0.4600
    assert book["best_bid_size"] == Decimal("10.00")


def test_kalshi_taker_fee_ceil():
    # ceil(0.07 * 10 * 0.50 * 0.50 * 100) = ceil(17.5) = 18 cents.
    assert kalshi_taker_fee_cents(10, 0.50) == 18
    # ceil(0.07 * 1 * 0.5350 * 0.4650 * 100) = ceil(1.741425) = 2 cents.
    assert kalshi_taker_fee_cents(1, Decimal("0.5350")) == 2
    # Series multiplier doubles the fee: ceil(0.07*2*10*0.5*0.5*100) = 35.
    assert kalshi_taker_fee_cents(10, 0.50, multiplier=2) == 35


# --- reliability safeguards + telegram controls -------------------------------


def test_idempotent_client_order_id_is_deterministic():
    from btc_edge.connectors.kalshi_client import idempotent_client_order_id

    a = idempotent_client_order_id("ACCT", "KXBTC15M-X", "26NOV0806", "yes", 55)
    b = idempotent_client_order_id("ACCT", "KXBTC15M-X", "26NOV0806", "yes", 55)
    assert a == b  # same logical order -> same id across retries (no double-fill)
    assert a.startswith("AI_v3_") and len(a) == 6 + 24
    # Different price / side / ticker -> different id.
    assert a != idempotent_client_order_id("ACCT", "KXBTC15M-X", "26NOV0806", "yes", 56)
    assert a != idempotent_client_order_id("ACCT", "KXBTC15M-X", "26NOV0806", "no", 55)


def test_maker_sweep_decision():
    from btc_edge.kings_picks.account_guards import maker_sweep_decision

    # <= 45s to expiry -> cancel.
    assert maker_sweep_decision(
        time_to_expiry_sec=40, signal_confident=True, bot_enabled=True
    ) == (True, "near_expiry")
    # Bot toggled OFF -> cancel.
    assert maker_sweep_decision(
        time_to_expiry_sec=100, signal_confident=True, bot_enabled=False
    ) == (True, "bot_disabled")
    # Signal flipped / not confident -> cancel.
    assert maker_sweep_decision(
        time_to_expiry_sec=100, signal_confident=False, bot_enabled=True
    ) == (True, "signal_not_confident")
    # Healthy resting order -> keep.
    assert maker_sweep_decision(
        time_to_expiry_sec=100, signal_confident=True, bot_enabled=True
    ) == (False, "")


def test_spot_feed_fresh_blocks_stale():
    from btc_edge.kings_picks.account_guards import spot_feed_fresh

    assert spot_feed_fresh(100.0, 101.5) is True  # 1.5s old -> fresh
    assert spot_feed_fresh(100.0, 103.0) is False  # 3.0s old -> stale
    assert spot_feed_fresh(100.0, 104.0) is False  # 4.0s old -> stale


def test_spot_is_fresh_wiring():
    import time as _time

    from btc_edge.connectors.spot_feeds import spot_is_fresh

    class State:
        spot_ts = {"kalshi": _time.time() - 1.0}

    assert spot_is_fresh(State(), venue="kalshi") is True
    State.spot_ts["kalshi"] = _time.time() - 10.0
    assert spot_is_fresh(State(), venue="kalshi") is False
    # A venue that has never ticked -> stale (no timestamp).
    assert spot_is_fresh(type("S", (), {"spot_ts": {}})(), venue="kalshi") is False


def test_resting_maker_tracker():
    from btc_edge.kings_picks.account_guards import RestingMakerTracker

    tracker = RestingMakerTracker()
    tracker.add("ACCT", "KXBTC15M-X", "ord-1")
    assert tracker.get("ACCT", "KXBTC15M-X") == "ord-1"
    assert tracker.all_for_account("ACCT") == ["ord-1"]
    assert len(tracker) == 1
    assert tracker.pop("ACCT", "KXBTC15M-X") == "ord-1"
    assert tracker.get("ACCT", "KXBTC15M-X") is None
    assert len(tracker) == 0


def test_shark_controls_toggle_via_callback(tmp_path):
    from btc_edge.kings_picks import shark_controls as sc

    store = WalletConfigStore(str(tmp_path / "wc.db"))
    store.get_or_create("ACCOUNT_A", defaults={"shark_bot_enabled": 1})

    # Master switch toggles shark_bot_enabled.
    cfg = sc.handle_shark_action(store, "ACCOUNT_A", "master")
    assert cfg.shark_bot_enabled is False
    cfg = sc.handle_shark_action(store, "ACCOUNT_A", "master")
    assert cfg.shark_bot_enabled is True

    # Asset toggles.
    sc.handle_shark_action(store, "ACCOUNT_A", "asset:SOL")
    sc.handle_shark_action(store, "ACCOUNT_A", "asset:XRP")
    cfg = store.get("ACCOUNT_A")
    assert cfg.trade_sol is False and cfg.trade_xrp is True

    # Risk toggles.
    sc.handle_shark_action(store, "ACCOUNT_A", "maker_only")
    sc.handle_shark_action(store, "ACCOUNT_A", "strict_band")
    cfg = store.get("ACCOUNT_A")
    assert cfg.maker_only_mode is True and cfg.strict_price_band is True

    # Reserve cycle 40% -> 45%.
    sc.handle_shark_action(store, "ACCOUNT_A", "reserve_cycle")
    cfg = store.get("ACCOUNT_A")
    assert abs(cfg.locked_reserve_pct - 0.45) < 1e-9

    # Preset: BTC only.
    sc.handle_shark_action(store, "ACCOUNT_A", "preset:BTC_ONLY")
    cfg = store.get("ACCOUNT_A")
    assert cfg.trade_btc is True and cfg.trade_eth is False and cfg.trade_sol is False

    # Keyboard renders live labels.
    kb = sc.build_asset_keyboard(cfg)
    labels = [b["text"] for row in kb["inline_keyboard"] for b in row]
    assert any("✅ BTC" in t for t in labels)
    assert any("❌ ETH" in t for t in labels)
    assert "🪙" not in labels  # asset submenu, not main menu
    store.close()


def test_fanout_plan_for_asset(tmp_path):
    from btc_edge.kings_picks.account_guards import fanout_plan_for_asset

    store = WalletConfigStore(str(tmp_path / "wc.db"))
    store.get_or_create("ACCOUNT_A", defaults={"shark_bot_enabled": 1})
    store.get_or_create("ACCOUNT_B", defaults={"shark_bot_enabled": 1})
    store.set_trade_asset("ACCOUNT_B", "BTC", False)

    verdicts = fanout_plan_for_asset(
        store,
        asset="BTC",
        price_cents=50,
        equity_by_account={"ACCOUNT_A": 1000.0, "ACCOUNT_B": 1000.0},
        cash_by_account={"ACCOUNT_A": 800.0, "ACCOUNT_B": 800.0},
    )
    # Only ACCOUNT_A trades BTC (B toggled it off).
    assert set(verdicts) == {"ACCOUNT_A"}
    assert verdicts["ACCOUNT_A"]["status"] == "allowed"
    store.close()


def test_15m_and_hourly_calls_route_to_group():
    from btc_edge.telegram_routing import DEFAULT_GROUP_CHAT_ID, guard_outbound_chat

    group = DEFAULT_GROUP_CHAT_ID
    assert group == -1004487238478

    # 15-minute DUNECALLS card (real Kalshi market link) stays in the group.
    fifteen_m = "THE BLACK PEARL https://kalshi.com/markets/kxbtc15m/26nov080600"
    assert guard_outbound_chat(group, fifteen_m, admin_id="8462870321") == str(group)

    # Hourly (1H) king pick ("Market KXBTCD..." contract form) stays in the group.
    hourly = "Market KXBTCD-26NOV0810-T95000 — Open on Kalshi"
    assert guard_outbound_chat(group, hourly, admin_id="8462870321") == str(group)

    # A non-whale diagnostic is bounced to the Admin DM, never silently dropped.
    assert (
        guard_outbound_chat(group, "15m sniper engine diagnostic", admin_id="8462870321")
        == "8462870321"
    )


def test_maker_sweeper_reconcile_and_sweep():
    import asyncio

    from btc_edge.execution.maker_sweeper import (
        reconcile_resting_orders,
        sweep_tracked_orders,
    )
    from btc_edge.kings_picks.account_guards import RestingMakerTracker

    class FakeClient:
        def __init__(self):
            self.cancelled = []

        async def get_orders(self, status=None):
            return {
                "orders": [
                    {"order_id": "ord-orphan", "ticker": "KXBTC15M-X"},
                    {"order_id": "ord-2", "ticker": "KXBTC15M-Y"},
                ]
            }

        async def cancel_order(self, order_id, ticker=None):
            self.cancelled.append(order_id)
            return {}

    # Startup reconcile cancels every resting order.
    client = FakeClient()
    n = asyncio.run(reconcile_resting_orders(client))
    assert n == 2
    assert set(client.cancelled) == {"ord-orphan", "ord-2"}

    # Sweep cancels only orders ``decide`` flags, and pops them from the tracker.
    tracker = RestingMakerTracker()
    tracker.add("ACCT", "KXBTC15M-X", "ord-1")
    tracker.add("ACCT", "KXBTC15M-Y", "ord-2")
    client2 = FakeClient()

    def decide(ticker, order_id):
        return (order_id == "ord-1", "near_expiry")

    n2 = asyncio.run(
        sweep_tracked_orders(client2, tracker=tracker, account_id="ACCT", decide=decide)
    )
    assert n2 == 1
    assert client2.cancelled == ["ord-1"]
    assert tracker.get("ACCT", "KXBTC15M-X") is None  # popped
    assert tracker.get("ACCT", "KXBTC15M-Y") == "ord-2"  # kept


def test_resting_maker_iter_account():
    from btc_edge.kings_picks.account_guards import RestingMakerTracker

    tracker = RestingMakerTracker()
    tracker.add("A", "T1", "o1")
    tracker.add("A", "T2", "o2")
    tracker.add("B", "T1", "o3")
    assert sorted(tracker.iter_account("A")) == [("T1", "o1"), ("T2", "o2")]
    assert sorted(tracker.iter_account("B")) == [("T1", "o3")]


def test_build_kalshi_order_body_preserves_client_order_id_and_maker_only():
    from btc_edge.connectors.kalshi_client import build_kalshi_order_body

    body = build_kalshi_order_body(
        "KXBTC15M-X", "yes", "buy", 5, 0.55,
        client_order_id="AI_v3_deadbeef", maker_only=True,
    )
    assert body["client_order_id"] == "AI_v3_deadbeef"
    assert body["post_only"] is True
    assert body["side"] == "bid"  # yes + buy -> bid

    # Without maker_only, post_only stays False and a fresh id is minted.
    body2 = build_kalshi_order_body("KXBTC15M-X", "yes", "buy", 5, 0.55)
    assert body2["post_only"] is False
    assert body2["client_order_id"].startswith("AI_v3_")
    assert body2["client_order_id"] != "AI_v3_deadbeef"


def test_submit_guaranteed_order_accepts_client_order_id_and_maker_only():
    import asyncio

    from btc_edge.connectors.kalshi_client import KalshiClient

    client = KalshiClient(signer=None, base_url="https://api.kalshi.com/trade-api/v2")
    client.dry_run = True

    async def run():
        return await client.submit_guaranteed_order(
            "KXBTC15M-X", "yes", "buy", 5, 0.55,
            client_order_id="AI_v3_deadbeef", maker_only=True,
        )

    result = asyncio.run(run())
    # The dry-run shadow ack carries the explicit idempotent client_order_id.
    assert result["order_id"] == "AI_v3_deadbeef"
    assert result["order"]["client_order_id"] == "AI_v3_deadbeef"


def test_get_resting_maker_tracker_singleton():
    from btc_edge.kings_picks import account_guards

    account_guards.reset_resting_maker_tracker()
    t1 = account_guards.get_resting_maker_tracker()
    t2 = account_guards.get_resting_maker_tracker()
    assert t1 is t2  # process-wide singleton
    t1.add("ACCT", "KXBTC15M-X", "ord-1")
    assert t2.get("ACCT", "KXBTC15M-X") == "ord-1"
    account_guards.reset_resting_maker_tracker()


def test_submit_shark_fanout_guardrails_and_tracking(tmp_path):
    import asyncio

    from btc_edge.execution.shark_fanout import submit_shark_fanout
    from btc_edge.kings_picks.account_guards import (
        get_resting_maker_tracker,
        reset_resting_maker_tracker,
    )

    reset_resting_maker_tracker()

    store = WalletConfigStore(str(tmp_path / "wc.db"))
    store.get_or_create("ACCOUNT_A", defaults={"shark_bot_enabled": 1})
    store.get_or_create("ACCOUNT_B", defaults={"shark_bot_enabled": 1})
    store.set_trade_asset("ACCOUNT_B", "BTC", False)  # B does not trade BTC
    store.set_maker_only_mode("ACCOUNT_A", True)  # A is post-only maker

    submitted = []

    async def submit(account_key, ticker, side, count, price, *, maker_only, client_order_id):
        submitted.append((account_key, maker_only, client_order_id))
        return {"order": {"order_id": f"ord-{account_key}", "status": "resting"}}

    kwargs = dict(
        store=store, submit=submit, asset="BTC", ticker="KXBTC15M-X",
        side="yes", price=0.50, count=5,
        equity_by_account={"ACCOUNT_A": 1000.0, "ACCOUNT_B": 1000.0},
        cash_by_account={"ACCOUNT_A": 800.0, "ACCOUNT_B": 800.0},
        spot_last_update_ts=100.0, now=101.0,
    )

    result = asyncio.run(submit_shark_fanout(**kwargs))

    # Only ACCOUNT_A trades BTC and is allowed; B is filtered by fanout_plan_for_asset.
    assert len(submitted) == 1
    account_key, maker_only, cid = submitted[0]
    assert account_key == "ACCOUNT_A"
    assert maker_only is True  # maker_only_mode honored
    assert cid.startswith("AI_v3_")  # idempotent client_order_id

    # The "resting" order is registered in the shared sweeper tracker.
    tracker = get_resting_maker_tracker()
    assert tracker.get("ACCOUNT_A", "KXBTC15M-X") == "ord-ACCOUNT_A"

    # Tag carries [SHARK | ASSET | MAKER].
    assert result["outcomes"][0]["tag"] == "[SHARK | BTC | MAKER]"

    # Stale spot feed (> 3s) blocks every account.
    stale = dict(kwargs, spot_last_update_ts=100.0, now=104.0)
    result2 = asyncio.run(submit_shark_fanout(**stale))
    assert result2["status"] == "blocked" and result2["reason"] == "stale_feed"

    reset_resting_maker_tracker()
    store.close()


def test_format_grader_scorecard_win_loss_and_escaping():
    from btc_edge.grader_scorecard import format_grader_scorecard

    win = format_grader_scorecard(
        verdict="WIN", market_label="BTC $59,400.00 (NO)", family_tag="REGULAR CALL",
        entry_cents=78, settle_cents=100,
    )
    assert "🟢 WIN" in win
    assert "$1.00" in win
    assert "78¢" in win and "100¢" in win
    assert "+28% ROI" in win

    loss = format_grader_scorecard(
        verdict="LOSS", market_label="ETH $3,100.00 (YES)", entry_cents=78, settle_cents=0,
    )
    assert "🔴 LOSS" in loss
    assert "$0.00" in loss
    assert "0¢" in loss
    assert "-100% ROI" in loss

    # HTML escaping: & < > never leak raw into parse_mode="HTML".
    escaped = format_grader_scorecard(
        verdict="WIN", market_label="BTC <Rocket> & Friends", entry_cents=50, settle_cents=100,
    )
    assert "&lt;Rocket&gt;" in escaped
    assert "&amp; Friends" in escaped
    assert "<Rocket>" not in escaped


def test_grader_scorecard_dedup():
    from btc_edge.grader_scorecard import GraderScorecardDedup

    dedup = GraderScorecardDedup()
    assert dedup.record("KXBTC15M-X", "yes") is True
    assert dedup.record("KXBTC15M-X", "yes") is False  # duplicate -> skip
    assert dedup.record("KXBTC15M-X", "no") is True    # different side
    assert dedup.record("KXBTC15M-Y", "yes") is True   # different ticker
    assert dedup.seen("KXBTC15M-X", "yes") is True
    assert dedup.seen("KXBTC15M-Z", "yes") is False


def test_route_grader_scorecard_to_group():
    from btc_edge.grader_scorecard import format_grader_scorecard, route_grader_scorecard
    from btc_edge.telegram_routing import DEFAULT_GROUP_CHAT_ID

    group = DEFAULT_GROUP_CHAT_ID
    card = format_grader_scorecard(
        verdict="WIN", market_label="BTC $59,400.00 (NO)", entry_cents=78, settle_cents=100,
    )
    # The "WHALE SCORECARD" marker keeps it in the supergroup.
    assert route_grader_scorecard(group, card) == str(group)


def test_dispatch_settlement_scorecards_posts_once():
    import asyncio

    from btc_edge.grader_scorecard import (
        EmittedCallTracker,
        GraderScorecardDedup,
        dispatch_settlement_scorecards,
    )

    tracker = EmittedCallTracker()
    tracker.record(
        ticker="KXBTC15M-X", side="yes", entry_cents=78, timeframe="15m",
        family="REGULAR CALL", market_label="BTC $59,400.00 (NO)",
    )

    sent = []

    async def send(chat_id, text):
        sent.append((chat_id, text))

    dedup = GraderScorecardDedup()
    settlements = [{"ticker": "KXBTC15M-X", "side": "yes", "settle_cents": 100}]

    # First pass posts one scorecard to the group.
    posted = asyncio.run(dispatch_settlement_scorecards(
        tracker=tracker, settlements=settlements, send=send, dedup=dedup,
        group_chat_id=-1004487238478,
    ))
    assert posted == ["KXBTC15M-X"]
    assert len(sent) == 1
    assert str(sent[0][0]) == "-1004487238478"
    assert "🟢 WIN" in sent[0][1]

    # Second pass with the same settlement: dedup prevents a re-post.
    posted2 = asyncio.run(dispatch_settlement_scorecards(
        tracker=tracker, settlements=settlements, send=send, dedup=dedup,
        group_chat_id=-1004487238478,
    ))
    assert posted2 == []
    assert len(sent) == 1  # still exactly one scorecard


def test_normalize_settlements():
    from btc_edge.grader_scorecard import normalize_settlements

    raw = [{"market_ticker": "KXBTC15M-X", "yes_value": 100, "no_value": 0}]
    norm = normalize_settlements(raw)
    assert {"ticker": "KXBTC15M-X", "side": "yes", "settle_cents": 100} in norm
    assert {"ticker": "KXBTC15M-X", "side": "no", "settle_cents": 0} in norm


def test_emitted_call_recorded_and_matched():
    import asyncio

    from btc_edge.grader_scorecard import (
        dispatch_settlement_scorecards,
        get_emitted_call_tracker,
        reset_emitted_call_tracker,
    )
    from btc_edge.kings_picks.links import royal_whale_alert
    from btc_edge.kings_picks.signal_parser import KingsSignal

    reset_emitted_call_tracker()

    signal = KingsSignal(
        contract_type="15m", side="yes", max_entry_price=0.78,
        ticker="KXBTC15M-X", strike_price=59400.0,
    )
    card = royal_whale_alert(
        signal, "KXBTC15M-X", wager_usd=39.0, contracts=50,
        fill_price=0.78, order_status="filled", order_id="o1",
    )
    assert "THE BLACK PEARL" in card

    # The emitter recorded the call (normalized side + int cents + timeframe).
    tracker = get_emitted_call_tracker()
    call = tracker.get("KXBTC15M-X", "yes")
    assert call is not None
    assert call.entry_cents == 78
    assert call.timeframe == "15m"
    assert "REGULAR" in call.family

    # A finalized settlement then dispatches exactly one scorecard.
    sent = []

    async def send(chat_id, text):
        sent.append((chat_id, text))

    posted = asyncio.run(dispatch_settlement_scorecards(
        tracker=tracker,
        settlements=[{"ticker": "KXBTC15M-X", "side": "yes", "settle_cents": 100}],
        send=send,
        group_chat_id=-1004487238478,
    ))
    assert posted == ["KXBTC15M-X"]
    assert len(sent) == 1 and "🟢 WIN" in sent[0][1]

    reset_emitted_call_tracker()


if __name__ == "__main__":
    import pytest

    sys.exit(pytest.main([__file__, "-v"]))
