"""Tests for live-card lifecycle, pin reconciliation, and DLQ admin (``discord_ops``)."""

from __future__ import annotations

import pytest

from btc_edge.discord_events import EventKind, LifecycleState, build_event
from btc_edge.discord_mirror import DeadLetterStore
from btc_edge.discord_ops import (
    DLQAdmin,
    LiveCardController,
    LiveCardLedger,
    build_card_payload,
)
from btc_edge.discord_transport import TransportResult

CHANNEL = "1579416062250844234"
CHANNELS = {"live_calls": CHANNEL, "pnl_scorecards": "999", "alerts": "888"}


class FakeSender:
    """Records every post and returns a successful TransportResult."""

    def __init__(self, *, ok: bool = True, message_id: str = "m1") -> None:
        self.posts: list[dict] = []
        self.ok = ok
        self.message_id = message_id
        self.n = 0

    async def __call__(self, **kwargs) -> TransportResult:
        self.posts.append(kwargs)
        self.n += 1
        if not self.ok:
            return TransportResult(ok=False, status=500, reason="http_500")
        return TransportResult(ok=True, status=200, message_id=f"{self.message_id}{self.n}")


@pytest.fixture()
def ledger(tmp_path) -> LiveCardLedger:
    return LiveCardLedger(str(tmp_path / "cards.db"))


# --------------------------------------------------------------------------- #
# Payload rendering
# --------------------------------------------------------------------------- #
def test_build_card_payload_is_a_single_themed_embed():
    ev = build_event(EventKind.SIGNAL, text="LONG BTC", subject="BTC-15M")
    assert ev is not None
    payload = build_card_payload(ev)
    assert payload["content"] == ""
    assert len(payload["embeds"]) == 1
    embed = payload["embeds"][0]
    assert embed["title"] == ev.title
    assert "The Black Pearl" in embed["footer"]["text"]


# --------------------------------------------------------------------------- #
# Live card: post once, edit thereafter
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_first_event_posts_a_new_card(ledger):
    send = FakeSender()
    ctl = LiveCardController(send=send, ledger=ledger, channels=CHANNELS)
    ev = build_event(EventKind.SIGNAL, text="BARBOSSA CALL YES", subject="BTC-15M")
    out = await ctl.apply(ev)
    assert out.action == "posted" and out.ok and out.message_id
    assert out.state == LifecycleState.OPEN.value
    assert len(send.posts) == 1


@pytest.mark.asyncio
async def test_identical_retry_is_a_noop_duplicate(ledger):
    send = FakeSender()
    ctl = LiveCardController(send=send, ledger=ledger, channels=CHANNELS)
    ev = build_event(EventKind.SIGNAL, text="BARBOSSA CALL YES", subject="BTC-15M")
    await ctl.apply(ev)
    again = await ctl.apply(ev)
    assert again.action == "duplicate" and again.ok
    assert len(send.posts) == 1  # no second HTTP call — the retry cost nothing


@pytest.mark.asyncio
async def test_content_change_edits_the_card_in_place(ledger):
    calls: list[tuple] = []

    async def edit(message_id, payload, *, channel_id="", webhook_url=""):
        calls.append((message_id, payload["embeds"][0]["description"]))
        return 200, {}, ""

    send = FakeSender()
    ctl = LiveCardController(send=send, ledger=ledger, channels=CHANNELS, edit_fn=edit)

    open_ev = build_event(EventKind.POSITION_OPENED, text="entry 60c", subject="BTC-15M")
    first = await ctl.apply(open_ev)
    assert first.action == "posted"

    upd_ev = build_event(EventKind.POSITION_UPDATED, text="bid 66c", subject="BTC-15M")
    second = await ctl.apply(upd_ev)
    assert second.action == "edited"
    assert second.message_id == first.message_id      # same card, updated
    assert second.state == LifecycleState.UPDATED.value
    assert len(send.posts) == 1                        # never posted a duplicate
    assert calls and calls[0][1] == "bid 66c"


@pytest.mark.asyncio
async def test_terminal_card_refuses_further_edits(ledger):
    async def edit(*_a, **_k):
        return 200, {}, ""

    send = FakeSender()
    ctl = LiveCardController(send=send, ledger=ledger, channels=CHANNELS, edit_fn=edit)

    settled = build_event(EventKind.SETTLEMENT, text="WIN +$10", subject="BTC-15M", state="settled")
    first = await ctl.apply(settled)
    assert first.action == "posted"

    late = build_event(EventKind.POSITION_UPDATED, text="bid 70c", subject="BTC-15M")
    out = await ctl.apply(late)
    assert out.action == "skipped" and out.reason.startswith("illegal_transition")
    assert len(send.posts) == 1


