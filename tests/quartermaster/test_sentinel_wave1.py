"""Wave-1 regression tests for the Quartermaster Sentinel exit fixes.

P0-1  favourite profit-lock can never realize a loss (genuine-profit arming,
      no-loss limit floor, multi-tick confirmation, liquidity guard).
P1-2  longshots (entry <= 35c) never panic-stop; exit only via profitable TP;
      never sell into a 1c bid cliff or a wide spread.
P1-3  a unique client_order_id per exit attempt + truthful IOC fill recording.
P1-4  unknown close time fails closed (no ttc=0 endgame); closed markets pruned.
"""
from __future__ import annotations

import asyncio
import random
from types import SimpleNamespace

import pytest

from btc_edge.quartermaster.sentinel import (
    FEE_BUFFER_CENTS,
    NormalizedPosition,
    PendingExitLock,
    PositionState,
    QuartermasterSentinel,
    SentinelDecision,
    evaluate_exit,
    parse_exit_fill,
)

PROFIT_CODES = {"PROFIT_LOCK_TP", "PROFIT_LOCK_TRAIL", "LONGSHOT_TP"}


def _book(bid_c: int, ask_c: int | None = None, depth: float = 20.0) -> SimpleNamespace:
    """YES-side book in cents; ``ask`` defaults to a 1c spread."""
    ask_c = bid_c + 1 if ask_c is None else ask_c
    lvl = SimpleNamespace(size=depth)
    return SimpleNamespace(best_bid=bid_c / 100.0, best_ask=ask_c / 100.0,
                           bids=[lvl, lvl, lvl], asks=[lvl, lvl, lvl])


def _walk(entry: int, bids: list[int], ttc: float = 400.0, **kw):
    state = PositionState()
    out = []
    for b in bids:
        d = evaluate_exit(side="yes", count=10, entry_cents=entry, book=_book(b),
                          ttc_sec=ttc, spot_winning=False, state=state, **kw)
        out.append(d)
    return out, state


# --- P0-1 favourite profit lock ----------------------------------------------
def test_p01_favourite_80c_dip_never_profit_locks():
    ds, state = _walk(80, [79, 62, 62, 62, 62])
    assert all(d.reason_code not in PROFIT_CODES for d in ds)
    assert state.profit_armed is False
    # Any exit that does happen is the confirmed stop-loss, never a "profit" lock.
    assert [d.reason_code for d in ds if d.action == "sell"] in ([], ["BAILOUT_DRAWDOWN"],
                                                                ["BAILOUT_DRAWDOWN"] * 2)
    assert ds[1].action == "hold"  # the first dip tick never dumps the position


def test_p01_entry_55_spike_82_pullback_locks_profit_above_entry():
    ds, state = _walk(55, [60, 70, 82, 68, 68, 68])
    assert state.profit_armed is True
    sells = [d for d in ds if d.action == "sell"]
    assert len(sells) == 1 and sells[0].reason_code == "PROFIT_LOCK_TRAIL"
    assert ds[3].action == "hold" and ds[4].action == "hold"  # confirming ticks
    assert sells[0].sell_price_cents > 55
    assert sells[0].sell_price_cents >= 55 + FEE_BUFFER_CENTS


def test_p01_single_stale_tick_cannot_take_profit():
    ds, _ = _walk(80, [92, 80, 80, 80])
    assert all(d.reason_code not in PROFIT_CODES or d.action == "hold" for d in ds)
    assert not any(d.action == "sell" and d.reason_code in PROFIT_CODES for d in ds)


def test_p01_tp_limit_floored_at_entry_plus_fee_buffer():
    # Entry 86, bid 90 -> raw limit would be 90-4=86 (= entry): floored to 88.
    ds, _ = _walk(86, [92, 90, 90, 90])
    sell = [d for d in ds if d.action == "sell"][0]
    assert sell.reason_code == "PROFIT_LOCK_TP"
    assert sell.sell_price_cents == 86 + FEE_BUFFER_CENTS


def test_p01_profit_lock_holds_when_bid_below_no_loss_floor():
    # Armed at 90 from entry 84, then trails down to 85 (< 84+2 floor? no: 85 < 86).
    ds, state = _walk(84, [90, 85, 85, 85])
    assert state.profit_armed is True
    assert not any(d.action == "sell" and d.reason_code in PROFIT_CODES for d in ds)


def test_p01_profit_lock_requires_liquidity():
    state = PositionState()
    d = None
    for _ in range(4):
        d = evaluate_exit(side="yes", count=10, entry_cents=50, book=_book(91, 99),
                          ttc_sec=400.0, state=state)  # 8c spread ok, now thin depth:
    assert d.action == "sell"  # sanity: liquid book sells
    state = PositionState()
    for _ in range(4):
        d = evaluate_exit(side="yes", count=10, entry_cents=50,
                          book=_book(91, 92, depth=1.0), ttc_sec=400.0, state=state)
    assert d.action == "hold" and d.reason_code == "PROFIT_ILLIQUID"


