"""Tests for the @anchor15 collectors + Pirate Newsroom formatter."""

from __future__ import annotations

import time

import pytest

from btc_edge.anchor15.collectors.rss_adapter import parse_feed_xml, strip_html, tag_topics
from btc_edge.anchor15.collectors.youtube_adapter import parse_youtube_xml
from btc_edge.anchor15.digests import AnchorDigestStore, Digest, ingest_digest
from btc_edge.anchor15.pirate_newsroom import (
    format_news_broadcast,
    format_quarterdeck_dispatch,
)

RSS20 = """<?xml version="1.0"?>
<rss version="2.0"><channel><title>CoinDesk</title>
<item>
  <title>Bitcoin ETF Approved by SEC</title>
  <link>https://example.com/a1</link>
  <guid>a1</guid>
  <pubDate>Wed, 02 Dec 2026 12:00:00 GMT</pubDate>
  <description><![CDATA[<p>The SEC approved the <b>ETF</b> &amp; markets surged.</p>]]></description>
</item>
<item>
  <title>Missing Timestamp Item</title>
  <link>https://example.com/missing-ts</link>
  <guid>missing-ts</guid>
</item>
</channel></rss>"""

ATOM = """<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<entry>
  <title>Fed Raises Rates</title>
  <link href="https://example.com/fed1"/>
  <id>fed1</id>
  <updated>2026-12-02T12:00:00Z</updated>
  <summary>FOMC hikes <b>rates</b>.</summary>
</entry>
</feed>"""


def test_strip_html_and_entities():
    assert strip_html("<p>Hello <b>World</b> &amp; Co</p>") == "Hello World & Co"


def test_tag_topics():
    assert "ETF" in tag_topics("Bitcoin ETF approved", "")
    assert "REGULATION" in tag_topics("SEC sues", "")
    assert "MACRO" in tag_topics("Fed raises rates", "")


def test_parse_rss20_and_missing_ts():
    items = parse_feed_xml(RSS20, "CoinDesk")
    assert len(items) == 1  # the missing-timestamp item is dropped
    d = items[0]
    assert d.title == "Bitcoin ETF Approved by SEC"
    assert d.url == "https://example.com/a1"
    assert "ETF" in d.topics and "REGULATION" in d.topics
    assert d.source_ts > 0


def test_parse_atom():
    items = parse_feed_xml(ATOM, "Federal Reserve")
    assert len(items) == 1
    assert items[0].kind == "news"
    assert "MACRO" in items[0].topics


def test_ingest_digest_backfill_and_dedup(tmp_path):
    store = AnchorDigestStore(path=tmp_path / "d.db")
    now = time.time()
    # fresh -> new
    d = Digest(source_id="s1", kind="article", title="T", source_ts=now, topics=("ETF",))
    assert ingest_digest(d, max_age_s=3600, store=store, now=now)["reason"] == "new"
    # duplicate -> duplicate
    assert ingest_digest(d, max_age_s=3600, store=store, now=now)["reason"] == "duplicate"
    # backfill guard: an old item (older than max_age) -> stale
    old = Digest(source_id="s2", kind="news", title="O", source_ts=now - 7200)
    assert ingest_digest(old, max_age_s=3600, store=store, now=now)["reason"] == "stale"


# --- YouTube ----------------------------------------------------------------
YT = """<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:yt="http://www.youtube.com/xml/schemas/2015"
      xmlns:media="http://search.yahoo.com/mrss/">
<entry>
  <title>Bitcoin Breakout Analysis</title>
  <yt:videoId>abc123</yt:videoId>
  <link rel="alternate" href="https://www.youtube.com/watch?v=abc123"/>
  <published>2026-12-02T12:00:00+00:00</published>
  <media:group><media:description>BTC breakout and market structure.</media:description></media:group>
</entry>
<entry>
  <title>Some Short</title>
  <yt:videoId>short1</yt:videoId>
  <link rel="alternate" href="https://www.youtube.com/shorts/short1"/>
  <published>2026-12-02T12:00:00+00:00</published>
</entry>
</feed>"""


def test_parse_youtube_and_shorts_filter():
    items = parse_youtube_xml(YT, "ChannelA")
    assert len(items) == 1  # the /shorts/ entry is filtered out
    assert items[0].kind == "youtube"
    assert items[0].url == "https://www.youtube.com/watch?v=abc123"


# --- Pirate Newsroom --------------------------------------------------------
def test_newsroom_escapes_html():
    d = Digest("a", "article", "Bitcoin <ETF> & Halving", "https://x",
               time.time() - 30, "SEC ok", ("ETF",), "HIGH", "SEC")
    msg = format_news_broadcast([d], edition=1)[0]
    assert "&lt;ETF&gt;" in msg
    assert "CANNONBALL BREAKING" in msg  # HIGH urgency -> breaking section


def test_newsroom_splits_long_messages():
    # 120 items with long titles -> multiple messages, each <= 3900 chars.
    digests = [
        Digest(f"d{i}", "article", f"Headline number {i} with a very long title " + "x" * 80,
               f"https://example.com/{i}", time.time() - i, "takeaway " * 5,
               ("MACRO",), "NORMAL", "CoinDesk")
        for i in range(120)
    ]
    msgs = format_news_broadcast(digests, edition=1)
    assert len(msgs) > 1
    assert all(len(m) <= 3900 for m in msgs)


