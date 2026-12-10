"""Adapter parsing, service integration, source labelling and credential safety."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal

import pytest
from fixture_builder import build, market

from btc_edge.dead_reckoning.adapters import (
    BenchmarkAdapter,
    BenchmarkError,
    CoinbaseAdapter,
    backoff_delay,
    parse_cf_frame,
    parse_cf_history,
    parse_coinbase_match,
)
from btc_edge.dead_reckoning.models import QUALITY_LIVE
from btc_edge.dead_reckoning.service import TerminalService

T0 = (1_796_000_000_000 // 900_000) * 900_000


class FakeSigner:
    """Stands in for KalshiSigner. Holds a recognisable fake secret so tests can
    prove it never reaches any serialized output."""

    access_key_id = "FAKE-ACCESS-KEY-ID-123"
    _key = "-----BEGIN PRIVATE KEY-----FAKESECRET-----END PRIVATE KEY-----"

    def sign(self, method, path):
        class R:
            headers = {
                "KALSHI-ACCESS-KEY": "FAKE-ACCESS-KEY-ID-123",
                "KALSHI-ACCESS-SIGNATURE": "sig",
                "KALSHI-ACCESS-TIMESTAMP": "1",
            }

        return R()


# -------------------------------------------------------------- parsing
def test_parse_cf_frame_string_and_validation():
    assert parse_cf_frame('{"type":"value","id":"BRTI","time":1710000000123,"value":"68000.12"}') == (
        1710000000123,
        Decimal("68000.12"),
    )
    assert parse_cf_frame('{"time":1710000000,"value":"68000"}')[0] == 1710000000000  # seconds → ms
    for bad in ("not json", '{"time":1,"value":"0"}', '{"value":"68000"}', '{"time":"x","value":"1"}', None):
        assert parse_cf_frame(bad) is None


def test_parse_cf_history_nested_payload():
    payload = {
        "data": {
            "serverTime": "x",
            "payload": [
                {"value": "91000.5", "time": 1710000001000},
                {"value": "91000.1", "time": 1710000000000},
                {"value": "-1", "time": 1710000002000},
            ],
        }
    }
    pts = parse_cf_history(payload)
    assert [p[0] for p in pts] == [1710000000000, 1710000001000]


def test_parse_coinbase_match_rejects_bad_fields():
    good = {
        "type": "match",
        "trade_id": 5,
        "sequence": 9,
        "time": "2026-12-10T03:30:00.123456Z",
        "price": "91000.10",
        "size": "0.01",
        "product_id": "BTC-USD",
    }
    o = parse_coinbase_match(good, 1)
    assert o.trade_id == "5" and o.size == Decimal("0.01") and o.event_ts_ms == 1796873400123
    assert parse_coinbase_match({**good, "price": "0"}, 1) is None
    assert parse_coinbase_match({**good, "size": "-1"}, 1) is None
    assert parse_coinbase_match({**good, "product_id": "ETH-USD"}, 1) is None
    assert parse_coinbase_match({**good, "time": None}, 1) is None


def test_backoff_bounded():
    for a in range(12):
        assert 0 <= backoff_delay(a, 1.0, 60.0) <= 60.0


# ------------------------------------------------------- benchmark adapter
def _bmsg(seq, t, v, final=None):
    body = {
        "index_id": "BRTI",
        "received_at": t + 20,
        "data": json.dumps({"type": "value", "id": "BRTI", "time": t, "value": v}),
        "avg_60s_data": {
            "value": f"{v}.00000000",
            "window_size": 59,
            "window_start_ts_ms": t - 60000,
            "window_end_ts_exclusive": t,
        },
    }
    if final:
        body["last_60s_windowed_average_15min"] = final
    return {"type": "cfbenchmarks_value", "sid": 1, "seq": seq, "msg": body}


def test_benchmark_messages_gap_duplicate_and_final_minute_average():
    svc = TerminalService(signer=FakeSigner())
    ad = BenchmarkAdapter(svc, FakeSigner())
    close = T0 + 900_000
    ad.handle_message(_bmsg(1, close - 30_000, "91000"), close - 29_800)
    ad.handle_message(_bmsg(1, close - 30_000, "91000"), close - 29_700)  # replayed seq ignored
    final = {
        "value": "91002.50000000",
        "window_size": 31,
        "window_start_ts_ms": close - 60_000,
        "window_end_ts_exclusive": close - 29_000,
    }
    ad.handle_message(_bmsg(3, close - 29_000, "91005", final), close - 28_800)  # seq gap 1→3
    assert svc.gap_events[-1]["fromSeq"] == 1 and svc.gap_events[-1]["toSeq"] == 3
    assert svc.brti.value == Decimal("91005")
    assert svc.brti_final_avg["closeTs"] == close
    assert svc.feeds["brti"].messages == 3
    with pytest.raises(BenchmarkError):
        ad.handle_message({"type": "error", "msg": {"code": 6, "msg": "Unauthorized"}}, close)


def test_benchmark_without_credentials_reports_unavailable():
    svc = TerminalService(signer=None)
    asyncio.run(BenchmarkAdapter(svc, None).run())
    snap = svc.snapshot()
    assert snap["official"]["state"] == "UNAVAILABLE"
    assert "OFFICIAL BENCHMARK UNAVAILABLE" in snap["official"]["unavailableReason"]
    assert snap["official"]["available"] is False


def test_coinbase_handle_ticker_and_heartbeat():
    svc = TerminalService()
    ad = CoinbaseAdapter(svc)
    ad.handle_message(
        {
            "type": "ticker",
            "time": "2026-12-10T03:30:00Z",
            "best_bid": "91000.00",
            "best_ask": "91000.01",
            "best_bid_size": "0.5",
            "best_ask_size": "0.2",
        },
        1796873400100,
    )
    ad.handle_message(
        {"type": "ticker", "time": "2026-12-10T03:30:01Z", "best_bid": "91010", "best_ask": "91000"},
        1796873401100,
    )  # crossed book rejected
    assert svc.cb_top["ask"] == Decimal("91000.01")
    ad.handle_message(
        {
            "type": "match",
            "trade_id": 1,
            "time": "2026-12-10T03:30:00.5Z",
            "price": "91000.01",
            "size": "0.1",
        },
        1796873400600,
    )
    ad.handle_message(
        {
            "type": "match",
            "trade_id": 1,
            "time": "2026-12-10T03:30:00.5Z",
            "price": "91000.01",
            "size": "0.1",
        },
        1796873400700,
    )  # duplicate delivery
    assert svc.book.duplicates == 1
    assert svc.cb_last.value == Decimal("91000.01")


# --------------------------------------------------------------- service
def _service_from_fixture(tmp_path, now_ms):
    p = tmp_path / "fx.json"
    p.write_text(json.dumps(build(now_ms)), encoding="utf-8")
    svc = TerminalService(signer=FakeSigner())
    svc.load_fixture(p)
    return svc


def test_fixture_snapshot_is_labelled_demo_and_complete(tmp_path):
    now = T0 + 412_000
    svc = _service_from_fixture(tmp_path, now)
    snap = svc.snapshot(now)
    assert snap["mode"] == "DEMO"
    assert all(f["state"] == "DEMO" for f in snap["feeds"].values())
    c = snap["contract"]
    assert c["phase"] == "OPEN" and c["closeTs"] == T0 + 900_000 and c["strike"] is not None
    d = snap["distance"]
    assert d["basis"] == "OFFICIAL" and d["referenceSource"] == "BRTI" and d["label"] == "DISTANCE"
    assert Decimal(d["value"]) == (Decimal(d["reference"]) - Decimal(d["strike"])).quantize(Decimal("0.01"))
    assert d["side"] in ("ABOVE STRIKE", "BELOW STRIKE", "AT STRIKE")
    assert snap["comparison"]["official"] is not None and snap["comparison"]["coinbase"] is not None
    assert snap["book"]["imbalance5"] is not None
    led = svc.ledger(now=now)["contracts"]
    assert len(led) == 3 and all(r["officialOutcome"] in ("YES", "NO") for r in led)


def test_distance_falls_back_to_labelled_proxy_when_official_unavailable():
    svc = TerminalService(signer=None)
    svc.feeds["brti"].mark_unavailable("no creds")
    m = market(T0, T0 + 900_000, status="active", strike=91000.0, yes_bid="0.4", yes_ask="0.42")
    svc.on_kalshi_markets([m], T0 + 5000)
    from btc_edge.dead_reckoning.models import Observation

    svc.on_coinbase_trade(
        Observation(
            "COINBASE",
            "BTC-USD",
            T0 + 4000,
            T0 + 4100,
            Decimal("90990.50"),
            Decimal("0.1"),
            None,
            "1",
            QUALITY_LIVE,
        )
    )
    d = svc.snapshot(T0 + 5000)["distance"]
    assert d["basis"] == "PROXY" and d["label"] == "PROXY DISTANCE" and d["referenceSource"] == "COINBASE"
    assert d["value"] == "-9.50" and d["side"] == "BELOW STRIKE"


def test_at_strike_neutral_state():
    svc = TerminalService()
    m = market(T0, T0 + 900_000, status="active", strike=91000.0)
    svc.on_kalshi_markets([m], T0 + 5000)
    svc.feeds["brti"].mark_connected()
    svc.on_brti_tick(T0 + 4000, T0 + 4100, Decimal("91000.003"))
    assert svc.snapshot(T0 + 4200)["distance"]["side"] == "AT STRIKE"


def test_candles_endpoint_shape_and_sources_never_mixed(tmp_path):
    now = T0 + 412_000
    svc = _service_from_fixture(tmp_path, now)
    b = svc.candles("BRTI", 15)
    c = svc.candles("COINBASE", 15)
    assert b["source"] == "BRTI" and c["source"] == "COINBASE"
    assert b["hasVolume"] is False and c["hasVolume"] is True
    assert all(x["volume"] is None for x in b["candles"])
    with pytest.raises(ValueError):
        svc.candles("BRTI", 7)
    with pytest.raises(ValueError):
        svc.candles("BINANCE", 15)
    delta = svc.candles("BRTI", 15, after_seq=b["seq"])
    assert delta["candles"] == []


def test_no_credentials_in_any_serialized_output(tmp_path):
    now = T0 + 412_000
    svc = _service_from_fixture(tmp_path, now)
    blob = json.dumps(
        [
            svc.snapshot(now),
            svc.candles("BRTI", 15),
            svc.ledger(),
            svc.contract_prices(svc.contracts.active_ticker),
            svc.lead_lag_result(),
        ]
    )
    for secret in ("FAKE-ACCESS-KEY-ID-123", "FAKESECRET", "PRIVATE KEY", "KALSHI-ACCESS"):
        assert secret not in blob


def test_lead_lag_on_fixture_reports_measured_or_insufficient_honestly(tmp_path):
    now = T0 + 412_000
    svc = _service_from_fixture(tmp_path, now)
    res = svc.lead_lag_result("event")
    assert res["verdict"] in ("MEASURED", "NO MEASURABLE LEAD", "INSUFFICIENT DATA")
    if res["verdict"] == "MEASURED":
        # the synthetic fixture is built with Coinbase leading by 2 s
        assert res["leader"] == "COINBASE" and res["leadSeconds"] == 2
