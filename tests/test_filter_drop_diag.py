"""P1 regression: pre-edge entry-filter drops are counted per side and persisted."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

from btc_edge.execution.filter_drop_ledger import FilterDropLedger, normalize_reason
from btc_edge.execution.trading_loop import TradingLoop


def test_reason_normalization_collapses_numbers():
    assert normalize_reason("unified_entry_guard:entry conviction 52% < 55% floor") == \
        normalize_reason("unified_entry_guard:entry conviction 53% < 55% floor")


def test_drops_flush_to_sqlite_and_feed_edge_diag(tmp_path):
    led = FilterDropLedger(tmp_path / "drops.db", flush_every_s=0.0)
    for _ in range(3):
        led.add("kalshi_eth", "up", "btc_lead_lag:1m velocity misaligned")
    led.add("kalshi_eth", "down", "entry_warmup")
    assert led.take_recent("kalshi_eth").startswith("btc_lead_lag:#m velocity misaligned:3")
    assert led.take_recent("kalshi_eth") == "none"  # consumed per diag line
    assert led.flush(now=7300.0) == 4
    rows = sqlite3.connect(tmp_path / "drops.db").execute(
        "SELECT hour_ts, venue, side, reason, n FROM entry_filter_drops ORDER BY n DESC").fetchall()
    assert rows[0] == (7200, "kalshi_eth", "up", "btc_lead_lag:#m velocity misaligned", 3)
    led.add("kalshi_eth", "up", "btc_lead_lag:1m velocity misaligned")
    led.flush(now=7400.0)
    n = sqlite3.connect(tmp_path / "drops.db").execute(
        "SELECT n FROM entry_filter_drops WHERE side='up'").fetchone()[0]
    assert n == 4  # upsert accumulates within the hour


def test_default_path_never_written_under_testing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BTC_EDGE_FILTER_DROPS_DB", raising=False)
    led = FilterDropLedger()
    led.add("kalshi", "up", "entry_warmup")
    assert led.flush() == 0 and not (tmp_path / "data").exists()


def test_trading_loop_records_drop_on_both_counters(tmp_path):
    fake = SimpleNamespace(_gate_rejects={}, _filter_drops=FilterDropLedger(tmp_path / "d.db"))
    fake._record_gate_reject = lambda r: TradingLoop._record_gate_reject(fake, r)
    TradingLoop._record_filter_drop(fake, SimpleNamespace(venue="kalshi_sol"),
                                    SimpleNamespace(side="down"), "btc_lead_lag:5m misaligned")
    assert fake._gate_rejects == {"btc_lead_lag:5m misaligned": 1}
    assert fake._filter_drops.take_recent("kalshi_sol") == "btc_lead_lag:#m misaligned:1"


def test_polymarket_buys_dropped_until_book_wired(tmp_path, monkeypatch):
    from btc_edge.execution.trading_loop import polymarket_entries_enabled

    monkeypatch.delenv("POLYMARKET_ENTRIES_ENABLED", raising=False)
    fake = SimpleNamespace(_gate_rejects={}, _filter_drops=FilterDropLedger(tmp_path / "d.db"))
    fake._record_gate_reject = lambda r: TradingLoop._record_gate_reject(fake, r)
    fake._record_filter_drop = lambda c, d, r: TradingLoop._record_filter_drop(fake, c, d, r)
    buy, sell = SimpleNamespace(action="buy", side="up"), SimpleNamespace(action="sell", side="up")
    ctx = SimpleNamespace(venue="polymarket")
    assert not polymarket_entries_enabled()
    assert TradingLoop._drop_unbookable_polymarket_entries(fake, [buy, sell], ctx, "polymarket") == [sell]
    assert TradingLoop._drop_unbookable_polymarket_entries(fake, [buy], ctx, "kalshi") == [buy]
    monkeypatch.setenv("POLYMARKET_ENTRIES_ENABLED", "1")
    assert TradingLoop._drop_unbookable_polymarket_entries(fake, [buy], ctx, "polymarket") == [buy]
