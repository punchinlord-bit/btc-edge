"""X / social signal collector — multi-backend (``rss_bridge`` | ``official_v2``).

``rss_bridge`` (default, zero API cost) polls configurable RSSHub/Nitter endpoints
(``ANCHOR15_X_ENDPOINTS``) for tracked handles (``ANCHOR15_X_HANDLES``).
``official_v2`` uses ``X_BEARER_TOKEN`` against the X v2 recent-search API with
``x-rate-limit-remaining`` / ``x-rate-limit-reset`` tracking. If neither endpoint
nor token is configured it warns, backs off and returns ``[]`` — never affecting
RSS/YouTube/market collectors.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
from typing import Any

from btc_edge.anchor15.collectors.base import (
    is_backed_off,
    make_http_client,
    next_backoff,
    normalize_source_ts,
)
from btc_edge.anchor15.collectors.rss_adapter import parse_feed_xml, strip_html, tag_topics, tag_urgency
from btc_edge.anchor15.digests import Digest

logger = logging.getLogger(__name__)

X_V2_URL = "https://api.x.com/2/tweets/search/recent"


def x_mode() -> str:
    return os.getenv("ANCHOR15_X_MODE", "rss_bridge").strip().lower()


def configured_endpoints() -> list[str]:
    return [e.strip() for e in os.getenv("ANCHOR15_X_ENDPOINTS", "").split(",") if e.strip()]


def configured_handles() -> list[str]:
    return [h.strip().lstrip("@") for h in os.getenv("ANCHOR15_X_HANDLES", "").split(",") if h.strip()]


def _social_digest(handle: str, title: str, link: str, source_ts: float | None, summary: str) -> Digest | None:
    if not title or not source_ts:
        return None
    source_id = "x:" + hashlib.sha256(f"{handle}|{link}".encode("utf-8")).hexdigest()[:24]
    return Digest(
        source_id=source_id, kind="x", title=title, url=link, source_ts=source_ts,
        summary=summary, topics=tag_topics(title, summary),
        urgency=tag_urgency(title, summary), source_name=f"@{handle}",
    )


async def _collect_rss_bridge(client: Any, semaphore: Any, health: Any) -> list[Digest]:
    endpoints = configured_endpoints()
    if not endpoints:
        logger.info("x: no ANCHOR15_X_ENDPOINTS; rss_bridge disabled")
        return []
    digests: list[Digest] = []
    for endpoint in endpoints:
        if health is not None and is_backed_off(health, f"x:{endpoint}"):
            continue
        try:
            async with semaphore:
                resp = await client.get(endpoint)
            resp.raise_for_status()
            items = parse_feed_xml(resp.text, f"x:{endpoint}")
            for d in items:
                d.kind = "x"
                d.source_name = f"@{endpoint.rsplit('/', 1)[-1]}"
            digests.extend(items)
            if health is not None:
                health.mark_success(f"x:{endpoint}", items=len(items), latency_ms=0.0)
        except Exception as exc:  # noqa: BLE001
            logger.warning("x: rss_bridge %s failed: %s", endpoint, exc)
            if health is not None:
                n = health.get(f"x:{endpoint}").get("consecutive_failures", 0)
                health.mark_error(f"x:{endpoint}", backoff_seconds=next_backoff(n))
    return digests


async def _collect_official(client: Any, semaphore: Any, health: Any) -> list[Digest]:
    token = os.getenv("X_BEARER_TOKEN", "").strip()
    if not token:
        logger.warning("x: official_v2 requested but X_BEARER_TOKEN missing; disabling")
        return []
    handles = configured_handles()
    if not handles:
        logger.info("x: no ANCHOR15_X_HANDLES; official_v2 idle")
        return []
    query = "(" + " OR ".join(f"from:{h}" for h in handles) + ") (bitcoin OR btc OR kalshi OR etf OR fed OR crypto)"
    try:
        async with semaphore:
            resp = await client.get(
                X_V2_URL,
                params={"query": query, "max_results": 20, "tweet.fields": "created_at,text"},
                headers={"Authorization": f"Bearer {token}"},
            )
        if resp.status_code == 429:
            reset = resp.headers.get("x-rate-limit-reset")
            backoff = max(30.0, float(reset) - time.time()) if reset else 60.0
            if health is not None:
                health.mark_error("x:official", backoff_seconds=backoff)
            logger.warning("x: official_v2 rate-limited; backing off %.0fs", backoff)
            return []
        resp.raise_for_status()
        data = resp.json()
        digests: list[Digest] = []
        import datetime as _dt

        for tw in (data.get("data") or []):
            text = strip_html(tw.get("text", ""))
            ts = None
            try:
                ts = normalize_source_ts(_dt.datetime.fromisoformat(tw["created_at"].replace("Z", "+00:00")).timestamp())
            except Exception:  # noqa: BLE001
                ts = None
            if not text or ts is None:
                continue
            uid = str(tw.get("id") or "")
            d = _social_digest(uid or "x", text, f"https://x.com/i/status/{uid}", ts, "")
            if d is not None:
                digests.append(d)
        if health is not None:
            health.mark_success("x:official", items=len(digests), latency_ms=0.0)
        return digests
    except Exception as exc:  # noqa: BLE001
        logger.warning("x: official_v2 failed: %s", exc)
        if health is not None:
            health.mark_error("x:official", backoff_seconds=next_backoff(0))
        return []


async def collect_x(client: Any, semaphore: Any, health: Any) -> list[Digest]:
    try:
        if x_mode() == "official_v2":
            return await _collect_official(client, semaphore, health)
        return await _collect_rss_bridge(client, semaphore, health)
    except Exception as exc:  # noqa: BLE001 - the X lane never crashes the daemon
        logger.error("x: collector raised: %s", exc)
        return []


__all__ = ["collect_x", "configured_endpoints", "configured_handles", "x_mode"]