@pytest.mark.asyncio
async def test_edit_failure_falls_back_to_a_fresh_post(ledger):
    async def edit(*_a, **_k):
        return 500, {}, "nope"

    send = FakeSender()
    ctl = LiveCardController(send=send, ledger=ledger, channels=CHANNELS, edit_fn=edit)
    await ctl.apply(build_event(EventKind.SIGNAL, text="a", subject="S"))
    out = await ctl.apply(build_event(EventKind.SIGNAL, text="b", subject="S"))
    assert out.action == "posted" and len(send.posts) == 2


@pytest.mark.asyncio
async def test_send_failure_is_reported_not_raised(ledger):
    send = FakeSender(ok=False)
    ctl = LiveCardController(send=send, ledger=ledger, channels=CHANNELS)
    out = await ctl.apply(build_event(EventKind.SIGNAL, text="x", subject="S"))
    assert out.action == "failed" and not out.ok
    assert out.reason == "http_500"


@pytest.mark.asyncio
async def test_event_with_no_route_is_skipped(ledger):
    from btc_edge.discord_events import DeskEvent

    send = FakeSender()
    ctl = LiveCardController(send=send, ledger=ledger, channels=CHANNELS)
    # A SERVICE-kind event resolves to no route and must never reach Discord.
    out = await ctl.apply(DeskEvent(kind=EventKind.SERVICE, description="noise"))
    assert out.action == "skipped" and out.reason == "no_route"
    assert send.posts == []


def test_service_noise_never_builds_an_event():
    """The service filter runs before the controller ever sees the message."""
    assert build_event(EventKind.ALERT, text="Alice joined the group") is None
    assert build_event(EventKind.ALERT, text="STORM WARNING: degraded") is not None


# --------------------------------------------------------------------------- #
# Pin reconciliation
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_pin_is_applied_once_on_post(ledger):
    pinned: list[tuple] = []

    async def pin_fn(channel_id, message_id):
        pinned.append((channel_id, message_id))
        return True

    send = FakeSender()
    ctl = LiveCardController(send=send, ledger=ledger, channels=CHANNELS, pin_fn=pin_fn)
    ev = build_event(EventKind.SIGNAL, text="primary call", subject="BTC-15M")
    out = await ctl.apply(ev, pin=True)
    assert out.pinned is True
    assert len(pinned) == 1 and pinned[0][0] == CHANNEL
    assert ledger.counts()["pinned"] == 1


@pytest.mark.asyncio
async def test_pin_respects_cap(ledger):
    async def pin_fn(channel_id, message_id):
        raise AssertionError("pin must not be attempted when the cap is 0")

    send = FakeSender()
    ctl = LiveCardController(send=send, ledger=ledger, channels=CHANNELS, pin_fn=pin_fn,
                             pin_cap=0)
    out = await ctl.apply(build_event(EventKind.SIGNAL, text="x", subject="S"), pin=True)
    assert out.action == "posted" and out.pinned is False


@pytest.mark.asyncio
async def test_pin_failure_does_not_mark_pinned(ledger):
    async def pin_fn(channel_id, message_id):
        return False

    send = FakeSender()
    ctl = LiveCardController(send=send, ledger=ledger, channels=CHANNELS, pin_fn=pin_fn)
    out = await ctl.apply(build_event(EventKind.SIGNAL, text="x", subject="S"), pin=True)
    assert out.pinned is False and ledger.counts()["pinned"] == 0


@pytest.mark.asyncio
async def test_edited_card_preserves_pinned_flag(ledger):
    async def edit(*_a, **_k):
        return 200, {}, ""

    async def pin_fn(channel_id, message_id):
        return True

    send = FakeSender()
    ctl = LiveCardController(send=send, ledger=ledger, channels=CHANNELS,
                             edit_fn=edit, pin_fn=pin_fn)
    await ctl.apply(build_event(EventKind.SIGNAL, text="a", subject="S"), pin=True)
    out = await ctl.apply(build_event(EventKind.POSITION_UPDATED, text="b", subject="S"))
    assert out.action == "edited" and out.pinned is True


# --------------------------------------------------------------------------- #
# DLQ admin
# --------------------------------------------------------------------------- #
def _dlq(tmp_path) -> DeadLetterStore:
    store = DeadLetterStore(str(tmp_path / "dlq.db"))
    store.add(tg_chat_id=-100, tg_message_id=1, key="live_calls",
              url="https://discord.com/api/webhooks/1/supersecret", text="missed call A",
              reason="http_500")
    store.add(tg_chat_id=-100, tg_message_id=2, key="alerts",
              url="https://discord.com/api/webhooks/1/supersecret", text="missed call B",
              reason="queue_full")
    return store


