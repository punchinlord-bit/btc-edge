"""Wave 3: resolved Kalshi windows record the LAST VALID executable quote.

In the closing seconds a decided 15m book goes one-sided (99.9c / empty side)
and then empty, so the final-tick ``book_quote`` is None. The recorder must use
the window's ``last_valid_quote`` snapshot instead — but only when that snapshot
belongs to the window being recorded (ticker + window_ts match).
"""

from __future__ import annotations

from btc_edge.execution.trading_loop import _recorded_book_quote

TICKER = "KXBTC15M-26DEC111345-45"
WTS = 1797013800

QUOTE = {
    "yes_bid": 0.40, "yes_ask": 0.41, "no_bid": 0.59, "no_ask": 0.60,
    "yes_bid_size": 10.0, "yes_ask_size": 12.0, "spread_cents": 1.0,
}


def _snap(ticker: str = TICKER, window_ts: int = WTS) -> dict:
    return {**QUOTE, "ts": WTS + 600.0, "time_remaining": 300.0,
            "ticker": ticker, "window_ts": window_ts}


def test_snapshot_used_when_final_tick_quote_is_none():
    w = {"window_ts": WTS, "window_ticker": TICKER, "book_quote": None,
         "last_valid_quote": _snap()}
    q = _recorded_book_quote(w)
    assert q is not None
    assert (q["yes_ask"], q["no_ask"], q["yes_bid"], q["no_bid"]) == (0.41, 0.60, 0.40, 0.59)
    assert q["spread_cents"] == 1.0


def test_both_none_records_null():
    assert _recorded_book_quote({"window_ts": WTS, "book_quote": None,
                                 "last_valid_quote": None}) is None
    assert _recorded_book_quote(None) is None


def test_ticker_mismatch_never_leaks_stale_quote():
    w = {"window_ts": WTS, "window_ticker": "KXBTC15M-26DEC111400-00",
         "book_quote": None, "last_valid_quote": _snap()}
    assert _recorded_book_quote(w) is None


def test_window_ts_mismatch_never_leaks_stale_quote():
    # A skipped rollover: the snapshot is from the previous window.
    w = {"window_ts": WTS, "window_ticker": TICKER, "book_quote": None,
         "last_valid_quote": _snap(window_ts=WTS - 900)}
    assert _recorded_book_quote(w) is None


def test_record_and_gate_writes_snapshot_quote_and_quadratic_fee():
    """End to end through _record_and_gate: real asks/bids + quadratic fee land."""
    from types import SimpleNamespace

    from btc_edge.execution.trading_loop import TradingLoop

    recorded = []

    class _Reg:
        def record_window(self, w):
            recorded.append(w)

    class _Ens:
        def update(self, *a, **k):
            pass

        def schedule_retrain(self):
            pass

    loop = SimpleNamespace(registry=_Reg(), _persist_learning=lambda *a, **k: None)
    window = {"window_ts": WTS, "window_ticker": TICKER, "book_quote": None,
              "last_valid_quote": _snap(), "floor_strike": 90000.0}
    TradingLoop._record_and_gate(
        loop, _Ens(), 900, "kalshi", {}, 1.0, 90000.0, 90010.0, window=window
    )
    assert len(recorded) == 1
    r = recorded[0]
    assert (r.market_ask_up, r.market_ask_down, r.yes_bid, r.no_bid) == (0.41, 0.60, 0.40, 0.59)
    assert r.spread_cents == 1.0
    assert r.fee_rate == 0.02  # ceil(0.07 * 0.41 * 0.59 * 100) / 100
