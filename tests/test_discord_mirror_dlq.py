"""Tests for the Discord mirror's durable dead-letter queue (Step 4)."""

from __future__ import annotations

import pytest

from btc_edge.discord_mirror import DeadLetterStore, DiscordMirror, MirroredMessageStore


def test_dead_letter_store_roundtrip(tmp_path):
    s = DeadLetterStore(str(tmp_path / "dlq.db"))
    assert s.count() == 0
    s.add(tg_chat_id=-100123, tg_message_id=5, key="live_calls",
          url="https://discord.com/api/webhooks/1/tok", text="STORM WARNING", reason="http_500")
    assert s.count() == 1
    row = s.pending()[0]
    assert row[1] == "-100123" and row[5] == "STORM WARNING" and row[6] == 0
    s.mark_attempt(row[0], ok=False)
    assert s.pending()[0][6] == 1
    s.mark_attempt(row[0], ok=True)
    assert s.count() == 0
    s.close()


@pytest.mark.asyncio
async def test_retry_dead_letters_drains(tmp_path):
    calls: list[str] = []

    async def fake_send(url, data, files=None):
        calls.append(url)
        return 200, {}, '{"id": "999"}'

    class _WH:
        def configured(self):
            return True

        def url_for(self, key):
            return "https://x/y"

    dlq = DeadLetterStore(str(tmp_path / "dlq2.db"))
    dlq.add(tg_chat_id=-100, tg_message_id=7, key="live_calls",
            url="https://x/y", text="missed pick", reason="queue_full")
    mirror = DiscordMirror(
        webhooks=_WH(),
        store=MirroredMessageStore(str(tmp_path / "mirror.db")),
        routing={"-100": "live_calls"},
        dlq=dlq,
        send=fake_send,
    )
    sent = await mirror.retry_dead_letters()
    assert sent == 1 and calls == ["https://x/y"]
    assert dlq.count() == 0
    dlq.close()


@pytest.mark.asyncio
async def test_enqueue_full_goes_to_dead_letter(tmp_path):
    """A full queue must persist to the DLQ instead of dropping the message."""
    dlq = DeadLetterStore(str(tmp_path / "dlq3.db"))

    class _WH:
        def configured(self):
            return True

        def url_for(self, key):
            return "https://x/y"

    mirror = DiscordMirror(
        webhooks=_WH(),
        store=MirroredMessageStore(str(tmp_path / "mirror3.db")),
        routing={"-100": "live_calls"},
        dlq=dlq,
        queue_size=1,
    )
    assert mirror.enqueue(-100, 1, "first") is True   # fills the single slot
    assert mirror.enqueue(-100, 2, "second") is False  # queue full -> DLQ
    assert dlq.count() == 1
    assert dlq.pending()[0][5] == "second"
    dlq.close()


def test_mirror_read_media_skips_missing_and_oversize(tmp_path, monkeypatch):
    from btc_edge import discord_mirror as dm

    monkeypatch.setattr(dm, "UPLOAD_MEDIA", True)
    monkeypatch.setattr(dm, "MEDIA_MAX_BYTES", 4)
    assert dm.DiscordMirror._read_media(str(tmp_path / "nope.png")) is None
    ok = tmp_path / "ok.png"
    ok.write_bytes(b"abc")
    assert dm.DiscordMirror._read_media(str(ok)) == b"abc"
    big = tmp_path / "big.png"
    big.write_bytes(b"abcdef")
    assert dm.DiscordMirror._read_media(str(big)) is None


def test_desk_agent_mirror_hook_calls_enqueue():
    """The live Telegram poller feeds the Discord mirror via _mirror_telegram()."""
    from btc_edge.ml.ollama_telegram_agent import AutonomousDeskAgent

    class FakeMirror:
        def __init__(self):
            self.calls = []

        def enqueue(self, chat_id, msg_id, text):
            self.calls.append((chat_id, msg_id, text))

    stub = type("Stub", (), {})()
    stub._mirror = FakeMirror()
    msg = {"chat": {"id": -1004487238478}, "message_id": 42}
    AutonomousDeskAgent._mirror_telegram(stub, msg, "BARBOSSA CALL")
    assert stub._mirror.calls == [("-1004487238478", 42, "BARBOSSA CALL")]

    # No mirror yet -> no-op, must never raise.
    stub2 = type("Stub2", (), {})()
    stub2._mirror = None
    AutonomousDeskAgent._mirror_telegram(stub2, msg, "x")


def test_transport_stats_exposes_runtime_telemetry(tmp_path):
    """transport_stats() must surface breaker, retry/fallback counters and DLQ depth."""

    class _WH:
        def configured(self):
            return True

        def url_for(self, key):
            return "https://x/y"

    store = MirroredMessageStore(str(tmp_path / "m.db"))
    dlq = DeadLetterStore(str(tmp_path / "d.db"))
    mirror = DiscordMirror(
        webhooks=_WH(),
        store=store,
        routing={"-100": "live_calls"},
        dlq=dlq,
        channels={"live_calls": "123"},
    )
    stats = mirror.transport_stats()

    assert stats["dlq_pending"] == 0
    assert stats["mirrored_records"] == 0
    assert stats["breaker_trips"] == 0
    assert stats["breaker_open"] == []
    assert stats["webhooks_configured"] is True
    assert stats["service_filter"] is True
    assert stats["service_skipped"] == 0
    assert stats["routes"] == 1

    counters = stats["counters"]
    assert counters["sends"] == 0
    assert "bot_fallbacks" in counters
    assert "retries_429" in counters

    store.close()
    dlq.close()


def test_transport_stats_never_raises_on_closed_store(tmp_path):
    """Telemetry must degrade gracefully, never blow up a health endpoint."""

    class _WH:
        def configured(self):
            return True

        def url_for(self, key):
            return "https://x/y"

    store = MirroredMessageStore(str(tmp_path / "m2.db"))
    dlq = DeadLetterStore(str(tmp_path / "d2.db"))
    mirror = DiscordMirror(webhooks=_WH(), store=store, routing={}, dlq=dlq, channels={})
    store.close()
    dlq.close()
    stats = mirror.transport_stats()
    assert stats["mirrored_records"] == -1
    assert stats["dlq_pending"] == -1
