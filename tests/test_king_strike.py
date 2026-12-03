"""King-Strike (Sleeve B) + historical data fusion correctness tests.

Covers: zero candle lookahead, ``v0_backfill`` NULL handling, Sleeve B isolation
from Sleeve A's Brier throttle, and ``KING_STRIKE_LIVE_ENABLED=False`` enforcement.
"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest

from btc_edge.ml.brain_dataset import _SCHEMA, _migrate_schema


def _load_backfill():
    spec = importlib.util.spec_from_file_location(
        "backfill_brain_history", Path("scripts/backfill_brain_history.py")
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# zero candle lookahead
# ---------------------------------------------------------------------------

def test_zero_lookahead_features_at() -> None:
    backfill = _load_backfill()
    series = backfill.SpotSeries(
        [(1000, 100.0), (1060, 101.0), (1120, 102.0), (1180, 103.0), (1240, 104.0)]
    )
    feats = backfill.features_at(series, 1200.0, None)
    assert feats is not None
    # Only candles with open+60 <= 1200 (open <= 1140) are used -> last close = 102.
    expected = (102.0 - 101.0) / 101.0 * 10_000.0
    assert feats["1m_return_bps"] == pytest.approx(expected, rel=1e-6)

    # A future candle (open 1300 > ts 1200) must NOT change the features.
    series2 = backfill.SpotSeries(
        [(1000, 100.0), (1060, 101.0), (1120, 102.0), (1180, 103.0), (1240, 104.0), (1300, 500.0)]
    )
    feats2 = backfill.features_at(series2, 1200.0, None)
    assert feats2["1m_return_bps"] == feats["1m_return_bps"]


def test_exhaustion_flag_reversal() -> None:
    backfill = _load_backfill()
    # Sharp up-stretch then a reversal-down tick.
    assert backfill.exhaustion_flag([10.0, 10.0, 10.0, 10.0, 10.0, -12.0]) == 1
    # No reversal (last tick continues the stretch) -> no exhaustion.
    assert backfill.exhaustion_flag([10.0, 10.0, 10.0, 10.0, 10.0, 10.0]) == 0
    # Tiny stretch -> no exhaustion.
    assert backfill.exhaustion_flag([1.0, 1.0, 1.0, 1.0, 1.0, -1.0]) == 0


# ---------------------------------------------------------------------------
# v0_backfill NULL handling
# ---------------------------------------------------------------------------

def test_backfill_book_imbalance_null(tmp_path: Path) -> None:
    backfill = _load_backfill()
    conn = backfill._open_dataset(tmp_path / "ds.db")
    backfill._upsert_snapshot(
        conn, window_id=1, asset="BTC", venue="kalshi", features={},
        market_mid=None, velocity=None, ts=1.0,
    )
    conn.commit()
    row = conn.execute(
        "SELECT book_imbalance, feature_schema_version, sleeve FROM window_snapshots WHERE window_id=1"
    ).fetchone()
    assert row[0] is None  # book_imbalance stays NULL, never coerced to 0.0
    assert row[1] == "v0_backfill"
    assert row[2] == "shark_core"
    conn.close()

# ---------------------------------------------------------------------------
# KING_STRIKE_LIVE_ENABLED=False enforcement
# ---------------------------------------------------------------------------

def test_king_strike_live_disabled_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from btc_edge.strategies.king_strike import KingStrikeEngine, king_strike_live_enabled

    monkeypatch.delenv("KING_STRIKE_LIVE_ENABLED", raising=False)
    assert king_strike_live_enabled() is False

    # A valid reversal setup still reports live=False (shadow-only).
    eng = KingStrikeEngine()
    hist = [(float(i), 100.0 + 2.0 * i) for i in range(15)]
    hist.append((15.0, 100.0 + 2.0 * 15 - 10.0))  # sharp reversal down
    decision = eng.evaluate(
        spot_history=hist, strike=100.0, time_remaining=300.0,
        yes_bid=0.85, yes_ask=0.87, ask_size=100.0, bankroll=100.0,
    )
    assert decision is not None and decision.approved
    assert decision.side == "down"
    assert decision.live is False


def test_king_strike_rejects_non_reversal() -> None:
    from btc_edge.strategies.king_strike import KingStrikeEngine

    eng = KingStrikeEngine()
    # No reversal (spot drifting flat / same direction) -> no trigger.
    hist = [(float(i), 100.0 + 0.01 * i) for i in range(20)]
    decision = eng.evaluate(
        spot_history=hist, strike=100.0, time_remaining=300.0,
        yes_bid=0.10, yes_ask=0.12, ask_size=10.0, bankroll=100.0,
    )
    assert decision is None


# ---------------------------------------------------------------------------
# Sleeve B isolation from Sleeve A Brier throttle
# ---------------------------------------------------------------------------

def test_sleeve_b_isolation_from_sleeve_a(tmp_path: Path) -> None:
    from btc_edge.ml.brain_update import compute_adverse_selection, evaluate_king_strike

    db = tmp_path / "iso.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(_SCHEMA)
    _migrate_schema(conn)
    # Sleeve A execution (shark_core) — one filled row with both markouts.
    conn.execute(
        "INSERT INTO execution_ledger (order_id, asset, venue, side, fill_status, "
        "post_only_maker_price, markout_15s, markout_60s, sleeve) "
        "VALUES ('a','BTC','kalshi','up','filled',0.5,0.51,0.52,'shark_core')"
    )
    # Sleeve B setups (king_strike) — 100 settled tail events.
    for i in range(100):
        won = 1 if i % 3 == 0 else 0
        conn.execute(
            "INSERT INTO king_strike_setups (setup_id, window_id, asset, venue, side, "
            "entry_price, status, outcome, net_ev, created_ts) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (f"ks_{i}", i, "BTC", "kalshi", "up", 0.15, "settled", won, (1 if won else 0) - 0.15, float(i)),
        )
    conn.commit()
    conn.close()

    # Sleeve B gate counts ONLY king_strike setups (not Sleeve A executions).
    result = evaluate_king_strike(db)
    assert result["n"] == 100
    assert result["ready"] is True
    assert result["profit_factor"] is not None

    # Sleeve A adverse-selection metric counts ONLY shark_core executions.
    adverse = compute_adverse_selection(db)
    assert adverse["n"] == 1


def test_evaluate_king_strike_not_ready_under_100() -> None:
    from btc_edge.ml.brain_update import evaluate_king_strike

    result = evaluate_king_strike("data/__nonexistent_ks_test__.db")
    assert result["ready"] is False
    assert result["n"] == 0
