#!/usr/bin/env python
"""Backfill the three Discord member streams from local DBs (chronological, paced).

Streams and sources (window ``--since`` .. ``--until``, default Dec 8 00:00 UTC .. now):

* ``live_calls``     <- ``kings_picks_audit.db::kings_signals`` (whale calls + exits)
* ``kraken_live``    <- ``squid_trades.db::squid_trades`` (Kraken picks + flips)
* ``pnl_scorecards`` <- ``wager_grades.db::wager_grade_announcements`` (Whale, non-PUSH)
                        + ``squid_trades`` CLOSED/SETTLED (Kraken, theoretical)

Cards come from :mod:`btc_edge.discord_cards`, the same formatters the live hooks use.
Zero duplicates, two ways: every event is claimed in ``discord_delivery_log``
(``UNIQUE(stream, event_key)``, shared with the live engine), and the Discord
channels are scanned first so anything the Dec 8 Telegram migration already
posted (matched by ticker+side) is skipped.

Usage::

    python scripts/backfill_discord_streams.py            # dry run (default)
    python scripts/backfill_discord_streams.py --apply    # post, ~1.5s apart
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.chdir(ROOT)

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

import httpx  # noqa: E402

from btc_edge.discord_cards import (  # noqa: E402
    kraken_call_embed,
    kraken_flip_embed,
    kraken_score_facts,
    score_facts_from_grade_card,
    scorecard_embed,
    whale_call_embed,
    whale_exit_embed,
)
from btc_edge.discord_streams import (  # noqa: E402
    STREAM_KRAKEN,
    STREAM_LIVE_CALLS,
    STREAM_SCORECARDS,
    DeliveryLog,
    _with_wait,
    payload_digest,
    resolve_bindings,
    sanitize_payload,
)
from btc_edge.discord_transport import DiscordTransport  # noqa: E402
from btc_edge.kings_picks.discord_listener import (  # noqa: E402
    DISCORD_STATUS_1H_OFF,
    DISCORD_STATUS_HELD,
    DISCORD_STATUS_LIVE,
    DISCORD_STATUS_SHADOW,
    _entry_band_text,
    _exit_band_text,
)
from btc_edge.kings_picks.signal_parser import parse_kings_signal  # noqa: E402

API = "https://discord.com/api/v10"
PACE_SEC = 1.5
_TICK = re.compile(r"KX[A-Z0-9]+-\d{2}[A-Z]{3}\d{4,6}-[A-Z0-9.]+")


def ro(db: str) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


# --------------------------------------------------------------------------- #
# Candidate builders: (source_ts, stream, event_key, embed, match_key, label)
# --------------------------------------------------------------------------- #
def whale_calls(since: float, until: float) -> list[tuple]:
    con = ro("data/kings_picks_audit.db")
    rows = con.execute(
        "SELECT * FROM kings_signals WHERE ts>=? AND ts<? ORDER BY ts", (since, until)).fetchall()
    bridge = {}
    for r in rows:
        if r["source"] == "bridge" and r["discord_message_id"]:
            bridge.setdefault(round(r["ts"], 1), r["discord_message_id"])
    out = []
    for r in rows:
        if r["source"] != "discord":
            continue
        mid = r["discord_message_id"] or bridge.get(round(r["ts"], 1))
        key_id = mid or f"sig{r['id']}"
        sig = parse_kings_signal(r["raw_text"] or "")
        if sig is None:
            continue
        outcome = str(r["outcome"] or "")
        if outcome == "exit":
            emb = whale_exit_embed(
                side=sig.side, exit_mode=sig.exit_mode, exit_lo=sig.exit_price_lo,
                exit_hi=sig.exit_price_hi, entry=_entry_band_text(r["raw_text"]),
                ticker=sig.ticker, asset=sig.asset or "BTC", contract_type=sig.contract_type,
                ts=r["ts"], band_text=_exit_band_text(r["raw_text"]))
            out.append((r["ts"], STREAM_LIVE_CALLS, f"whale_exit:{key_id}", emb,
                        None, f"EXIT {sig.side}"))
            continue
        if outcome in ("unparseable", "claimed"):
            continue
        if outcome == "skipped" and (r["error"] or "") == "hourly_whale_disabled":
            status = DISCORD_STATUS_1H_OFF
        elif outcome == "held":
            status = DISCORD_STATUS_HELD
        elif outcome == "shadow":
            status = DISCORD_STATUS_SHADOW
        else:
            status = DISCORD_STATUS_LIVE
        ticker = sig.ticker or (_TICK.search(r["raw_text"] or "") or [None])[0] or ""
        emb = whale_call_embed(
            ticker=ticker, side=sig.side, max_entry=sig.max_entry_price,
            asset=sig.asset or "BTC", url=sig.url, conviction=sig.conviction,
            strike=sig.strike_price, status=status,
            call_tier=r["call_tier"] or "STANDARD", ts=r["ts"])
        out.append((r["ts"], STREAM_LIVE_CALLS, f"whale:{key_id}", emb,
                    (ticker.upper(), sig.side), f"{ticker} {sig.side} [{outcome}]"))
    return out


def kraken_rows(since: float, until: float, col: str) -> list[sqlite3.Row]:
    return ro("data/squid_trades.db").execute(
        f"SELECT * FROM squid_trades WHERE {col}>=? AND {col}<? ORDER BY {col}",
        (since, until)).fetchall()


def kraken_calls(since: float, until: float) -> list[tuple]:
    out = []
    rows = kraken_rows(since, until, "opened_at")
    by_id = {r["id"]: r for r in ro("data/squid_trades.db").execute("SELECT * FROM squid_trades")}
    for r in rows:
        emb = kraken_call_embed(
            ticker=r["ticker"], side=r["side"], entry_cents=int(r["entry_cents"] or 0),
            tier=r["theo_tier"] or "", theo_wager=r["theo_wager"],
            theo_contracts=r["theo_contracts"], ts=r["opened_at"])
        out.append((r["opened_at"], STREAM_KRAKEN, f"kraken_entry:{r['id']}", emb,
                    (str(r["ticker"]).upper(), r["side"]), f"{r['ticker']} {r['side']}"))
        if r["flip_group_id"] and r["parent_trade_id"] in by_id:
            p = by_id[r["parent_trade_id"]]
            emb = kraken_flip_embed(
                ticker=r["ticker"], closed_side=p["side"], exit_cents=int(p["exit_cents"] or 0),
                locked_pnl=float(p["theo_pnl"] or 0), new_side=r["side"],
                entry_cents=int(r["entry_cents"] or 0), contracts=int(r["theo_contracts"] or 0),
                ts=r["opened_at"] + 0.5)
            out.append((r["opened_at"] + 0.5, STREAM_KRAKEN, f"kraken_flip:{r['flip_group_id']}",
                        emb, None, f"FLIP {r['ticker']}"))
    return out


def scorecards(since: float, until: float, include_push: bool) -> list[tuple]:
    out = []
    con = ro("data/wager_grades.db")
    for r in con.execute(
            "SELECT * FROM wager_grade_announcements WHERE graded_at>=? AND graded_at<? ORDER BY graded_at",
            (since, until)):
        if r["verdict"] == "PUSH" and not include_push:
            continue
        f = score_facts_from_grade_card(card=r["card"], ticker=r["ticker"], close_type=r["close_type"],
                                        net_pnl_cents=int(r["net_pnl_cents"] or 0),
                                        graded_at=r["graded_at"])
        if f is None:
            continue
        out.append((r["graded_at"], STREAM_SCORECARDS, f"whale:{r['entry_batch_id']}",
                    scorecard_embed(f), (r["ticker"].upper(), f.side),
                    f"WHALE {r['ticker']} {r['verdict']} {f.net_usd:+.2f}"))
    for r in kraken_rows(since, until, "closed_at"):
        if r["status"] not in ("CLOSED", "SETTLED") or r["theo_pnl"] is None or not r["theo_contracts"]:
            continue
        f = kraken_score_facts(dict(r))
        out.append((r["closed_at"], STREAM_SCORECARDS, f"kraken:{r['id']}", scorecard_embed(f),
                    ("K:" + str(r["ticker"]).upper(), r["side"]),
                    f"KRAKEN {r['ticker']} {f.verdict} {f.net_usd:+.2f}"))
    return out


# --------------------------------------------------------------------------- #
# Existing Discord content (Dec 8 migration overlap)
# --------------------------------------------------------------------------- #
def _snowflake_ts(sid: str) -> float:
    return ((int(sid) >> 22) + 1420070400000) / 1000.0


def scan_channel(cli: httpx.Client, channel_id: str, since: float) -> list[dict[str, Any]]:
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    headers = {"Authorization": f"Bot {token}", "User-Agent": "BlackPearlBackfill/1.0"}
    out, before = [], None
    while True:
        params = {"limit": 100, **({"before": before} if before else {})}
        r = cli.get(f"{API}/channels/{channel_id}/messages", headers=headers, params=params)
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 1)) + 0.25)
            continue
        if r.status_code != 200:
            raise SystemExit(f"channel scan failed for {channel_id}: HTTP {r.status_code}")
        batch = r.json()
        stop = False
        for m in batch:
            if _snowflake_ts(m["id"]) < since:
                stop = True
                break
            out.append(m)
        if stop or len(batch) < 100:
            return out
        before = batch[-1]["id"]


def _text(m: dict[str, Any]) -> str:
    parts = [m.get("content") or ""]
    for e in m.get("embeds") or []:
        parts += [e.get("title") or "", e.get("description") or ""]
        parts += [f"{f.get('name')} {f.get('value')}" for f in e.get("fields") or []]
    return "\n".join(parts)


def _side_of(text: str) -> str | None:
    up = re.search(r"PICK:\s*YES|GO UP|\(YES @|⬆️|YES · UP", text)
    dn = re.search(r"PICK:\s*NO|GO DOWN|\(NO @|⬇️|NO · DOWN", text)
    if up and not dn:
        return "yes"
    if dn and not up:
        return "no"
    return None


def existing_keys(messages: dict[str, list[dict[str, Any]]]) -> set[tuple[str, str | None]]:
    """(ticker, side) already present per stream; Kraken settlements prefixed ``K:``."""
    keys: set[tuple[str, str | None]] = set()
    for stream, msgs in messages.items():
        for m in msgs:
            t = _text(m)
            side = _side_of(t)
            for tick in set(_TICK.findall(t.upper())):
                if stream == STREAM_KRAKEN and "SETTLED" in t.upper():
                    keys.add(("K:" + tick, side))   # old-style Kraken settlement card
                elif stream == STREAM_SCORECARDS and "KRAKEN" in t.upper():
                    keys.add(("K:" + tick, side))
                else:
                    keys.add((tick, side))
    return keys


# --------------------------------------------------------------------------- #
async def post_all(items: list[tuple], log: DeliveryLog, bindings: dict, pace: float) -> dict:
    transport = DiscordTransport()
    sent: dict[str, int] = {}
    failed: dict[str, int] = {}
    for i, (ts, stream, key, embed, _mk, label) in enumerate(items, 1):
        payload = sanitize_payload({"embeds": [embed]})
        b = bindings[stream]
        if not log.claim(stream=stream, key=key, payload=payload, digest=payload_digest(payload),
                         channel_id=b["channel_id"], origin="backfill", source_ts=ts,
                         status="backfill_pending"):
            row = log.get(stream, key) or {}
            if row.get("status") != "backfill_pending":
                continue  # already delivered (live or an earlier run)
        res = await transport.send(data=payload, url=_with_wait(b["url"]),
                                   channel_id=b["channel_id"], key=stream)
        if res.ok:
            log.mark_sent(stream, key, message_id=res.message_id,
                          via="bot" if res.used_bot_fallback else "webhook",
                          webhook_id="" if res.used_bot_fallback else b["webhook_id"],
                          channel_id=b["channel_id"])
            sent[stream] = sent.get(stream, 0) + 1
        else:
            log._q("UPDATE discord_delivery_log SET status='failed', attempts=attempts+1, last_error=?,"
                   " next_attempt_at=? WHERE stream=? AND event_key=?",
                   (res.reason or f"http_{res.status}", time.time(), stream, key))
            failed[stream] = failed.get(stream, 0) + 1
            print(f"  FAIL {stream} {key}: {res.reason or res.status}")
        if i % 25 == 0:
            print(f"  progress {i}/{len(items)} sent={sent} failed={failed}", flush=True)
        rem = res.headers.get("x-ratelimit-remaining") if res.headers else None
        reset = res.headers.get("x-ratelimit-reset-after") if res.headers else None
        wait = pace
        if rem is not None and float(rem) <= 0 and reset:
            wait = max(pace, float(reset) + 0.1)
        await asyncio.sleep(wait)
    return {"sent": sent, "failed": failed}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="actually post (default: dry run)")
    ap.add_argument("--since", default="2026-12-08T00:00:00+00:00")
    ap.add_argument("--until", default="")
    ap.add_argument("--include-push", action="store_true",
                    help="also post PUSH grades (crew held no position)")
    ap.add_argument("--pace", type=float, default=PACE_SEC)
    ap.add_argument("--stream", choices=["all", STREAM_LIVE_CALLS, STREAM_KRAKEN, STREAM_SCORECARDS],
                    default="all")
    args = ap.parse_args()

    since = dt.datetime.fromisoformat(args.since).timestamp()
    until = dt.datetime.fromisoformat(args.until).timestamp() if args.until else time.time()
    bindings = resolve_bindings()
    for s in (STREAM_LIVE_CALLS, STREAM_KRAKEN, STREAM_SCORECARDS):
        print(f"binding {s:15} -> channel {bindings[s]['channel_id']} -> webhook "
              f"{bindings[s]['webhook_id'] or '<none>'}")

    items = whale_calls(since, until) + kraken_calls(since, until) + scorecards(since, until, args.include_push)
    if args.stream != "all":
        items = [it for it in items if it[1] == args.stream]
    items.sort(key=lambda it: it[0])

    with httpx.Client(timeout=15) as cli:
        msgs = {s: scan_channel(cli, bindings[s]["channel_id"], since)
                for s in (STREAM_LIVE_CALLS, STREAM_KRAKEN, STREAM_SCORECARDS)}
    present = existing_keys(msgs)
    log = DeliveryLog()

    todo, skip_discord, skip_log = [], {}, {}
    for it in items:
        _ts, stream, key, _e, match, _label = it
        row = log.get(stream, key)
        if row and row["status"] not in ("backfill_pending", "failed"):
            skip_log[stream] = skip_log.get(stream, 0) + 1
            continue
        if match is not None and (match in present or (match[0], None) in present):
            skip_discord[stream] = skip_discord.get(stream, 0) + 1
            continue
        todo.append(it)

    print(f"\nwindow {dt.datetime.fromtimestamp(since, dt.timezone.utc):%Y-%m-%d %H:%M} -> "
          f"{dt.datetime.fromtimestamp(until, dt.timezone.utc):%Y-%m-%d %H:%M} UTC")
    print(f"{'stream':16}{'candidates':>11}{'in Discord':>12}{'in log':>8}{'to post':>9}")
    for s in (STREAM_LIVE_CALLS, STREAM_KRAKEN, STREAM_SCORECARDS):
        c = sum(1 for it in items if it[1] == s)
        t = sum(1 for it in todo if it[1] == s)
        print(f"{s:16}{c:>11}{skip_discord.get(s, 0):>12}{skip_log.get(s, 0):>8}{t:>9}")
    print(f"existing Discord msgs since window start: { {s: len(m) for s, m in msgs.items()} }")
    days: dict[tuple[str, str], int] = {}
    for it in todo:
        d = dt.datetime.fromtimestamp(it[0], dt.timezone.utc).strftime("%m-%d")
        days[(it[1], d)] = days.get((it[1], d), 0) + 1
    print("to post per day:", json.dumps({f"{s}@{d}": n for (s, d), n in sorted(days.items())}))
    print(f"est. duration at {args.pace}s pacing: {len(todo) * args.pace / 60:.1f} min")
    for it in todo[:5]:
        print("  first:", dt.datetime.fromtimestamp(it[0], dt.timezone.utc).strftime("%m-%d %H:%M"),
              it[1], it[2], it[5])

    if not args.apply:
        print("\nDRY RUN — nothing posted. Re-run with --apply to post.")
        return 0
    result = asyncio.run(post_all(todo, log, bindings, args.pace))
    print("\nDONE", json.dumps(result))
    return 0 if not result["failed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