def test_quarterdeck_dispatch_escapes_and_badge():
    pulse = {
        "spot": 60000.0, "implied_prob": 0.55, "book_imbalance": 0.1, "rollover": False,
        "distance_usd": 100.0, "distance_pct": 0.17,
        "context": {"floor_strike": 59900.0},
    }
    msg = format_quarterdeck_dispatch(ticker="KXBTC15M<X>", pulse=pulse, model_p_up=0.60, net_edge=0.03)
    assert "KXBTC15M&lt;X&gt;" in msg
    assert "QUARTERDECK" in msg


# --- Kalshi quadratic taker fee --------------------------------------------
def test_kalshi_quadratic_fee():
    from btc_edge.anchor15.edge import kalshi_taker_fee, net_edge_after_fees

    assert kalshi_taker_fee(0.50) == 0.02  # max ~1.75c -> 2c rounded up
    assert kalshi_taker_fee(0.10) == 0.01  # 0.63c -> 1c
    assert kalshi_taker_fee(0.90) == 0.01
    assert kalshi_taker_fee(0.0) == 0.0
    assert kalshi_taker_fee(1.0) == 0.0
    # the 50c midpoint pays MORE fee than the cheap extremes (true post-fee edge)
    assert kalshi_taker_fee(0.50) > kalshi_taker_fee(0.10)
    assert net_edge_after_fees(0.65, 0.55) > 0.0
    assert net_edge_after_fees(0.51, 0.55) < 0.0


# --- X adapter (backoff) ----------------------------------------------------
def test_next_backoff_exponential():
    from btc_edge.anchor15.collectors.base import next_backoff

    assert next_backoff(0) == 5.0
    assert next_backoff(1) == 10.0
    assert next_backoff(3) == 40.0
    assert next_backoff(20) == 600.0  # capped


class _FakeResp:
    def __init__(self, status_code=200, headers=None, text="", json_data=None):
        self.status_code = status_code
        self.headers = headers or {}
        self.text = text
        self._json = json_data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise Exception(f"HTTP {self.status_code}")

    def json(self):
        return self._json or {}


class _FakeClient:
    def __init__(self, response):
        self._response = response
        self.requests = []

    async def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        return self._response

    async def aclose(self):
        pass


def test_x_official_429_backoff(monkeypatch, tmp_path):
    import asyncio

    from btc_edge.anchor15.collectors import x_adapter
    from btc_edge.anchor15.collectors.base import CollectorHealthStore

    monkeypatch.setenv("ANCHOR15_X_MODE", "official_v2")
    monkeypatch.setenv("X_BEARER_TOKEN", "tok")
    monkeypatch.setenv("ANCHOR15_X_HANDLES", "someone")
    health = CollectorHealthStore(path=tmp_path / "h.db")
    client = _FakeClient(_FakeResp(429, {"x-rate-limit-reset": str(int(time.time()) + 120)}))
    items = asyncio.run(x_adapter._collect_official(client, asyncio.Semaphore(8), health))
    assert items == []
    assert health.backoff_until("x:official") > time.time()


def test_x_rss_bridge_disabled_without_endpoints(monkeypatch):
    import asyncio

    from btc_edge.anchor15.collectors import x_adapter

    monkeypatch.delenv("ANCHOR15_X_ENDPOINTS", raising=False)
    monkeypatch.setenv("ANCHOR15_X_MODE", "rss_bridge")
    assert asyncio.run(x_adapter.collect_x(_FakeClient(_FakeResp(200)), asyncio.Semaphore(8), None)) == []


# --- End-to-end daemon (--once --dry-run) -----------------------------------
def test_daemon_once_dry_run_persists(monkeypatch, tmp_path):
    import asyncio

    from btc_edge.anchor15 import collector_daemon as cd
    from btc_edge.anchor15.collectors.base import CollectorHealthStore

    pulse = {
        "spot": 60000.0, "implied_prob": 0.55, "book_imbalance": 0.1, "rollover": False,
        "distance_usd": 100.0, "distance_pct": 0.17,
        "context": {"floor_strike": 59900.0, "ticker": "KXBTC15M"},
        "net_edge": 0.02,
    }

    async def fake_pulse(client):
        return pulse

    async def fake_x(client, semaphore, health):
        return []

    monkeypatch.setattr(cd, "collect_market_pulse", fake_pulse)
    monkeypatch.setattr(cd, "collect_x", fake_x)
    # point the digest store + health at tmp
    monkeypatch.setenv("ANCHOR15_DIGEST_DB", str(tmp_path / "digests.db"))
    monkeypatch.setenv("ANCHOR15_HEALTH_DB", str(tmp_path / "health.db"))

    # A fake client that returns empty RSS/YouTube feeds (zero network leaks).
    client = _FakeClient(_FakeResp(200, text="<rss><channel></channel></rss>"))
    result = asyncio.run(
        cd.run_once(client, asyncio.Semaphore(8), CollectorHealthStore(path=tmp_path / "h.db"), dry_run=True)
    )
    assert result["digests"] == 0  # empty feed -> nothing to ingest
    assert "pulse" in result

