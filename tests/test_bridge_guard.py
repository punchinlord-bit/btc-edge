"""Fail-closed ingress guard for the whale bridge."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from btc_edge import bridge_guard as bg
from btc_edge.bridge_guard import BridgeGuard, GuardConfig

GUILD = "1561726909103079455"
CHAN = "1561735559616012338"

CALL_BRIDGE = ("@Knight\n Down, 15-minute market: closes 12:30am EST, Conviction: BRONZE, Open on Kalshi,"
               "+$176-250,Potential profit on $1,000\nEntry: 80-85¢\nMarket: KXBTC15M-26DEC120030-30")
CALL_MARKDOWN = "<@&1561735203934969937>\n# ⬇️ Down\n## ⏱️ 15-minute market · closes 6pm EST\n### [↗ Open on Kalshi]"
CALL_NO_PING = "Up, 15-minute market · closes 1:15pm EST, Open on Kalshi,+$250-333,Potential profit on $1,000"
CALL_HOURLY = "No · $65,600, Hourly market · closes 2pm EST, Open on Kalshi"
CALL_STRUCT = "Market `KXBTCD-26NOV0821-T75099.99`\nHourly market ABOVE 75099.99\nEntry 80-82c"
EXIT_CARD = "@Knight\nPartly closed ·  UP · BTC 15-Minute,\nExit: 65-70¢\nEntry: 30-35¢\nClosed: 10:43 PM"
EXIT_FULL = "@Knight\nClosed ·  DOWN · BTC 15-Minute,\nExit: 65-70¢\nEntry: 75-80¢"
RESULT_CARD = "WIN +$220.16\n ABOVE $65,700 · BTC Hourly\nEntry\n70-75¢\nExit\nSettled 100¢"


def guard(**cfg: Any) -> BridgeGuard:
    return BridgeGuard(GuardConfig(**cfg), alert_url="", log_path=None)


def msg(content: str, **over: Any) -> dict[str, Any]:
    m = {"message_id": "1581000000000000000", "guild_id": GUILD, "channel_id": CHAN,
         "author": "TheKing", "content": content, "embeds": []}
    m.update(over)
    return m


# --------------------------------------------------------------------------- admits real whale cards
@pytest.mark.parametrize("text,kind", [
    (CALL_BRIDGE, "call"), (CALL_MARKDOWN, "call"), (CALL_NO_PING, "call"), (CALL_HOURLY, "call"),
    (CALL_STRUCT, "call"), (EXIT_CARD, "exit"), (EXIT_FULL, "exit"), (RESULT_CARD, "result"),
])
def test_real_whale_cards_are_admitted(text: str, kind: str) -> None:
    v = guard().check(msg(text))
    assert v.admit and v.kind == kind


def test_card_in_embed_is_admitted() -> None:
    m = msg("", embeds=[{"title": "Down", "description": "15-minute market · closes 6pm EST"}])
    assert guard().check(m).admit


# --------------------------------------------------------------------------- guild / channel
def test_dm_without_guild_is_rejected_and_alerts() -> None:
    v = guard().check(msg(CALL_BRIDGE, guild_id=None))
    assert not v.admit and v.reason == "dm_or_group_dm" and v.alert


def test_wrong_guild_is_rejected() -> None:
    v = guard().check(msg(CALL_BRIDGE, guild_id="123"))
    assert not v.admit and v.reason.startswith("wrong_guild")


@pytest.mark.parametrize("chan", ["999", "", None])
def test_non_allowlisted_or_missing_channel_is_rejected(chan: Any) -> None:
    v = guard().check(msg(CALL_BRIDGE, channel_id=chan))
    assert not v.admit and v.reason.startswith("wrong_channel")


def test_second_allowlisted_channel_is_admitted() -> None:
    assert guard().check(msg(CALL_BRIDGE, channel_id="1561735555895656494")).admit


def test_rest_message_uses_assumed_guild() -> None:
    m = msg(CALL_BRIDGE)
    del m["guild_id"]
    assert not guard().check(m).admit
    assert guard().check(m, assumed_guild_id=GUILD).admit


# --------------------------------------------------------------------------- mentions
@pytest.mark.parametrize("extra", ["<@123456789>", "<@!123456789>", "kyod1209", "@kai", "@SomeUser"])
def test_user_mentions_on_a_card_are_rejected_and_alert(extra: str) -> None:
    v = guard().check(msg(CALL_BRIDGE + "\n" + extra))
    assert not v.admit and v.reason == "user_mention" and v.alert


def test_mentions_list_is_rejected() -> None:
    v = guard().check(msg(CALL_BRIDGE, mentions=[{"id": "42"}]))
    assert not v.admit and v.reason == "user_mention"


def test_knight_role_ping_is_not_a_user_mention() -> None:
    assert bg.user_mentions(CALL_BRIDGE, {}) == []
    assert bg.user_mentions(CALL_MARKDOWN, {}) == []


def test_kai_handle_needs_word_boundary() -> None:
    assert bg.user_mentions("@kaiden here", {}) == ["@kaiden"]  # a user mention, not the protected one
    assert "protected:kai" in bg.user_mentions("ping @kai", {})


def test_chatter_mention_is_dropped_without_alert() -> None:
    v = guard().check(msg("@Bonapartee im at $280 how long would it take to grow to $1000?"))
    assert not v.admit and v.reason == "user_mention" and not v.alert


# --------------------------------------------------------------------------- structure
@pytest.mark.parametrize("text", [
    "Cash out??", "So fk close", "do i cash out and get my $1 back",
    "Oof started down, sold lost 17, got on up, lost $20 selling.",
    "haha i had the up on the 15 min at 64,464 and it landed right", "lol", "",
])
def test_chatter_is_not_a_whale_card(text: str) -> None:
    v = guard().check(msg(text))
    assert not v.admit and v.reason == "not_a_whale_card" and not v.alert


# --------------------------------------------------------------------------- authors / apps
def test_unallowlisted_bot_or_webhook_is_rejected() -> None:
    v = guard().check(msg(CALL_BRIDGE, author={"id": "7", "username": "spam", "bot": True}))
    assert not v.admit and v.reason == "app_not_allowlisted" and v.alert
    v = guard().check(msg(CALL_BRIDGE, author={"id": "7", "username": "hook"}, webhook_id="55"))
    assert not v.admit and v.reason == "app_not_allowlisted"


def test_allowlisted_app_is_admitted() -> None:
    m = msg(CALL_BRIDGE, author={"id": "7", "username": "dune", "bot": True}, application_id="99")
    assert guard(allowed_app_ids=frozenset({"99"})).check(m).admit


def test_author_allowlist_is_log_only_unless_enforced() -> None:
    cfg = {"allowed_authors": frozenset({"theking"})}
    v = guard(**cfg).check(msg(CALL_BRIDGE, author="unknown"))
    assert v.admit and v.notes == ["author_unverified:unknown"]
    v = guard(**cfg, enforce_authors=True).check(msg(CALL_BRIDGE, author="unknown"))
    assert not v.admit and v.reason == "author_not_allowlisted"
    assert guard(**cfg, enforce_authors=True).check(msg(CALL_BRIDGE, author="TheKing")).admit


def test_env_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_GUARD_AUTHORS", "TheKing, Dune")
    monkeypatch.setenv("BRIDGE_GUARD_ENFORCE_AUTHORS", "1")
    cfg = GuardConfig.from_env(guild_id=int(GUILD), channel_ids=[int(CHAN)])
    assert cfg.allowed_authors == {"theking", "dune"} and cfg.enforce_authors
    assert cfg.guild_id == GUILD and cfg.channel_ids == {CHAN}


# --------------------------------------------------------------------------- fail closed + logging + alerts
def test_internal_error_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("x")

    monkeypatch.setattr(bg, "card_kind", boom)
    v = guard().check(msg(CALL_BRIDGE))
    assert not v.admit and v.reason == "guard_error:RuntimeError"


def test_drops_are_logged_to_file(tmp_path: Path) -> None:
    log = tmp_path / "bridge_guard.log"
    g = BridgeGuard(GuardConfig(), alert_url="", log_path=log)
    g.check(msg("Cash out??"))
    for h in bg.logger.handlers:
        h.flush()
    assert "reason=not_a_whale_card" in log.read_text(encoding="utf-8")
    for h in list(bg.logger.handlers):
        if getattr(h, "baseFilename", "") == str(log.resolve()):
            bg.logger.removeHandler(h)
            h.close()


def test_probe_alert_is_posted_once_per_minute(monkeypatch: pytest.MonkeyPatch) -> None:
    posted: list[str] = []

    async def fake_post(self: BridgeGuard, text: str) -> None:
        posted.append(text)

    monkeypatch.setattr(BridgeGuard, "_post", fake_post)

    async def run() -> None:
        g = BridgeGuard(GuardConfig(), alert_url="https://discord.test/hook", log_path=None)
        g.check(msg(CALL_BRIDGE, guild_id=None))
        g.check(msg(CALL_BRIDGE, guild_id=None))  # rate-limited
        g.check(msg(CALL_BRIDGE + " <@1>"))       # different reason -> alerts
        await asyncio.sleep(0)

    asyncio.run(run())
    assert len(posted) == 2
    assert "dm_or_group_dm" in posted[0] and "user_mention" in posted[1]


def test_no_alert_without_event_loop_or_url() -> None:
    g = BridgeGuard(GuardConfig(), alert_url="https://discord.test/hook", log_path=None)
    assert not g.check(msg(CALL_BRIDGE, guild_id=None)).admit  # sync caller: logged, no crash


# --------------------------------------------------------------------------- listener integration
def test_listener_http_ingress_rejects_chatter_before_parsing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from btc_edge.kings_picks.audit import WhaleAlphaLogger
    from btc_edge.kings_picks.discord_listener import DiscordKingsListener
    from btc_edge.kings_picks.state import KingsPicksConfig, set_kings_config

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DISCORD_WEBHOOK_ADMIN_TELEMETRY", raising=False)
    cfg = KingsPicksConfig(path=tmp_path / "cfg.json")
    cfg.data.update(active=False, sound_enabled=False)
    set_kings_config(cfg)

    async def _send(*_a: Any, **_k: Any) -> None:
        return None

    listener = DiscordKingsListener(cfg, executor=None, logger=WhaleAlphaLogger(tmp_path / "a.db"), grader=None,
                                    send_telegram=_send, kalshi_client=None, get_spot=lambda: 95000.0,
                                    active_flag=None, port=0, listener_start_epoch=0.0,
                                    last_seen_path=tmp_path / "ls.json")
    handled: list[dict[str, Any]] = []

    async def _capture(m: dict[str, Any]) -> None:
        handled.append(m)

    monkeypatch.setattr(listener, "_dedup_handle", _capture)

    class Req:
        def __init__(self, body: dict[str, Any]) -> None:
            self.body = body

        async def json(self) -> dict[str, Any]:
            return self.body

    async def post(body: dict[str, Any]) -> dict[str, Any]:
        resp = await listener._http_handle_signal(Req(body))  # type: ignore[arg-type]
        await asyncio.sleep(0)
        return json.loads(resp.body)

    from btc_edge.kings_picks.discord_listener import make_snowflake

    async def run() -> None:
        assert (await post(msg("Cash out??", message_id=make_snowflake())))["status"] == "rejected"
        assert (await post(msg(CALL_BRIDGE, message_id=make_snowflake(), guild_id=None)))["status"] == "rejected"
        assert (await post(msg(EXIT_CARD, message_id=make_snowflake())))["status"] == "ok"

    asyncio.run(run())
    assert len(handled) == 1 and handled[0]["content"] == EXIT_CARD
