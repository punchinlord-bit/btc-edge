"""Deterministic unit tests for the Dead Reckoning Terminal core (no network)."""

from __future__ import annotations

import math
import random
from decimal import Decimal

import pytest
from fixture_builder import market

from btc_edge.dead_reckoning.candles import CandleBook, CandleSeries
from btc_edge.dead_reckoning.contracts import (
    PHASE_AWAITING,
    PHASE_CLOSED,
    PHASE_DETERMINED,
    PHASE_OPEN,
    PHASE_SETTLED,
    PHASE_UPCOMING,
    BookSnapshot,
    ContractStateManager,
    KalshiContract,
)
from btc_edge.dead_reckoning.feed_health import FeedHealth
from btc_edge.dead_reckoning.lead_lag import LeadLagAnalyzer
from btc_edge.dead_reckoning.models import Observation, to_decimal, validate_btc_price

D = Decimal
T0 = 1_796_000_000_000  # fixed epoch ms, aligned below
T0 = (T0 // 900_000) * 900_000


def obs(t_ms, price, size=None, src="BRTI", tid=None, seq=None, quality="live"):
    return Observation(
        src,
        "BTC-USD",
        t_ms,
        t_ms + 100,
        D(str(price)),
        None if size is None else D(str(size)),
        seq,
        tid,
        quality,
    )


# --------------------------------------------------------------------- models
def test_to_decimal_rejects_garbage_and_nonfinite():
    assert to_decimal("91234.56") == D("91234.56")
    assert to_decimal(0.1) == D("0.1")
    for bad in (None, "", "abc", "NaN", "Infinity", True):
        assert to_decimal(bad) is None
    assert not validate_btc_price(D("0"))
    assert not validate_btc_price(D("-5"))
    assert validate_btc_price(D("91000"))


# -------------------------------------------------------------------- candles
def test_ohlc_from_first_high_low_last_by_event_time():
    s = CandleSeries("BRTI", "BTC-USD", 15)
    for i, (dt, p) in enumerate([(1000, 100.0), (4000, 105.5), (7000, 98.25), (14_000, 101.0)]):
        s.ingest(obs(T0 + dt, p + 90_000), i + 1)
    c = s.candles()[0]
    assert c["time"] == T0 // 1000
    assert (c["open"], c["high"], c["low"], c["close"]) == ("90100.0", "90105.5", "90098.25", "90101.0")
    assert c["volume"] is None  # benchmark ticks carry no volume — never invented
    assert c["count"] == 4


def test_out_of_order_events_resolve_open_and_close_by_event_time():
    s = CandleSeries("COINBASE", "BTC-USD", 30)
    s.ingest(obs(T0 + 20_000, 90_010, 1, "COINBASE", "b"), 1)
    s.ingest(obs(T0 + 2_000, 90_000, 2, "COINBASE", "a"), 2)  # arrives late, earlier event
    s.ingest(obs(T0 + 25_000, 90_020, 0.5, "COINBASE", "c"), 3)
    s.ingest(obs(T0 + 10_000, 89_990, 1, "COINBASE", "d"), 4)  # late, middle
    c = s.candles()[0]
    assert c["open"] == "90000" and c["close"] == "90020"
    assert c["high"] == "90020" and c["low"] == "89990"
    assert D(c["volume"]) == D("4.5")


def test_duplicates_dropped_globally_and_seq_advances():
    book = CandleBook((5, 15))
    o = obs(T0 + 1000, 90_000, 1, "COINBASE", "t1")
    assert book.ingest(o) is True
    assert book.ingest(o) is False
    assert book.ingest(obs(T0 + 1000, 90_000, 1, "COINBASE", "t1")) is False
    assert book.duplicates == 2 and book.seq == 1
    # index ticks dedupe on (event time, price)
    assert book.ingest(obs(T0 + 2000, 90_001)) and not book.ingest(obs(T0 + 2000, 90_001))


def test_gaps_are_reported_not_filled():
    s = CandleSeries("BRTI", "BTC-USD", 5)
    s.ingest(obs(T0 + 0, 90_000), 1)
    s.ingest(obs(T0 + 5_000, 90_001), 2)
    s.ingest(obs(T0 + 30_000, 90_002), 3)  # 4 empty buckets in between
    assert len(s.candles()) == 3
    assert s.gaps() == [[T0 // 1000 + 10, T0 // 1000 + 25]]


def test_retention_bounded_and_ancient_late_events_dropped():
    s = CandleSeries("BRTI", "BTC-USD", 5, max_candles=10)
    for i in range(20):
        s.ingest(obs(T0 + i * 5000, 90_000 + i), i + 1)
    assert len(s) == 10
    assert s.ingest(obs(T0, 1.0e5), 99) is False
    assert s.dropped_late == 1


def test_seed_never_overwrites_live_and_rejects_malformed():
    book = CandleBook((60,))
    book.ingest(obs(T0 + 5000, 90_000, 1, "COINBASE", "x"))
    start = T0 // 1000
    n = book.seed_complete(
        "COINBASE",
        "BTC-USD",
        60,
        [
            {
                "time": start,
                "open": D(1),
                "high": D(2),
                "low": D(1),
                "close": D(2),
                "volume": D(3),
            },  # live exists
            {
                "time": start - 60,
                "open": D(91000),
                "high": D(91010),
                "low": D(90990),
                "close": D(91005),
                "volume": D(3),
            },
            {
                "time": start - 120,
                "open": D(91000),
                "high": D(90000),
                "low": D(90990),
                "close": D(91005),
                "volume": D(3),
            },
        ],
    )
    assert n == 1
    s = book.series("COINBASE", "BTC-USD", 60)
    assert s.get(start).open == D(90000)


def test_first_live_bucket_marked_partial():
    book = CandleBook((60,))
    book.ingest(obs(T0 + 37_000, 90_000))
    assert book.series("BRTI", "BTC-USD", 60).candles()[0]["partial"] is True
    book.ingest(obs(T0 + 61_000, 90_001))
    assert book.series("BRTI", "BTC-USD", 60).candles()[1]["partial"] is False


# ------------------------------------------------------------------ contracts
def test_contract_parse_and_lifecycle_phases():
    m = market(
        T0, T0 + 900_000, status="active", strike=91234.56, yes_bid="0.48", yes_ask="0.50", last="0.49"
    )
    c = KalshiContract.from_api(m, T0 + 1000)
    assert c.strike == D("91234.56") and c.yes_bid == D("0.48") and c.no_ask == D("0.5200")
    assert c.phase(T0 - 1) == PHASE_UPCOMING
    assert c.phase(T0 + 10) == PHASE_OPEN
    assert c.phase(T0 + 900_000) == PHASE_CLOSED  # past close, exchange not yet 'closed'
    assert c.official_outcome() is None
    c.status = "closed"
    assert c.phase(T0 + 901_000) == PHASE_AWAITING and c.official_outcome() is None
    c.status, c.result = "determined", "yes"
    assert c.phase() == PHASE_DETERMINED and c.official_outcome() == "YES"
    c.status = "finalized"
    assert c.phase() == PHASE_SETTLED
    assert c.final_window() == {"start": T0 + 840_000, "end": T0 + 900_000}
    assert c.strike_window() == {"start": T0 - 60_000, "end": T0}


def test_invalid_contract_prices_rejected():
    m = market(T0, T0 + 900_000, status="active", strike=91000.0, yes_bid="1.70", yes_ask="-0.2")
    c = KalshiContract.from_api(m)
    assert c.yes_bid is None and c.yes_ask is None


def test_rollover_selects_next_window_and_isolates_history():
    mgr = ContractStateManager()
    a = market(T0, T0 + 900_000, status="active", strike=91000.0, yes_bid="0.40", yes_ask="0.42")
    b = market(T0 + 900_000, T0 + 1_800_000, status="initialized", strike=None)
    ev = mgr.update_markets([a, b], T0 + 10_000)
    assert ev["to"] == a["ticker"]
    ca = mgr.active
    mgr.record_quote(ca, T0 + 10_000)
    mgr.record_quote(ca, T0 + 9_000)  # out-of-order poll ignored
    assert len(mgr.quote_history(a["ticker"])) == 1
    # time passes: A closes, B opens with its own strike
    b2 = market(T0 + 900_000, T0 + 1_800_000, status="active", strike=91050.0, yes_bid="0.55", yes_ask="0.57")
    ev = mgr.update_markets([b2], T0 + 900_500)
    assert ev == {"from": a["ticker"], "to": b2["ticker"], "t": T0 + 900_500}
    assert mgr.active.strike == D("91050.0")
    mgr.record_quote(mgr.active, T0 + 901_000)
    assert len(mgr.quote_history(b2["ticker"])) == 1
    assert len(mgr.quote_history(a["ticker"])) == 1  # previous contract preserved, not contaminated
    assert a["ticker"] in mgr.pending_settlement(T0 + 901_000)


def test_status_never_regresses_and_strike_persists():
    mgr = ContractStateManager()
    fin = market(
        T0, T0 + 900_000, status="finalized", strike=91000.0, result="no", expiration_value="90990.10"
    )
    mgr.upsert(KalshiContract.from_api(fin, T0 + 1_000_000))
    stale = market(T0, T0 + 900_000, status="closed", strike=None)
    c = mgr.upsert(KalshiContract.from_api(stale, T0 + 1_000_001))
    assert c.status == "finalized" and c.result == "no" and c.strike == D("91000.0")
    row = mgr.ledger(T0 + 2_000_000)[0]
    assert row["officialOutcome"] == "NO" and row["differenceFromStrike"] == "-9.90"


def test_book_imbalance_and_implied_asks():
    b = BookSnapshot.from_api(
        {
            "orderbook_fp": {
                "yes_dollars": [["0.48", "100"], ["0.47", "100"]],
                "no_dollars": [["0.50", "50"], ["bad", "1"]],
            }
        },
        T0,
    )
    j = b.to_json()
    assert j["yesAsksImplied"][0] == ["0.50", "50"]
    assert D(j["imbalance5"]) == D("0.6")


# --------------------------------------------------------------- feed health
def test_feed_health_transitions_and_never_live_when_disconnected():
    h = FeedHealth("brti", "BRTI", 3.0, 10.0)
    assert h.state(T0) == "UNAVAILABLE"
    h.mark_connecting()
    assert h.state(T0) == "RECONNECTING"
    h.mark_connected()
    assert h.state(T0) == "STALE"  # connected but no valid data yet
    h.mark_valid(T0 - 200, T0)
    assert h.state(T0 + 1000) == "LIVE"
    assert h.state(T0 + 5000) == "DELAYED"
    assert h.state(T0 + 11_000) == "STALE"
    h.mark_error("socket closed")
    assert h.state(T0 + 1000) == "RECONNECTING"
    h.mark_unavailable("no credentials")
    assert h.state(T0 + 1000) == "UNAVAILABLE"
    h.demo = True
    assert h.state() == "DEMO"


# ------------------------------------------------------------------- lead/lag
def _walk(n, seed):
    rng = random.Random(seed)
    p, out = 91_000.0, []
    for _ in range(n):
        p *= math.exp(rng.gauss(0, 0.0004))
        out.append(p)
    return out


def test_lead_lag_detects_known_coinbase_lead():
    ll = LeadLagAnalyzer(window_s=1800)
    path = _walk(1300, 3)
    base = T0
    for i in range(1200):
        ll.add_coinbase(base + i * 1000 + 50, base + i * 1000 + 90, path[i + 3])
        ll.add_brti(base + i * 1000 + 100, base + i * 1000 + 300, path[i])
    res = ll.analyze("event")
    assert res["verdict"] == "MEASURED"
    assert res["leader"] == "COINBASE" and res["leadSeconds"] == 3
    assert res["samples"] >= 1000 and res["peakCi95"][0] > res["lag0Ci95"][1]


def test_lead_lag_independent_series_and_insufficient_data():
    ll = LeadLagAnalyzer()
    a, b = _walk(900, 1), _walk(900, 2)
    for i in range(900):
        ll.add_coinbase(T0 + i * 1000, T0 + i * 1000, a[i])
        ll.add_brti(T0 + i * 1000, T0 + i * 1000, b[i])
    res = ll.analyze()
    assert res["verdict"] in ("NO MEASURABLE LEAD", "MEASURED")
    assert abs(res["lag0Correlation"]) < 0.2
    small = LeadLagAnalyzer()
    for i in range(100):
        small.add_coinbase(T0 + i * 1000, T0 + i * 1000, a[i])
        small.add_brti(T0 + i * 1000, T0 + i * 1000, a[i])
    assert small.analyze()["verdict"] == "INSUFFICIENT DATA"


def test_lead_lag_stale_points_are_missing_not_carried():
    ll = LeadLagAnalyzer(max_staleness_s=2.0)
    path = _walk(700, 9)
    for i in range(700):
        ll.add_coinbase(T0 + i * 1000, T0 + i * 1000, path[i])
        if i % 10 == 0:  # BRTI only every 10 s → most grid points are stale/missing
            ll.add_brti(T0 + i * 1000, T0 + i * 1000, path[i])
    res = ll.analyze()
    assert res["verdict"] == "INSUFFICIENT DATA"
    assert res["coverage"] is not None and res["coverage"] < 0.2


@pytest.mark.parametrize("basis", ["event", "receipt"])
def test_lead_lag_bases_both_supported(basis):
    ll = LeadLagAnalyzer()
    assert ll.analyze(basis)["verdict"] == "INSUFFICIENT DATA"
