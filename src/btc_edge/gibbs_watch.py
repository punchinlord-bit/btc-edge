"""Mr. Gibbs' Watch — a free, public, append-in-place live read of the Kalshi BTC 15m window.

Standalone and read-only: it never imports or calls trading, sizing, gating or order
code. Inputs are polled over HTTP (Kalshi public market data, the engine's local
telemetry endpoint for the CF RTI proxy, and Coinbase spot), so the engine is never
blocked or restarted by this process.

Every number shown is computed here in Python. DeepSeek only writes prose from a
facts JSON; if its text contains any number that is not in the facts, or the call
times out or errors, a deterministic template is used instead.

One Discord card is posted per 15-minute window and edited in place (PATCH) as the
window develops; a fresh chart replaces the old one on every edit.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import logging
import math
import os
import re
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger("gibbs_watch")

ET = ZoneInfo("America/New_York")
KALSHI_API = "https://api.elections.kalshi.com/trade-api/v2"
COINBASE_TICKER = "https://api.exchange.coinbase.com/products/BTC-USD/ticker"
TELEMETRY_URL = "http://127.0.0.1:8080/api/btc-15m/telemetry"
DEEPSEEK_URL = "https://api.deepseek.com"
DEEPSEEK_MODEL = "deepseek-flash"

TITLE = "🧭 MR. GIBBS' WATCH — LIVE WINDOW LOG"
FOOTER = ("Mr. Gibbs' Watch · Free Live AI Read (DeepSeek) · Not financial advice · "
          "Paid Whale/Kraken auto-calls at blackpearlbtc.com")
CHART_NAME = "gibbs_watch.png"
COLOR_UP, COLOR_DOWN, COLOR_FLAT = 0x00E5FF, 0xF59E0B, 0xD4AF37

# Shift-detection thresholds
MOVE_USD = 35.0
KALSHI_SHIFT_CENTS = 8
FINAL_SEC = 180
COOLDOWN_SEC = 60
MAX_UPDATES = 6
DIVERGENCE_PTS = 6
# Timeline limits
DESC_CAP = 3800
KEEP_SHIFTS = 4
# Loop cadence
TICK_SEC = 5
REFRESH_SEC = 60
LLM_TIMEOUT_SEC = 12.0
BOOK_WAIT_SEC = 60


# --------------------------------------------------------------------------- #
# Formatting helpers
# --------------------------------------------------------------------------- #
def usd(x: float, sign: bool = False) -> str:
    s = f"${abs(x):,.2f}"
    if sign:
        return ("+" if x >= 0 else "-") + s
    return ("-" + s) if x < 0 else s


def usd0(x: float) -> str:
    return f"${abs(x):,.0f}"


def et_label(ts: float) -> str:
    t = dt.datetime.fromtimestamp(ts, ET)
    return f"{(t.hour % 12) or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def mmss(sec: float) -> str:
    sec = max(0, int(sec))
    return f"{sec // 60}m {sec % 60:02d}s"


def norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def window_for(now: float) -> tuple[float, float]:
    """(open, close) of the 15-minute window containing ``now`` (boundaries are UTC-aligned)."""
    close = (int(now) // 900 + 1) * 900
    return close - 900.0, float(close)


def kxbtc15m_ticker(close_ts: float) -> str:
    t = dt.datetime.fromtimestamp(close_ts, ET)
    return f"KXBTC15M-{t:%y}{t.strftime('%b').upper()}{t:%d}{t:%H%M}-{t:%M}"


def kxbtcd_event(hour_close_ts: float) -> str:
    t = dt.datetime.fromtimestamp(hour_close_ts, ET)
    return f"KXBTCD-{t:%y}{t.strftime('%b').upper()}{t:%d}{t:%H}"


def realized_sigma(series: list[tuple[float, float]], lookback: float = 1200.0) -> float | None:
    """Per-sqrt-second volatility of the index proxy from recent ticks (dollars)."""
    if len(series) < 8:
        return None
    t_end = series[-1][0]
    pts = [(t, p) for t, p in series if t >= t_end - lookback]
    if len(pts) < 8:
        return None
    var = 0.0
    dur = 0.0
    for (t0, p0), (t1, p1) in zip(pts, pts[1:]):
        d = t1 - t0
        if d <= 0 or d > 120:
            continue
        var += (p1 - p0) ** 2
        dur += d
    if dur <= 0:
        return None
    return max(math.sqrt(var / dur), 0.5)


# --------------------------------------------------------------------------- #
# Snapshot + facts (all math lives here)
# --------------------------------------------------------------------------- #
@dataclass
class Snapshot:
    now: float
    ticker: str
    open_ts: float
    close_ts: float
    strike: float
    brti: float
    yes_bid: int
    yes_ask: int
    no_bid: int
    no_ask: int
    sigma: float
    coinbase: float | None = None
    hourly: list[dict[str, Any]] = field(default_factory=list)

    @property
    def gap(self) -> float:
        return self.brti - self.strike

    @property
    def t_left(self) -> float:
        return max(0.0, self.close_ts - self.now)

    @property
    def swing(self) -> float:
        return self.sigma * math.sqrt(max(self.t_left, 1.0))

    @property
    def p_up(self) -> float:
        return norm_cdf(self.gap / self.swing)

    @property
    def yes_mid(self) -> float:
        return (self.yes_bid + self.yes_ask) / 2.0

    @property
    def book_ready(self) -> bool:
        return 0 < self.yes_bid and self.yes_ask < 100 and self.yes_ask >= self.yes_bid

    def core(self) -> dict[str, float]:
        return {"ts": self.now, "brti": self.brti, "gap": self.gap, "yes_mid": self.yes_mid,
                "p_up": self.p_up}


def lean_of(snap: Snapshot) -> dict[str, Any]:
    p = snap.p_up
    side = "UP" if p >= 0.5 else "DOWN"
    # honest range: same read with the typical swing 25% wider / 20% narrower
    a = norm_cdf(snap.gap / (snap.swing * 1.25))
    b = norm_cdf(snap.gap / (snap.swing * 0.8))
    lo, hi = sorted((a, b) if side == "UP" else (1 - a, 1 - b))
    lo_pct, hi_pct = round(lo * 100), round(hi * 100)
    if hi < 0.58:
        text = "No clear lean, coin-flip territory. Sitting tight"
        side = "FLAT"
    elif lo_pct == hi_pct:
        text = f"{side.title()} ~{lo_pct}%, not a sure thing"
    else:
        text = f"{side.title()} ~{lo_pct}–{hi_pct}%, not a sure thing"
    return {"side": side, "lo": lo_pct, "hi": hi_pct, "text": text, "strength": max(p, 1 - p)}


def build_facts(snap: Snapshot) -> dict[str, Any]:
    lean = lean_of(snap)
    kalshi_up = snap.yes_mid
    model_up = round(snap.p_up * 100)
    div = model_up - round(kalshi_up)
    flag = abs(div) >= DIVERGENCE_PTS
    if flag:
        cheap = "Up" if div > 0 else "Down"
        edge = (f"Model has Up at {model_up}% vs Kalshi ~{round(kalshi_up)}%, a {abs(div)} pt gap; "
                f"{cheap} looks cheap on Kalshi by our math")
    else:
        edge = f"Model ({model_up}% Up) and Kalshi (~{round(kalshi_up)}% Up) roughly agree. No edge, sitting tight"
    why: list[str] = []
    if flag:
        why.append("Our model is a simple random-walk read on recent volatility; it does not see order flow or news")
        if snap.coinbase is not None and abs(snap.coinbase - snap.brti) >= 5:
            cb_gap = snap.coinbase - snap.brti
            why.append(f"Coinbase is {usd(abs(cb_gap))} {'above' if cb_gap > 0 else 'below'} the CF RTI proxy, "
                       "and Kalshi settles on CF RTI, not Coinbase")
        if snap.t_left > 600:
            why.append(f"Plenty of time left; one typical swing is about ±{usd0(snap.swing)}")
        why.append(f"A {abs(div)} pt gap against live money often means traders see something the tape has not shown yet")
    away = abs(snap.gap)
    k = away / snap.swing if snap.swing else 0.0
    if snap.gap >= 0:
        flip = (f"BTC falling below {usd(snap.strike)} flips it to Down. That is {usd(away)} away; "
                f"a typical move over the time left is about ±{usd0(snap.swing)}")
    else:
        flip = (f"BTC climbing above {usd(snap.strike)} flips it to Up. That is {usd(away)} away; "
                f"a typical move over the time left is about ±{usd0(snap.swing)}")
    pay_side = lean["side"] if lean["side"] != "FLAT" else ("UP" if snap.p_up >= 0.5 else "DOWN")
    ask = snap.yes_ask if pay_side == "UP" else snap.no_ask
    payout = (f"At {ask}¢, {pay_side.title()} pays ~{100 - ask}¢ gross per contract / "
              f"costs {ask}¢ if it loses")
    facts = {
        "window": f"{et_label(snap.open_ts)}–{et_label(snap.close_ts)} ET",
        "ticker": snap.ticker,
        "time_left": mmss(snap.t_left),
        "strike": usd(snap.strike),
        "btc_cf_rti_proxy": usd(snap.brti),
        "gap_vs_strike": usd(snap.gap, sign=True),
        "btc_is": "above" if snap.gap >= 0 else "below",
        "kalshi_yes": f"{snap.yes_bid}–{snap.yes_ask}¢",
        "kalshi_no": f"{snap.no_bid}–{snap.no_ask}¢",
        "kalshi_up_pct": f"{round(kalshi_up)}%",
        "model_up_pct": f"{model_up}%",
        "lean_side": lean["side"],
        "lean_text": lean["text"],
        "divergence_pts": abs(div),
        "divergence_flag": flag,
        "edge_text": edge,
        "why_kalshi_might_be_right": why,
        "flip_text": flip,
        "flip_level": usd(snap.strike),
        "distance_in_swings": f"{k:.1f}",
        "typical_swing": f"±{usd0(snap.swing)}",
        "payout_text": payout,
    }
    if snap.coinbase is not None:
        facts["coinbase_spot"] = usd(snap.coinbase)
        facts["coinbase_vs_cf_rti"] = usd(snap.coinbase - snap.brti, sign=True)
    return facts


def shift_changes(prev: dict[str, float], snap: Snapshot) -> tuple[list[str], str]:
    """Python-written list of what changed since the last update, plus the lean trend."""
    ch: list[str] = []
    d = snap.brti - prev["brti"]
    if abs(d) >= 1:
        ch.append(f"BTC {'jumped' if d > 0 else 'dipped'} {usd(abs(d))} to {usd(snap.brti)}")
    if (prev["gap"] >= 0) != (snap.gap >= 0):
        ch.append(f"BTC crossed the {usd(snap.strike)} strike and is now {'above' if snap.gap >= 0 else 'below'} it")
    dy = snap.yes_mid - prev["yes_mid"]
    if abs(dy) >= 1:
        ch.append(f"Kalshi Yes repriced {round(prev['yes_mid'])}¢ → {round(snap.yes_mid)}¢")
    if snap.t_left <= FINAL_SEC:
        ch.append(f"Final {mmss(snap.t_left)} of the window")
    before = max(prev["p_up"], 1 - prev["p_up"])
    after = max(snap.p_up, 1 - snap.p_up)
    flipped = (prev["p_up"] >= 0.5) != (snap.p_up >= 0.5)
    if flipped:
        trend = "flipped"
    elif after - before >= 0.03:
        trend = "stronger"
    elif before - after >= 0.03:
        trend = "weaker"
    else:
        trend = "about the same"
    return ch, trend


# --------------------------------------------------------------------------- #
# Shift detection
# --------------------------------------------------------------------------- #
def shift_reason(last: dict[str, float] | None, snap: Snapshot, now: float, last_llm_ts: float,
                 n_updates: int, final_done: bool) -> str | None:
    """Return why a shift update should be appended now, or None.

    Triggers: BTC moved >= $35 since the last update or crossed the strike; Kalshi Yes
    moved >= 8¢; or the window entered its final 3 minutes. A 60s cooldown between
    DeepSeek calls applies unless the strike is crossed inside the final 3 minutes.
    At most ``MAX_UPDATES`` shifts per window.
    """
    if last is None or n_updates >= MAX_UPDATES or snap.t_left <= 0:
        return None
    in_final = snap.t_left <= FINAL_SEC
    crossed = (last["gap"] >= 0) != (snap.gap >= 0)
    if now - last_llm_ts < COOLDOWN_SEC and not (crossed and in_final):
        return None
    if crossed:
        return "cross"
    if in_final and not final_done:
        return "final3"
    if abs(snap.brti - last["brti"]) >= MOVE_USD:
        return "move"
    if abs(snap.yes_mid - last["yes_mid"]) >= KALSHI_SHIFT_CENTS:
        return "kalshi"
    return None


# --------------------------------------------------------------------------- #
# Timeline + embed
# --------------------------------------------------------------------------- #
def render_description(window_line: str, initial: dict[str, str], updates: list[dict[str, str]],
                       settled: str | None = None, cap: int = DESC_CAP) -> str:
    """Initial read + appended shift lines (+ settled stamp), capped under ``cap`` chars.

    When over the cap, keep the initial read and the most recent ``KEEP_SHIFTS`` shifts.
    """
    def build(shifts: list[dict[str, str]], trimmed: int, init_text: str) -> str:
        parts = [window_line, "", f"**{initial['ts']} ET — Initial Read**", init_text]
        if trimmed:
            parts += ["", f"_…{trimmed} earlier shift{'s' if trimmed != 1 else ''} trimmed_"]
        for u in shifts:
            parts += ["", f"**{u['ts']} ET — Shift:** {u['text']}"]
        if settled:
            parts += ["", settled]
        return "\n".join(parts)

    text = build(updates, 0, initial["text"])
    if len(text) <= cap:
        return text
    keep = updates[-KEEP_SHIFTS:]
    text = build(keep, len(updates) - len(keep), initial["text"])
    if len(text) <= cap:
        return text
    over = len(text) - cap + 1
    return build(keep, len(updates) - len(keep), initial["text"][: max(0, len(initial["text"]) - over - 1)] + "…")


def hourly_block(rows: list[dict[str, Any]]) -> str:
    lines = ["Strike       Kalshi Yes   Model"]
    for r in rows:
        lines.append(f"{usd(r['strike']):<12} {r['yes']:<12} {r['model']}")
    return "```\n" + "\n".join(lines) + "\n```"


def build_embed(snap: Snapshot, facts: dict[str, Any], description: str, closed: bool = False) -> dict[str, Any]:
    side = facts["lean_side"]
    color = COLOR_UP if side == "UP" else COLOR_DOWN if side == "DOWN" else COLOR_FLAT
    fields = [
        {"name": "🎯 Target (strike)", "value": facts["strike"], "inline": True},
        {"name": "₿ BTC (CF RTI proxy)", "value": f"{facts['btc_cf_rti_proxy']} · gap {facts['gap_vs_strike']}",
         "inline": True},
        {"name": "⏳ Time left", "value": "Closed" if closed else facts["time_left"], "inline": True},
        {"name": "🏛️ Kalshi", "value": f"Yes {facts['kalshi_yes']} · No {facts['kalshi_no']} "
                                       f"(≈{facts['kalshi_up_pct']} Up)", "inline": True},
        {"name": "🧮 Model", "value": f"{facts['model_up_pct']} Up · swing {facts['typical_swing']}",
         "inline": True},
    ]
    if "coinbase_spot" in facts:
        fields.append({"name": "🪙 Coinbase", "value": f"{facts['coinbase_spot']} ({facts['coinbase_vs_cf_rti']} vs RTI)",
                       "inline": True})
    if snap.hourly and not closed:
        fields.append({"name": "🕐 Hourly read (top of the hour)", "value": hourly_block(snap.hourly)[:1024],
                       "inline": False})
    return {
        "title": TITLE,
        "description": description,
        "color": color,
        "fields": fields,
        "image": {"url": f"attachment://{CHART_NAME}"},
        "footer": {"text": FOOTER},
        "timestamp": dt.datetime.fromtimestamp(snap.now, dt.timezone.utc).isoformat(),
    }


RADAR_TITLE = "📡 15M BTC RADAR"
RADAR_FOOTER = "Free live radar · Not financial advice · Paid Whale/Kraken auto-calls at blackpearlbtc.com"
_RADAR_FIELDS = ("🎯", "₿", "⏳", "🏛️", "🧮")


def build_radar_embed(snap: Snapshot, facts: dict[str, Any], *, closed: bool = False,
                      settled_line: str | None = None, deck_channel_id: str | None = None) -> dict[str, Any]:
    """Compact live card for a busy chat channel: market state + chart, no AI prose."""
    lines = [f"Window **{facts['window']}** · `{snap.ticker}`"]
    if settled_line:
        lines.append(settled_line)
    elif not closed:
        lines.append(f"Model lean: **{facts['lean_text']}**")
    if deck_channel_id:
        lines.append(f"Full live read from Mr. Gibbs: <#{deck_channel_id}>")
    embed = build_embed(snap, facts, "\n".join(lines), closed=closed)
    embed["title"] = RADAR_TITLE
    embed["fields"] = [f for f in embed["fields"] if f["name"].startswith(_RADAR_FIELDS)]
    embed["footer"] = {"text": RADAR_FOOTER}
    return embed


def card_payload(embed: dict[str, Any]) -> dict[str, Any]:
    return {"content": "", "embeds": [embed], "allowed_mentions": {"parse": []}}


def multipart_request(payload: dict[str, Any], png: bytes) -> tuple[dict[str, str], dict[str, Any]]:
    """Multipart body for POST or PATCH that leaves exactly ONE chart on the message.

    On PATCH, ``attachments`` lists what the message keeps; naming only the new upload
    (id 0 -> files[0]) drops every earlier chart, so images never pile up.
    """
    body = dict(payload)
    body["attachments"] = [{"id": 0, "filename": CHART_NAME}]
    return {"payload_json": json.dumps(body)}, {"files[0]": (CHART_NAME, png, "image/png")}


def embed_chars(embed: dict[str, Any]) -> int:
    n = len(embed.get("title", "")) + len(embed.get("description", ""))
    n += len((embed.get("footer") or {}).get("text", ""))
    n += sum(len(f["name"]) + len(f["value"]) for f in embed.get("fields", []))
    return n


# --------------------------------------------------------------------------- #
# Chart
# --------------------------------------------------------------------------- #
def render_chart(series: list[tuple[float, float]], strike: float, open_ts: float, close_ts: float,
                 markers: list[float], settled: float | None = None) -> bytes:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    surface, cyan, gold, ink, ink2, grid = "#111827", "#00E5FF", "#D4AF37", "#F3F4F6", "#9CA3AF", "#263042"
    pts = sorted((t, p) for t, p in series if open_ts - 60 <= t <= close_ts + 5)
    fig = plt.figure(figsize=(8, 3.6), dpi=120, facecolor=surface)
    ax = fig.add_axes((0.11, 0.14, 0.86, 0.72), facecolor=surface)
    if pts:
        xs = [(t - open_ts) / 60 for t, _ in pts]
        ys = [p for _, p in pts]
        ax.plot(xs, ys, color=cyan, linewidth=2, zorder=3)
        ax.scatter([xs[-1]], [ys[-1]], s=36, color=cyan, zorder=4, edgecolors=surface, linewidths=2)
        ax.annotate(usd(ys[-1]), (xs[-1], ys[-1]), xytext=(6, 6), textcoords="offset points",
                    color=ink, fontsize=9, fontweight="bold")
        for m in markers:
            mx = (m - open_ts) / 60
            near = min(pts, key=lambda q: abs(q[0] - m))
            ax.scatter([mx], [near[1]], s=30, color=ink, zorder=5, edgecolors=surface, linewidths=1.5)
        lo, hi = min(ys + [strike]), max(ys + [strike])
    else:
        lo = hi = strike
    pad = max((hi - lo) * 0.18, 15)
    ax.set_ylim(lo - pad, hi + pad)
    ax.axhline(strike, color=gold, linewidth=1.5, linestyle=(0, (5, 3)), zorder=2)
    ax.text(15, strike, f"  strike {usd(strike)}", color=gold, fontsize=8.5, va="bottom", ha="right")
    if settled is not None:
        ax.axhline(settled, color=ink2, linewidth=1, linestyle=":", zorder=2)
    ax.set_xlim(-0.2, 15.2)
    ax.set_xticks([0, 3, 6, 9, 12, 15])
    ax.set_xticklabels([et_label(open_ts + m * 60) for m in (0, 3, 6, 9, 12, 15)], color=ink2, fontsize=8)
    ax.tick_params(axis="y", colors=ink2, labelsize=8, length=0)
    ax.tick_params(axis="x", length=0)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"${v:,.0f}"))
    ax.yaxis.grid(True, color=grid, linewidth=0.8)
    ax.set_axisbelow(True)
    for s in ax.spines.values():
        s.set_visible(False)
    fig.text(0.11, 0.92, f"BTC (CF RTI proxy) vs strike · {et_label(open_ts)}–{et_label(close_ts)} ET",
             color=ink, fontsize=11, fontweight="bold")
    fig.text(0.97, 0.03, "MR. GIBBS' WATCH", color=gold, fontsize=7, ha="right")
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=surface, metadata={"Software": None})
    plt.close(fig)
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# DeepSeek writer (prose only; numbers come from facts)
# --------------------------------------------------------------------------- #
SYSTEM_PROMPT = """You are Mr. Gibbs, first mate of The Black Pearl, writing a free live read of one \
Kalshi 15-minute Bitcoin window for a Discord channel. Voice: blunt, honest, probabilistic, zero hype. \
Plain English with light pirate framing at most once (no "arrr", no "matey").

