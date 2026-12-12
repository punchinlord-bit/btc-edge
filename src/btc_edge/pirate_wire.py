"""The Pirate Wire — a curated, low-volume BTC / Kalshi / Coinbase / macro news desk for Discord.

Replaces the old @anchor15 "Crow's Nest" broadsheet, which spammed because it:
deduplicated by source id only (four outlets on one story = four posts), applied
its age limit only on the first cycle, kept its edition cooldown in memory (reset
on every restart), posted keyword-"breaking" items without any cap, and pulled
noisy X / YouTube / altcoin feeds with no relevance scoring.

Pipeline (standalone process; never imported by the engine):

1. fetch a short list of focused feeds (per-source cap);
2. hard gates: <= 24h old, not already posted (canonical URL hash), on-topic,
   not altcoin / SEO noise;
3. cluster the same story across outlets (headline similarity) and drop anything
   that matches a story posted in the last 72h;
4. DeepSeek scores every candidate 1-10 for 15m / 1H BTC and Kalshi traders and
   flags cross-outlet duplicates; anything < 7 is dropped;
5. DeepSeek writes an original 2-sentence brief + 1-line deck angle per winner.
   Every number must appear in the source headline/snippet and no long phrase may
   be copied from it, otherwise the story is dropped;
6. post one ledger-style card per story, 2s apart, at most once per ET day for the
   brief and never more than 5 posts in any rolling 24h.

Any DeepSeek timeout or error posts nothing (the next scheduled run tries again).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
import sqlite3
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger("pirate_wire")

ET = ZoneInfo("America/New_York")
DEEPSEEK_URL = "https://api.deepseek.com"
DEEPSEEK_MODEL = "deepseek-flash"
LLM_TIMEOUT_SEC = 12.0

MAX_AGE_SEC = 24 * 3600
RECENT_STORY_SEC = 72 * 3600
DAILY_CAP = 5             # hard ceiling: posts in any rolling 24h
BRIEF_MAX_POSTS = 4       # default stories per morning brief
MIN_SCORE = 7
BREAKING_MIN_SCORE = 9
PER_SOURCE_CAP = 12
SIMILARITY = 0.5
POST_PACE_SEC = 2.0

FOOTER = "🏴‍☠️ The Pirate Wire · Daily BTC / Kalshi / Coinbase Desk · Not financial advice"

#: (display name, url, authority 1-5, always-on-topic)
FEEDS: tuple[tuple[str, str, int, bool], ...] = (
    ("Kalshi News", "https://news.kalshi.com/feed", 5, True),
    ("Coinbase Status", "https://status.coinbase.com/history.rss", 5, True),
    ("Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml", 5, True),
    ("BLS", "https://www.bls.gov/feed/bls_latest.rss", 5, True),
    ("CFTC", "https://www.cftc.gov/RSS/RSSGP/rssgp.xml", 5, False),
    ("SEC", "https://www.sec.gov/news/pressreleases.rss", 4, False),
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/", 4, False),
    ("The Block", "https://www.theblock.co/rss.xml", 4, False),
    ("Cointelegraph", "https://cointelegraph.com/rss/tag/bitcoin", 3, False),
    ("Decrypt", "https://decrypt.co/feed", 3, False),
    ("Bitcoin Magazine", "https://bitcoinmagazine.com/.rss/full/", 3, False),
    ("Google News", "https://news.google.com/rss/search?q=Kalshi+when:1d&hl=en-US&gl=US&ceid=US:en", 2, False),
    ("Google News", "https://news.google.com/rss/search?q=bitcoin+ETF+flows+when:1d&hl=en-US&gl=US&ceid=US:en",
     2, False),
)
#: outlets accepted through Google News (anything else is dropped as low-grade/SEO)
OUTLET_AUTHORITY = {"politico": 4, "marketwatch": 3, "the information": 4, "semafor": 4, "reuters": 5, "bloomberg": 5, "the wall street journal": 5, "cnbc": 4, "financial times": 5,
                    "associated press": 5, "ap news": 5, "axios": 4, "the block": 4, "coindesk": 4,
                    "fortune": 4, "barron's": 4, "yahoo finance": 3, "cointelegraph": 3, "decrypt": 3,
                    "the guardian": 4, "new york times": 5, "the new york times": 5}

CATEGORIES = {
    "kalshi": ("Kalshi / Prediction Markets", 0xD4AF37, "🎯"),
    "coinbase": ("Coinbase / Infrastructure", 0x06B6D4, "🏛️"),
    "btc": ("BTC Flows & Market Structure", 0xF59E0B, "₿"),
    "macro": ("Macro / High-Volatility", 0xEF4444, "🌪️"),
}
IMPACT = {"high": "🔴 High", "medium": "🟠 Medium", "low": "🟡 Low"}

_TOPIC_RE = re.compile(
    r"\b(bitcoin|btc|kalshi|prediction market|polymarket|coinbase|etf|spot etf|fed\b|fomc|powell|rate cut|"
    r"rate hike|cpi|inflation|payroll|nfp|jobs report|treasury|yields?|tariff|cftc|sec\b|liquidat|"
    r"open interest|funding rate|strategy|microstrategy|saylor|stablecoin|crypto market|exchange outage)",
    re.I)
_ALT_RE = re.compile(r"\b(solana|sol\b|xrp|ripple|dogecoin|doge|shiba|pepe|memecoin|meme coin|nft|airdrop|"
                     r"cardano|ada\b|tron|toncoin|bnb|avalanche|polkadot|litecoin|hyperliquid|altcoin)", re.I)
_BTC_ANCHOR_RE = re.compile(r"\b(bitcoin|btc|kalshi|coinbase|etf|fed|fomc|cpi)\b", re.I)
_SEO_RE = re.compile(r"(stock quote|price prediction|price forecast|quote price|should you buy|"
                     r"top \d+ |best crypto|sponsored|press release|how to buy|\bwhere to buy\b)", re.I)
_WORD_RE = re.compile(r"[a-z0-9$]+")
_STOP = frozenset("the a an and or of to in on for with as at by from is are was be its it this that after "
                  "over into amid says say new news why how what will could may vs".split())


# --------------------------------------------------------------------------- #
# Items, canonical URLs, similarity
# --------------------------------------------------------------------------- #
@dataclass
class Item:
    id: str
    title: str
    url: str
    source: str
    published: float
    snippet: str = ""
    authority: int = 2
    on_topic_feed: bool = False
    duplicates: list[str] = field(default_factory=list)

    @property
    def age_h(self) -> float:
        return (time.time() - self.published) / 3600


def canonical_url(url: str) -> str:
    """Lower-case host, no fragment, no tracking params, no trailing slash."""
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return url.strip()
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=False)
         if not k.lower().startswith(("utm_", "ref", "fbclid", "gclid", "mc_", "cmp", "oc"))]
    host = p.netloc.lower().removeprefix("www.")
    return urlunsplit((p.scheme.lower() or "https", host, p.path.rstrip("/") or "/", urlencode(q), ""))


def url_hash(url: str) -> str:
    return hashlib.sha256(canonical_url(url).encode()).hexdigest()[:24]


def title_tokens(title: str) -> frozenset[str]:
    return frozenset(w for w in _WORD_RE.findall(title.lower()) if w not in _STOP and len(w) > 2)


def similarity(a: frozenset[str], b: frozenset[str]) -> float:
    """Overlap coefficient: share of the shorter headline's words found in the other."""
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def split_google_title(title: str) -> tuple[str, str | None]:
    """Google News titles end with ' - Outlet'."""
    if " - " in title:
        head, outlet = title.rsplit(" - ", 1)
        if 2 <= len(outlet) <= 60:
            return head.strip(), outlet.strip()
    return title, None


