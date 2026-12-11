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
    assert r.fee_rate == 0.017  # ceil_centicent(0.07 * 0.41 * 0.59) = 0.0170


# --- Decision-time / mid-window snapshots (priority) -----------------------------

def _q(ask: float, **kw) -> dict:
    return {"yes_bid": ask - 0.01, "yes_ask": ask, "no_bid": 1 - ask, "no_ask": 1 - ask + 0.01,
            "spread_cents": 1.0, "ticker": TICKER, "window_ts": WTS, **kw}


def test_decision_quote_beats_mid_window_and_closing():
    w = {"window_ts": WTS, "window_ticker": TICKER, "book_quote": None,
         "decision_quote": _q(0.45), "mid_window_quote": _q(0.30), "last_valid_quote": _q(0.03)}
    assert _recorded_book_quote(w)["yes_ask"] == 0.45


def test_mid_window_quote_used_when_no_decision_ran():
    w = {"window_ts": WTS, "window_ticker": TICKER, "book_quote": None,
         "decision_quote": None, "mid_window_quote": _q(0.30), "last_valid_quote": _q(0.03)}
    assert _recorded_book_quote(w)["yes_ask"] == 0.30


def test_stale_decision_quote_falls_through_to_valid_mid_window():
    w = {"window_ts": WTS, "window_ticker": TICKER, "book_quote": None,
         "decision_quote": _q(0.45, window_ts=WTS - 900), "mid_window_quote": _q(0.30)}
    assert _recorded_book_quote(w)["yes_ask"] == 0.30


def test_snapshot_decision_quote_freezes_first_decision_only():
    import time as _t
    from types import SimpleNamespace

    from btc_edge.execution.trading_loop import TradingLoop

    w = {"window_ts": WTS, "window_ticker": TICKER, "last_valid_quote": _q(0.45, ts=_t.time())}
    loop = SimpleNamespace(
        _windows={(900, "kalshi"): w},
        DECISION_QUOTE_MAX_AGE_S=TradingLoop.DECISION_QUOTE_MAX_AGE_S,
    )
    d = SimpleNamespace(side="down", strategy="shark_core")
    TradingLoop._snapshot_decision_quote(loop, 900, "kalshi", d)
    assert w["decision_quote"]["yes_ask"] == 0.45
    assert w["decision_quote"]["decision_side"] == "down"
    # A later decision in the same window never overwrites it.
    w["last_valid_quote"] = _q(0.05, ts=_t.time())
    TradingLoop._snapshot_decision_quote(loop, 900, "kalshi", d)
    assert w["decision_quote"]["yes_ask"] == 0.45


def test_snapshot_decision_quote_rejects_old_quote():
    from types import SimpleNamespace

    from btc_edge.execution.trading_loop import TradingLoop

    w = {"window_ts": WTS, "window_ticker": TICKER, "last_valid_quote": _q(0.45, ts=1.0)}
    loop = SimpleNamespace(_windows={(900, "kalshi"): w}, DECISION_QUOTE_MAX_AGE_S=5.0)
    TradingLoop._snapshot_decision_quote(loop, 900, "kalshi", SimpleNamespace(side="up", strategy="x"))
    assert w.get("decision_quote") is None


# --- window label: the SETTLED window's own start (not the next window's) --------

def test_window_label_is_settled_window_start():
    from btc_edge.execution.trading_loop import _settled_window_start

    assert _settled_window_start({"window_ts": WTS}, 900) == WTS
    import time as _t

    now_ws = (int(_t.time()) // 900) * 900
    assert _settled_window_start(None, 900) == now_ws - 900


def test_record_and_gate_labels_row_with_settled_window():
    from types import SimpleNamespace

    from btc_edge.execution.trading_loop import TradingLoop

    rec = []
    loop = SimpleNamespace(registry=SimpleNamespace(record_window=rec.append),
                           _persist_learning=lambda *a, **k: None)
    ens = SimpleNamespace(update=lambda *a, **k: None, schedule_retrain=lambda: None)
    TradingLoop._record_and_gate(loop, ens, 900, "kalshi", {}, 1.0, 90000.0, 90010.0,
                                 window={"window_ts": WTS, "window_ticker": TICKER,
                                         "book_quote": None, "last_valid_quote": _snap()})
    assert rec[0].window_start_sec == WTS


def test_save_registry_full_upsert_overwrites_outcome(tmp_path):
    import sqlalchemy as sa
    from sqlalchemy.orm import Session

    from btc_edge.db.models import Base, Btc15mWindowEvaluation
    from btc_edge.ml.promotion_gate import WindowEvaluation
    from btc_edge.ml.strategy_registry import save_registry

    eng = sa.create_engine(f"sqlite:///{tmp_path / 'r.db'}")
    Base.metadata.create_all(eng)

    def _reg(outcome, strike):
        w = WindowEvaluation(window_start_sec=WTS, strike_price=strike, close_price=strike + 1,
                             outcome=outcome, regime="trend", market_key="kalshi")
        return SimpleNamespace(versions={}, windows=[w])

    from types import SimpleNamespace

    with Session(eng) as s:
        save_registry(s, _reg(0, 100.0)); s.commit()
    with Session(eng) as s:
        save_registry(s, _reg(1, 200.0)); s.commit()
        row = s.get(Btc15mWindowEvaluation, ("kalshi", WTS))
        assert (row.outcome, row.strike_price) == (1, 200.0)


# --- calibrated model P(up) recorded at decision / mid-window time ---------------

def test_recorded_model_prob_precedence_and_no_closing_tick():
    from btc_edge.execution.trading_loop import _recorded_model_prob

    assert _recorded_model_prob({"decision_quote": {"model_prob": 0.31},
                                 "mid_window_model_prob": 0.62,
                                 "last_model_prob": 0.99}) == 0.31
    assert _recorded_model_prob({"mid_window_model_prob": 0.62, "last_model_prob": 0.99}) == 0.62
    # The closing-tick probability alone is NEVER recorded (look-ahead).
    assert _recorded_model_prob({"last_model_prob": 0.99}) is None
    assert _recorded_model_prob(None) is None


def test_record_and_gate_persists_model_prob_roundtrip(tmp_path):
    from types import SimpleNamespace

    import sqlalchemy as sa
    from sqlalchemy.orm import Session

    from btc_edge.db.models import Base
    from btc_edge.execution.trading_loop import TradingLoop
    from btc_edge.ml.strategy_registry import load_registry, save_registry

    rec = []
    loop = SimpleNamespace(registry=SimpleNamespace(record_window=rec.append),
                           _persist_learning=lambda *a, **k: None)
    ens = SimpleNamespace(update=lambda *a, **k: None, schedule_retrain=lambda: None)
    TradingLoop._record_and_gate(loop, ens, 900, "kalshi", {}, 1.0, 90000.0, 90010.0,
                                 window={"window_ts": WTS, "window_ticker": TICKER,
                                         "book_quote": None, "last_valid_quote": _snap(),
                                         "mid_window_model_prob": 0.57,
                                         "last_model_prob": 0.995})
    assert rec[0].model_prob_up == 0.57

    eng = sa.create_engine(f"sqlite:///{tmp_path / 'r.db'}")
    Base.metadata.create_all(eng)
    with Session(eng) as s:
        save_registry(s, SimpleNamespace(versions={}, windows=rec)); s.commit()
    with Session(eng) as s:
        assert load_registry(s).windows[0].model_prob_up == 0.57
