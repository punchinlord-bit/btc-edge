#!/usr/bin/env python
"""Backfill BOTH ledgers (Normal + Kraken) into Discord (resumable, paced).

Normal Ledger = ``wallet_configs.db::whale_grader_ledger`` (main 15m BTC whale
calls, one row per settled call). Kraken Ledger = ``squid_trades.db::squid_trades``
(the Kraken theoretical mirror). Embeds are tagged ``[NORMAL LEDGER]`` (gold) vs
``[KRAKEN LEDGER]`` (purple / green-red win-loss). Composite dedup keys
``normal:<id>`` / ``kraken:<id>`` prevent cross-ledger collisions.

Usage: python scripts/backfill_pnl_to_discord.py [--source all|normal|kraken] [--limit N] [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from btc_edge.discord_ledger import (
    kraken_ledger_embed,
    normal_ledger_embed,
)
from btc_edge.discord_mirror import (
    COLOR_DAILY,
    COLOR_KRAKEN,
    LEDGER_KRAKEN,
    LEDGER_NORMAL,
    MirroredMessageStore,
    WebhookResolver,
    footer_text,
    ledger_dedup_key,
    ledger_prefix,
    mask_url,
)

PACE_SEC = 2.5
TIMEOUT_SEC = 3.0
PROGRESS_EVERY = 25  # print progress every N rows
PROGRESS_EVERY_SEC = 60.0  # or every N seconds, whichever comes first
SQUID_DB = "data/squid_trades.db"
WALLET_DB = "data/wallet_configs.db"


def _rows(db_path: str, table: str, where: str = "") -> list[dict[str, Any]]:
    if not Path(db_path).exists():
        return []
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        q = f"SELECT * FROM \"{table}\"{(' WHERE ' + where) if where else ''}"
        rows = con.execute(q).fetchall()
    except sqlite3.OperationalError:
        rows = []
    con.close()
    return [dict(r) for r in rows]


def load_normal(db_path: str = WALLET_DB) -> list[dict[str, Any]]:
    """Normal Ledger = whale_grader_ledger (main 15m BTC settled calls)."""
    return _rows(db_path, "whale_grader_ledger")


def load_kraken(db_path: str = SQUID_DB) -> list[dict[str, Any]]:
    """Kraken Ledger = squid_trades (theoretical mirror, closed/settled)."""
    return _rows(db_path, "squid_trades", "status IN ('CLOSED','SETTLED') AND theo_pnl IS NOT NULL")


def _to_day(ts: Any) -> str:
    """Normalize an epoch float or ISO-8601 string to ``YYYY-MM-DD`` (UTC)."""
    if ts is None:
        return ""
    if isinstance(ts, (int, float)):
        return time.strftime("%Y-%m-%d", time.gmtime(float(ts)))
    s = str(ts)
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S"):
        try:
            return time.strftime("%Y-%m-%d", time.gmtime(time.mktime(time.strptime(s, fmt))))
        except (ValueError, OverflowError):
            continue
    return s[:10]


def _to_epoch(ts: Any) -> float:
    """Normalize an epoch float or ISO-8601 (UTC) string to epoch seconds."""
    import calendar

    if ts is None:
        return 0.0
    if isinstance(ts, (int, float)):
        return float(ts)
    s = str(ts)
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S"):
        try:
            return calendar.timegm(time.strptime(s, fmt))
        except (ValueError, OverflowError):
            continue
    return 0.0


def normal_entry(r: dict[str, Any]) -> tuple[str, dict[str, Any] | None, str, float]:
    """Normal Ledger entry -> (webhook_key, embed|None, dedup_suffix).

    ``embed`` is ``None`` for a phantom (``$0.00`` / zero-contract) settlement,
    which the caller skips so a ``+$0.00`` win is never posted to Discord.
    """
    return (
        "pnl_scorecards",
        normal_ledger_embed(r),
        ledger_dedup_key(LEDGER_NORMAL, r.get("call_id")),
        _to_epoch(r.get("graded_at")),
    )


def kraken_entry(t: dict[str, Any]) -> tuple[str, dict[str, Any] | None, str, float]:
    """Kraken Ledger entry -> (webhook_key, embed|None, dedup_suffix).

    Kraken settlements go to their OWN ``kraken_live`` channel so the PnL
    scorecards stay pure normal-desk wins/losses.
    """
    return (
        "kraken_live",
        kraken_ledger_embed(t),
        ledger_dedup_key(LEDGER_KRAKEN, t.get("id")),
        _to_epoch(t.get("closed_at")),
    )


def daily_embed(source: str, day: str, records: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
    """Daily aggregate -> (webhook_key, embed)."""
    if source == "kraken":
        pnls = [float(t.get("theo_pnl") or 0.0) for t in records]
        color = COLOR_KRAKEN
    else:
        pnls = [int(r.get("admin_pnl_cents") or 0) / 100.0 for r in records]
        color = COLOR_DAILY
    net = sum(pnls)
    wins = sum(1 for p in pnls if p >= 0)
    n = len(pnls)
    win_rate = f"{wins / n * 100:.0f}%" if n else "0%"
    title = f"{ledger_prefix(source)} 📊 Daily Ledger — {day}"
    desc = f"{n} trades · {wins} wins · win rate {win_rate} · net {'+' if net >= 0 else '-'}${abs(net):.2f}"
    embed = {"title": title, "description": desc[:4096], "color": color,
             "footer": {"text": footer_text()}}
    return "daily_ledger", embed


async def post(url: str, data: dict[str, Any]) -> tuple[int, str]:
    async with httpx.AsyncClient(timeout=TIMEOUT_SEC) as cli:
        resp = await cli.post(url, json=data)
        return resp.status_code, resp.text


async def deliver(
    url: str, data: dict[str, Any], tg_key: str, *, max_attempts: int = 4,
) -> tuple[bool, int]:
    """Post one payload with exponential backoff on 429; returns ``(success, retries)``.

    Never raises. Discord ``429`` responses honor ``retry_after`` when present and
    otherwise fall back to exponential backoff (1s · 2s · 4s · 8s, capped at 8s).
    """
    retries = 0
    for attempt in range(max_attempts):
        try:
            status, body = await post(url, data)
        except Exception as exc:  # noqa: BLE001 - a timeout/network error must not crash
            print(f"[warn] {tg_key} send error: {exc}")
            if attempt < max_attempts - 1:
                await asyncio.sleep(min(2.0 ** attempt, 8.0))
                continue
            return False, retries
        if status in (200, 204):
            return True, retries
        if status == 429:
            retries += 1
            retry = min(2.0 ** attempt, 8.0)
            with contextlib.suppress(Exception):
                retry = max(retry, float((json.loads(body) or {}).get("retry_after", 0.0)) + 0.25)
            print(f"[429] {tg_key} rate-limited — backoff {retry:.2f}s (attempt {attempt + 1})")
            await asyncio.sleep(retry)
            continue
        print(f"[warn] {tg_key} rejected HTTP {status}: {body[:160]}")
        return False, retries
    print(f"[warn] {tg_key} exhausted {max_attempts} attempts (429 loop)")
    return False, retries


def readiness_summary(resolver: WebhookResolver) -> None:
    """Print masked webhook readiness for the ledger targets."""
    print("=== webhook readiness ===")
    for key in ("daily_ledger", "pnl_scorecards", "kraken_live"):
        url = resolver.url_for(key)
        status = "READY" if url else "MISSING"
        print(f"  {key:16s} -> {status}  {mask_url(url)}")


async def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", default="all", choices=("all", "normal", "kraken"))
    parser.add_argument("--limit", type=int, default=0, help="max records per ledger (0 = all)")
    parser.add_argument("--dry-run", action="store_true", help="preview without posting")
    parser.add_argument("--wallet-db", default=WALLET_DB, help="normal ledger sqlite path")
    parser.add_argument("--squid-db", default=SQUID_DB, help="kraken ledger sqlite path")
    args = parser.parse_args()

    resolver = WebhookResolver()
    store = MirroredMessageStore()
    readiness_summary(resolver)

    entries: list[tuple[float, str, dict[str, Any], str]] = []  # (ts, key, embed, dedup)
    day_buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    phantoms = 0

    if args.source in ("all", "normal"):
        normal = load_normal(args.wallet_db)
        for r in normal:
            key, embed, dedup, ts = normal_entry(r)
            if embed is None:  # phantom $0.00 / zero-contract settlement
                phantoms += 1
                continue
            entries.append((ts, key, embed, dedup))
            day = _to_day(r.get("graded_at"))
            if day:
                day_buckets.setdefault(("normal", day), []).append(r)
        print(f"normal ledger rows: {len(normal)}")

    if args.source in ("all", "kraken"):
        kraken = load_kraken(args.squid_db)
        for t in kraken:
            key, embed, dedup, ts = kraken_entry(t)
            if embed is None:  # phantom $0.00 / zero-contract settlement
                phantoms += 1
                continue
            entries.append((ts, key, embed, dedup))
            day = _to_day(t.get("closed_at"))
            if day:
                day_buckets.setdefault(("kraken", day), []).append(t)
        print(f"kraken ledger rows: {len(kraken)}")

    if phantoms:
        print(f"phantom settlements suppressed: {phantoms}")

    entries.sort(key=lambda e: e[0])  # chronological by epoch
    if args.limit and args.limit > 0:
        entries = entries[: args.limit]

    total = len(entries)
    processed = 0
    skipped = 0
    sent = 0
    retries_429 = 0
    missing_url = 0
    started = time.monotonic()
    last_log = started

    def _eta(remaining: int) -> str:
        secs = remaining * PACE_SEC
        return f"{int(secs // 60)}m{int(secs % 60)}s"

    for processed, (_ts, key, embed, dedup) in enumerate(entries, 1):
        if store.already_mirrored("backfill", dedup):
            skipped += 1
        elif args.dry_run:
            print(f"[dry-run] {key}: {embed['title']} {embed['description']}")
        else:
            url = resolver.url_for(key)
            if not url:
                missing_url += 1
            else:
                data = {"content": "", "embeds": [embed]}
                ok, retries = await deliver(url, data, dedup)
                retries_429 += retries
                if ok:
                    store.record("backfill", dedup)
                    sent += 1
        now = time.monotonic()
        if processed % PROGRESS_EVERY == 0 or (now - last_log) >= PROGRESS_EVERY_SEC:
            last_log = now
            remaining = total - processed
            print(
                f"[progress] {processed}/{total} processed · {sent} sent · "
                f"{skipped} skipped · {missing_url} no-webhook · "
                f"{retries_429} 429-retries · ETA {_eta(remaining)}"
            )
        if not args.dry_run:
            await asyncio.sleep(PACE_SEC)

    for (source, day), records in sorted(day_buckets.items()):
        key, embed = daily_embed(source, day, records)
        dedup = f"daily:{source}:{day}"
        if store.already_mirrored("backfill_daily", dedup):
            skipped += 1
            continue
        if args.dry_run:
            print(f"[dry-run] {key}: {embed['title']} {embed['description']}")
            continue
        url = resolver.url_for(key)
        if not url:
            missing_url += 1
            continue
        data = {"content": "", "embeds": [embed]}
        ok, retries = await deliver(url, data, dedup)
        retries_429 += retries
        if ok:
            store.record("backfill_daily", dedup)
            sent += 1
        await asyncio.sleep(PACE_SEC)

    store.close()
    print(
        f"done — {total} processed · {sent} sent · {skipped} skipped · "
        f"{missing_url} no-webhook · {retries_429} 429-retries · "
        f"{phantoms} phantoms suppressed"
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

