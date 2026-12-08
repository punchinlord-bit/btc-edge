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
