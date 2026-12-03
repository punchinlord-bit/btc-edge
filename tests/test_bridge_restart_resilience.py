"""Restart-resilience regression tests for the passive Discord bridge.

Background
----------
The bridge used to gate on ``cutoff_ms = max(listener_start_epoch, now - 90)``.
That floor is structurally hostile to a 15-minute Kalshi contract: if the engine
is restarted during a round, every call created before the restart instant is
rejected *by construction* — even a 45-second-old live call.  A 2-day outage plus
a restart therefore swallowed a real signal.

The fix removes the listener-start floor and keeps only the 90s age window.
Replay protection moves to an exact, persisted ``message_id`` claim (SQLite
``bridge_seen_ids``), which is strictly stronger than a time floor: a time floor
guesses, an id claim is exact.  A Firefox tab refresh re-POSTs the same id and is
rejected as a duplicate, even after a restart.

These tests pin that behaviour:

* a 45s-old message created BEFORE ``listener_start_epoch`` is accepted,
* the same ``message_id`` on a second pass (tab refresh) is rejected,
* the same ``message_id`` is rejected by a brand-new listener instance sharing the
  persisted store (engine restart),
* a 95s-old message is rejected as stale.
"""

from __future__ import annotations

import time

from btc_edge.kings_picks.bridge_seen import SeenIdStore
from btc_edge.kings_picks.discord_listener import DiscordKingsListener, make_snowflake
from btc_edge.kings_picks.state import KingsPicksConfig


class _LogStub:
    """WhaleAlphaLogger stand-in: the bridge verdict path never logs a signal."""

    def log_signal(self, *a, **k):  # noqa: ANN002, ANN003 - duck-typed stub
        return None


def _make_listener(tmp_path, *, started_at: float, db_path=None) -> DiscordKingsListener:
    """Build a bridge-only listener with hermetic on-disk state."""
    cfg = KingsPicksConfig(path=tmp_path / "cfg.json")
    cfg.data.update(
        {
            "use_direct_discord_token": False,
            "discord_token": "never-used-token",
            "channel_id": 1561735559616012338,
            "guild_id": 1561726909103079455,
            "allowed_channel_ids": [1561735559616012338, 1561735555895656494],
            "bridge_max_age_seconds": 90.0,
        }
    )
    return DiscordKingsListener(
        cfg,
        logger=_LogStub(),
        send_telegram=lambda *a, **k: None,
        port=0,
        listener_start_epoch=started_at,
        last_seen_path=tmp_path / "last_seen.json",
        seen_store=SeenIdStore(db_path or (tmp_path / "seen.db")),
    )


def test_bridge_accepts_pre_restart_message_and_blocks_tab_refresh(tmp_path):
    """45s-old pre-start message is accepted once; refresh + restart are rejected."""
    now = time.time()

    # The listener started 120s ago, so a 45s-old message was created BEFORE the
    # listener start.  The old code rejected it outright.
    listener = _make_listener(tmp_path, started_at=now - 120.0)

    # --- 95s-old message: still stale (tab-refresh protection intact) ---------
    stale = make_snowflake(int((now - 95.0) * 1000))
    stale_verdict = listener._bridge_verdict({"message_id": stale})
    assert stale_verdict["action"] == "stale", stale_verdict
    assert "older than 90s" in stale_verdict["reason"]

    # --- 45s-old message created before listener_start_epoch: ACCEPTED --------
    live = make_snowflake(int((now - 45.0) * 1000))
    first = listener._bridge_verdict({"message_id": live})
    assert first["action"] == "fresh", first
    assert 40.0 <= first["age_seconds"] <= 50.0, first

    # --- second pass of the same id (Firefox tab refresh): REJECTED ----------
    # ``_mark_seen`` is the claim the pipeline performs on a fresh verdict.
    assert listener._mark_seen(live) is True
    second = listener._bridge_verdict({"message_id": live})
    assert second["action"] == "duplicate", second

    # --- a brand-new listener sharing the persisted store: REJECTED ----------
    # This is the engine-restart path: memory is empty, the SQLite claim is not.
    restarted = _make_listener(tmp_path, started_at=now)
    restarted._load_last_seen()
    third = restarted._bridge_verdict({"message_id": live})
    assert third["action"] == "duplicate", third


def test_bridge_verdict_does_not_use_listener_start_as_age_floor(tmp_path):
    """The listener-start floor must be gone; only the 90s window may reject."""
    now = time.time()
    # Started 600s ago — under the old code nothing newer than 600s ago... rather,
    # nothing OLDER than the start was accepted.  A 60s-old message is well within
    # the 90s window, so it must pass regardless of when the listener started.
    listener = _make_listener(tmp_path, started_at=now - 600.0)
    recent = make_snowflake(int((now - 60.0) * 1000))
    verdict = listener._bridge_verdict({"message_id": recent})
    assert verdict["action"] == "fresh", verdict

    # Exactly at the edge: 89s passes, 91s does not.
    edge_ok = make_snowflake(int((now - 89.0) * 1000))
    edge_bad = make_snowflake(int((now - 91.0) * 1000))
    assert listener._bridge_verdict({"message_id": edge_ok})["action"] == "fresh"
    assert listener._bridge_verdict({"message_id": edge_bad})["action"] == "stale"


def test_seen_id_store_claim_is_idempotent_across_instances(tmp_path):
    """The persisted claim returns True exactly once and survives a reopen."""
    db = tmp_path / "seen.db"
    store = SeenIdStore(db)
    assert store.load_all() == set()
    assert store.mark("1234567890") is True
    assert store.mark("1234567890") is False
    assert "1234567890" in store
    assert store.load_all() == {"1234567890"}
    store.close()

    reopened = SeenIdStore(db)
    assert reopened.load_all() == {"1234567890"}
    assert reopened.mark("1234567890") is False
    assert reopened.mark("") is False
    reopened.close()
