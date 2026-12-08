#!/usr/bin/env python
"""Repair (or mint) the Black Pearl Discord webhooks — one LIVE webhook per route.

The raw backfill left **10 of 19 webhooks returning 404** (deleted channels),
which is why live Kraken calls and alerts were silently dropped. This script:

  1. reads the current webhook for each route key (SQLite ``discord_webhooks`` -> ``.env``)
  2. validates it (``GET /webhooks/{id}/{token}``) and checks it still points at the
     intended channel
  3. mints a *fresh* webhook in the target channel via the bot when it is dead
  4. upserts every working URL into ``data/discord_webhooks.db`` (what
     ``WebhookResolver`` reads) so no route is ever left dangling

Usage:
  python scripts/discord_repair_webhooks.py --dry-run
  python scripts/discord_repair_webhooks.py
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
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
UA = "BlackPearlWebhookRepair/1.0"
TOKEN = os.getenv("DISCORD_BOT_TOKEN", "").strip()
GID = os.getenv("DISCORD_GUILD_ID", "").strip() or "1579198784179536097"
DB_PATH = Path(os.getenv("DISCORD_WEBHOOK_DB", str(REPO / "data" / "discord_webhooks.db")))

#: route key -> (target channel id, channel label)
ROUTES: dict[str, tuple[str, str]] = {
    "live_calls":      ("1579416062250844234", "\u2694\ufe0f\u30fbprimary-calls"),
    "kraken_live":     ("1579834875865858188", "\U0001f419\u30fbkraken-live-calls"),
    "pnl_scorecards":  ("1579416099714367569", "\U0001f3c6\u30fbpnl-scorecards"),
    "daily_ledger":    ("1579416126197075979", "\U0001f4d2\u30fbdaily-ledger"),
    "announcements":   ("1579416029065646173", "\U0001f4e2\u30fbcaptains-dispatches"),
    "alerts":          ("1579416029065646173", "\U0001f4e2\u30fbcaptains-dispatches"),
    "news":            ("1579268088673869964", "\U0001f4e1\u30fbfleet-wire"),
    "public_btc":      ("1579268070214738022", "\U0001f4c8\u30fb15m-btc-calls"),
    "charts":          ("1579268138325774356", "\U0001f4ca\u30fbcharts-radar"),
    "admin_telemetry": ("1579268322678284388", "\U0001f916\u30fbbot-telemetry"),
    "vip_alerts":      ("1579268230655119414", "\U0001f514\u30fbvip-alerts-mirror"),
}


def log(m: str) -> None:
    print(f"[webhooks] {m}", flush=True)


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


def _parts(url: str) -> tuple[str, str] | None:
    m = re.search(r"/webhooks/(\d+)/([\w-]+)", url or "")
    return (m.group(1), m.group(2)) if m else None


#: themed webhook display names (the author line shown in Discord)
NAMES: dict[str, str] = {
    "live_calls": "\u2694\ufe0f Black Pearl \u00b7 Primary Calls",
    "kraken_live": "\U0001f419 Black Pearl \u00b7 Kraken Desk",
    "pnl_scorecards": "\U0001f3c6 Black Pearl \u00b7 PnL Scorecards",
    "daily_ledger": "\U0001f4d2 Black Pearl \u00b7 Daily Ledger",
    "announcements": "\U0001f4e2 Black Pearl \u00b7 Captain's Dispatches",
    "alerts": "\u26a0\ufe0f Black Pearl \u00b7 Storm Warnings",
    "news": "\U0001f4e1 Black Pearl \u00b7 Fleet Wire",
    "public_btc": "\U0001f4c8 Black Pearl \u00b7 15M BTC Calls",
    "charts": "\U0001f4ca Black Pearl \u00b7 Charts & Radar",
    "admin_telemetry": "\U0001f916 Black Pearl \u00b7 Telemetry",
    "vip_alerts": "\U0001f514 Black Pearl \u00b7 VIP Alerts",
}


def rename(url: str, name: str) -> bool:
    """Re-skin a webhook's display name (the author line)."""
    p = _parts(url)
    if not p:
        return False
    req = urllib.request.Request(
        f"{API}/webhooks/{p[0]}/{p[1]}", data=json.dumps({"name": name}).encode(), method="PATCH",
        headers={"User-Agent": UA, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310
            return r.status in (200, 204)
    except Exception:  # noqa: BLE001
        return False


def existing_urls() -> dict[str, str]:
    urls: dict[str, str] = {}
    if DB_PATH.exists():
        try:
            con = sqlite3.connect(str(DB_PATH))
            for key, url in con.execute("SELECT key, url FROM discord_webhooks"):
                urls[str(key)] = str(url)
            con.close()
        except Exception as exc:  # noqa: BLE001
            log(f"db read failed: {exc}")
    for key in ROUTES:
        if key not in urls:
            env = os.getenv(f"DISCORD_WEBHOOK_{key.upper()}", "").strip()
            if env:
                urls[key] = env
    return urls


def validate(url: str) -> tuple[bool, str]:
    """Return ``(alive, channel_id)``."""
    p = _parts(url)
    if not p:
        return False, ""
    try:
        req = urllib.request.Request(f"{API}/webhooks/{p[0]}/{p[1]}", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310
            return True, str((json.loads(r.read().decode()) or {}).get("channel_id", ""))
    except urllib.error.HTTPError:
        return False, ""
    except Exception:  # noqa: BLE001
        return False, ""


def mint(key: str, channel_id: str) -> str:
    s, b = api("POST", f"/channels/{channel_id}/webhooks", {"name": f"Black Pearl {key.upper()}"})
    if s in (200, 201):
        return str((json.loads(b) or {}).get("url", ""))
    log(f"mint {key} failed HTTP {s}: {b[:120]}")
    return ""


def save(urls: dict[str, str]) -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(DB_PATH))
    con.execute("CREATE TABLE IF NOT EXISTS discord_webhooks "
                "(key TEXT PRIMARY KEY, url TEXT, channel_id TEXT, channel_name TEXT, created_at TEXT)")
    for key, url in urls.items():
        ch, name = ROUTES.get(key, ("", ""))
        con.execute("INSERT INTO discord_webhooks(key,url,channel_id,channel_name,created_at) "
                    "VALUES (?,?,?,?,CURRENT_TIMESTAMP) "
                    "ON CONFLICT(key) DO UPDATE SET url=excluded.url, channel_id=excluded.channel_id, "
                    "channel_name=excluded.channel_name",
                    (key, url, ch, name))
    con.commit()
    con.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Repair/mint the Black Pearl Discord webhooks")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="re-mint every route even if alive")
    args = ap.parse_args(argv)
    if not TOKEN:
        raise SystemExit("DISCORD_BOT_TOKEN not set")
    current = existing_urls()
    repaired: dict[str, str] = {}
    table: list[str] = []
    for key, (chan, label) in ROUTES.items():
        url = current.get(key, "")
        alive, ch = validate(url)
        ok = bool(alive and (not ch or ch == chan))
        if (not ok) or args.force:
            if alive and ch and ch != chan:
                log(f"{key}: webhook points at {ch}, want {chan} -> re-mint")
            if args.dry_run:
                table.append(f"{key:16} DEAD   -> would mint in {label}")
                continue
            new = mint(key, chan)
            if new:
                repaired[key] = new
                table.append(f"{key:16} FIXED  -> {label}")
            else:
                table.append(f"{key:16} FAILED -> {label}")
        else:
            repaired[key] = url
            table.append(f"{key:16} OK     -> {label}")
    if not args.dry_run:
        save(repaired)
        for key, url in repaired.items():
            name = NAMES.get(key, f"Black Pearl {key.upper()}")
            if url and rename(url, name):
                table.append(f"{key:16} renamed -> {name}")
    log("\n" + "\n".join(table))
    log(f"{len(repaired)}/{len(ROUTES)} routes live" + (" (dry-run)" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

