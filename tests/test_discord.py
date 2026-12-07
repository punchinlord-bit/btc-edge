"""Discord integration tests: account linking, webhook publisher queue, sizing."""

from __future__ import annotations

import time

import pytest

from btc_edge.discord_links import LINK_CODE_TTL_SEC, DiscordLinkStore, reset_link_store
from btc_edge.discord_publisher import (
    COLOR_GOLD,
    DiscordPublisher,
    build_embed,
    load_webhooks,
    webhook_payload,
)


# --- discord_links ----------------------------------------------------------
def test_link_code_generation_and_binding(tmp_path):
    store = DiscordLinkStore(tmp_path / "links.db")
    code = store.create_link("d1")
    assert len(code) == 6 and code.isdigit()
    assert store.verify("000000", 111) is None  # wrong code
    assert store.verify(code, 111) == "d1"
    assert store.is_verified("d1")
    assert store.verify(code, 222) is None  # replay-guard (code cleared)
    store.close()


def test_link_code_expiry(tmp_path):
    store = DiscordLinkStore(tmp_path / "links.db")
    code = store.create_link("d1")
    store._now_fn = lambda: time.time() + LINK_CODE_TTL_SEC + 10
    assert store.verify(code, 111) is None
    store.close()


def test_link_code_reissue_overwrites(tmp_path):
    store = DiscordLinkStore(tmp_path / "links.db")
    c1 = store.create_link("d1")
    c2 = store.create_link("d1")
    assert store.verify(c1, 111) is None  # old code invalidated
    assert store.verify(c2, 111) == "d1"
    store.close()


# --- discord_publisher ------------------------------------------------------
def test_build_embed_truncates_and_colors():
    e = build_embed(title="t" * 500, description="d", color=COLOR_GOLD,
                    fields=[{"name": "x", "value": "v" * 2000}])
    assert len(e["title"]) <= 256
    assert e["color"] == COLOR_GOLD
    assert len(e["fields"][0]["value"]) <= 1024


def test_load_webhooks_reads_env(monkeypatch):
    monkeypatch.setenv("DISCORD_WEBHOOK_PUBLIC_BTC", "https://x")
    w = load_webhooks()
    assert w["DISCORD_WEBHOOK_PUBLIC_BTC"] == "https://x"


def test_publish_nowait_false_when_unconfigured():
    pub = DiscordPublisher(webhooks={})
    assert pub.publish_nowait("DISCORD_WEBHOOK_PUBLIC_BTC", webhook_payload([])) is False


@pytest.mark.asyncio
async def test_publisher_never_retries_400():
    calls: list[int] = []

    async def send(url, payload):
        calls.append(1)
        return 400, {}, "{}"

    pub = DiscordPublisher(webhooks={"K": "https://x"}, send=send)
    await pub.start()
    pub.publish_nowait("K", webhook_payload([]))
    await pub._queue.join()
    await pub.stop()
    assert len(calls) == 1  # 400 is NOT retried (Cloudflare-ban guard)


@pytest.mark.asyncio
async def test_publisher_retries_429_once():
    calls: list[int] = []
    state = {"throttled": True}

    async def send(url, payload):
        calls.append(1)
        if state["throttled"]:
            state["throttled"] = False
            return 429, {"retry-after": "0.01"}, "{}"
        return 204, {}, ""

    pub = DiscordPublisher(webhooks={"K": "https://x"}, send=send)
    await pub.start()
    pub.publish_nowait("K", webhook_payload([]))
    await pub._queue.join()
    await pub.stop()
    assert len(calls) == 2  # 429 -> retried once -> 204


# --- wallet sizing validation ----------------------------------------------
def test_wallet_sizing_bounds(tmp_path):
    from btc_edge.kings_picks.wallet_store import (
        MAX_BASE_UNIT_PCT,
        MIN_BASE_UNIT_PCT,
        WalletConfigStore,
    )

    store = WalletConfigStore(tmp_path / "wallet.db")
    cfg = store.get_or_create("TEST", defaults={"base_unit_pct": 0.5})
    assert MIN_BASE_UNIT_PCT <= cfg.base_unit_pct <= MAX_BASE_UNIT_PCT
    # set_bot_enabled pause/resume round-trips
    assert store.set_bot_enabled("TEST", False).bot_enabled is False
    assert store.set_bot_enabled("TEST", True).bot_enabled is True
    store.close()


# --- telegram /link handler routing ----------------------------------------
@pytest.mark.asyncio
async def test_telegram_link_command_binds(tmp_path, monkeypatch):
    from btc_edge.kings_picks import personal_dm_console as console

    monkeypatch.setattr("btc_edge.discord_links.DEFAULT_DISCORD_LINK_DB", str(tmp_path / "links.db"))
    reset_link_store()

    from btc_edge.discord_links import get_link_store

    code = get_link_store().create_link("discord-1")

    sent: list[tuple[str, str]] = []

    async def fake_send(chat_id, text, **kwargs):
        sent.append((str(chat_id), text))

    monkeypatch.setattr(console, "send_message", fake_send)

    ok = await console.handle_command(f"/link {code}", user_id=111, chat_id=111)
    assert ok is True
    assert any("linked" in t.lower() for _c, t in sent)
    reset_link_store()


def test_blueprint_is_valid_json():
    import json
    from pathlib import Path

    bp = json.loads(Path("discord_blueprint.json").read_text(encoding="utf-8"))
    assert bp["guild_id"] == "1579198784179536097"
    # Provisioned guild: 4 roles, 4 re-theme categories, 5 ledger/call webhooks.
    assert len(bp["roles"]) == 4
    role_names = " ".join(r["name"] for r in bp["roles"])
    for expected in ("Captain", "Quartermaster", "Crew", "Deckhand"):
        assert expected in role_names
    assert len(bp["categories"]) == 4
    # Every declared webhook key resolves to a DISCORD_WEBHOOK_<KEY> env name.
    webhooks = sorted(
        ch["webhook"]
        for cat in bp["categories"]
        for ch in cat.get("channels", [])
        if ch.get("webhook")
    )
    assert webhooks == [
        "alerts",
        "announcements",
        "daily_ledger",
        "live_calls",
        "pnl_scorecards",
    ]
    for key in webhooks:
        assert f"DISCORD_WEBHOOK_{key.upper()}"
