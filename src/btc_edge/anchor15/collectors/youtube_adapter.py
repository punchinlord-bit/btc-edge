"""YouTube channel Atom feed collector.

Polls official ``https://www.youtube.com/feeds/videos.xml?channel_id=<ID>`` feeds,
extracts ``yt:videoId``, title, channel, published ts, description snippet and the
watch URL, and drops YouTube Shorts (``/shorts/``) unless the title/summary carries
an urgent market keyword.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
from typing import Any
from xml.etree import ElementTree as ET

from btc_edge.anchor15.collectors.base import (
    is_backed_off,
    make_http_client,
    next_backoff,
)
from btc_edge.anchor15.collectors.rss_adapter import (
    parse_date,
    strip_html,
    strip_namespaces,
    tag_topics,
    tag_urgency,
)
from btc_edge.anchor15.digests import Digest

logger = logging.getLogger(__name__)

_YT_FEED = "https://www.youtube.com/feeds/videos.xml?channel_id={cid}"

_URGENT = ("bitcoin", "btc", "kalshi", "crypto", "etf", "fed", "macro", "crash", "breakout", "sec")


def _is_short(link: str) -> bool:
    return "/shorts/" in link


def parse_youtube_xml(xml_text: str, channel_name: str) -> list[Digest]:
    try:
        root = ET.fromstring(strip_namespaces(xml_text))
    except ET.ParseError as exc:
        logger.warning("youtube: %s XML parse failed: %s", channel_name, exc)
        return []
    ns = {"yt": "http://www.youtube.com/xml/schemas/2015", "media": "http://search.yahoo.com/mrss/"}
    digests: list[Digest] = []
    for entry in [el for el in root.iter() if el.tag == "entry" or el.tag.endswith("}entry")]:
        title = strip_html(entry.findtext("title"))
        vid = entry.findtext("yt:videoId", namespaces=ns) or ""
        link = entry.findtext("link")
        if not link:
            for el in entry.findall("link"):
                link = el.get("href") or link
        link = (link or "").strip() or (f"https://www.youtube.com/watch?v={vid}" if vid else "")
        if not title or not link:
            continue
        published = entry.findtext("published") or entry.findtext("updated") or ""
        source_ts = parse_date(published)
        if source_ts is None:
            continue
        media_group = entry.find("media:group", namespaces=ns)
        desc = ""
        if media_group is not None:
            desc = strip_html(media_group.findtext("media:description", namespaces=ns))[:400]
        if _is_short(link) and not any(k in f"{title} {desc}".lower() for k in _URGENT):
            continue
        source_id = "yt:" + hashlib.sha256((vid or link).encode("utf-8")).hexdigest()[:24]
        digests.append(
            Digest(
                source_id=source_id, kind="youtube", title=title, url=link,
                source_ts=source_ts, summary=desc, topics=tag_topics(title, desc),
                urgency=tag_urgency(title, desc), source_name=channel_name,
            )
        )
    return digests


def configured_channels() -> list[tuple[str, str]]:
    raw = os.getenv("ANCHOR15_YOUTUBE_CHANNELS", "").strip()
    out: list[tuple[str, str]] = []
    for pair in raw.split(","):
        if "|" not in pair:
            continue
        name, cid = pair.split("|", 1)
        out.append((name.strip(), cid.strip()))
    return out


class YouTubeCollector:
    def __init__(self, client: Any = None, semaphore: Any = None, health: Any = None) -> None:
        self.client = client
        self.semaphore = semaphore or asyncio.Semaphore(8)
        self.health = health

    async def _fetch(self, name: str, cid: str) -> list[Digest]:
        client = self.client or make_http_client()
        own_client = self.client is None
        try:
            if self.health is not None and is_backed_off(self.health, f"yt:{name}"):
                return []
            started = time.monotonic()
            async with self.semaphore:
                resp = await client.get(_YT_FEED.format(cid=cid))
            resp.raise_for_status()
            items = parse_youtube_xml(resp.text, name)
            if self.health is not None:
                self.health.mark_success(
                    f"yt:{name}", items=len(items),
                    latency_ms=(time.monotonic() - started) * 1000.0,
                )
            return items
        except Exception as exc:  # noqa: BLE001
            logger.warning("youtube: %s fetch failed: %s", name, exc)
            if self.health is not None:
                n = self.health.get(f"yt:{name}").get("consecutive_failures", 0)
                self.health.mark_error(f"yt:{name}", backoff_seconds=next_backoff(n))
            return []
        finally:
            if own_client:
                await client.aclose()

    async def collect(self) -> list[Digest]:
        channels = configured_channels()
        if not channels:
            logger.info("youtube: no ANCHOR15_YOUTUBE_CHANNELS configured; skipping")
            return []
        results = await asyncio.gather(
            *(self._fetch(name, cid) for name, cid in channels), return_exceptions=True
        )
        out: list[Digest] = []
        for r in results:
            if isinstance(r, list):
                out.extend(r)
        return out


__all__ = ["YouTubeCollector", "configured_channels", "parse_youtube_xml"]
