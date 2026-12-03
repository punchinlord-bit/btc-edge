"""Crypto, macro & breaking-news RSS/Atom collector (stdlib parsing only).

Parses RSS 2.0 and Atom using ``xml.etree.ElementTree`` + ``email.utils``, strips
HTML/entities to clean summary text, derives a stable SHA-256 ``source_id``, and
tags each item with topic/urgency keywords. Items with a missing/unparseable
``source_ts`` are dropped (never defaulted to now).
"""

from __future__ import annotations

import asyncio
import hashlib
import html as html_lib
import logging
import os
import re
import time
from email.utils import parsedate_to_datetime
from typing import Any
from xml.etree import ElementTree as ET

from btc_edge.anchor15.collectors.base import (
    CollectorHealthStore,
    is_backed_off,
    make_http_client,
    next_backoff,
    normalize_source_ts,
)
from btc_edge.anchor15.digests import Digest

logger = logging.getLogger(__name__)

DEFAULT_RSS_FEEDS: tuple[tuple[str, str], ...] = (
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    ("Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml"),
    ("SEC", "https://www.sec.gov/news/pressreleases.rss"),
    ("Bitcoin Magazine", "https://bitcoinmagazine.com/.rss/full/"),
)

_TOPIC_KEYWORDS: dict[str, tuple[str, ...]] = {
    "MACRO": ("fed", "federal reserve", "rate", "inflation", "cpi", "treasury", "yield", "gdp"),
    "ETF": ("etf", "bitwise", "blackrock", "fidelity", "vaneck", "sec approval"),
    "REGULATION": ("sec", "cftc", "regulation", "regulatory", "lawsuit", "enforcement", "congress"),
    "WHALE": ("whale", "accumulat", "microstrategy", "treasury reserve", "institutional"),
    "EXCHANGE": ("exchange", "binance", "coinbase", "kraken", "hack", "listing", "delisting"),
    "MINING": ("mining", "hashrate", "miner", "halving", "difficulty"),
}

_URGENT_KEYWORDS: tuple[str, ...] = (
    "breaking", "emergency", "halt", "suspends", "freeze", "hack", "lawsuit",
    "enforcement", "approves", "rejects", "raises rates", "cuts rates",
)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ENTITY_RE = re.compile(r"&[a-zA-Z#0-9]+;")
_NS_RE = re.compile(r'\sxmlns="[^"]*"')


def strip_namespaces(xml_text: str) -> str:
    """Strip the DEFAULT XML namespace (keep prefixed ``yt:``/``media:``)."""
    return _NS_RE.sub("", xml_text or "")


def strip_html(text: Any) -> str:
    raw = str(text or "")
    raw = _HTML_TAG_RE.sub(" ", raw)  # drop <...> markup
    raw = html_lib.unescape(raw)      # &amp; -> &, &lt; -> <, &gt; -> >
    return " ".join(raw.split())


def tag_topics(title: str, summary: str) -> tuple[str, ...]:
    text = f"{title} {summary}".lower()
    return tuple(tag for tag, kws in _TOPIC_KEYWORDS.items() if any(k in text for k in kws))


def tag_urgency(title: str, summary: str) -> str:
    text = f"{title} {summary}".lower()
    return "HIGH" if any(k in text for k in _URGENT_KEYWORDS) else "NORMAL"


def _item_link(item: ET.Element) -> str:
    link = (item.findtext("link") or "").strip()
    if link:
        return link
    for el in item.findall("link"):
        href = el.get("href")
        if href:
            return href.strip()
    return ""


def _item_guid(item: ET.Element, link: str) -> str:
    return (item.findtext("guid") or item.findtext("id") or link or "").strip()


def parse_date(raw: str) -> float | None:
    """Parse RFC 2822 or ISO-8601 into a validated epoch (``None`` on failure)."""
    text = (raw or "").strip()
    if not text:
        return None
    # RFC 2822 (RSS pubDate)
    try:
        return normalize_source_ts(parsedate_to_datetime(text).timestamp())
    except (TypeError, ValueError):
        pass
    # ISO 8601 (Atom updated / YouTube published)
    try:
        from datetime import datetime as _dt

        return normalize_source_ts(_dt.fromisoformat(text.replace("Z", "+00:00")).timestamp())
    except (TypeError, ValueError):
        pass
    return None