def test_p01_unknown_entry_never_profit_locks():
    ds, state = _walk(0, [95, 95, 95, 95])
    assert state.profit_armed is False
    assert not any(d.reason_code in PROFIT_CODES for d in ds)


def test_profit_exits_never_realize_a_loss_randomized():
    """Invariant: no profit-coded sell is ever priced below entry + fee buffer."""
    rng = random.Random(1234)
    for _ in range(400):
        entry = rng.randint(5, 95)
        bids = [max(1, min(99, entry + rng.randint(-40, 40))) for _ in range(30)]
        ds, _ = _walk(entry, bids, ttc=rng.choice([400.0, 40.0]))
        for d in ds:
            if d.action == "sell" and d.reason_code in PROFIT_CODES:
                assert d.sell_price_cents >= entry + FEE_BUFFER_CENTS, (entry, bids, d)


# --- P1-2 longshot regime ----------------------------------------------------
def test_p12_longshot_dip_never_bails_out():
    ds, _ = _walk(20, [19, 14, 14, 14, 14, 12, 10, 14])
    assert all(d.action == "hold" for d in ds)
    assert not any(d.reason_code == "BAILOUT_DRAWDOWN" for d in ds)


def test_p12_longshot_spike_takes_profit_above_entry():
    ds, _ = _walk(20, [19, 40, 60, 60, 60])
    sells = [d for d in ds if d.action == "sell"]
    assert len(sells) == 1 and sells[0].reason_code == "LONGSHOT_TP"
    assert sells[0].sell_price_cents > 20
    assert sells[0].sell_price_cents == 56  # bid 60 - 4c vacuum cap, above floor


def test_p12_longshot_below_tp_trigger_holds():
    # TP trigger for a 20c entry = max(40, 45) = 45c; 44c never sells.
    ds, _ = _walk(20, [44, 44, 44, 44])
    assert all(d.action == "hold" for d in ds)


def test_p12_bid_cliff_skips_exit():
    state = PositionState()
    for _ in range(5):
        d = evaluate_exit(side="yes", count=10, entry_cents=20, book=_book(1, 3),
                          ttc_sec=400.0, spot_winning=False, state=state)
        assert d.action == "hold" and d.reason_code == "BID_CLIFF"
    # Applies to core positions too: never dump at 1c.
    state = PositionState(hwm_bid_cents=60)
    for _ in range(5):
        d = evaluate_exit(side="yes", count=10, entry_cents=60, book=_book(1, 3),
                          ttc_sec=400.0, spot_winning=False, state=state)
        assert d.action == "hold"


def test_p12_longshot_wide_spread_skips_exit():
    state = PositionState()
    for _ in range(4):
        d = evaluate_exit(side="yes", count=10, entry_cents=20, book=_book(60, 80),
                          ttc_sec=400.0, state=state)
    assert d.action == "hold" and d.reason_code == "PROFIT_ILLIQUID"


def test_p12_longshot_endgame_never_sells_at_a_loss():
    d = evaluate_exit(side="yes", count=10, entry_cents=30, book=_book(26, 27),
                      ttc_sec=10.0, spot_adverse=True)
    assert d.action == "hold"
    # A core position in the same spot still gets the coin-flip sweep.
    d = evaluate_exit(side="yes", count=10, entry_cents=50, book=_book(26, 27),
                      ttc_sec=10.0, spot_adverse=True)
    assert d.reason_code == "ENDGAME_COINFLIP_SWEEP"


def test_p12_longshot_threshold_is_configurable(monkeypatch):
    # 36c is core by default -> confirmed bailout still applies.
    ds, _ = _walk(36, [35, 20, 20, 20])
    assert any(d.reason_code == "BAILOUT_DRAWDOWN" for d in ds)
    monkeypatch.setenv("QM_LONGSHOT_MAX_ENTRY_CENTS", "40")
    ds, _ = _walk(36, [35, 20, 20, 20])
    assert not any(d.reason_code == "BAILOUT_DRAWDOWN" for d in ds)


# --- P1-3 order ids + truthful fills -----------------------------------------
class _SellClient:
    def __init__(self, fills: list[int], held: int = 5):
        self.fills = list(fills)
        self.held = held
        self.orders: list[dict] = []

    async def get_positions(self, limit=200):
        return {"market_positions": [{"ticker": "KXETH15M-T", "position_fp": f"{self.held}.00",
                                      "yes_total_cost_dollars": f"{self.held * 0.5:.2f}"}]}

    async def create_order(self, ticker, side, action, count, price, **kw):
        self.orders.append({"count": count, **kw})
        filled = self.fills.pop(0)
        self.held -= filled
        return {"order": {"order_id": f"o{len(self.orders)}", "status": "executed" if filled else "canceled",
                          "fill_count_fp": f"{filled}.00"}}