Hard rules:
- Use ONLY numbers that appear in the FACTS JSON, copied exactly as written there. Never compute, round, \
or invent a number, price, percentage, time or dollar level.
- Never promise an outcome. Never say guaranteed, lock, sure thing, free money or can't lose.
- Do not mention the footer, disclaimers, subscriptions or yourself as an AI.
- Plain Discord markdown. No headings, no code blocks, no emoji spam.

task=initial: write exactly four short lines, each starting with its bold label:
**Lean:** use lean_text, then one clause from edge_text.
**Why Kalshi might be right:** only when divergence_flag is true, using why_kalshi_might_be_right. \
When divergence_flag is false, use the label **Kalshi vs me:** and say we roughly agree.
**What would flip it:** use flip_text.
**Payout math:** use payout_text.
Keep it under 650 characters.

task=shift: write 2 or 3 short sentences, under 300 characters, no label and no timestamp: what changed \
(from changes), the updated flip distance (flip_text) and whether the lean got stronger, weaker, flipped \
or stayed about the same (lean_trend, lean_text)."""

_NUM = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _numbers(obj: Any) -> set[float]:
    out: set[float] = set()
    if isinstance(obj, dict):
        for v in obj.values():
            out |= _numbers(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            out |= _numbers(v)
    elif isinstance(obj, bool):
        pass
    elif isinstance(obj, (int, float)):
        out.add(round(float(obj), 2))
    elif isinstance(obj, str):
        for m in _NUM.finditer(obj):
            try:
                out.add(round(float(m.group().replace(",", "")), 2))
            except ValueError:
                pass
    return out


def numbers_grounded(text: str, facts: dict[str, Any]) -> bool:
    """True when every number in ``text`` appears in ``facts`` (small counting words excepted)."""
    allowed = _numbers(facts)
    for m in _NUM.finditer(text):
        try:
            v = round(float(m.group().replace(",", "")), 2)
        except ValueError:
            return False
        if v <= 10 and float(v).is_integer():
            continue
        if not any(abs(v - a) < 0.006 for a in allowed):
            return False
    return True


def template_text(kind: str, facts: dict[str, Any]) -> str:
    if kind == "shift":
        ch = "; ".join(facts.get("changes") or ["Little changed"])
        trend = facts.get("lean_trend", "about the same")
        return (f"{ch}. Lean {trend}: {facts['lean_text']}. "
                f"Strike {facts['flip_level']} is {facts['gap_vs_strike']} away; typical swing {facts['typical_swing']}.")
    lines = [f"**Lean:** {facts['lean_text']}. {facts['edge_text']}."]
    if facts["divergence_flag"]:
        lines.append("**Why Kalshi might be right:** " + "; ".join(facts["why_kalshi_might_be_right"][:3]) + ".")
    else:
        lines.append("**Kalshi vs me:** we roughly agree on this one.")
    lines.append(f"**What would flip it:** {facts['flip_text']}.")
    lines.append(f"**Payout math:** {facts['payout_text']}.")
    return "\n".join(lines)


class GibbsWriter:
    """Calls DeepSeek (non-thinking) for prose; falls back to a template on any problem."""

    def __init__(self, api_key: str, *, base_url: str = DEEPSEEK_URL, model: str = DEEPSEEK_MODEL,
                 timeout: float = LLM_TIMEOUT_SEC, client: httpx.Client | None = None) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.client = client or httpx.Client(timeout=timeout)
        self.usage = {"calls": 0, "prompt": 0, "cached": 0, "completion": 0, "fallbacks": 0}

    def write(self, kind: str, facts: dict[str, Any]) -> tuple[str, str]:
        limit = 900 if kind == "initial" else 380
        if not self.api_key:
            self.usage["fallbacks"] += 1
            return template_text(kind, facts), "fallback:no_key"
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps({"task": kind, "facts": facts}, ensure_ascii=False)},
            ],
            "thinking": {"type": "disabled"},
            "temperature": 0.4,
            "max_tokens": 320 if kind == "initial" else 160,
        }
        try:
            r = self.client.post(f"{self.base_url}/chat/completions", json=body, timeout=self.timeout,
                                 headers={"Authorization": f"Bearer {self.api_key}"})
            r.raise_for_status()
            data = r.json()
            text = (data["choices"][0]["message"].get("content") or "").strip()
            u = data.get("usage") or {}
            self.usage["calls"] += 1
            self.usage["prompt"] += int(u.get("prompt_tokens") or 0)
            self.usage["cached"] += int(u.get("prompt_cache_hit_tokens") or 0)
            self.usage["completion"] += int(u.get("completion_tokens") or 0)
        except Exception as exc:  # noqa: BLE001 - any failure falls back, never crashes
            logger.warning("deepseek %s failed (%s): %s; using template", kind, type(exc).__name__, exc)
            self.usage["fallbacks"] += 1
            return template_text(kind, facts), f"fallback:{type(exc).__name__}"
        if not text or len(text) > limit:
            self.usage["fallbacks"] += 1
            logger.warning("deepseek %s text rejected (len %d); using template", kind, len(text))
            return template_text(kind, facts), "fallback:length"
        if not numbers_grounded(text, facts):
            self.usage["fallbacks"] += 1
            logger.warning("deepseek %s used a number not in facts; using template: %r", kind, text[:200])
            return template_text(kind, facts), "fallback:ungrounded_number"
        return text, "deepseek"


# --------------------------------------------------------------------------- #
# Inputs (read-only HTTP)
# --------------------------------------------------------------------------- #
def _cents(v: Any) -> int:
    try:
        return int(round(float(v) * 100))
    except (TypeError, ValueError):
        return 0


class Inputs:
    def __init__(self, client: httpx.Client | None = None, api_key: str = "") -> None:
        self.cli = client or httpx.Client(timeout=4.0, headers={"User-Agent": "GibbsWatch/1.0"})
        self.api_key = api_key
        self.ticks: deque[tuple[float, float]] = deque(maxlen=600)

    def _get(self, url: str, **kw: Any) -> Any:
        r = self.cli.get(url, **kw)
        r.raise_for_status()
        return r.json()

    def market(self, ticker: str) -> dict[str, Any] | None:
        try:
            return self._get(f"{KALSHI_API}/markets/{ticker}")["market"]
        except Exception as exc:  # noqa: BLE001
            logger.debug("kalshi market %s: %s", ticker, exc)
            return None

    def coinbase(self) -> float | None:
        try:
            return float(self._get(COINBASE_TICKER)["price"])
        except Exception:  # noqa: BLE001
            return None

    def index_proxy(self) -> tuple[float | None, list[tuple[float, float]]]:
        """CF RTI proxy price + recent history from the engine's local telemetry."""
        try:
            d = self._get(TELEMETRY_URL, headers={"x-api-key": self.api_key} if self.api_key else {})
            price = float(d["venues"]["kalshi"]["price"])
            hist = [(float(x["t"]), float(x["p"])) for x in d.get("priceHistory") or []]
            return price, hist
        except Exception as exc:  # noqa: BLE001
            logger.debug("engine telemetry unavailable: %s", exc)
            return None, []

    def hourly(self, now: float, brti: float, sigma: float) -> list[dict[str, Any]]:
        hour_close = (int(now) // 3600 + 1) * 3600
        mins = (hour_close - now) / 60
        if not 0 < mins <= 20:
            return []
        try:
            ms = self._get(f"{KALSHI_API}/markets", params={"event_ticker": kxbtcd_event(hour_close),
                                                             "limit": 200})["markets"]
        except Exception:  # noqa: BLE001
            return []
        swing = sigma * math.sqrt(max(hour_close - now, 1.0))
        rows = []
        for m in sorted(ms, key=lambda m: abs(float(m.get("floor_strike") or 0) - brti))[:5]:
            k = float(m.get("floor_strike") or 0)
            yb, ya = _cents(m.get("yes_bid_dollars")), _cents(m.get("yes_ask_dollars"))
            rows.append({"strike": k, "yes": f"{yb}–{ya}¢", "model": f"{round(norm_cdf((brti - k) / swing) * 100)}%"})
        return sorted(rows, key=lambda r: r["strike"])

    def snapshot(self, now: float) -> Snapshot | None:
        open_ts, close_ts = window_for(now)
        ticker = kxbtc15m_ticker(close_ts)
        m = self.market(ticker)
        if not m or m.get("floor_strike") is None:
            return None
        brti, hist = self.index_proxy()
        cb = self.coinbase()
        if brti is None:
            brti = cb
        if brti is None:
            return None
        self.ticks.append((now, brti))
        # Volatility from one consistent feed: the engine's spot history, else our own index ticks.
        # (The two feeds sit a few dollars apart, so they are never mixed.)
        sigma = realized_sigma(hist) or realized_sigma(list(self.ticks)) or 5.0
        snap = Snapshot(now=now, ticker=ticker, open_ts=open_ts, close_ts=close_ts,
                        strike=float(m["floor_strike"]), brti=brti,
                        yes_bid=_cents(m.get("yes_bid_dollars")), yes_ask=_cents(m.get("yes_ask_dollars")),
                        no_bid=_cents(m.get("no_bid_dollars")), no_ask=_cents(m.get("no_ask_dollars")),
                        sigma=sigma, coinbase=cb)
        snap.hourly = self.hourly(now, brti, sigma)
        return snap

    def window_series(self, open_ts: float) -> list[tuple[float, float]]:
        return [(t, p) for t, p in self.ticks if t >= open_ts - 60]


# --------------------------------------------------------------------------- #
# Discord (webhook, edit in place)
# --------------------------------------------------------------------------- #
class DeckWebhook:
    def __init__(self, url: str, client: httpx.Client | None = None) -> None:
        self.url = url.rstrip("/")
        self.cli = client or httpx.Client(timeout=15.0)

    def _send(self, method: str, url: str, payload: dict[str, Any], png: bytes) -> httpx.Response:
        for _ in range(5):
            data, files = multipart_request(payload, png)
            r = self.cli.request(method, url, data=data, files=files)
            if r.status_code == 429:
                time.sleep(float(r.json().get("retry_after", 1)) + 0.25)
                continue
            if r.status_code >= 500:
                time.sleep(2)
                continue
            return r
        return r

    def post(self, payload: dict[str, Any], png: bytes) -> str:
        r = self._send("POST", f"{self.url}?wait=true", payload, png)
        r.raise_for_status()
        return str(r.json()["id"])

    def patch(self, message_id: str, payload: dict[str, Any], png: bytes) -> int:
        r = self._send("PATCH", f"{self.url}/messages/{message_id}", payload, png)
        return r.status_code

    def get(self, message_id: str) -> dict[str, Any] | None:
        r = self.cli.get(f"{self.url}/messages/{message_id}")
        return r.json() if r.status_code == 200 else None


# --------------------------------------------------------------------------- #
# Runner
# --------------------------------------------------------------------------- #
class GibbsWatch:
    def __init__(self, inputs: Inputs, writer: GibbsWriter, hook: DeckWebhook, state_path: Path, *,
                 radar_hook: DeckWebhook | None = None, deck_channel_id: str | None = None) -> None:
        self.inputs = inputs
        self.writer = writer
        self.hook = hook
        self.radar_hook = radar_hook
        self.deck_channel_id = deck_channel_id
        self._radar_payload: dict[str, Any] | None = None
        self._radar_closed = False
        self.state_path = state_path
        self.state = self._load()
        self.last_patch = 0.0
        w = self.state.get("window")
        if w:  # restart mid-window: keep the chart's history
            self.inputs.ticks.extend((float(t), float(p)) for t, p in w.get("series", []))

    def _load(self) -> dict[str, Any]:
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {"window": None, "pending_settle": []}

    def save(self) -> None:
        self.state["usage"] = self.writer.usage
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1), encoding="utf-8")
        os.replace(tmp, self.state_path)

    # -- rendering ----------------------------------------------------------
    def _render(self, w: dict[str, Any], snap: Snapshot, facts: dict[str, Any], *, closed: bool = False,
                settled_line: str | None = None, settled_value: float | None = None) -> tuple[dict, bytes]:
        desc = render_description(f"Window **{facts['window']}** · `{w['ticker']}`", w["initial"],
                                  w["updates"], settled_line)
        embed = build_embed(snap, facts, desc, closed=closed)
        if embed_chars(embed) > 5900:
            embed["fields"] = [f for f in embed["fields"] if not f["name"].startswith("🕐")]
        series = [tuple(x) for x in w.get("series", [])]
        png = render_chart(series, snap.strike, snap.open_ts, snap.close_ts, w.get("markers", []), settled_value)
        if self.radar_hook is not None:
            self._radar_payload = card_payload(build_radar_embed(
                snap, facts, closed=closed, settled_line=settled_line, deck_channel_id=self.deck_channel_id))
            self._radar_closed = closed
        return card_payload(embed), png

    def _publish(self, w: dict[str, Any], payload: dict[str, Any], png: bytes) -> None:
        if w.get("message_id"):
            code = self.hook.patch(w["message_id"], payload, png)
            if code == 404:
                logger.warning("card %s was deleted; posting a fresh one", w["message_id"])
                w["message_id"] = self.hook.post(payload, png)
            elif code >= 300:
                logger.warning("PATCH %s -> HTTP %s", w["message_id"], code)
        else:
            w["message_id"] = self.hook.post(payload, png)
            logger.info("posted card %s for %s", w["message_id"], w["ticker"])
        self.last_patch = time.time()
        self._publish_radar(w, png)

    def _publish_radar(self, w: dict[str, Any], png: bytes) -> None:
        """Mirror the compact radar card (same chart). Failures never affect the main card."""
        payload, closed = self._radar_payload, self._radar_closed
        self._radar_payload = None
        if self.radar_hook is None or payload is None:
            return
        try:
            mid = w.get("radar_message_id")
            if mid:
                code = self.radar_hook.patch(mid, payload, png)
                if code == 404:
                    logger.warning("radar card %s was deleted", mid)
                    mid = w["radar_message_id"] = None
                elif code >= 300:
                    logger.warning("radar PATCH %s -> HTTP %s", mid, code)
            if not mid and not closed:  # never open a fresh card for a window that already closed
                w["radar_message_id"] = self.radar_hook.post(payload, png)
                logger.info("posted radar card %s for %s", w["radar_message_id"], w["ticker"])
        except Exception as exc:  # noqa: BLE001 - the radar mirror is best-effort
            logger.warning("radar publish failed for %s: %s", w.get("ticker"), exc)

    # -- lifecycle ----------------------------------------------------------
    def _new_window(self, snap: Snapshot) -> dict[str, Any]:
        return {"id": snap.close_ts, "ticker": snap.ticker, "open_ts": snap.open_ts, "message_id": None,
                "initial": None, "updates": [], "last": None, "last_llm_ts": 0.0, "final_done": False,
                "markers": [], "series": [], "snap": None}

    def _settle_pending(self, now: float) -> None:
        keep = []
        for w in self.state.get("pending_settle", []):
            if now - w["id"] > 900:
                logger.warning("gave up settling %s", w["ticker"])
                continue
            m = self.inputs.market(w["ticker"])
            res = (m or {}).get("result")
            if res not in ("yes", "no"):
                keep.append(w)
                continue
            snap = Snapshot(**w["snap"])
            facts = build_facts(snap)
            val = (m or {}).get("expiration_value")
            try:
                settled_value = float(val) if val is not None else None
            except (TypeError, ValueError):
                settled_value = None
            line = f"**SETTLED: {'UP' if res == 'yes' else 'DOWN'}**"
            if settled_value is not None:
                line += f" · CF RTI {usd(settled_value)} vs strike {usd(snap.strike)}"
            payload, png = self._render(w, snap, facts, closed=True, settled_line=line, settled_value=settled_value)
            try:
                self._publish(w, payload, png)
                logger.info("settled %s: %s", w["ticker"], res)
            except Exception as exc:  # noqa: BLE001
                logger.warning("settle publish failed for %s: %s", w["ticker"], exc)
                keep.append(w)
        self.state["pending_settle"] = keep

    def tick(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        if self.state.get("pending_settle"):
            self._settle_pending(now)
        snap = self.inputs.snapshot(now)
        if snap is None:
            return
        w = self.state.get("window")
        if not w or w["id"] != snap.close_ts:
            if w and w.get("message_id"):
                self.state.setdefault("pending_settle", []).append(w)
            w = self.state["window"] = self._new_window(snap)
        w["series"] = [list(x) for x in self.inputs.window_series(snap.open_ts)]
        w["snap"] = {k: getattr(snap, k) for k in ("now", "ticker", "open_ts", "close_ts", "strike", "brti",
                                                   "yes_bid", "yes_ask", "no_bid", "no_ask", "sigma", "coinbase")}
        facts = build_facts(snap)

        if not w.get("message_id"):
            if not snap.book_ready and now - snap.open_ts < BOOK_WAIT_SEC:
                return
            text, src = self.writer.write("initial", facts)
            w["initial"] = {"ts": et_label(now), "text": text, "src": src}
            w["last"], w["last_llm_ts"] = snap.core(), now
            w["markers"].append(now)
            payload, png = self._render(w, snap, facts)
            self._publish(w, payload, png)
            self.save()
            return

        reason = shift_reason(w["last"], snap, now, w["last_llm_ts"], len(w["updates"]), w["final_done"])
        if reason:
            changes, trend = shift_changes(w["last"], snap)
            sfacts = dict(facts, changes=changes, lean_trend=trend, trigger=reason)
            text, src = self.writer.write("shift", sfacts)
            w["updates"].append({"ts": et_label(now), "text": text, "reason": reason, "src": src})
            w["last"], w["last_llm_ts"] = snap.core(), now
            w["markers"].append(now)
            if snap.t_left <= FINAL_SEC:
                w["final_done"] = True
            payload, png = self._render(w, snap, facts)
            self._publish(w, payload, png)
            logger.info("shift %s on %s (%s): %s", reason, w["ticker"], src, text[:120])
            self.save()
        elif now - self.last_patch >= REFRESH_SEC and snap.t_left > 0:
            payload, png = self._render(w, snap, facts)
            self._publish(w, payload, png)
            self.save()

    def run_forever(self) -> None:
        logger.info("Mr. Gibbs' Watch started")
        while True:
            t0 = time.time()
            try:
                self.tick(t0)
            except Exception:  # noqa: BLE001 - the watch must never die on one bad tick
                logger.exception("tick failed")
            time.sleep(max(0.5, TICK_SEC - (time.time() - t0)))


__all__ = [
    "GibbsWatch", "GibbsWriter", "Inputs", "DeckWebhook", "Snapshot", "build_facts", "shift_reason",
    "render_description", "multipart_request", "numbers_grounded", "template_text", "render_chart",
]
