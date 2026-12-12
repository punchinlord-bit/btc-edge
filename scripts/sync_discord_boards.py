#!/usr/bin/env python
"""Publish / edit-in-place the Black Pearl server boards (Welcome, Ship Code, FAQ).

Idempotent: every board message's Discord id and content digest are stored in
``data/discord_board_state.json``. A re-run GETs each stored message and

* does nothing when the digest is unchanged (no-op),
* ``PATCH``es it in place when the content changed,
* re-posts only if the stored message was deleted (404).

Content lives in ``config/discord_server_boards.json``. Two pieces are built from
real data: the FAQ chart ``data/entries_by_hour_et.png`` (settled crew entries in
``wager_grades.db`` by hour ET) and the Welcome "Example Dispatch" (the most recent
settled crew call, win or loss — never cherry-picked).

Pre-flight validation enforces Discord limits (content <= 2000, title <= 256,
description <= 4096, field value <= 1024, <= 25 fields, <= 10 embeds, <= 6000
chars across a message's embeds) and every post disables all mentions.

Usage::

    python scripts/sync_discord_boards.py            # dry run (default)
    python scripts/sync_discord_boards.py --apply
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.chdir(ROOT)

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

import httpx  # noqa: E402

from btc_edge.discord_cards import kalshi_urls, ticker_close_label, ticker_timeframe  # noqa: E402

CONFIG = ROOT / "config" / "discord_server_boards.json"
STATE = ROOT / "data" / "discord_board_state.json"
CHART = ROOT / "data" / "entries_by_hour_et.png"
GRADES_DB = ROOT / "data" / "wager_grades.db"
API = "https://discord.com/api/v10"
ET = dt.timezone(dt.timedelta(hours=-5), "ET")

LIMITS = {"content": 2000, "title": 256, "description": 4096, "field_name": 256,
          "field_value": 1024, "fields": 25, "footer": 2048, "embeds": 10, "total": 6000}
_TICK = re.compile(r"^KX[A-Z0-9]+-(\d{2})([A-Z]{3})(\d{2})(\d{2})(\d{2})?")
_MON = {m: i for i, m in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1)}


# --------------------------------------------------------------------------- #
# Real-data pieces
# --------------------------------------------------------------------------- #
def _window_close(ticker: str) -> dt.datetime | None:
    m = _TICK.match(str(ticker or "").upper())
    if not m or m.group(2) not in _MON:
        return None
    try:
        return dt.datetime(2000 + int(m.group(1)), _MON[m.group(2)], int(m.group(3)),
                           int(m.group(4)), int(m.group(5) or 0), tzinfo=ET)
    except ValueError:
        return None


def crew_entries() -> list[dict[str, Any]]:
    """Settled grades the crew actually held (WIN/LOSS). PUSH = not entered."""
    con = sqlite3.connect(f"file:{GRADES_DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute(
        "SELECT * FROM wager_grade_announcements WHERE verdict IN ('WIN','LOSS') ORDER BY graded_at")]
    con.close()
    return rows


def entry_hour_counts(rows: list[dict[str, Any]]) -> tuple[Counter, int, str]:
    """Hour (ET) of the market window entered = hour containing the minute before close."""
    counts: Counter = Counter()
    for r in rows:
        close = _window_close(r["ticker"])
        if close is None:
            continue
        counts[(close - dt.timedelta(minutes=1)).hour] += 1
    n = sum(counts.values())
    first = dt.datetime.fromtimestamp(rows[0]["graded_at"], ET) if rows else None
    last = dt.datetime.fromtimestamp(rows[-1]["graded_at"], ET) if rows else None
    span = f"{first:%b %-d} – {last:%b %-d, %Y}" if first and os.name != "nt" else (
        f"{first.strftime('%b')} {first.day} – {last.strftime('%b')} {last.day}, {last.year}" if first else "—")
    return counts, n, span


def _hour_label(h: int) -> str:
    return f"{(h % 12) or 12}{'a' if h < 12 else 'p'}"


def busiest_sentence(counts: Counter) -> str:
    if not counts:
        return "Not enough settled history yet."
    # best 3-hour block (wraps midnight)
    best = max(range(24), key=lambda h: sum(counts.get((h + i) % 24, 0) for i in range(3)))
    total = sum(counts.values())
    block = sum(counts.get((best + i) % 24, 0) for i in range(3))
    top = counts.most_common(1)[0]
    end = (best + 3) % 24
    return (f"The busiest stretch has been **{_hour_label(best)}–{_hour_label(end)} ET** "
            f"({block} of {total} crew entries), and the single busiest hour is "
            f"**{_hour_label(top[0])} ET**. Calls can fire at any hour.")


def render_chart(counts: Counter, n: int, span: str, path: Path = CHART) -> str:
    """Dark-mode single-series bar chart. Returns a data digest (not file bytes)."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    surface, cyan, gold = "#111827", "#00E5FF", "#D4AF37"
    ink, ink2, grid = "#F3F4F6", "#9CA3AF", "#263042"
    hours = list(range(24))
    vals = [counts.get(h, 0) for h in hours]
    ymax = max(vals + [1])

    fig = plt.figure(figsize=(10, 5.2), dpi=150, facecolor=surface)
    ax = fig.add_axes((0.07, 0.13, 0.9, 0.66), facecolor=surface)
    # 0.78 width leaves a clear surface gap between adjacent bars.
    ax.bar(hours, vals, width=0.78, color=cyan, linewidth=0, zorder=3)
    peak = max(hours, key=lambda h: vals[h])
    ax.text(peak, vals[peak] + ymax * 0.03, f"{vals[peak]}", ha="center", va="bottom",
            color=ink, fontsize=10, fontweight="bold")
    ax.set_xlim(-0.7, 23.7)
    ax.set_ylim(0, ymax * 1.15)
    ax.set_xticks(hours[::3])
    ax.set_xticklabels([_hour_label(h) for h in hours[::3]], color=ink2, fontsize=9)
    ax.tick_params(axis="y", colors=ink2, labelsize=9, length=0)
    ax.tick_params(axis="x", length=0)
    ax.yaxis.grid(True, color=grid, linewidth=0.8)
    ax.set_axisbelow(True)
    for s in ax.spines.values():
        s.set_visible(False)
    ax.set_ylabel("Crew entries", color=ink2, fontsize=9)
    ax.set_xlabel("Hour of day (ET)", color=ink2, fontsize=9)
    fig.text(0.07, 0.93, "Entries by Time of Day (ET)", color=ink, fontsize=16, fontweight="bold")
    fig.text(0.07, 0.875, f"Settled Black Pearl crew entries · {span} · n = {n} · hour of market window entered",
             color=ink2, fontsize=9)
    fig.add_artist(plt.Line2D([0.07, 0.17], [0.86, 0.86], color=gold, linewidth=2))
    fig.text(0.97, 0.02, "THE BLACK PEARL", color=gold, fontsize=8, ha="right", alpha=0.9)
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, facecolor=surface, metadata={"Software": None})
    plt.close(fig)
    return hashlib.sha256(json.dumps([vals, n, span]).encode()).hexdigest()[:16]


