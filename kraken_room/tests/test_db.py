"""Tests for KrakenDB — chat persistence, prediction rounds, vote dedup, mutes."""

from __future__ import annotations

import pytest

from app.db import KrakenDB


@pytest.fixture
async def db(tmp_path):
    d = KrakenDB(str(tmp_path / "kraken.db"))
    await d.init()
    yield d
    await d.close()


async def test_chat_persistence_and_order(db):
    await db.add_message("u1", "alice", False, "hello")
    await db.add_message("u2", "bob", True, "world")
    msgs = await db.get_recent_messages(50)
    assert len(msgs) == 2
    assert msgs[0]["body"] == "hello"
    assert msgs[1]["body"] == "world"
    assert msgs[1]["is_admin"] is True


async def test_soft_delete_message(db):
    m = await db.add_message("u1", "alice", False, "bad")
    assert await db.soft_delete_message(m["id"]) is True
    assert await db.get_recent_messages(50) == []
    assert await db.soft_delete_message(9999) is False


async def test_prediction_round_create_and_status(db):
    p = await db.create_prediction("BTC 15m", "BTC")
    assert p["status"] == "OPEN"
    got = await db.get_prediction(p["id"])
    assert got["title"] == "BTC 15m"

    assert await db.set_prediction_status(p["id"], "LOCKED") is True
    assert (await db.get_prediction(p["id"]))["status"] == "LOCKED"

    assert await db.set_prediction_status(p["id"], "SETTLED", "UP") is True
    settled = await db.get_prediction(p["id"])
    assert settled["status"] == "SETTLED"
    assert settled["winning_side"] == "UP"
    assert settled["closed_at"] is not None


async def test_active_prediction_and_close(db):
    p1 = await db.create_prediction("first", "BTC")
    # The admin flow closes the prior OPEN round before creating a new one.
    assert await db.close_active_predictions() == 1
    assert (await db.get_prediction(p1["id"]))["status"] == "LOCKED"

    p2 = await db.create_prediction("second", "BTC")
    active = await db.get_active_prediction()
    assert active is not None
    assert active["id"] == p2["id"]
    assert active["status"] == "OPEN"


async def test_vote_upsert_dedup(db):
    p = await db.create_prediction("BTC 15m", "BTC")
    await db.upsert_vote(p["id"], "u1", "UP")
    await db.upsert_vote(p["id"], "u2", "UP")
    await db.upsert_vote(p["id"], "u3", "DOWN")
    counts = await db.get_vote_counts(p["id"])
    assert counts == {"UP": 2, "DOWN": 1}

    # Re-vote changes the side, does not double-count (PRIMARY KEY dedup).
    await db.upsert_vote(p["id"], "u1", "DOWN")
    counts = await db.get_vote_counts(p["id"])
    assert counts == {"UP": 1, "DOWN": 2}
    assert await db.get_vote(p["id"], "u1") == "DOWN"


async def test_mute_user(db):
    now = 1000.0
    assert await db.is_muted("u1", now) is False
    await db.mute_user("u1", now + 600)
    assert await db.is_muted("u1", now + 10) is True
    assert await db.is_muted("u1", now + 700) is False