# --------------------------------------------------------------------------- #
# Fetch + gates
# --------------------------------------------------------------------------- #
def fetch_feed(cli: httpx.Client, name: str, url: str, authority: int, on_topic: bool) -> list[Item]:
    from btc_edge.anchor15.collectors.rss_adapter import parse_feed_xml

    try:
        r = cli.get(url)
        if r.status_code != 200:
            logger.warning("feed %s -> HTTP %s", name, r.status_code)
            return []
        digests = parse_feed_xml(r.text, name)
    except Exception as exc:  # noqa: BLE001 - one bad feed never stops the run
        logger.warning("feed %s failed: %s", name, exc)
        return []
    items: list[Item] = []
    for d in sorted(digests, key=lambda d: d.source_ts or 0, reverse=True)[:PER_SOURCE_CAP]:
        title, source, auth = d.title.strip(), name, authority
        if name == "Google News":
            title, outlet = split_google_title(title)
            source = outlet or "Google News"
            if source.lower() not in OUTLET_AUTHORITY:
                continue
            auth = OUTLET_AUTHORITY[source.lower()]
        if not title or not d.url:
            continue
        items.append(Item(id="", title=title, url=d.url, source=source, published=float(d.source_ts or 0),
                          snippet=re.sub(r"\s+", " ", d.summary or "")[:300], authority=auth,
                          on_topic_feed=on_topic))
    return items