def example_dispatch(rows: list[dict[str, Any]], colors: dict[str, int]) -> dict[str, Any]:
    """Most recent settled-at-expiry crew call (win OR loss), as a historical card."""
    pick = next((r for r in reversed(rows) if r["close_type"] == "settled"), rows[-1])
    m = re.search(r"\((YES|NO)\s*@\s*(\d+)¢", pick["card"] or "")
    side = (m.group(1) if m else "YES").upper()
    entry = f"{m.group(2)}¢" if m else "—"
    exact, _series = kalshi_urls(pick["ticker"])
    net = int(pick["net_pnl_cents"] or 0) / 100.0
    result = f"{'✅ WIN' if net > 0 else '❌ LOSS'} · {'+' if net > 0 else '-'}${abs(net):,.2f} real crew net"
    arrow = "⬆️ YES · UP" if side == "YES" else "⬇️ NO · DOWN"
    return {
        "color": colors["obsidian"],
        "title": f"🗂️ EXAMPLE DISPATCH · PAST CALL ({ticker_timeframe(pick['ticker'])})",
        "description": ("This is what a call card looks like. It is a **real past call** from the ledger "
                        "(the most recent settled one), **not a current call**."),
        "fields": [
            {"name": "🎯 Direction", "value": arrow, "inline": True},
            {"name": "⏱️ Market closed", "value": ticker_close_label(pick["ticker"]) or "—", "inline": True},
            {"name": "💰 Entry", "value": entry, "inline": True},
            {"name": "📈 Ticker", "value": f"`{pick['ticker']}`", "inline": False},
            {"name": "🏁 Result", "value": result, "inline": False},
            {"name": "🔗 Kalshi", "value": f"[Open this contract]({exact})", "inline": False},
        ],
        "footer": {"text": "Historical example only · Not financial advice · Any call can lose."},
    }


