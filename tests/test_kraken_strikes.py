"""Tests for the Kraken strike-ladder fetcher (offline, deterministic)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "blackpearl_relay"))

from kraken_strikes import (  # noqa: E402
    active_window_markets,
    build_payload,
    extract_strikes,
    infer_step,
    parse_utc,
)

NOW = parse_utc("2026-12-09T11:10:00Z")  # 2026-12-09 ~11:10 UTC
_OPEN = parse_utc("2026-12-09T11:00:00Z")
_CLOSE = parse_utc("2026-12-09T11:15:00Z")


def _market(open_ts, close_ts, floor=None, cap=None, ticker="KXBTC15M-26DEC09"):
    m = {"ticker": ticker, "open_time": open_ts, "close_time": close_ts}
    if floor is not None:
        m["floor_strike"] = floor
    if cap is not None:
        m["cap_strike"] = cap
    return m


def test_parse_utc_iso_and_epoch():
    from datetime import UTC, datetime

    expected = datetime(2026, 12, 9, 11, 0, tzinfo=UTC).timestamp()
    assert parse_utc("2026-12-09T11:00:00Z") == expected
    assert parse_utc("2026-12-09T11:00:00+00:00") == expected
    assert parse_utc(expected) == expected
    assert parse_utc(None) is None
    assert parse_utc("garbage") is None


def test_infer_step_from_sorted_strikes():
    assert infer_step([97000, 97500, 98000, 98500, 99000, 99500, 100000]) == 500.0
    assert infer_step([97000.0]) is None
    assert infer_step([]) is None


def test_extract_strikes_dedupes_and_sorts():
    markets = [
        _market(0, 0, floor=97500.0, cap=98000.0),
        _market(0, 0, floor=97000.0, cap=97500.0),
        _market(0, 0, floor=98000.0, ticker="KXBTC15M-26DEC09-T96500"),
    ]
    assert extract_strikes(markets) == [96500.0, 97000.0, 97500.0, 98000.0]


def test_active_window_markets_filters_by_time():
    markets = [
        _market("2026-12-09T10:45:00Z", "2026-12-09T11:00:00Z", floor=50000),  # past
        _market("2026-12-09T11:00:00Z", "2026-12-09T11:15:00Z", floor=50675),  # active
        _market("2026-12-09T11:15:00Z", "2026-12-09T11:30:00Z", floor=50700),  # future
    ]
    active = active_window_markets(markets, NOW)
    assert [m["floor_strike"] for m in active] == [50675]


def test_build_payload_stale_when_no_window():
    payload = build_payload(series="KXBTC15M", spot={"price": 50613.0}, markets=[], now=NOW)
    assert payload["stale"] is True
    assert payload["stale_reason"] == "no_active_kalshi_window"
    assert payload["spot_price"] == 50613.0


def test_build_payload_stale_when_spot_missing():
    payload = build_payload(
        series="KXBTC15M", spot={"price": float("nan")},
        markets=[_market(0, 0, floor=1)], now=NOW,
    )
    assert payload["stale"] is True
    assert payload["stale_reason"] == "coinbase_spot_unavailable"
    assert payload["spot_price"] is None


def test_build_payload_with_live_ladder():
    markets = [
        _market("2026-12-09T11:00:00Z", "2026-12-09T11:15:00Z", floor=97000, cap=97500),
        _market("2026-12-09T11:00:00Z", "2026-12-09T11:15:00Z", floor=97500, cap=98000),
    ]
    payload = build_payload(
        series="KXBTC15M", spot={"price": 97250.0, "source": "coinbase"},
        markets=markets, now=NOW,
    )
    assert payload["stale"] is False
    assert payload["strike_step"] == 500.0
    assert [r["strike"] for r in payload["strikes"]] == [97000.0, 97500.0, 98000.0]
    assert payload["window_close_ts"] > payload["window_start_ts"]