def fetch_all(feeds: tuple[tuple[str, str, int, bool], ...] = FEEDS, client: httpx.Client | None = None) -> list[Item]:
    cli = client or httpx.Client(timeout=12, follow_redirects=True,
                                 headers={"User-Agent": "Mozilla/5.0 (PirateWire RSS reader)"})
    with ThreadPoolExecutor(max_workers=6) as ex:
        batches = list(ex.map(lambda f: fetch_feed(cli, *f), feeds))
    return [i for b in batches for i in b]


def gate(items: list[Item], store: WireStore, now: float | None = None) -> tuple[list[Item], dict[str, int]]:
    """Age / posted / topic / noise gates. Returns survivors and drop counts."""
    now = time.time() if now is None else now
    stats = {"fetched": len(items), "too_old": 0, "already_posted": 0, "off_topic": 0, "noise": 0}
    seen_urls: set[str] = set()
    out: list[Item] = []
    for it in items:
        if not it.published or now - it.published > MAX_AGE_SEC or it.published > now + 3600:
            stats["too_old"] += 1
            continue
        h = url_hash(it.url)
        if h in seen_urls or store.posted(h):
            stats["already_posted"] += 1
            continue
        text = f"{it.title} {it.snippet}"
        if _SEO_RE.search(it.title) or (_ALT_RE.search(it.title) and not _BTC_ANCHOR_RE.search(it.title)):
            stats["noise"] += 1
            continue
        if not it.on_topic_feed and not _TOPIC_RE.search(text):
            stats["off_topic"] += 1
            continue
        seen_urls.add(h)
        it.id = h
        out.append(it)
    return out, stats


def cluster(items: list[Item], recent_titles: list[str] = ()) -> tuple[list[Item], int, int]:
    """Collapse the same story across outlets; drop stories already posted recently.

    Returns (representatives, merged_count, recent_repeat_count). The representative
    is the most authoritative outlet (ties -> earliest publisher).
    """
    recent = [title_tokens(t) for t in recent_titles]
    reps: list[Item] = []
    merged = repeats = 0
    for it in sorted(items, key=lambda i: (-i.authority, i.published)):
        tok = title_tokens(it.title)
        if any(similarity(tok, r) >= SIMILARITY for r in recent):
            repeats += 1
            continue
        match = next((r for r in reps if similarity(tok, title_tokens(r.title)) >= SIMILARITY), None)
        if match:
            match.duplicates.append(it.source)
            merged += 1
        else:
            reps.append(it)
    return reps, merged, repeats


# --------------------------------------------------------------------------- #
# Delivery log (SQLite) + caps
# --------------------------------------------------------------------------- #
class WireStore:
    def __init__(self, path: str | Path = "data/pirate_wire.db") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path))
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS pirate_wire_delivery_log ("
            " url_hash TEXT PRIMARY KEY, url TEXT, title TEXT, source TEXT, category TEXT, score INTEGER,"
            " kind TEXT, status TEXT, message_id TEXT, published_at REAL, created_at REAL, posted_at REAL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS pirate_wire_runs (run_day TEXT, kind TEXT, ran_at REAL,"
                        " candidates INTEGER, posted INTEGER, note TEXT)")
        self.db.commit()

    def posted(self, h: str) -> bool:
        return self.db.execute("SELECT 1 FROM pirate_wire_delivery_log WHERE url_hash=? AND status='sent'",
                               (h,)).fetchone() is not None

    def sent_since(self, since: float) -> int:
        return self.db.execute("SELECT COUNT(*) FROM pirate_wire_delivery_log WHERE status='sent' AND posted_at>=?",
                               (since,)).fetchone()[0]

    def recent_titles(self, since: float) -> list[str]:
        return [r[0] for r in self.db.execute(
            "SELECT title FROM pirate_wire_delivery_log WHERE status='sent' AND posted_at>=?", (since,))]

    def brief_done(self, day: str) -> bool:
        return self.db.execute("SELECT 1 FROM pirate_wire_runs WHERE run_day=? AND kind='brief' AND posted>0",
                               (day,)).fetchone() is not None

    def mark_sent(self, it: Item, card: dict[str, Any], kind: str, message_id: str,
                  now: float | None = None) -> None:
        now = time.time() if now is None else now
        self.db.execute(
            "INSERT OR REPLACE INTO pirate_wire_delivery_log VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (it.id, it.url, it.title, it.source, card["category"], int(card["score"]), kind, "sent", message_id,
             it.published, now, now))
        self.db.commit()

    def log_run(self, day: str, kind: str, candidates: int, posted: int, note: str) -> None:
        self.db.execute("INSERT INTO pirate_wire_runs VALUES (?,?,?,?,?,?)",
                        (day, kind, time.time(), candidates, posted, note))
        self.db.commit()