class _Store:
    def __init__(self):
        self.orders = []
        self.positions = []

    def record_order(self, o):
        self.orders.append(o)
        return o

    def upsert_position(self, p):
        self.positions.append(p)
        return p


class _Alerter:
    def __init__(self):
        self.sent = []

    async def send(self, text, *a, **k):
        self.sent.append(text)


def _live_sentinel(tmp_path, client, store, alerter, clock):
    return QuartermasterSentinel(
        config_store=SimpleNamespace(get=lambda w: SimpleNamespace(enabled=True)),
        clients={"ADMIN": client}, alerter=alerter, dry_run=False, autonomous_live=True,
        alert_cooldown=0.0, exec_cooldown=0.0, now_fn=lambda: clock[0],
        lock=PendingExitLock(str(tmp_path / "lock.db")), state_store=store,
        shark_owned_fn=lambda p: False,
    )


def _sell_decision(count=5):
    return SentinelDecision("sell", "PROFIT_LOCK_TP", side="yes", sell_count=count,
                            sell_price_cents=88, state=PositionState())


def test_p13_partial_then_retry_uses_new_client_order_id(tmp_path, monkeypatch):
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "TRUE")
    client, store, alerter, clock = _SellClient([2, 3]), _Store(), _Alerter(), [1000.0]
    s = _live_sentinel(tmp_path, client, store, alerter, clock)
    pos = NormalizedPosition(ticker="KXETH15M-T", side="yes", count=5, entry_cents=50)
    asyncio.run(s._execute_sell("ADMIN", client, pos, _sell_decision(5), None, None))
    clock[0] += 0.001  # same millisecond-ish retry still gets a distinct id
    asyncio.run(s._execute_sell("ADMIN", client, pos, _sell_decision(5), None, None))
    cids = [o["client_order_id"] for o in client.orders]
    assert len(cids) == 2 and cids[0] != cids[1]
    # Kalshi V2-valid (<=40 chars, allowed charset) and bot-tagged for classifiers.
    from btc_edge.connectors.kalshi_client import is_valid_client_order_id

    assert all(c.startswith("qm-x:") and len(c) <= 40 and is_valid_client_order_id(c) for c in cids)
    # Retry sized to what is still actually held (5 - 2 = 3).
    assert client.orders[1]["count"] == 3
    assert all(o["reduce_only"] is True and o["order_type"] == "ioc" for o in client.orders)


def test_p13_partial_fill_recorded_truthfully(tmp_path, monkeypatch):
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "TRUE")
    client, store, alerter = _SellClient([2]), _Store(), _Alerter()
    s = _live_sentinel(tmp_path, client, store, alerter, [1000.0])
    pos = NormalizedPosition(ticker="KXETH15M-T", side="yes", count=5, entry_cents=50)
    asyncio.run(s._execute_sell("ADMIN", client, pos, _sell_decision(5), None, None))
    (order,) = store.orders
    assert order.status == "partial"
    assert order.filled_qty == 2 and order.requested_qty == 5
    assert order.order_id == "o1"
    assert store.positions == []  # not SETTLED on a partial
    assert len(alerter.sent) == 1  # a real (partial) fill is alerted


def test_p13_zero_fill_recorded_unfilled_and_not_alerted(tmp_path, monkeypatch):
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "TRUE")
    client, store, alerter = _SellClient([0]), _Store(), _Alerter()
    s = _live_sentinel(tmp_path, client, store, alerter, [1000.0])
    pos = NormalizedPosition(ticker="KXETH15M-T", side="yes", count=5, entry_cents=50)
    asyncio.run(s._execute_sell("ADMIN", client, pos, _sell_decision(5), None, None))
    (order,) = store.orders
    assert order.status == "unfilled" and order.filled_qty == 0
    assert store.positions == []
    assert alerter.sent == []  # never claims SOLD when nothing traded


def test_p13_full_fill_executed_and_settled(tmp_path, monkeypatch):
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "TRUE")
    client, store, alerter = _SellClient([5]), _Store(), _Alerter()
    s = _live_sentinel(tmp_path, client, store, alerter, [1000.0])
    pos = NormalizedPosition(ticker="KXETH15M-T", side="yes", count=5, entry_cents=50)
    asyncio.run(s._execute_sell("ADMIN", client, pos, _sell_decision(5), None, None))
    (order,) = store.orders
    assert order.status == "executed" and order.filled_qty == 5
    assert len(store.positions) == 1


