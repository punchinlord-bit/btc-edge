"""Standalone Black Pearl collector daemon (24/7 on the upgraded VPS).

``python -m btc_edge.anchor15.collector_daemon`` runs a dual-cadence async loop:
a fast Market Pulse loop (KXBTC15M + spot basis + rollover) and a slower
Intelligence Broadsheet loop (concurrent RSS/YouTube/X collection + scheduled
Crow's Nest editions). Fault isolation is absolute: any single feed/network error
is caught, backed off, and skipped.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import os
import sys
import time
from typing import Any

from btc_edge.anchor15.collectors.base import (
    CollectorHealthStore,
    make_http_client,
    max_digest_age_s,
)
from btc_edge.anchor15.collectors.market_pulse import collect_market_pulse
from btc_edge.anchor15.collectors.rss_adapter import RSSCollector
from btc_edge.anchor15.collectors.x_adapter import collect_x
from btc_edge.anchor15.collectors.youtube_adapter import YouTubeCollector
from btc_edge.anchor15.digests import Digest, get_digest_store, ingest_digest
from btc_edge.anchor15.edge import net_edge_after_fees
from btc_edge.anchor15.pirate_newsroom import (
    format_news_broadcast,
    format_quarterdeck_dispatch,
)
from btc_edge.anchor15.publisher import (
    alert_chat_id,
    digest_chat_id,
    post_digest,
    post_html,
)

logger = logging.getLogger(__name__)

#: per-(ticker, direction) alert cooldown (seconds).
ALERT_COOLDOWN_S = 60.0
_alert_cooldown: dict[str, float] = {}
_first_cycle = True


# --- Fleet Intelligence / Crow's Nest broadcast gating -----------------------
def fleet_intel_enabled() -> bool:
    """Whether the Fleet Intelligence / Crow's Nest broadcast is enabled.

    Defaults to FALSE so the intelligence broadsheet never spams the group. Set
    ``ENABLE_FLEET_INTEL_BROADCAST=true`` to opt in.
    """
    return os.getenv("ENABLE_FLEET_INTEL_BROADCAST", "false").strip().lower() in (
        "1", "true", "yes", "on",
    )


def fleet_intel_min_interval() -> float:
    """Minimum seconds between Fleet Intelligence editions (default 3600s / 1h)."""
    try:
        return max(60.0, float(os.getenv("FLEET_INTEL_MIN_INTERVAL_SEC", "3600")))
    except (TypeError, ValueError):
        return 3600.0


#: Last edition timestamp + content hash (cooldown + content-change gates).
_last_edition_ts: float = 0.0
_last_edition_hash: str = ""


def _digest_hash(digests: list[Digest]) -> str:
    """Stable content hash of a digest batch (deduped source ids)."""
    ids = sorted(str(d.source_id) for d in digests)
    return hashlib.sha256("|".join(ids).encode("utf-8")).hexdigest()


def _broadcast_edition_allowed(digests: list[Digest], now: float) -> tuple[bool, str]:
    """Gate the Fleet Intelligence edition: disabled / cooldown / no-content.

    Side effect: when the gate returns ``"ok"`` it records the broadcast timestamp
    + content hash so the NEXT call is correctly cooldown/duplicate-gated.
    """
    global _last_edition_ts, _last_edition_hash
    if not fleet_intel_enabled():
        return False, "fleet_intel_disabled"
    if not digests:
        return False, "no_new_digests"
    if now - _last_edition_ts < fleet_intel_min_interval():
        return False, "min_interval_cooldown"
    digest_hash = _digest_hash(digests)
    if digest_hash == _last_edition_hash:
        return False, "duplicate_digest"
    _last_edition_ts = now
    _last_edition_hash = digest_hash
    return True, "ok"


async def run_collect(
    client: Any, semaphore: asyncio.Semaphore, health: CollectorHealthStore
) -> list[Digest]:
    """Run RSS + YouTube + X concurrently; ingest (dedup + staleness); return new."""
    global _first_cycle
    store = get_digest_store()
    rss = RSSCollector(client=client, semaphore=semaphore, health=health)
    yt = YouTubeCollector(client=client, semaphore=semaphore, health=health)
    rss_items, yt_items, x_items = await asyncio.gather(
        rss.collect(), yt.collect(), collect_x(client, semaphore, health),
        return_exceptions=True,
    )
    raw: list[Digest] = []
    for batch in (rss_items, yt_items, x_items):
        if isinstance(batch, list):
            raw.extend(batch)

    age_limit = max_digest_age_s() if _first_cycle else None
    _first_cycle = False

    new: list[Digest] = []
    for d in raw:
        if d.source_ts <= 0:
            continue
        if age_limit is not None and (time.time() - d.source_ts) > age_limit:
            continue  # startup backfill guard
        max_age = age_limit if age_limit is not None else 86400.0
        result = ingest_digest(d, max_age_s=max_age, store=store)
        if result.get("accepted"):
            new.append(d)
    return new


async def run_pulse(client: Any) -> dict[str, Any]:
    """Fetch market pulse, gate on post-fee edge, and post a Quarterdeck alert."""
    pulse = await collect_market_pulse(client)
    implied = pulse.get("implied_prob")
    spot = pulse.get("spot")
    strike = (pulse.get("context") or {}).get("floor_strike")
    net_edge = None
    if implied is not None and spot is not None and strike is not None:
        # price = implied prob (mid), model P(up) = implied (no external model here)
        net_edge = net_edge_after_fees(implied, implied)
    return {**pulse, "net_edge": net_edge}



async def run_once(
    client: Any,
    semaphore: asyncio.Semaphore,
    health: CollectorHealthStore,
    *,
    dry_run: bool = False,
    edition: int = 1,
) -> dict[str, Any]:
    """One full cycle: pulse + collect + format + (optionally) publish."""
    pulse = await run_pulse(client)
    # When Fleet Intelligence is disabled (the default), skip the idle
    # RSS/YouTube/X polling entirely — the digest store is only consumed by the
    # Crow's Nest edition, which is also gated off.
    if fleet_intel_enabled():
        digests = await run_collect(client, semaphore, health)
    else:
        digests = []

    ticker = (pulse.get("context") or {}).get("ticker") or "KXBTC15M"
    net_edge = pulse.get("net_edge")
    alert_html = format_quarterdeck_dispatch(
        ticker=ticker, pulse=pulse,
        model_p_up=pulse.get("implied_prob"), net_edge=net_edge,
    )

    breaking = [d for d in digests if d.urgency == "HIGH"]
    routine = [d for d in digests if d.urgency != "HIGH"]
    editions = format_news_broadcast(
        routine, edition=edition,
        sentiment=round((pulse.get("implied_prob") or 0.5) * 100),
        active_sources=3, healthy_ratio="3/3",
    )

    if dry_run:
        print("=== QUARTERDECK DISPATCH ===")
        print(alert_html)
        for b in breaking:
            print(f"=== BREAKING [{b.source_name}] {b.title} ===")
        for e in editions:
            print("=== CROW'S NEST EDITION ===")
            print(e)
        return {"pulse": pulse, "digests": len(digests), "breaking": len(breaking)}

    # Post the Quarterdeck alert when edge clears the reef (with cooldown dedup).
    alert_target = alert_chat_id()
    if alert_target and net_edge is not None and net_edge >= 0.01:
        key = ticker
        if time.time() >= _alert_cooldown.get(key, 0.0):
            await post_html(alert_target, alert_html)
            _alert_cooldown[key] = time.time() + ALERT_COOLDOWN_S

    # Breaking items post immediately; routine items batch into editions — but the
    # WHOLE Fleet Intelligence broadcast is hard-gated: disabled by default, with a
    # 1h minimum cooldown and a strict content-change (no duplicate / no empty)
    # gate, so it can never spam the group every 1-2 minutes.
    digest_target = digest_chat_id()
    allowed, gate_reason = _broadcast_edition_allowed(digests, time.time())
    if allowed:
        for b in breaking:
            await post_digest(kind=b.kind, title=b.title, url=b.url, summary=b.summary,
                              chat_id=digest_target)
        for e in editions:
            if digest_target:
                await post_html(digest_target, e)
    else:
        logger.info("collector daemon: Fleet Intelligence edition skipped (%s)", gate_reason)

    # Maintenance: prune old digests so SQLite never bloats.
    try:
        get_digest_store().prune_old_digests(max_retention_days=14)
    except Exception as exc:  # noqa: BLE001
        logger.warning("collector daemon: prune failed: %s", exc)

    return {"pulse": pulse, "digests": len(digests), "breaking": len(breaking)}


async def _scheduler(args: argparse.Namespace) -> None:
    client = make_http_client()
    semaphore = asyncio.Semaphore(args.concurrency)
    health = CollectorHealthStore()
    edition = 0
    try:
        while True:
            try:
                edition += 1
                result = await run_once(
                    client, semaphore, health, dry_run=args.dry_run, edition=edition
                )
                logger.info(
                    "collector cycle #%d: %d digests, %d breaking",
                    edition, result["digests"], result["breaking"],
                )
            except Exception as exc:  # noqa: BLE001 - the daemon never dies
                logger.error("collector cycle failed: %s", exc)
            await asyncio.sleep(args.digest_interval)
    finally:
        await client.aclose()
        health.close()


def main(argv: list[str] | None = None) -> int:
    # Load ``.env`` so the standalone daemon is self-sufficient (the systemd unit
    # also injects env via ``EnvironmentFile``; this makes ``--once``/``--dry-run``
    # work out of the box on any host).
    try:
        from dotenv import load_dotenv

        load_dotenv(override=False)
    except Exception:  # noqa: BLE001 - optional dependency must not block the daemon
        pass

    parser = argparse.ArgumentParser(description="Black Pearl @anchor15 collector daemon")
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--dry-run", action="store_true", help="persist but print to stdout (no Telegram)")
    parser.add_argument("--pulse-interval", type=int, default=15)
    parser.add_argument("--digest-interval", type=int, default=90)
    parser.add_argument("--edition-interval", type=int, default=900)
    parser.add_argument("--concurrency", type=int, default=8)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.once:
        async def _once() -> int:
            client = make_http_client()
            semaphore = asyncio.Semaphore(args.concurrency)
            health = CollectorHealthStore()
            try:
                result = await run_once(client, semaphore, health, dry_run=args.dry_run)
                logger.info("once: %d digests, %d breaking", result["digests"], result["breaking"])
                return 0
            finally:
                await client.aclose()
                health.close()

        return asyncio.run(_once())

    asyncio.run(_scheduler(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

