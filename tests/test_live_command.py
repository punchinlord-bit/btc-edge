"""Tests for the group-safe Kraken ``/live`` button builder."""

from __future__ import annotations

from btc_edge.kings_picks.personal_dm_console import kraken_live_button


def _btn(markup: dict) -> dict:
    return markup["inline_keyboard"][0][0]


def test_private_chat_uses_web_app(monkeypatch):
    monkeypatch.delenv("KRAKEN_DIRECT_LINK_URL", raising=False)
    monkeypatch.setenv("KRAKEN_MINI_APP_URL", "https://example.com/kraken/")
    btn = _btn(kraken_live_button("private"))
    assert "web_app" in btn
    assert "url" not in btn
    assert btn["web_app"]["url"] == "https://example.com/kraken/"


def test_group_chat_uses_url_button(monkeypatch):
    monkeypatch.setenv("KRAKEN_DIRECT_LINK_URL", "https://t.me/mybot/kraken")
    monkeypatch.setenv("KRAKEN_MINI_APP_URL", "https://example.com/kraken/")
    for chat_type in ("group", "supergroup", "channel"):
        btn = _btn(kraken_live_button(chat_type))
        assert "web_app" not in btn, chat_type
        assert "url" in btn, chat_type
        assert btn["url"] == "https://t.me/mybot/kraken", chat_type


def test_group_chat_falls_back_to_mini_app(monkeypatch):
    monkeypatch.delenv("KRAKEN_DIRECT_LINK_URL", raising=False)
    monkeypatch.setenv("KRAKEN_MINI_APP_URL", "https://example.com/kraken/")
    for chat_type in ("group", "supergroup", "channel"):
        btn = _btn(kraken_live_button(chat_type))
        assert "web_app" not in btn, chat_type
        assert btn["url"] == "https://example.com/kraken/", chat_type


def test_default_chat_type_is_private(monkeypatch):
    monkeypatch.delenv("KRAKEN_DIRECT_LINK_URL", raising=False)
    monkeypatch.setenv("KRAKEN_MINI_APP_URL", "https://example.com/kraken/")
    btn = _btn(kraken_live_button())
    assert "web_app" in btn