def et_day(ts: float | None = None) -> str:
    return dt.datetime.fromtimestamp(time.time() if ts is None else ts, ET).strftime("%Y-%m-%d")


def remaining_cap(store: WireStore, now: float | None = None) -> int:
    now = time.time() if now is None else now
    return max(0, DAILY_CAP - store.sent_since(now - 86400))


# --------------------------------------------------------------------------- #
# DeepSeek: score + write (strict JSON, grounded)
# --------------------------------------------------------------------------- #
SCORE_PROMPT = """You are the news editor for The Pirate Wire, a desk for traders of Kalshi 15-minute and \
hourly Bitcoin contracts and Coinbase spot. Score each candidate 1-10 for real trading edge or awareness \
for THOSE traders in the next 24 hours. 9-10: market-moving now (exchange outage, Kalshi rule or settlement \
change, surprise macro shock, huge ETF flow swing). 7-8: clearly useful context (scheduled CPI/FOMC/NFP, \
notable flows, BTC market structure, Kalshi product news). <=6: generic, opinion, altcoins, price \
predictions, PR, recaps. Category is one of kalshi, coinbase, btc, macro. Impact is high, medium or low. \
If two candidates are the same story, set dup_of on the weaker one to the stronger one's id.
Return JSON: {"scores":[{"id":..., "score":int, "category":..., "impact":..., "dup_of":id-or-null}]} and \
include ONLY candidates scoring 6 or more."""

WRITE_PROMPT = """You write news cards for The Pirate Wire. For each story write, in your own words:
- headline: a clean factual headline (max 90 chars), not clickbait;
- brief_2_sentences: exactly two short sentences stating what happened, using ONLY facts in the given \
title and snippet. Do not copy phrases from the snippet. Never invent numbers, names or dates;
- deck_angle_1_line: one line (max 140 chars) on why it matters for Kalshi 15m/1H BTC or Coinbase traders. \
Be honest and probabilistic; no price predictions, no hype, no advice to buy or sell.
Any number you write must appear in that story's title or snippet.
Return JSON: {"cards":[{"id":..., "headline":..., "brief_2_sentences":..., "deck_angle_1_line":...}]}"""

_NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")


def numbers_grounded(text: str, source: str) -> bool:
    allowed = {round(float(m.replace(",", "")), 2) for m in _NUM_RE.findall(source)}
    for m in _NUM_RE.findall(text):
        v = round(float(m.replace(",", "")), 2)
        if (v <= 10 and v.is_integer()) or v in (15.0, 24.0):  # counting words, "15m", "24h"
            continue
        if v not in allowed:
            return False
    return True


def copies_source(text: str, source: str, span: int = 10) -> bool:
    """True when ``text`` reuses a run of ``span`` consecutive words from ``source``."""
    words = _WORD_RE.findall(source.lower())
    grams = {" ".join(words[i:i + span]) for i in range(max(0, len(words) - span + 1))}
    tw = _WORD_RE.findall(text.lower())
    return any(" ".join(tw[i:i + span]) in grams for i in range(max(0, len(tw) - span + 1)))