def _item_ts(item: ET.Element) -> float | None:
    for tag in ("pubDate", "published", "updated", "dc:date", "date"):
        raw = (item.findtext(tag) or "").strip()
        if not raw:
            continue
        ts = parse_date(raw)
        if ts is not None:
            return ts
    return None


def _iter_items(root: ET.Element) -> list[ET.Element]:
    """Return RSS ``<item>`` or Atom ``<entry>`` elements (namespace-agnostic)."""
    return [
        el for el in root.iter()
        if el.tag == "item" or el.tag == "entry" or el.tag.endswith("}entry")
    ]


def parse_feed_xml(xml_text: str, source_name: str) -> list[Digest]:
    """Parse RSS 2.0 / Atom XML into ``Digest`` items (missing ts dropped)."""
    try:
        root = ET.fromstring(strip_namespaces(xml_text))
    except ET.ParseError as exc:
        logger.warning("rss: %s XML parse failed: %s", source_name, exc)
        return []
    items = _iter_items(root)
    digests: list[Digest] = []
    for item in items:
        title = strip_html(item.findtext("title"))
        link = _item_link(item)
        if not title or not link:
            continue
        source_ts = _item_ts(item)
        if source_ts is None:
            continue
        summary = strip_html(item.findtext("description") or item.findtext("summary") or "")[:500]
        guid = _item_guid(item, link)
        source_id = "rss:" + hashlib.sha256(f"{source_name}|{guid}".encode("utf-8")).hexdigest()[:24]
        kind = "news" if source_name in ("Federal Reserve", "SEC") else "article"
        topics = tag_topics(title, summary)
        if source_name in ("Federal Reserve", "SEC") and "REGULATION" not in topics:
            topics = ("REGULATION",) + topics
        digests.append(
            Digest(
                source_id=source_id, kind=kind, title=title, url=link,
                source_ts=source_ts, summary=summary, topics=topics,
                urgency=tag_urgency(title, summary), source_name=source_name,
            )
        )
    return digests


def configured_feeds() -> list[tuple[str, str]]:
    raw = os.getenv("ANCHOR15_RSS_FEEDS", "").strip()
    if not raw:
        return list(DEFAULT_RSS_FEEDS)
    out: list[tuple[str, str]] = []
    for pair in raw.split(","):
        if "|" not in pair:
            continue
        name, url = pair.split("|", 1)
        out.append((name.strip(), url.strip()))
    return out or list(DEFAULT_RSS_FEEDS)



class RSSCollector:
    """Concurrent RSS/Atom collector over a shared client + semaphore."""

    def __init__(self, client: Any = None, semaphore: Any = None, health: Any = None) -> None:
        self.client = client
        self.semaphore = semaphore or asyncio.Semaphore(8)
        self.health = health

    async def _fetch(self, name: str, url: str) -> list[Digest]:
        client = self.client or make_http_client()
        own_client = self.client is None
        try:
            if self.health is not None and is_backed_off(self.health, f"rss:{name}"):
                return []
            started = time.monotonic()
            async with self.semaphore:
                resp = await client.get(url)
            resp.raise_for_status()
            items = parse_feed_xml(resp.text, name)
            if self.health is not None:
                self.health.mark_success(
                    f"rss:{name}", items=len(items),
                    latency_ms=(time.monotonic() - started) * 1000.0,
                    etag=resp.headers.get("etag"),
                    last_modified=resp.headers.get("last-modified"),
                )
            return items
        except Exception as exc:  # noqa: BLE001 - fault isolation per source
            logger.warning("rss: %s fetch failed: %s", name, exc)
            if self.health is not None:
                n = self.health.get(f"rss:{name}").get("consecutive_failures", 0)
                self.health.mark_error(f"rss:{name}", backoff_seconds=next_backoff(n))
            return []
        finally:
            if own_client:
                await client.aclose()

    async def collect(self) -> list[Digest]:
        results = await asyncio.gather(
            *(self._fetch(name, url) for name, url in configured_feeds()),
            return_exceptions=True,
        )
        out: list[Digest] = []
        for r in results:
            if isinstance(r, list):
                out.extend(r)
        return out


__all__ = [
    "DEFAULT_RSS_FEEDS",
    "RSSCollector",
    "configured_feeds",
    "parse_feed_xml",
    "strip_html",
    "tag_topics",
    "tag_urgency",
]