def test_dlq_inspect_redacts_webhook_tokens(tmp_path):
    store = _dlq(tmp_path)
    admin = DLQAdmin(store, audit_path=str(tmp_path / "audit.log"))
    report = admin.inspect()
    assert report["total"] == 2
    assert report["stats"]["by_reason"]["http_500"] == 1
    for row in report["pending"]:
        assert "supersecret" not in row["url"]
    store.close()


@pytest.mark.asyncio
async def test_dlq_replay_dry_run_sends_nothing(tmp_path):
    store = _dlq(tmp_path)
    admin = DLQAdmin(store, audit_path=str(tmp_path / "audit.log"))
    calls = []

    async def sender(url, payload):
        calls.append(url)
        return 200, {}, "{}"

    out = await admin.replay(dry_run=True, sender=sender)
    assert out["dry_run"] is True and out["would_replay"] == 2
    assert calls == [] and store.count() == 2
    store.close()


@pytest.mark.asyncio
async def test_dlq_replay_without_confirm_is_refused(tmp_path):
    store = _dlq(tmp_path)
    admin = DLQAdmin(store, audit_path=str(tmp_path / "audit.log"))

    async def sender(url, payload):
        raise AssertionError("must not send without confirmation")

    out = await admin.replay(dry_run=False, confirm=False, sender=sender)
    assert out["ok"] is False and out["reason"] == "confirm_required"
    assert store.count() == 2
    store.close()


@pytest.mark.asyncio
async def test_dlq_replay_with_confirm_drains_queue(tmp_path):
    store = _dlq(tmp_path)
    admin = DLQAdmin(store, audit_path=str(tmp_path / "audit.log"))
    calls = []

    async def sender(url, payload):
        calls.append(url)
        return 200, {}, '{"id": "1"}'

    out = await admin.replay(dry_run=False, confirm=True, sender=sender)
    assert out["ok"] is True and out["sent"] == 2 and out["remaining"] == 0
    assert len(calls) == 2
    store.close()


@pytest.mark.asyncio
async def test_dlq_replay_keeps_row_on_failure(tmp_path):
    store = _dlq(tmp_path)
    admin = DLQAdmin(store, audit_path=str(tmp_path / "audit.log"))

    async def sender(url, payload):
        return 500, {}, "down"

    out = await admin.replay(dry_run=False, confirm=True, sender=sender)
    assert out["failed"] == 2 and store.count() == 2
    assert store.stats()["max_attempts"] == 1
    store.close()


def test_dlq_purge_is_dry_run_by_default(tmp_path):
    store = _dlq(tmp_path)
    admin = DLQAdmin(store, audit_path=str(tmp_path / "audit.log"))
    out = admin.purge()
    assert out["dry_run"] is True and out["would_purge"] == 2
    assert store.count() == 2
    store.close()


def test_dlq_purge_requires_confirm(tmp_path):
    store = _dlq(tmp_path)
    admin = DLQAdmin(store, audit_path=str(tmp_path / "audit.log"))
    out = admin.purge(dry_run=False, confirm=False)
    assert out["ok"] is False and out["reason"] == "confirm_required"
    assert store.count() == 2
    store.close()


def test_dlq_purge_with_confirm_removes_rows(tmp_path):
    store = _dlq(tmp_path)
    audit = tmp_path / "audit.log"
    admin = DLQAdmin(store, audit_path=str(audit))
    out = admin.purge(dry_run=False, confirm=True)
    assert out["ok"] is True and out["removed"] == 2 and store.count() == 0
    assert admin.audit_tail()  # every action stays auditable
    store.close()


def test_dlq_purge_by_max_attempts(tmp_path):
    store = _dlq(tmp_path)
    row_id = store.pending()[0][0]
    store.mark_attempt(row_id, ok=False)
    admin = DLQAdmin(store, audit_path=str(tmp_path / "audit.log"))
    out = admin.purge(dry_run=False, confirm=True, max_attempts=1)
    assert out["removed"] == 1 and store.count() == 1
    store.close()


def test_dlq_store_stats_and_purge_api(tmp_path):
    store = _dlq(tmp_path)
    assert store.stats()["total"] == 2
    assert set(store.stats()["by_reason"]) == {"http_500", "queue_full"}
    rows = store.rows()
    assert len(rows) == 2 and rows[0]["reason"]
    assert store.purge(ids=[rows[0]["id"]]) == 1
    assert store.count() == 1
    assert store.purge() == 1  # ids=None clears the queue
    assert store.count() == 0
    assert store.purge(ids=[]) == 0  # empty list is a no-op, not a full purge
    store.close()