class Editor:
    def __init__(self, api_key: str, *, model: str = DEEPSEEK_MODEL, base_url: str = DEEPSEEK_URL,
                 timeout: float = LLM_TIMEOUT_SEC, client: httpx.Client | None = None) -> None:
        self.api_key, self.model, self.base_url, self.timeout = api_key, model, base_url.rstrip("/"), timeout
        self.cli = client or httpx.Client(timeout=timeout)
        self.usage = {"calls": 0, "prompt": 0, "completion": 0}

    def _call(self, system: str, payload: Any, max_tokens: int) -> dict[str, Any]:
        body = {"model": self.model, "thinking": {"type": "disabled"}, "temperature": 0.0, "max_tokens": max_tokens,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]}
        r = self.cli.post(f"{self.base_url}/chat/completions", json=body, timeout=self.timeout,
                          headers={"Authorization": f"Bearer {self.api_key}"})
        r.raise_for_status()
        data = r.json()
        u = data.get("usage") or {}
        self.usage["calls"] += 1
        self.usage["prompt"] += int(u.get("prompt_tokens") or 0)
        self.usage["completion"] += int(u.get("completion_tokens") or 0)
        return json.loads(data["choices"][0]["message"]["content"])

    def score(self, items: list[Item]) -> dict[str, dict[str, Any]]:
        payload = [{"id": i.id, "title": i.title, "source": i.source, "snippet": i.snippet[:220],
                    "age_hours": round(i.age_h, 1)} for i in items]
        out = self._call(SCORE_PROMPT, {"candidates": payload}, 1500)
        res: dict[str, dict[str, Any]] = {}
        for s in out.get("scores") or []:
            try:
                sid = str(s["id"])
                cat = str(s.get("category", "")).lower()
                res[sid] = {"score": int(s["score"]), "category": cat if cat in CATEGORIES else "btc",
                            "impact": str(s.get("impact", "medium")).lower(), "dup_of": s.get("dup_of")}
            except (KeyError, TypeError, ValueError):
                continue
        return res

    def write(self, items: list[Item]) -> dict[str, dict[str, str]]:
        payload = [{"id": i.id, "title": i.title, "snippet": i.snippet[:300], "source": i.source} for i in items]
        out = self._call(WRITE_PROMPT, {"stories": payload}, 1200)
        return {str(c.get("id")): c for c in out.get("cards") or [] if isinstance(c, dict)}


def select(items: list[Item], scores: dict[str, dict[str, Any]], *, min_score: int, limit: int) -> list[Item]:
    ids = {i.id for i in items}
    keep = [i for i in items if i.id in scores and scores[i.id]["score"] >= min_score
            and not (scores[i.id].get("dup_of") and str(scores[i.id]["dup_of"]) in ids
                     and str(scores[i.id]["dup_of"]) != i.id)]
    keep.sort(key=lambda i: (-scores[i.id]["score"], -i.authority, -i.published))
    return keep[:limit]


def build_card(it: Item, score: dict[str, Any], text: dict[str, str]) -> dict[str, Any] | None:
    """Validated card dict, or None when the writer's text is unusable."""
    src = f"{it.title} {it.snippet}"
    headline = str(text.get("headline") or it.title).strip()[:240]
    brief = re.sub(r"\s+", " ", str(text.get("brief_2_sentences") or "")).strip()
    angle = re.sub(r"\s+", " ", str(text.get("deck_angle_1_line") or "")).strip()
    sentences = [s for s in re.split(r"(?<=[.!?])\s+", brief) if s]
    if not brief or not angle or len(sentences) > 3 or len(brief) > 480 or len(angle) > 200:
        return None
    for t in (headline, brief, angle):
        if not numbers_grounded(t, src):
            logger.warning("dropping %s: ungrounded number in %r", it.url, t[:80])
            return None
    if copies_source(brief, it.snippet) or copies_source(angle, it.snippet):
        logger.warning("dropping %s: brief copies the source", it.url)
        return None
    return {"headline": headline, "category": score["category"], "impact": score.get("impact", "medium"),
            "score": score["score"], "brief_2_sentences": brief, "deck_angle_1_line": angle,
            "source_name": it.source, "url": it.url, "published_at": it.published}


def card_embed(card: dict[str, Any]) -> dict[str, Any]:
    name, color, icon = CATEGORIES.get(card["category"], CATEGORIES["btc"])
    ts = int(card["published_at"])
    return {
        "title": card["headline"][:256],
        "url": card["url"],
        "color": color,
        "description": (f"**The Brief**\n{card['brief_2_sentences']}\n\n"
                        f"**Deck Angle**\n⚓ {card['deck_angle_1_line']}")[:4096],
        "fields": [
            {"name": "Category", "value": f"{icon} {name}", "inline": True},
            {"name": "Impact", "value": f"{IMPACT.get(card['impact'], IMPACT['medium'])} · {card['score']}/10",
             "inline": True},
            {"name": "Source", "value": f"[{card['source_name']}]({card['url']}) · <t:{ts}:R>"[:1024],
             "inline": True},
        ],
        "footer": {"text": FOOTER},
        "timestamp": dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat(),
    }


def embed_ok(e: dict[str, Any]) -> bool:
    total = len(e["title"]) + len(e["description"]) + len(e["footer"]["text"])
    total += sum(len(f["name"]) + len(f["value"]) for f in e["fields"])
    return (len(e["title"]) <= 256 and len(e["description"]) <= 4096 and total <= 6000
            and all(len(f["value"]) <= 1024 for f in e["fields"]) and e["url"].startswith("http"))


