"""discord_streams + discord_cards: delivery log, sanitization, retries, edits, cards."""

from __future__ import annotations

import asyncio
import json

import pytest

from btc_edge import discord_streams as ds
from btc_edge.discord_cards import (
    ScoreFacts,
    kraken_call_embed,
    kraken_score_facts,
    score_facts_from_grade_card,
    scorecard_embed,
    ticker_close_label,
    whale_call_embed,
)
from btc_edge.discord_transport import DiscordTransport

WH = "https://discord.com/api/webhooks/111/tok"
ADMIN = "https://discord.com/api/webhooks/999/adm"


def _bindings():
    return {
        "live_calls": {"url": WH, "channel_id": "1579416062250844234", "webhook_id": "111"},
        "kraken_live": {"url": WH, "channel_id": "1579834875865858188", "webhook_id": "111"},
        "pnl_scorecards": {"url": WH, "channel_id": "1579416099714367569", "webhook_id": "111"},
        "admin_telemetry": {"url": ADMIN, "channel_id": "", "webhook_id": "999"},
    }


class FakeDiscord:
    def __init__(self, script=None):
        self.calls: list[tuple[str, str, dict]] = []
        self.script = list(script or [])
        self.n = 0

    async def __call__(self, method, url, payload):
        self.calls.append((method, url, payload))
        if self.script:
            status, headers = self.script.pop(0)
        else:
            status, headers = 200, {}
        self.n += 1
        return status, headers, json.dumps({"id": f"m{self.n}", "channel_id": "x"})


async def _nosleep(_s):
    return None


def _pub(tmp_path, fake):
    log = ds.DeliveryLog(str(tmp_path / "d.db"))
    transport = DiscordTransport(bot_token="", send=lambda u, d, f=None: fake("POST", u, d),
                                 sleep=_nosleep, max_attempts=3)
    return ds.StreamPublisher(log=log, bindings=_bindings(), transport=transport,
                              request=fake, sleep=_nosleep), log


def test_sanitize_limits_and_mentions():
    big = {"title": "t" * 400, "description": "@everyone " + "d" * 5000,
           "fields": [{"name": "n" * 300, "value": "v" * 2000} for _ in range(30)],
           "url": "javascript:alert(1)"}
    out = ds.sanitize_payload({"content": "x" * 2500, "embeds": [big]})
    e = out["embeds"][0]
    assert len(out["content"]) <= 2000
    assert len(e["title"]) <= 256 and len(e["fields"]) <= 25
    assert all(len(f["value"]) <= 1024 for f in e["fields"])
    total = len(e["title"]) + sum(len(f["name"]) + len(f["value"]) for f in e["fields"]) + len(e.get("description", ""))
    assert total <= 6000
    assert "url" not in e
    assert out["allowed_mentions"] == {"parse": []}
    assert "@everyone" not in e.get("description", "")


def test_publish_delivers_once_and_marks_sent(tmp_path):
    fake = FakeDiscord()

    async def run():
        pub, log = _pub(tmp_path, fake)
        emb = whale_call_embed(ticker="KXBTC15M-26DEC080045-45", side="no", max_entry=0.65)
        assert pub.publish("live_calls", "whale:1", emb)
        assert not pub.publish("live_calls", "whale:1", emb)  # identical -> dup
        await pub.drain(5)
        row = log.get("live_calls", "whale:1")
        await pub.stop()
        return row

    row = asyncio.run(run())
    assert row["status"] == "sent" and row["discord_message_id"] == "m1"
    posts = [c for c in fake.calls if c[0] == "POST"]
    assert len(posts) == 1 and "wait=true" in posts[0][1]


def test_429_then_success(tmp_path):
    fake = FakeDiscord(script=[(429, {"retry-after": "0.01"}), (200, {})])

    async def run():
        pub, log = _pub(tmp_path, fake)
        pub.publish("pnl_scorecards", "whale:A|yes", {"title": "x"})
        await pub.drain(5)
        r = log.get("pnl_scorecards", "whale:A|yes")
        await pub.stop()
        return r

    assert asyncio.run(run())["status"] == "sent"


def test_exhausted_goes_dead_and_alerts_admin(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "MAX_DELIVERY_ATTEMPTS", 2)
    fake = FakeDiscord(script=[(400, {})] * 10)

    async def run():
        pub, log = _pub(tmp_path, fake)
        pub.publish("kraken_live", "kraken_entry:9", {"title": "x"})
        await pub.drain(5)
        await pub._deliver("kraken_live", "kraken_entry:9")  # second attempt -> dead
        r = log.get("kraken_live", "kraken_entry:9")
        await pub.stop()
        return r

    row = asyncio.run(run())
    assert row["status"] == "dead"
    assert any(u == ADMIN for _m, u, _p in fake.calls)


