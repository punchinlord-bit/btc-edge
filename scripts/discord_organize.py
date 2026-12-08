#!/usr/bin/env python
"""Organize + skin the Black Pearl Discord server (idempotent).

Fixes the messy state left by the raw backfill:
  * repair MOJIBAKE category/channel names (``ðŸ´â€â˜ ï¸`` -> ``🏴‍☠️``)
  * re-parent orphaned channels into their category
  * rename awkward ``-`` slugs to a clean ``emoji・kebab-name`` style
  * create any missing channels (Kraken live calls, etc.)
  * optionally PURGE the raw backfill messages (``--purge``)

Usage:
  python scripts/discord_organize.py --dry-run
  python scripts/discord_organize.py                 # apply renames/parents/creates
  python scripts/discord_organize.py --purge         # also bulk-delete the raw backfill
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from dotenv import load_dotenv

try:  # Windows consoles default to cp1252; emoji in log lines must not crash us
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:  # noqa: BLE001
    pass

REPO = Path(__file__).resolve().parents[1]
load_dotenv(REPO / ".env", override=True)

API = "https://discord.com/api/v10"
UA = "BlackPearlOrganizer/1.0 (+https://blackpearl-live.duckdns.org)"
TOKEN = os.getenv("DISCORD_BOT_TOKEN", "").strip()
GUILD = os.getenv("DISCORD_GUILD_ID", "").strip() or "1579198784179536097"

# --- correct (de-mojibaked) naming -------------------------------------------------
CATEGORIES: dict[str, str] = {
    "1579268055576608858": "\U0001f3f4\u200d\u2620\ufe0f\u30fbTHE MAIN DECK",
    "1579267506995204111": "\u2693\u30fbTHE GANGPLANK",
    "1579416097092804709": "\U0001f4b0\u30fbTREASURE CHEST",
    "1579268207423004822": "\U0001f48e\u30fbCAPTAINS QUARTERS",
    "1579268312397914312": "\U0001f6e0\ufe0f\u30fbENGINE ROOM",
}

MAIN_DECK, GANGPLANK, TREASURE, QUARTERS, ENGINE = (
    "1579268055576608858", "1579267506995204111", "1579416097092804709",
    "1579268207423004822", "1579268312397914312",
)

#: channel id -> (clean name, parent category id)
CHANNELS: dict[str, tuple[str, str]] = {
    # MAIN DECK — calls / charts / wire
    "1579416062250844234": ("\u2694\ufe0f\u30fbprimary-calls", MAIN_DECK),
    "1579268070214738022": ("\U0001f4c8\u30fb15m-btc-calls", MAIN_DECK),
    "1579268138325774356": ("\U0001f4ca\u30fbcharts-radar", MAIN_DECK),
    "1579268088673869964": ("\U0001f4e1\u30fbfleet-wire", MAIN_DECK),
    "1579416154513080390": ("\U0001f6df\u30fbsupport-desk", MAIN_DECK),
    # GANGPLANK — onboarding
    "1579268037088116847": ("\u2693\u30fbwelcome-aboard", GANGPLANK),
    "1579416019028410548": ("\U0001f4dc\u30fbship-manifest", GANGPLANK),
    "1579268042259697795": ("\u2696\ufe0f\u30fbship-rules", GANGPLANK),
    "1579268046764118026": ("\u2705\u30fbverify-deckhand", GANGPLANK),
    "1579268051231186944": ("\U0001f48e\u30fbhow-to-join-vip", GANGPLANK),
    "1579416029065646173": ("\U0001f4e2\u30fbcaptains-dispatches", GANGPLANK),
    # TREASURE CHEST — PnL / ledger
    "1579416099714367569": ("\U0001f3c6\u30fbpnl-scorecards", TREASURE),
    "1579416126197075979": ("\U0001f4d2\u30fbdaily-ledger", TREASURE),
    # CAPTAIN'S QUARTERS — VIP
    "1579268219049480333": ("\U0001f379\u30fbvip-lounge", QUARTERS),
    "1579268223625338940": ("\U0001f510\u30fbwallet-control-desk", QUARTERS),
    "1579268230655119414": ("\U0001f514\u30fbvip-alerts-mirror", QUARTERS),
    "1579268244290805801": ("\U0001f3ab\u30fbsupport-tickets", QUARTERS),
    # ENGINE ROOM — admin
    "1579268322678284388": ("\U0001f916\u30fbbot-telemetry", ENGINE),
    "1579268331989631068": ("\U0001f4e8\u30fbinvite-tracker", ENGINE),
    "1579268336930390048": ("\U0001f6e0\ufe0f\u30fbadmin-controls", ENGINE),
}

#: channels we must HAVE (name, parent, read_only) — created when missing
REQUIRED: list[tuple[str, str, bool]] = [
    ("\U0001f419\u30fbkraken-live-calls", MAIN_DECK, True),
]


def api(method: str, path: str, body: dict | None = None, *, retries: int = 4) -> tuple[int, str]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method,
                                 headers={"Authorization": f"Bot {TOKEN}", "User-Agent": UA,
                                          "Content-Type": "application/json"})
    for i in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=25) as r:  # noqa: S310
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            if e.code == 429:
                try:
                    ra = float(json.loads(e.read().decode()).get("retry_after") or 1.0)
                except Exception:  # noqa: BLE001
                    ra = 1.0
                time.sleep(ra + 0.25)
                continue
            return e.code, e.read().decode()
        except Exception:  # noqa: BLE001
            time.sleep(1.5 * (i + 1))
    return -1, "retries exhausted"


def log(m: str) -> None:
    print(f"[organize] {m}", flush=True)


def list_channels() -> list[dict]:
    s, b = api("GET", f"/guilds/{GUILD}/channels")
    return json.loads(b) if s == 200 else []


def organize(dry: bool) -> None:
    existing = {c["id"]: c for c in list_channels()}
    log(f"{len(existing)} channels visible")
    for cid, name in CATEGORIES.items():
        cur = existing.get(cid)
        if cur is None:
            log(f"category {cid} not found (skip)")
            continue
        if cur.get("name") != name:
            log(f"category {cid} {cur.get('name')!r} -> {name!r}")
            if not dry:
                api("PATCH", f"/channels/{cid}", {"name": name})
    for cid, (name, parent) in CHANNELS.items():
        cur = existing.get(cid)
        if cur is None:
            log(f"channel {cid} not found (skip)")
            continue
        patch: dict = {}
        if cur.get("name") != name:
            patch["name"] = name
        if cur.get("parent_id") != parent:
            patch["parent_id"] = parent
        if patch:
            log(f"channel {cid} {cur.get('name')!r} -> {name!r} {patch}")
            if not dry:
                api("PATCH", f"/channels/{cid}", patch)
        time.sleep(0.4)
    have = {c.get("name") for c in list_channels()}
    for name, parent, _ro in REQUIRED:
        if name in have:
            continue
        log(f"create channel {name!r} in {parent}")
        if not dry:
            s, _ = api("POST", f"/guilds/{GUILD}/channels",
                       {"name": name, "type": 0, "parent_id": parent})
            log(f"  -> {s}")
        time.sleep(0.4)


def purge(channels: list[str], dry: bool) -> int:
    """Bulk-delete every message in the given channels (<=100 per call, newest first)."""
    total = 0
    for cid in channels:
        while True:
            s, b = api("GET", f"/channels/{cid}/messages?limit=100")
            if s != 200:
                log(f"purge {cid}: read HTTP {s}")
                break
            msgs = json.loads(b)
            if not msgs:
                break
            ids = [m["id"] for m in msgs]
            if len(ids) == 1:
                s2, _ = api("DELETE", f"/channels/{cid}/messages/{ids[0]}")
            else:
                s2, _ = api("POST", f"/channels/{cid}/messages/bulk-delete", {"messages": ids})
            log(f"purge {cid}: {s2} x{len(ids)}")
            if dry or s2 not in (200, 204):
                break
            total += len(ids)
            time.sleep(1.2)  # bulk-delete is aggressively rate-limited
    return total


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Organize + skin the Black Pearl Discord server")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--purge", action="store_true", help="bulk-delete ALL messages in the backfill channels")
    ap.add_argument("--purge-channels", default="",
                    help="comma-separated channel ids (default: the 5 backfill targets)")
    args = ap.parse_args(argv)
    if not TOKEN:
        raise SystemExit("DISCORD_BOT_TOKEN not set")
    organize(args.dry_run)
    if args.purge:
        default = ["1579416062250844234", "1579416099714367569", "1579268088673869964",
                   "1579416126197075979", "1579416029065646173"]
        ids = [x.strip() for x in args.purge_channels.split(",") if x.strip()] or default
        log(f"purging {len(ids)} channel(s) ...")
        log(f"purged {purge(ids, args.dry_run)} message(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