# --------------------------------------------------------------------------- #
# Run
# --------------------------------------------------------------------------- #
class Webhook:
    def __init__(self, url: str, client: httpx.Client | None = None) -> None:
        self.url = url
        self.cli = client or httpx.Client(timeout=15)

    def post(self, embed: dict[str, Any]) -> str:
        body = {"content": "", "embeds": [embed], "allowed_mentions": {"parse": []}}
        for _ in range(5):
            r = self.cli.post(f"{self.url}?wait=true", json=body)
            if r.status_code == 429:
                time.sleep(float(r.json().get("retry_after", 1)) + 0.25)
                continue
            r.raise_for_status()
            return str(r.json()["id"])
        raise RuntimeError("rate limited")


def run(*, store: WireStore, editor: Editor, hook: Webhook | None, items: list[Item], mode: str = "brief",
        max_posts: int = BRIEF_MAX_POSTS, dry_run: bool = False, force: bool = False,
        sleep: Callable[[float], None] = time.sleep, now: float | None = None) -> dict[str, Any]:
    """One curation pass. ``mode`` is ``brief`` (daily) or ``breaking`` (>= 9/10 only, 1 post)."""
    now = time.time() if now is None else now
    day = et_day(now)
    report: dict[str, Any] = {"mode": mode, "day": day, "posted": [], "dry_run": dry_run}
    survivors, stats = gate(items, store, now)
    reps, merged, repeats = cluster(survivors, store.recent_titles(now - RECENT_STORY_SEC))
    report.update(stats, merged_duplicates=merged, recent_repeats=repeats, candidates=len(reps))
    cap = remaining_cap(store, now)
    report["cap_remaining"] = cap
    if mode == "brief" and store.brief_done(day) and not force:
        report["skipped"] = "brief_already_posted_today"
        return report
    limit = min(max_posts if mode == "brief" else 1, cap)
    if limit <= 0:
        report["skipped"] = "daily_cap_reached"
        return report
    if not reps:
        report["skipped"] = "no_candidates"
        return report
    try:
        scores = editor.score(reps)
    except Exception as exc:  # noqa: BLE001 - graceful skip, never a half-baked post
        logger.warning("deepseek score failed (%s): %s; posting nothing", type(exc).__name__, exc)
        report["skipped"] = f"deepseek_error:{type(exc).__name__}"
        return report
    report["scored_6plus"] = len(scores)
    picked = select(reps, scores, min_score=BREAKING_MIN_SCORE if mode == "breaking" else MIN_SCORE,
                    limit=limit + 2)  # a little slack for cards the validator rejects
    report["passed_threshold"] = len(picked)
    if not picked:
        report["skipped"] = "nothing_scored_high_enough"
        if not dry_run:
            store.log_run(day, mode, len(reps), 0, "nothing >= threshold")
        return report
    try:
        texts = editor.write(picked)
    except Exception as exc:  # noqa: BLE001
        logger.warning("deepseek write failed (%s): %s; posting nothing", type(exc).__name__, exc)
        report["skipped"] = f"deepseek_error:{type(exc).__name__}"
        return report
    cards = []
    for it in picked:
        c = build_card(it, scores[it.id], texts.get(it.id, {}))
        if c:
            cards.append((it, c))
    cards = cards[:limit]
    report["cards"] = [{"headline": c["headline"], "score": c["score"], "category": c["category"],
                        "source": c["source_name"], "also_covered_by": it.duplicates} for it, c in cards]
    if dry_run or hook is None:
        return report
    for n, (it, c) in enumerate(cards):
        if remaining_cap(store, now) <= 0:
            break
        e = card_embed(c)
        if not embed_ok(e):
            logger.warning("embed failed limits for %s", it.url)
            continue
        if n:
            sleep(POST_PACE_SEC)
        mid = hook.post(e)
        store.mark_sent(it, c, mode, mid, now)
        report["posted"].append({"message_id": mid, "headline": c["headline"]})
        logger.info("posted %s [%s %s/10] %s", mid, c["category"], c["score"], c["headline"])
    store.log_run(day, mode, len(reps), len(report["posted"]), "ok")
    return report


__all__ = ["Item", "WireStore", "Editor", "Webhook", "run", "gate", "cluster", "select", "build_card",
           "card_embed", "embed_ok", "canonical_url", "url_hash", "fetch_all", "remaining_cap"]
