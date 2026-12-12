"""The Pirate Wire: age gate, clustering, caps, scoring threshold, embed limits, DeepSeek failure."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import pytest

from btc_edge import pirate_wire as pw

NOW = 1_797_100_000.0


def item(title: str, url: str, *, age_h: float = 1.0, source: str = "The Block", authority: int = 4,
         snippet: str = "", on_topic: bool = False) -> pw.Item:
    return pw.Item(id="", title=title, url=url, source=source, published=NOW - age_h * 3600,
                   snippet=snippet, authority=authority, on_topic_feed=on_topic)


@pytest.fixture()
def store(tmp_path) -> pw.WireStore:
    return pw.WireStore(tmp_path / "wire.db")


class FakeEditor:
    def __init__(self, scores: dict[str, int] | None = None, fail: Exception | None = None,
                 default: int = 8, category: str = "btc") -> None:
        self.scores, self.fail, self.default, self.category = scores or {}, fail, default, category
        self.usage = {"calls": 0}

    def score(self, items: list[pw.Item]) -> dict[str, dict[str, Any]]:
        if self.fail:
            raise self.fail
        out = {}
        for i in items:
            s = self.scores.get(i.title, self.default)
            if s >= 6:
                out[i.id] = {"score": s, "category": self.category, "impact": "high", "dup_of": None}
        return out

    def write(self, items: list[pw.Item]) -> dict[str, dict[str, str]]:
        return {i.id: {"id": i.id, "headline": i.title,
                       "brief_2_sentences": "Desk summary one. Desk summary two.",
                       "deck_angle_1_line": "Worth watching for volatility around the hourly contracts."}
                for i in items}


class FakeHook:
    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []

    def post(self, embed: dict[str, Any]) -> str:
        self.posts.append(embed)
        return str(1000 + len(self.posts))


def go(store, items, editor=None, hook=None, **kw):
    return pw.run(store=store, editor=editor or FakeEditor(), hook=hook, items=items, sleep=lambda _s: None,
                  now=kw.pop("now", NOW), **kw)


# --------------------------------------------------------------------------- 24h age gate
def test_items_older_than_24h_are_dropped(store):
    fresh = item("Bitcoin ETF inflows hit record", "https://a.com/1", age_h=23.9)
    old = item("Bitcoin ETF inflows slow", "https://a.com/2", age_h=24.1)
    future = item("Bitcoin futures open interest jumps", "https://a.com/3", age_h=-2)
    out, stats = pw.gate([fresh, old, future], store, NOW)
    assert [i.url for i in out] == ["https://a.com/1"] and stats["too_old"] == 2


# --------------------------------------------------------------------------- dedup
def test_canonical_url_strips_tracking():
    a = pw.canonical_url("https://www.TheBlock.co/post/1/?utm_source=x&id=5#frag")
    assert a == pw.canonical_url("https://theblock.co/post/1?id=5")


def test_same_url_across_feeds_counts_once(store):
    a = item("Bitcoin ETF inflows hit record", "https://a.com/1?utm_source=rss")
    b = item("Bitcoin ETF inflows hit record", "https://www.a.com/1/")
    out, stats = pw.gate([a, b], store, NOW)
    assert len(out) == 1 and stats["already_posted"] == 1


def test_four_outlets_one_story_cluster_to_one_card(store):
    titles = [("Coinbase suffers outage as Bitcoin volatility spikes", "Reuters", 5),
              ("Coinbase outage hits traders during Bitcoin volatility spike", "CoinDesk", 4),
              ("Bitcoin volatility spike: Coinbase suffers outage", "Decrypt", 3),
              ("Traders hit as Coinbase outage strikes during Bitcoin spike", "Cointelegraph", 3)]
    items = [item(t, f"https://x.com/{n}", source=s, authority=a) for n, (t, s, a) in enumerate(titles)]
    out, _ = pw.gate(items, store, NOW)
    reps, merged, _ = pw.cluster(out)
    assert len(reps) == 1 and merged == 3 and reps[0].source == "Reuters"


def test_story_posted_in_last_72h_is_not_reposted(store):
    out, _ = pw.gate([item("Coinbase suffers outage during Bitcoin spike", "https://new.com/1")], store, NOW)
    reps, _, repeats = pw.cluster(out, ["Coinbase suffers outage as Bitcoin spikes"])
    assert reps == [] and repeats == 1


def test_llm_dup_of_drops_weaker_copy():
    a, b = item("Story A Bitcoin", "https://a.com"), item("Story B Bitcoin", "https://b.com")
    a.id, b.id = "a", "b"
    scores = {"a": {"score": 8, "dup_of": None}, "b": {"score": 8, "dup_of": "a"}}
    assert [i.id for i in pw.select([a, b], scores, min_score=7, limit=5)] == ["a"]


# --------------------------------------------------------------------------- noise + threshold
def test_altcoin_seo_and_off_topic_noise_is_gated(store):
    items = [item("Solana memecoin surges 300%", "https://n.com/1"),
             item("COIN Stock Quote Price and Forecast", "https://n.com/2"),
             item("Celebrity buys a yacht", "https://n.com/3"),
             item("Bitcoin and Solana ETFs see inflows", "https://n.com/4")]
    out, stats = pw.gate(items, store, NOW)
    assert [i.url for i in out] == ["https://n.com/4"] and stats["noise"] == 2 and stats["off_topic"] == 1


def test_scores_below_7_are_rejected(store):
    items = [item("Bitcoin ETF flows flat", "https://a.com/1"), item("Kalshi adds new BTC contract", "https://a.com/2"),
             item("Fed minutes due Wednesday", "https://a.com/3")]
    ed = FakeEditor(scores={"Bitcoin ETF flows flat": 6, "Kalshi adds new BTC contract": 8, "Fed minutes due Wednesday": 3})
    hook = FakeHook()
    r = go(store, items, ed, hook)
    assert [p["title"] for p in hook.posts] == ["Kalshi adds new BTC contract"] and r["passed_threshold"] == 1


# --------------------------------------------------------------------------- caps
_STORIES = ["{p} ETF inflows top weekly record", "{p} miners sell reserves into rally",
            "Kalshi lists {p} weekend range contracts", "Coinbase pauses withdrawals for {p} upgrade",
            "Fed minutes jolt {p} futures basis", "CPI surprise sends {p} volatility higher",
            "Treasury yields climb as {p} funding flips", "SEC delays {p} options decision"]


def _many(n: int, prefix: str = "Bitcoin") -> list[pw.Item]:
    """n distinct on-topic stories (the clusterer must not merge them)."""
    return [item(_STORIES[i].format(p=prefix), f"https://m.com/{prefix}{i}") for i in range(n)]


def test_hard_cap_of_five_per_24h(store):
    hook = FakeHook()
    go(store, _many(8), hook=hook, max_posts=4)
    assert len(hook.posts) == 4
    r = go(store, _many(8)[4:], hook=hook, max_posts=4, force=True, now=NOW + 60)
    assert len(hook.posts) == 5 and r["cap_remaining"] == 1
    r = go(store, [item("Kalshi settlement rule change for crypto", "https://k.com/9")], hook=hook, max_posts=4, force=True, now=NOW + 120)
    assert len(hook.posts) == 5 and r["skipped"] == "daily_cap_reached"


def test_brief_runs_once_per_day_and_rerun_posts_nothing(store):
    hook = FakeHook()
    go(store, _many(3), hook=hook, max_posts=3)
    r = go(store, _many(6)[3:], hook=hook, max_posts=3, now=NOW + 30)
    assert len(hook.posts) == 3 and r["skipped"] == "brief_already_posted_today"


def test_breaking_needs_9_and_posts_one(store):
    items = _many(3)
    ed = FakeEditor(scores={items[0].title: 9, items[1].title: 10, items[2].title: 8})
    hook = FakeHook()
    go(store, items, ed, hook, mode="breaking")
    assert len(hook.posts) == 1 and hook.posts[0]["title"] == items[1].title


# --------------------------------------------------------------------------- DeepSeek failure
def test_deepseek_timeout_posts_nothing(store):
    hook = FakeHook()
    r = go(store, _many(3), FakeEditor(fail=httpx.ReadTimeout("slow")), hook)
    assert hook.posts == [] and r["skipped"] == "deepseek_error:ReadTimeout"


def test_real_editor_timeout_raises_for_graceful_skip(store):
    def handler(req):
        raise httpx.ReadTimeout("slow", request=req)

    ed = pw.Editor("k", client=httpx.Client(transport=httpx.MockTransport(handler)))
    hook = FakeHook()
    r = go(store, _many(2), ed, hook)
    assert hook.posts == [] and r["skipped"].startswith("deepseek_error")


def test_editor_sends_strict_json_non_thinking_request():
    seen = {}

    def handler(req):
        seen.update(json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(
            {"scores": [{"id": "x", "score": 8, "category": "kalshi", "impact": "high", "dup_of": None}]})}}]})

    ed = pw.Editor("k", client=httpx.Client(transport=httpx.MockTransport(handler)))
    it = item("Kalshi BTC", "https://k.com")
    it.id = "x"
    assert ed.score([it])["x"]["category"] == "kalshi"
    assert seen["model"] == "deepseek-flash" and seen["thinking"] == {"type": "disabled"}
    assert seen["response_format"] == {"type": "json_object"}


# --------------------------------------------------------------------------- card validation + embed
def test_card_rejects_invented_numbers_and_copied_text():
    it = item("Bitcoin ETFs see $809M inflows", "https://a.com", snippet="Spot bitcoin ETFs saw net inflows of "
              "$809 million on Friday led by BlackRock as institutions returned to the market after a week")
    sc = {"score": 8, "category": "btc", "impact": "high"}
    ok = pw.build_card(it, sc, {"headline": "Spot BTC ETFs take in $809M", "brief_2_sentences":
                                "US spot bitcoin funds added $809M on Friday. BlackRock led the day.",
                                "deck_angle_1_line": "Steady inflows can support dips in hourly contracts."})
    assert ok is not None
    assert pw.build_card(it, sc, {"headline": "x", "brief_2_sentences": "Funds added $2.1B. Big day.",
                                  "deck_angle_1_line": "y"}) is None
    copied = ("Spot bitcoin ETFs saw net inflows of $809 million on Friday led by BlackRock as institutions "
              "returned. Big day.")
    assert pw.build_card(it, sc, {"headline": "x", "brief_2_sentences": copied, "deck_angle_1_line": "y"}) is None


def test_embed_layout_and_limits():
    card = {"headline": "H" * 300, "category": "kalshi", "impact": "high", "score": 9,
            "brief_2_sentences": "One. Two.", "deck_angle_1_line": "Angle.", "source_name": "Kalshi News",
            "url": "https://news.kalshi.com/x", "published_at": NOW}
    e = pw.card_embed(card)
    assert len(e["title"]) == 256 and e["url"] == card["url"] and e["color"] == 0xD4AF37
    assert [f["name"] for f in e["fields"]] == ["Category", "Impact", "Source"] and all(f["inline"] for f in e["fields"])
    assert "**The Brief**" in e["description"] and "**Deck Angle**" in e["description"]
    assert e["footer"]["text"] == pw.FOOTER and pw.embed_ok(e)
    assert {pw.card_embed(dict(card, category=c))["color"] for c in ("kalshi", "coinbase", "btc", "macro")} == {
        0xD4AF37, 0x06B6D4, 0xF59E0B, 0xEF4444}


def test_webhook_disables_mentions():
    seen = {}

    def handler(req):
        seen.update(json.loads(req.content))
        return httpx.Response(200, json={"id": "1"})

    pw.Webhook("https://discord.test/h", httpx.Client(transport=httpx.MockTransport(handler))).post({"title": "t"})
    assert seen["allowed_mentions"] == {"parse": []}


def test_google_news_title_split():
    assert pw.split_google_title("Kalshi wins ruling - Reuters") == ("Kalshi wins ruling", "Reuters")


def test_daily_cap_counts_rolling_24h(store):
    hook = FakeHook()
    go(store, _many(4), hook=hook, max_posts=4)
    assert pw.remaining_cap(store, NOW + 3600) == 1
    assert pw.remaining_cap(store, NOW + 86401) == 5
