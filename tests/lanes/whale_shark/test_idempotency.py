"""Idempotent client-order-id + claim-then-submit store."""
from __future__ import annotations

import threading

from btc_edge.lanes.whale_shark.idempotency import (
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_SUBMITTED,
    IdempotencyStore,
    client_order_id_for,
)

KW = {"window_id": "W1", "asset": "btc", "side": "yes", "edge_name": "late_window",
      "price_cents": 51, "contracts": 10}


def test_same_inputs_same_id_and_different_inputs_different_id():
    assert client_order_id_for(**KW) == client_order_id_for(**KW)
    assert client_order_id_for(**{**KW, "price_cents": 52}) != client_order_id_for(**KW)
    assert client_order_id_for(**{**KW, "contracts": 11}) != client_order_id_for(**KW)
    assert client_order_id_for(**{**KW, "resolution_mode": "locked"}) != client_order_id_for(**KW)


def test_claim_is_new_once_then_returns_prior_outcome(tmp_path):
    store = IdempotencyStore(tmp_path / "idem.db")
    coid = client_order_id_for(**KW)
    first = store.claim(coid, window_id="W1", asset="BTC", side="yes", now=100.0)
    assert first.is_new and first.status == STATUS_PENDING
    store.resolve(coid, status=STATUS_SUBMITTED, order_id="o1", filled_contracts=10,
                  fill_price_cents=51, now=101.0)
    again = store.claim(coid, window_id="W1", asset="BTC", side="yes", now=102.0)
    assert not again.is_new and again.already_resolved
    assert again.order_id == "o1" and again.filled_contracts == 10
    store.close()


def test_claim_survives_restart(tmp_path):
    path = tmp_path / "idem.db"
    s1 = IdempotencyStore(path)
    s1.claim("c1", window_id="W", asset="BTC", side="no", now=1.0)
    s1.close()
    s2 = IdempotencyStore(path)
    assert not s2.claim("c1", window_id="W", asset="BTC", side="no", now=2.0).is_new
    s2.close()


def test_concurrent_claims_have_exactly_one_winner(tmp_path):
    store = IdempotencyStore(tmp_path / "idem.db")
    wins: list[bool] = []

    def worker() -> None:
        wins.append(store.claim("race", window_id="W", asset="BTC", side="yes").is_new)

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert wins.count(True) == 1
    store.close()


def test_pending_older_than_only_returns_stale_pending(tmp_path):
    store = IdempotencyStore(tmp_path / "idem.db")
    store.claim("old", window_id="W", asset="BTC", side="yes", now=100.0)
    store.claim("fresh", window_id="W", asset="BTC", side="yes", now=190.0)
    store.claim("done", window_id="W", asset="BTC", side="yes", now=100.0)
    store.resolve("done", status=STATUS_FAILED, now=101.0)
    stale = store.pending_older_than(60.0, now=200.0)
    assert [r["client_order_id"] for r in stale] == ["old"]
    assert store.resolve("missing", status=STATUS_FAILED) is False
    store.close()