def test_changed_content_edits_in_place(tmp_path):
    fake = FakeDiscord()

    async def run():
        pub, log = _pub(tmp_path, fake)
        pub.publish("live_calls", "whale:2", {"title": "v1"})
        await pub.drain(5)
        pub.publish("live_calls", "whale:2", {"title": "v2"})
        await pub.drain(5)
        r = log.get("live_calls", "whale:2")
        await pub.stop()
        return r

    row = asyncio.run(run())
    assert row["status"] == "sent"
    methods = [m for m, _u, _p in fake.calls]
    assert methods.count("POST") == 1 and methods.count("PATCH") == 1
    patch_url = next(u for m, u, _p in fake.calls if m == "PATCH")
    assert patch_url.endswith("/messages/m1")


def test_publish_without_loop_stays_pending(tmp_path):
    log = ds.DeliveryLog(str(tmp_path / "d.db"))
    pub = ds.StreamPublisher(log=log, bindings=_bindings(), request=FakeDiscord())
    assert pub.publish("live_calls", "whale:3", {"title": "x"})
    assert log.get("live_calls", "whale:3")["status"] == "pending"
    assert [k for _s, k, _p in log.due()] == ["whale:3"]


def test_ticker_close_label():
    assert ticker_close_label("KXBTC15M-26DEC080045-45") == "Dec 8 · 12:45 AM ET"
    assert ticker_close_label("KXBTCD-26DEC0808-T47699.99") == "Dec 8 · 8:00 AM ET"
    assert ticker_close_label("garbage") == ""


def test_whale_call_card_has_links_and_facts():
    e = whale_call_embed(ticker="KXBTC15M-26DEC080045-45", side="no", max_entry=0.65,
                         conviction="bronze", spot=47206.49)
    assert "NO" in e["title"] and e["url"].startswith("https://kalshi.com/markets/")
    vals = " ".join(f["value"] for f in e["fields"])
    assert "KXBTC15M-26DEC080045-45" in vals and "BRONZE" in vals and "Live series" in vals
    assert "65¢" in e["description"]


def test_kraken_card_is_labelled_theoretical():
    e = kraken_call_embed(ticker="KXBTC15M-26DEC120030-30", side="no", entry_cents=68,
                          tier="🥶 LOW EARNING", theo_wager=325, theo_contracts=477)
    sizing = next(f["value"] for f in e["fields"] if "sizing" in f["name"].lower())
    assert "$325" in sizing and "theoretical" in sizing


CARD = """🏁 WAGER GRADED: [✅ WIN]
📊 Market: KXBTC15M-26DEC080145-45 (YES @ 64¢ → $1.00)
⏱️ Close Type: Settled at Expiry ($1.00)

💰 SHIP CREW P&L BREAKDOWN:
• 👑 ADMIN: +$5.44 (+51.5%) | 16x | Bal:$29.77
• 🤝 PARTNER: Skipped (0x) | Bal:$0.00
• 🦈 QUACK97: +$7.14 (+51.5%) | 21x | Bal:$—
📈 Crew Total Net: +$12.58"""


def test_grade_card_parse_drops_wallet_details():
    f = score_facts_from_grade_card(card=CARD, ticker="KXBTC15M-26DEC080145-45",
                                    close_type="settled", net_pnl_cents=1258, graded_at=1796711115)
    assert f.side == "yes" and f.entry_cents == 64 and f.contracts == 37
    assert f.exit_label == "Settled 100¢" and f.verdict == "WIN"
    assert f.roi_pct == pytest.approx(51.5, abs=0.5)
    e = scorecard_embed(f)
    blob = json.dumps(e, ensure_ascii=False)
    assert e["title"].startswith("✅ WIN · +$12.58")
    assert "ADMIN" not in blob and "QUACK97" not in blob and "Bal:" not in blob


def test_kraken_scorecard_marks_theo():
    f = kraken_score_facts({"ticker": "KXBTCD-26DEC1200-T47599.99", "side": "yes", "theo_pnl": -581.93,
                            "entry_cents": 55, "theo_contracts": 1000, "status": "SETTLED",
                            "closed_at": 1797051730})
    e = scorecard_embed(f)
    assert e["title"] == "❌ LOSS · -$581.93 (theo)" and "Kraken" in e["author"]["name"]
    assert isinstance(f, ScoreFacts) and f.ledger == "kraken"


def test_early_exit_card_reads_cents_not_dollars():
    card = ("🏁 WAGER GRADED: [❌ LOSS]\n📊 Market: KXBTC15M-26DEC081800-00 (YES @ 64¢ → 20¢)\n"
            "• 👑 ADMIN: -$20.64 (-72.7%) | 43x | Bal:$163.50")
    f = score_facts_from_grade_card(card=card, ticker="KXBTC15M-26DEC081800-00",
                                    close_type="early_exit", net_pnl_cents=-2064, graded_at=None)
    assert f.exit_label == "Sold 20¢" and f.verdict == "LOSS"