# --------------------------------------------------------------------------- #
# Build + validate
# --------------------------------------------------------------------------- #
_MASS = re.compile(r"@(everyone|here)", re.I)


def _subst(text: str, ctx: dict[str, str]) -> str:
    def rep(m: re.Match) -> str:
        key = m.group(1)
        if key.startswith("ch:"):
            return f"<#{ctx['channels'][key[3:]]}>"
        return str(ctx[key])
    return re.sub(r"\{\{([a-z_:]+)\}\}", rep, text)


def build_messages(cfg: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows = crew_entries()
    counts, n, span = entry_hour_counts(rows)
    chart_digest = render_chart(counts, n, span)
    ctx = {"channels": cfg["channels"], "busiest": busiest_sentence(counts), "n_entries": n, "span": span}
    colors = cfg["colors"]
    out = []
    for board in cfg["boards"]:
        for msg in board["messages"]:
            embeds = []
            for e in msg["embeds"]:
                if e.get("dynamic") == "example_dispatch":
                    embeds.append(example_dispatch(rows, colors))
                    continue
                emb: dict[str, Any] = {"color": colors.get(e.get("color", "gold"), colors["gold"])}
                for k in ("title", "description"):
                    if e.get(k):
                        emb[k] = _subst(e[k], ctx)
                if e.get("fields"):
                    emb["fields"] = [{"name": _subst(f["name"], ctx), "value": _subst(f["value"], ctx),
                                      "inline": bool(f.get("inline"))} for f in e["fields"]]
                if e.get("footer"):
                    emb["footer"] = {"text": _subst(e["footer"], ctx)}
                if e.get("image"):
                    emb["image"] = {"url": e["image"]}
                embeds.append(emb)
            payload: dict[str, Any] = {"content": "", "embeds": embeds, "allowed_mentions": {"parse": []}}
            if msg.get("buttons"):
                payload["components"] = [{"type": 1, "components": [
                    {"type": 2, "style": 5, "label": b["label"][:80], "url": b["url"]}
                    for b in msg["buttons"][:5]]}]
            attach = msg.get("attachment")
            digest_src = json.dumps(payload, sort_keys=True) + (chart_digest if attach else "")
            out.append({"key": msg["key"], "board": board["key"],
                        "channel_id": cfg["channels"][board["channel"]], "payload": payload,
                        "attachment": attach,
                        "digest": hashlib.sha256(digest_src.encode()).hexdigest()[:20]})
    return out, {"n_entries": n, "span": span, "busiest": ctx["busiest"], "chart_digest": chart_digest}


def validate(msg: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    p = msg["payload"]
    if len(p.get("content") or "") > LIMITS["content"]:
        errs.append("content > 2000")
    if len(p["embeds"]) > LIMITS["embeds"]:
        errs.append("> 10 embeds")
    total = 0
    blob = json.dumps(p, ensure_ascii=False)
    if _MASS.search(blob):
        errs.append("contains @everyone/@here")
    if p.get("allowed_mentions") != {"parse": []}:
        errs.append("mentions not disabled")
    for i, e in enumerate(p["embeds"]):
        t, d = e.get("title", ""), e.get("description", "")
        if len(t) > LIMITS["title"]:
            errs.append(f"embed {i} title {len(t)} > 256")
        if len(d) > LIMITS["description"]:
            errs.append(f"embed {i} description {len(d)} > 4096")
        fields = e.get("fields", [])
        if len(fields) > LIMITS["fields"]:
            errs.append(f"embed {i} > 25 fields")
        for f in fields:
            if len(f["name"]) > LIMITS["field_name"] or len(f["value"]) > LIMITS["field_value"]:
                errs.append(f"embed {i} field '{f['name'][:20]}' too long")
            if not f["value"].strip():
                errs.append(f"embed {i} field '{f['name'][:20]}' empty")
        ft = (e.get("footer") or {}).get("text", "")
        if len(ft) > LIMITS["footer"]:
            errs.append(f"embed {i} footer too long")
        total += len(t) + len(d) + len(ft) + sum(len(f["name"]) + len(f["value"]) for f in fields)
    if total > LIMITS["total"]:
        errs.append(f"embeds total {total} > 6000")
    for row in p.get("components", []):
        for b in row["components"]:
            if not str(b.get("url", "")).startswith("https://"):
                errs.append("button url must be https")
    if msg["attachment"] and not (CHART.parent / msg["attachment"]).exists():
        errs.append("attachment missing")
    msg["chars"] = total
    return errs


# --------------------------------------------------------------------------- #
# Discord I/O
# --------------------------------------------------------------------------- #
class Discord:
    def __init__(self) -> None:
        token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
        if not token:
            raise SystemExit("DISCORD_BOT_TOKEN missing")
        self.cli = httpx.Client(timeout=20, headers={"Authorization": f"Bot {token}",
                                                     "User-Agent": "BlackPearlBoards/1.0"})

    def call(self, method: str, path: str, *, payload: dict | None = None,
             attachment: str | None = None) -> httpx.Response:
        for _ in range(6):
            if attachment:
                body = dict(payload or {})
                body["attachments"] = [{"id": 0, "filename": attachment}]
                fpath = CHART.parent / attachment
                with open(fpath, "rb") as fh:
                    r = self.cli.request(method, API + path,
                                         data={"payload_json": json.dumps(body)},
                                         files={"files[0]": (attachment, fh.read(), "image/png")})
            elif payload is not None:
                r = self.cli.request(method, API + path, json=payload)
            else:
                r = self.cli.request(method, API + path)
            if r.status_code == 429:
                time.sleep(float(r.json().get("retry_after", 1)) + 0.25)
                continue
            if r.status_code >= 500:
                time.sleep(2)
                continue
            if r.headers.get("x-ratelimit-remaining") == "0":
                time.sleep(float(r.headers.get("x-ratelimit-reset-after", "1")) + 0.1)
            return r
        return r


def load_state() -> dict[str, Any]:
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"messages": {}}


def save_state(state: dict[str, Any]) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, STATE)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="publish/edit (default: dry run)")
    ap.add_argument("--dry-run", action="store_true", help="explicit dry run (the default)")
    args = ap.parse_args()

    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    msgs, info = build_messages(cfg)
    print(f"chart: {CHART.relative_to(ROOT)} · n={info['n_entries']} · {info['span']}")
    print(f"busiest: {info['busiest']}")
    bad = 0
    state = load_state()
    dc = Discord()
    print(f"\n{'board':9}{'message':14}{'channel':22}{'embeds':>7}{'chars':>7}  action")
    plan = []
    for m in msgs:
        errs = validate(m)
        prev = state["messages"].get(m["key"])
        if prev and prev.get("channel_id") == m["channel_id"]:
            r = dc.call("GET", f"/channels/{m['channel_id']}/messages/{prev['message_id']}")
            if r.status_code == 404:
                action = "POST (stored message deleted)"
            elif r.status_code != 200:
                action = f"ERROR GET {r.status_code}"
                errs.append(action)
            else:
                action = "no-op" if prev.get("digest") == m["digest"] else "PATCH"
        else:
            action = "POST"
        plan.append((m, action))
        print(f"{m['board']:9}{m['key']:14}{m['channel_id']:22}{len(m['payload']['embeds']):>7}"
              f"{m['chars']:>7}  {action}{'  ERR: ' + '; '.join(errs) if errs else ''}")
        bad += len(errs)
    if bad:
        print(f"\n{bad} validation error(s) — nothing published.")
        return 1
    print("\nvalidation: 0 errors")
    if not args.apply:
        print("DRY RUN — nothing published. Re-run with --apply.")
        return 0

    done = Counter()
    for m, action in plan:
        path = f"/channels/{m['channel_id']}/messages"
        if action == "no-op":
            done["no-op"] += 1
            continue
        if action == "PATCH":
            mid = state["messages"][m["key"]]["message_id"]
            r = dc.call("PATCH", f"{path}/{mid}", payload=m["payload"], attachment=m["attachment"])
        else:
            r = dc.call("POST", path, payload=m["payload"], attachment=m["attachment"])
        if r.status_code not in (200, 201):
            print(f"FAILED {action} {m['key']}: HTTP {r.status_code} {r.text[:200]}")
            return 1
        mid = r.json()["id"]
        state["messages"][m["key"]] = {"channel_id": m["channel_id"], "message_id": mid,
                                       "digest": m["digest"], "updated_at": time.time()}
        save_state(state)
        done[action.split()[0]] += 1
        print(f"  {action.split()[0]:5} {m['key']} -> message {mid}")
        time.sleep(1.0)
    print(f"\nDONE {dict(done)} · state -> {STATE.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