@pytest.mark.parametrize("resp,expected", [
    ({"order": {"order_id": "a", "fill_count_fp": "5.00"}}, (5, "executed", "a")),
    ({"order": {"order_id": "b", "filled_count": 2}}, (2, "partial", "b")),
    ({"order": {"order_id": "c", "fill_count_fp": "0.00"}}, (0, "unfilled", "c")),
    (None, (0, "unfilled", None)),
    ({}, (0, "unfilled", None)),
    ({"order": {"order_id": "d", "fill_count_fp": "9.00"}}, (5, "executed", "d")),  # clamp
])
def test_p13_parse_exit_fill(resp, expected):
    assert parse_exit_fill(resp, 5) == expected


# --- P1-4 close time fail-closed + expired pruning ----------------------------
class _RunClient:
    def __init__(self):
        self.book_calls = 0
        self.orders = []

    async def get_positions(self, limit=200):
        return {"market_positions": [{"ticker": "KXBTC15M-OLD", "position_fp": "10.00",
                                      "yes_total_cost_dollars": "5.00"}]}

    async def get_orderbook(self, ticker):
        self.book_calls += 1
        # 50c coin-flip book: under the OLD ttc=0 default this hit endgame sweeps.
        return {"orderbook_fp": {"yes_dollars": [["0.50", "50"]], "no_dollars": [["0.49", "50"]]}}

    async def create_order(self, *a, **k):
        self.orders.append(k)
        return {"order": {"order_id": "x", "fill_count_fp": "10.00"}}


async def _always_owned(wallet, client, pos):
    return True


def _run_sentinel(tmp_path, client, strike_fn, now=10_000.0):
    s = QuartermasterSentinel(
        config_store=SimpleNamespace(get=lambda w: SimpleNamespace(
            enabled=True, dead_money_bailout_enabled=True, early_profit_lock_enabled=True)),
        clients={"ADMIN": client}, dry_run=True, autonomous_live=False,
        now_fn=lambda: now, lock=PendingExitLock(str(tmp_path / "lock.db")),
        shark_owned_fn=lambda p: False, strike_fn=strike_fn,
        bot_owned_fn=_always_owned,
    )
    s._spot_adverse = lambda side: True  # worst case for the old ttc=0 bug
    return s


@pytest.mark.parametrize("info", [None, {"close_ts": None}, {"close_ts": "not-a-date"},
                                  {"close_ts": ""}])
def test_p14_missing_close_time_skips_evaluation(tmp_path, info):
    calls = []

    async def strike_fn(ticker):
        calls.append(ticker)
        return info

    client = _RunClient()
    s = _run_sentinel(tmp_path, client, strike_fn)
    assert asyncio.run(s.run_once()) == []
    assert client.book_calls == 0  # never evaluated -> no ttc=0 endgame rules
    assert client.orders == []
    assert s._states == {}
    assert s._last_in_endgame is False


def test_p14_iso_close_time_is_parsed_not_zero(tmp_path):
    async def strike_fn(ticker):
        return {"close_ts": "1970-01-01T03:00:00Z", "strike": None}  # 10800 > now 10000

    client = _RunClient()
    s = _run_sentinel(tmp_path, client, strike_fn)
    asyncio.run(s.run_once())
    assert client.book_calls == 1  # evaluated with a real ttc (800s), not endgame
    assert s._last_in_endgame is False
    assert s._ttc("1970-01-01T03:00:00Z", 10_000.0) == pytest.approx(800.0)
    now = 1_796_000_000.0
    assert s._ttc(1_796_000_800, now) == pytest.approx(800.0)  # epoch seconds
    assert s._ttc(1_796_000_800_000, now) == pytest.approx(800.0)  # epoch ms
    assert s._ttc("2026-12-11T13:15:00Z", 1_796_994_000.0) == pytest.approx(900.0)
    assert s._ttc(None, 10_000.0) is None


def test_p14_expired_market_is_pruned_and_never_reevaluated(tmp_path):
    calls = []

    async def strike_fn(ticker):
        calls.append(ticker)
        return {"close_ts": 9_000.0}  # closed 1000s ago

    client = _RunClient()
    s = _run_sentinel(tmp_path, client, strike_fn)
    s._states[("ADMIN", "KXBTC15M-OLD")] = PositionState(hwm_bid_cents=50)
    for _ in range(3):
        assert asyncio.run(s.run_once()) == []
    assert calls == ["KXBTC15M-OLD"]  # strike looked up once, then pruned
    assert client.book_calls == 0
    assert "KXBTC15M-OLD" in s._expired_tickers
    assert ("ADMIN", "KXBTC15M-OLD") not in s._states
