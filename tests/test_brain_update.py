"""Tests for the weekly brain-update pipeline + unified brain data store."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from btc_edge.ml.brain_update import (
    Candidate,
    evaluate_challenger,
    promote_champion,
    walk_forward_split,
)


def _rows(n: int) -> list[dict]:
    # Deterministic synthetic rows: monotonic window_id, a feature that is
    # genuinely predictive of the outcome (so a good challenger can win).
    out = []
    for i in range(n):
        feat = 1.0 if i % 2 == 0 else -1.0
        out.append(
            {
                "window_id": i,
                "features": {"x": feat},
                "market_mid": 0.5,
                "outcome": 1 if feat > 0 else 0,
            }
        )
    return out


def test_walk_forward_split_no_leakage():
    train, val = walk_forward_split(_rows(100), train_frac=0.8)
    assert len(train) == 80 and len(val) == 20
    # Strictly chronological: every train window_id < every val window_id.
    assert max(r["window_id"] for r in train) < min(r["window_id"] for r in val)


def test_champion_challenger_rejection():
    rows = _rows(200)
    _, val = walk_forward_split(rows, train_frac=0.75)  # 50 val rows
    # Champion = market baseline (always 0.5).
    champion = Candidate(version="baseline", feature_schema_version=1, config={"bias": 0.0})
    # Challenger = a WORSE config (predicts the wrong side).
    bad = Candidate(version="bad", feature_schema_version=1, config={"x": -2.0})
    result = evaluate_challenger(champion, bad, val)
    assert result.passed is False
    assert any("brier skill" in r or "net-EV" in r for r in result.reasons)


def test_champion_challenger_promotion():
    rows = _rows(200)
    _, val = walk_forward_split(rows, train_frac=0.75)
    champion = Candidate(version="baseline", feature_schema_version=1, config={"bias": 0.0})
    good = Candidate(version="good", feature_schema_version=1, config={"x": 5.0, "bias": 0.0})
    result = evaluate_challenger(champion, good, val)
    assert result.passed is True, result.reasons
    assert result.challenger_skill > result.champion_skill


def test_atomic_pointer_swap(tmp_path: Path):
    challenger = Candidate(version="v2", feature_schema_version=2, config={"x": 1.0})
    ptr = promote_champion(challenger, {"brier_skill": 0.5}, models_dir=tmp_path)
    assert ptr.exists()
    assert ptr.read_text(encoding="utf-8") == "v2"
    # Artifact + metadata written.
    assert (tmp_path / "champion_v2.pkl").exists()
    meta = json.loads((tmp_path / "champion_v2.json").read_text(encoding="utf-8"))
    assert meta["feature_schema_version"] == 2


def test_brain_dataset_append_only(tmp_path: Path):
    from btc_edge.ml.brain_dataset import BrainDataset

    ds = BrainDataset(tmp_path / "brain.db")
    ds.start()
    ds.record_snapshot(
        {"window_id": 1, "asset": "BTC", "venue": "kalshi", "features": {"x": 1.0},
         "raw_prob": 0.6, "calibrated_prob": 0.55, "market_mid": 0.5,
         "bid_ask_spread": 0.02, "book_imbalance": 0.3, "btc_velocity_15s_bps": 5.0, "ts": 1.0}
    )
    ds.record_outcome(
        {"window_id": 1, "asset": "BTC", "venue": "kalshi", "outcome": 1,
         "net_ev_per_contract": 0.1, "brier_score": 0.04, "oracle_basis": None}
    )
    ds.flush_and_close()

    conn = ds.read_only()
    snap = conn.execute("SELECT COUNT(*) FROM window_snapshots").fetchone()[0]
    outc = conn.execute("SELECT COUNT(*) FROM window_outcomes").fetchone()[0]
    conn.close()
    assert snap == 1 and outc == 1


def test_open_position_survives_restart(tmp_path: Path):
    """A fill persisted pre-restart must be settled by the startup reconciler."""
    from btc_edge.db.brain import BrainStore
    from btc_edge.db.models import BotTrade

    path = tmp_path / "brain.db"
    store = BrainStore(path)
    store.record_trade(
        {"trade_id": "t1", "venue": "kalshi", "window_start_ts": 123,
         "dir": "up", "entry_cents": 45, "contracts": 1.0, "status": "filled"}
    )
    store.record_outcome({"window_start_ts": 123, "kalshi_outcome": "up"})

    # Simulated restart: a fresh store instance reconciles the orphaned fill.
    store2 = BrainStore(path)
    with store2.session() as s:
        t = s.get(BotTrade, "t1")
        assert t.status == "settled"
        assert t.settled_pnl_usd is not None and t.settled_pnl_usd > 0
        assert t.won == 1


def test_null_markouts_excluded_from_adverse_selection(tmp_path: Path):
    from btc_edge.ml.brain_dataset import BrainDataset
    from btc_edge.ml.brain_update import compute_adverse_selection

    ds = BrainDataset(tmp_path / "ds.db")
    ds.start()
    # Fill with BOTH markouts present -> counted.
    ds.record_execution({"order_id": "a", "asset": "BTC", "venue": "kalshi", "side": "up",
                         "post_only_maker_price": 0.5, "size": 1, "fill_status": "filled",
                         "fill_ts": 1.0, "fee_paid": 0.0,
                         "markout_15s": 0.51, "markout_60s": 0.52})
    # Fill with NULL markouts (restart-within-60s) -> EXCLUDED, never coerced to 0.
    ds.record_execution({"order_id": "b", "asset": "BTC", "venue": "kalshi", "side": "up",
                         "post_only_maker_price": 0.5, "size": 1, "fill_status": "filled",
                         "fill_ts": 2.0, "fee_paid": 0.0,
                         "markout_15s": None, "markout_60s": None})
    ds.flush_and_close()
    result = compute_adverse_selection(tmp_path / "ds.db")
    assert result["n"] == 1
    assert abs(result["adverse_15s"] - 0.01) < 1e-9


class _NoResultClient:
    async def get_market(self, ticker):
        return {}  # no definitive result -> unreconciled


async def test_reconciler_marks_unreconciled(tmp_path: Path):
    from btc_edge.db.brain import BrainStore
    from btc_edge.ml.reconciler import reconcile_orphaned_async

    path = tmp_path / "brain.db"
    store = BrainStore(path)
    store.record_trade(
        {"trade_id": "t1", "venue": "kalshi_eth", "window_start_ts": 1793904300,
         "dir": "up", "entry_cents": 45, "contracts": 1.0, "status": "filled"}
    )
    s = await reconcile_orphaned_async(path, client=_NoResultClient())
    assert s["unreconciled"] == 1 and s["settled"] == 0
    with store.session() as sess:
        t = sess.get(__import__("btc_edge.db.models", fromlist=["BotTrade"]).BotTrade, "t1")
        assert t.status == "unreconciled"
