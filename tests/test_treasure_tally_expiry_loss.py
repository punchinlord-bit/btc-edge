"""Regression: a $0.00 expiry LOSS must post to BOTH the main channel and the
Treasure Tally (topic /758).

Root cause: ``_post_treasure_tally`` was gated behind ``broadcast_blocked()``,
whose fail-closed ``ALLOW_LIVE_TELEGRAM`` flag is unset in production, while the
main channel posts via the listener's ``active_flag.active``. Result: every tally
entry was silently skipped ("broadcast blocked (live_telegram_disabled)"). The fix
gates the tally on test-env + synthetic-ticker only, matching the main channel.
"""

from __future__ import annotations

import asyncio

import pytest

from btc_edge.kings_picks import wager_grader as wg


class _FakeLedger:
    def __init__(self, rows):
        self._rows = rows
        self.settled = []

    def open_entries(self):
        return list(self._rows)

    def settle(self, **kwargs):
        self.settled.append(kwargs)
        return True


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


class _FakeAsyncClient:
    """Records the httpx POST and returns ok=True."""

    posts: list[dict] = []

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None, **kw):
        self.posts.append({"url": url, "json": json})
        return _FakeResponse({"ok": True})


def test_expiry_loss_posts_to_main_channel_and_treasure_tally(tmp_path, monkeypatch):
    # Simulate production: not a pytest run, not a synthetic ticker, token present.
    monkeypatch.setattr("btc_edge.test_env.is_test_env", lambda: False)
    monkeypatch.setattr("btc_edge.test_env.is_synthetic_ticker", lambda t: False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setattr(wg, "tenant_account_labels", lambda: ())

    sent: list[tuple[str, str | None]] = []

    async def fake_send(card, markup=None, channel_type=None):
        sent.append((card, channel_type))
        return {"ok": True}

    import httpx

    _FakeAsyncClient.posts = []
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    ledger = _FakeLedger([
        {
            "account_key": "ADMIN",
            "ticker": "KXBTC15M-26DEC031130-30",
            "side": "yes",
            "contracts": 100,
            "entry_price_cents": 69,
            "call_id": "call-admin",
        }
    ])
    grader = wg.WagerGrader(
        ledger=ledger,
        store=wg.WagerGradeStore(tmp_path / "grades.db"),
        send=fake_send,
    )

    # Market settles "no" while we hold "yes" @ 69c -> $0.00 payout -> LOSS.
    result = asyncio.run(
        grader.grade_and_announce_wager(
            ticker="KXBTC15M-26DEC031130-30",
            side="yes",
            close_type=wg.CLOSE_SETTLED,
            market_result="no",
            entry_price_cents=69,
        )
    )

    # 1) Main channel fired (group + admin DM).
    channels = {ch for _, ch in sent}
    assert "knights_group" in channels, f"group not sent; channels={channels}"
    assert "admin_dm" in channels, f"admin DM not sent; channels={channels}"

    # 2) Treasure Tally fired (httpx POST to topic /758 with a LOSS entry).
    assert _FakeAsyncClient.posts, "treasure tally did not post"
    payload = _FakeAsyncClient.posts[0]["json"]
    assert payload["message_thread_id"] == wg.TREASURE_TALLY_THREAD_ID
    assert "THE TREASURE TALLY" in payload["text"]
    assert "LOSS" in payload["text"]
    assert "Settled 0" in payload["text"]  # the $0.00 expiry-loss close label

    # Sanity: the main-channel card also carries the LOSS verdict.
    group_card = next(ch for ch in sent if ch[1] == "knights_group")[0]
    assert "WAGER GRADED" in group_card and "LOSS" in group_card
