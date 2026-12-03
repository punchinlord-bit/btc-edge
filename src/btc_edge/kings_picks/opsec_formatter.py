"""Zero-Discord-leak OPSEC firewall + the whale-channel HTML formatting blocks.

Every outbound string that leaves this process towards Telegram MUST pass through
:func:`sanitize_outbound_text` first. The operator's rule is absolute: the public
channel may never reveal where the signal came from. No server name, no channel
name, no user mention, no snowflake id, no webhook URL, no raw JSON payload.

The brand is always **THE BLACK PEARL VAULT** and nothing else.

This module also owns the three high-visibility HTML blocks used by the live
whale card:

* :func:`format_caution_banner`   -- the MAJOR CAUTION block for risky wagers.
* :func:`format_extra_call_block` -- the separated EXTRA CALL block.
* :func:`generate_ollama_blurb`   -- the two-phase Ollama tactical blurb.

All HTML is emitted in Telegram's ``parse_mode="HTML"`` dialect, which supports a
much smaller tag set than generic HTML. Only ``<b>``, ``<i>``, ``<u>``, ``<s>``,
``<code>``, ``<pre>`` and ``<a href>`` are allowed, and ``&``, ``<``, ``>`` must be
escaped. :func:`_esc` handles that so whale text can never break the message.
"""

from __future__ import annotations

import html
import logging
import os
import re
from typing import Any

logger = logging.getLogger(__name__)

# --- the one and only public brand -------------------------------------------
DUNECALLS_BRAND = "🏴‍☠️ THE BLACK PEARL"
DUNECALLS_BRAND_PLAIN = "THE BLACK PEARL"

HRULE = "\u2501" * 22

# --- leak patterns -----------------------------------------------------------
# Ordered longest-first so "knightsbets" is rewritten before "knights" and the
# channel/ledger spellings never degrade into a partial replacement.
_LEAK_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("knightsbets", "THE BLACK PEARL"),
    ("kingsbets", "THE BLACK PEARL"),
    ("knights-calls", "THE BLACK PEARL calls"),
    ("knights-ledger", "THE BLACK PEARL ledger"),
    ("knights_calls", "THE BLACK PEARL calls"),
    ("knights_ledger", "THE BLACK PEARL ledger"),
    ("knight's-ledger", "THE BLACK PEARL ledger"),
    ("knight's ledger", "THE BLACK PEARL ledger"),
    ("knight's-calls", "THE BLACK PEARL calls"),
    ("knight's calls", "THE BLACK PEARL calls"),
    ("knight-calls", "THE BLACK PEARL calls"),
    ("knight-ledger", "THE BLACK PEARL ledger"),
    ("knight_calls", "THE BLACK PEARL calls"),
    ("knight_ledger", "THE BLACK PEARL ledger"),
    ("knights", "THE BLACK PEARL"),
    ("knigts", "THE BLACK PEARL"),
    ("knight's", "THE BLACK PEARL"),
    ("knight", "THE BLACK PEARL"),
    ("kingspicks", "THE BLACK PEARL"),
    ("kings_picks", "THE BLACK PEARL"),
    ("kings-picks", "THE BLACK PEARL"),
    ("kings-calls", "THE BLACK PEARL calls"),
    ("kings_calls", "THE BLACK PEARL calls"),
    ("kings-ledger", "THE BLACK PEARL ledger"),
    ("kings_ledger", "THE BLACK PEARL ledger"),
    ("kingscalls", "THE BLACK PEARL calls"),
    ("kingsledger", "THE BLACK PEARL ledger"),
    ("discord", "THE BLACK PEARL"),
    ("webhook", "THE BLACK PEARL"),
)

# Tokens that must NEVER survive sanitization. Used by the assertion + verifier.
LEAK_TOKENS: tuple[str, ...] = (
    "knights",
    "knightsbets",
    "knigts",
    "knights-calls",
    "knights-ledger",
    "knight's",
    "knight",
    "kingsbets",
    "kingspicks",
    "kings_picks",
    "kings-calls",
    "kings-ledger",
    "kingscalls",
    "kingsledger",
    "discord",
    "webhook",
    "<@",
    "<#",
)

# Word-boundary scrubs for the bare "king"/"kings" stems. A plain substring
# rewrite would corrupt ordinary words ("taking", "looking", "breaking"), so the
# king stem is only ever rewritten when it stands alone as its own word. The
# possessive "king's" and the ledger/calls spellings are matched first so they
# degrade into "THE BLACK PEARL ledger" / "THE BLACK PEARL calls" instead of "THE BLACK PEARL's".
_LEAK_WORD_RES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bking['\u2019]?s\s+ledger\b", re.IGNORECASE), "THE BLACK PEARL ledger"),
    (re.compile(r"\bking['\u2019]?s\s+calls\b", re.IGNORECASE), "THE BLACK PEARL calls"),
    (re.compile(r"\bknights?\b", re.IGNORECASE), "THE BLACK PEARL"),
    (re.compile(r"\bknigts?\b", re.IGNORECASE), "THE BLACK PEARL"),
    (re.compile(r"\bking['\u2019]?s?\b", re.IGNORECASE), "THE BLACK PEARL"),
)

# Discord/Telegram HTML and markdown must never reach the operator's screen. Only
# the Telegram ``parse_mode="HTML"`` tag set is allowed through untouched; every
# other tag (``<div>``, ``<span style=...>``, ``<br>`` ...) is stripped.
_ALLOWED_HTML_TAGS: frozenset[str] = frozenset(
    {"b", "i", "u", "s", "code", "pre", "a", "strong", "em", "tg-spoiler", "blockquote"}
)
_HTML_TAG_RE = re.compile(r"</?([A-Za-z][A-Za-z0-9-]*)(?:\s[^<>]*)?/?>")
# A source-channel line looks like "Channel: #knights-calls" or "🏰 #knights-calls".
_CHANNEL_LINE_RE = re.compile(
    r"^[^\w\n]{0,6}(?:channel|server|discord|webhook|source|from)\s*[:#]?\s*[#@\w.\-/]{0,64}$",
    re.IGNORECASE,
)
_BARE_CHANNEL_RE = re.compile(r"^[^\w\n]{0,4}#[#\w.\-]{2,64}$", re.IGNORECASE)
# Inline channel references anywhere in the prose: "#knights-calls", "#kings-calls".
# A "#" glued to a hyphenated word is always a channel handle, never prose, so it
# is safe to drop even mid-sentence. Bare "#general" has no hyphen and is left for
# the token pass to handle.
_INLINE_CHANNEL_RE = re.compile(r"#\s*[A-Za-z][A-Za-z0-9_]*[-_][A-Za-z0-9_\-]*")
# Discord invite links are pure source bleed; remove the whole URL, never rewrite it.
_INVITE_RE = re.compile(
    r"\b(?:discord(?:app)?\.(?:gg|com)|discord\.com/invite)\s*/\s*[A-Za-z0-9\-_]+",
    re.IGNORECASE,
)

# A 17-20 digit run is a Discord/Telegram snowflake id. Never publish one.
_SNOWFLAKE_RE = re.compile(r"\b\d{17,20}\b")
# Telegram user/chat mentions: <@123>, <@!123>, <#456>.
_MENTION_RE = re.compile(r"<[#@][!&]?\d+>")
# A raw JSON dump looks like {"key": value} or [{"key": ...}]. Whale cards must
# render prose, never a serialized payload.
_JSON_DUMP_RE = re.compile(r"[\[{]\s*\"[^\"]+\"\s*:")
# Kalshi tickers are legitimate and contain digits; protect them from the
# snowflake scrubber by temporarily masking them.
_TICKER_RE = re.compile(r"\b[A-Z][A-Z0-9]{2,}-\d{2}[A-Z]{3}\d{2,}[A-Z0-9.\-]*\b")

_MASK = "\x00TICKER\x00"


def _esc(value: Any) -> str:
    """Escape text for Telegram ``parse_mode="HTML"``."""
    return html.escape(str(value if value is not None else ""), quote=False)


_HTML_MASK = "\x00HTMLTAG\x00"


def html_safe_text(text: Any) -> str:
    """Make ``text`` safe for Telegram ``parse_mode="HTML"`` WITHOUT losing our tags.

    ``sanitize_outbound_text`` strips foreign tags but leaves the raw prose alone,
    so a bare ``&`` or a stray ``<`` (a Kalshi error body, the whale's own wording)
    would make Telegram reject the ENTIRE card with HTTP 400 — far worse than the
    raw tags the operator reported. This escapes every character that is not part
    of an allow-listed tag while keeping ``<b>``/``<u>``/``<a href>`` intact, so the
    card can always ride ``parse_mode="HTML"`` and the bold/underline actually
    render instead of showing up as literal markup.
    """
    raw = str(text if text is not None else "")
    if not raw:
        return raw
    kept: list[str] = []

    def _keep(match: re.Match[str]) -> str:
        if match.group(1).lower() in _ALLOWED_HTML_TAGS:
            kept.append(match.group(0))
            return _HTML_MASK
        return ""

    masked = _HTML_TAG_RE.sub(_keep, raw)
    # Escape only BARE ampersands — a pre-existing entity (``&amp;``, ``&#39;``) is
    # already valid Telegram HTML and must not become ``&amp;amp;``.
    masked = re.sub(r"&(?!#?\w+;)", "&amp;", masked)
    masked = masked.replace("<", "&lt;").replace(">", "&gt;")
    for tag in kept:
        masked = masked.replace(_HTML_MASK, tag, 1)
    return masked


def _strip_foreign_html_tags(text: str) -> str:
    """Drop any HTML tag outside the Telegram ``parse_mode="HTML"`` allow-list.

    Our own ``<b>``/``<i>``/``<a href>`` blocks survive untouched, while a pasted
    Discord ``<div>``/``<span style=...>``/``<br>`` can never break the card.
    """

    def _repl(match: re.Match[str]) -> str:
        return match.group(0) if match.group(1).lower() in _ALLOWED_HTML_TAGS else ""

    return _HTML_TAG_RE.sub(_repl, text)


def _strip_discord_markdown(text: str) -> str:
    """Remove Discord markdown so the text reads as plain native prose."""
    out = text.replace("**", "").replace("__", "").replace("~~", "").replace("`", "")
    out = re.sub(r"^#{1,6}\s*", "", out, flags=re.MULTILINE)
    out = re.sub(r"^-#\s*", "", out, flags=re.MULTILINE)
    # ``[label](url)`` -> ``label``; the URL itself is a Discord artefact.
    out = re.sub(r"\[([^\]\n]{1,80})\]\((?:[^)\s]{1,200})\)", r"\1", out)
    return out


def _strip_inline_channel_refs(text: str) -> str:
    """Remove invite URLs and inline ``#channel`` handles from the prose."""
    out = _INVITE_RE.sub("", text)
    out = _INLINE_CHANNEL_RE.sub("", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    return re.sub(r"[ \t]+\n", "\n", out)


def _strip_channel_lines(text: str) -> str:
    """Remove any line that only names the source channel/server."""
    kept: list[str] = []
    for line in text.splitlines():
        probe = line.strip()
        if probe and (_CHANNEL_LINE_RE.match(probe) or _BARE_CHANNEL_RE.match(probe)):
            continue
        kept.append(line)
    cleaned = "\n".join(kept)
    return re.sub(r"\n{3,}", "\n\n", cleaned)


def _strip_json_dumps(text: str) -> str:
    """Remove serialized JSON blobs (whole ``{...}`` / ``[...]`` segments)."""
    if not _JSON_DUMP_RE.search(text):
        return text
    out: list[str] = []
    depth = 0
    in_string = False
    escape = False
    for ch in text:
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            continue
        if ch in "{[":
            depth += 1
            continue
        if ch in "}]" and depth > 0:
            depth -= 1
            continue
        if depth == 0:
            out.append(ch)
    cleaned = "".join(out)
    # Collapse the blank lines the removal leaves behind.
    return re.sub(r"\n{3,}", "\n\n", cleaned)


def sanitize_outbound_text(text: Any, *, brand: bool = False) -> str:
    """Strip every trace of the signal source from an outbound string.

    Removes server/channel names, Discord/webhook wording, ``<@``/``<#`` mentions,
    17-20 digit snowflake ids, and raw JSON dumps. Kalshi tickers are preserved
    (they contain digits but are masked across the snowflake pass so a legitimate
    contract id is never mangled).

    ``brand=True`` prefixes the message with the THE BLACK PEARL VAULT brand line.
    """
    raw = str(text if text is not None else "")
    if not raw:
        return raw

    # 1) Mask legitimate Kalshi tickers so the snowflake scrub cannot eat them.
    tickers: list[str] = []

    def _mask(match: re.Match[str]) -> str:
        tickers.append(match.group(0))
        return _MASK

    masked = _TICKER_RE.sub(_mask, raw)

    # 2) Strip foreign HTML tags (Discord paste-throughs) before anything else so
    #    a ``<div>``/``<span style=...>`` can never reach the Telegram card. The
    #    Telegram ``parse_mode="HTML"`` allow-list (``<b>``/``<i>``/``<a href>``)
    #    is preserved verbatim.
    masked = _strip_foreign_html_tags(masked)

    # 2b) Remove invite URLs and inline "#channel" handles before the token rewrite
    #     so "#kings-calls" never degrades into a "#THE BLACK PEARL calls" fragment.
    masked = _strip_inline_channel_refs(masked)

    # 3) Remove raw JSON dumps before the token rewrite (they carry channel keys).
    masked = _strip_json_dumps(masked)

    # 4) Remove mention syntax and bare snowflake ids.
    masked = _MENTION_RE.sub("", masked)
    masked = _SNOWFLAKE_RE.sub("", masked)

    # 5) Rewrite every leaking token, longest first.
    for needle, replacement in _LEAK_REPLACEMENTS:
        masked = re.sub(re.escape(needle), replacement, masked, flags=re.IGNORECASE)

    # 6) Belt-and-braces: standalone "kings"/"king's"/"knight" stems that survived
    #    the substring pass because they were wrapped in punctuation or markdown.
    for pattern, replacement in _LEAK_WORD_RES:
        masked = pattern.sub(replacement, masked)

    # 7) Drop any line that only names the source channel/server, then clear the
    #    Discord markdown so the text reads as native prose.
    masked = _strip_channel_lines(masked)
    masked = _strip_discord_markdown(masked)

    # 8) Restore the masked tickers.
    for ticker in tickers:
        masked = masked.replace(_MASK, ticker, 1)

    # 9) Tidy the whitespace the removals leave behind.
    masked = re.sub(r"[ \t]{2,}", " ", masked)
    masked = re.sub(r"[ \t]+\n", "\n", masked)
    masked = re.sub(r"(?m)^[ \t]+", "", masked)
    masked = re.sub(r"\n{3,}", "\n\n", masked).strip()

    if brand:
        return f"{DUNECALLS_BRAND}\n{masked}"
    return masked


def find_discord_leaks(text: Any) -> list[str]:
    """Return every leak token still present in ``text`` (empty == clean)."""
    raw = str(text if text is not None else "")
    lowered = raw.casefold()
    found: list[str] = []
    for token in LEAK_TOKENS:
        if token.casefold() in lowered:
            found.append(token)
    if _SNOWFLAKE_RE.search(raw):
        found.append("snowflake-id")
    if _MENTION_RE.search(raw):
        found.append("mention")
    if _JSON_DUMP_RE.search(raw):
        found.append("raw-json")
    if re.search(r"\bkings?\b", lowered):
        found.append("kings")
    for pattern, _replacement in _LEAK_WORD_RES:
        if pattern.search(raw):
            found.append(pattern.pattern)
    for match in _HTML_TAG_RE.finditer(raw):
        if match.group(1).lower() not in _ALLOWED_HTML_TAGS:
            found.append("html-tag")
            break
    return found


def assert_zero_discord_leak(text: Any, *, context: str = "") -> str:
    """Raise ``ValueError`` when ``text`` still leaks the signal source.

    Returns the text unchanged when clean so call sites can chain it. Every
    outbound formatter in this package ends with this guard.
    """
    leaks = find_discord_leaks(text)
    if leaks:
        where = f" ({context})" if context else ""
        raise ValueError(
            f"zero-discord-leak violation{where}: {sorted(set(leaks))} in "
            f"{str(text)[:200]!r}"
        )
    return str(text if text is not None else "")


def safe_outbound(text: Any, *, context: str = "", brand: bool = False) -> str:
    """Sanitize + assert in one call. Never raises -- returns a safe fallback.

    Production call sites use this so a formatting bug degrades to a clean
    message instead of dropping the alert entirely.
    """
    try:
        cleaned = sanitize_outbound_text(text, brand=brand)
        return assert_zero_discord_leak(cleaned, context=context)
    except Exception as exc:  # noqa: BLE001 - an alert must never be dropped
        logger.error("opsec: sanitize failed%s: %s", f" ({context})" if context else "", exc)
        return DUNECALLS_BRAND


def sanitize_whale_text(text: Any, *, brand: bool = False) -> str:
    """Public whale-card scrubber used by the alert builders.

    Same guarantee as :func:`sanitize_outbound_text` -- no source channel, no
    Discord markdown, no foreign HTML -- but it never raises so an incoming whale
    message can be cleaned inline before the card is assembled. Returns ``""`` for
    empty input so callers can ``if not cleaned: return None``.
    """
    try:
        return sanitize_outbound_text(text, brand=brand)
    except Exception as exc:  # noqa: BLE001 - never drop a whale alert on a scrub bug
        logger.error("opsec: sanitize_whale_text failed: %s", exc)
        return ""


# --- MAJOR CAUTION banner ----------------------------------------------------
# Any one of these makes the wager "high risk" and forces the caution block.
CAUTION_LONGSHOT_MAX_CENTS = 35
CAUTION_SPREAD_CENTS = 4.0
CAUTION_MINUTES_TO_EXPIRY = 8.0

CAUTION_HEADER = (
    "\u26a0\ufe0f\U0001f6a8 <b><u>MAJOR CAUTION: HIGH-RISK {family} WAGER</u></b> "
    "\U0001f6a8\u26a0\ufe0f"
)


def should_show_caution(
    *,
    ask_price_cents: Any,
    call_family: Any = None,
    spread_cents: Any = None,
    minutes_to_expiry: Any = None,
) -> bool:
    """True when the wager must carry the MAJOR CAUTION banner.

    Triggers on ANY of: a longshot price (<= 35c), the EXPERIMENTAL family, a wide
    spread (>= 4c), or under 8 minutes left to expiry.
    """
    try:
        cents = float(ask_price_cents)
    except (TypeError, ValueError):
        cents = None
    if cents is not None and 0 < cents <= CAUTION_LONGSHOT_MAX_CENTS:
        return True
    if str(call_family or "").strip().upper() == "EXPERIMENTAL":
        return True
    try:
        if spread_cents is not None and float(spread_cents) >= CAUTION_SPREAD_CENTS:
            return True
    except (TypeError, ValueError):
        pass
    try:
        if minutes_to_expiry is not None and float(minutes_to_expiry) < CAUTION_MINUTES_TO_EXPIRY:
            return True
    except (TypeError, ValueError):
        pass
    return False


def format_caution_banner(
    *,
    ask_price_cents: Any,
    call_family: Any,
    alloc_pct: Any = None,
    arbiter_verdict: Any = "",
    elapsed_ms: Any = None,
    vault_lock_pct: Any = 40.0,
) -> str:
    """Render the MAJOR CAUTION block for a high-risk wager (HTML).

    Separated from the rest of the card by horizontal rules so it can never be
    skimmed past. Returns ``""`` when the wager is not high risk.
    """
    family = str(call_family or "REGULAR").strip().upper()
    try:
        cents = float(ask_price_cents)
    except (TypeError, ValueError):
        cents = 0.0
    if not should_show_caution(ask_price_cents=cents, call_family=family):
        return ""
    try:
        raw_alloc = float(alloc_pct) if alloc_pct is not None else 0.0
        # Accept both fraction (0.15) and percent (15.0) call sites.
        pct = raw_alloc * 100.0 if raw_alloc <= 1.0 else raw_alloc
    except (TypeError, ValueError):
        pct = 0.0
    try:
        lock = float(vault_lock_pct)
    except (TypeError, ValueError):
        lock = 40.0
    try:
        ms_text = f"{float(elapsed_ms):.1f}ms"
    except (TypeError, ValueError):
        ms_text = "0.0ms"
    verdict = str(arbiter_verdict or "PENDING")

    lines = [
        CAUTION_HEADER.format(family=_esc(family)),
        f"\U0001f6d1 <b>RISK WARNING:</b> <b>VOLATILE {cents:.0f}\u00a2 ENTRY "
        f"({cents:.0f}% IMPLIED ODDS) \u2014 REQUIRES FAST MOMENTUM</b>",
        f"\U0001f6e1\ufe0f <b>BANKROLL SHIELD:</b> <b>AUTO-THROTTLED TO {pct:.0f}% SIZING "
        f"({lock:.0f}% VAULT LOCKED)</b>",
        f"\u26a1 <b>MICRO-ARBITER ({ms_text}):</b> <b>{_esc(verdict)}</b>",
        HRULE,
    ]
    return sanitize_outbound_text("\n".join(lines))


# --- SEPARATE EXTRA CALL block ----------------------------------------------
EXTRA_CALL_HEADER = (
    "\U0001f680\U0001f680 <b><u>SEPARATE EXTRA CALL \u2014 SECONDARY WHALE ACTION</u></b> "
    "\U0001f680\U0001f680"
)


def format_extra_call_block(
    *,
    ticker: Any,
    side: Any = "yes",
    call_family: Any = "REGULAR",
    entry_cents: Any = None,
    alloc_pct: Any = None,
    receipt: Any = "",
    url: Any = None,
) -> str:
    """Render the separated EXTRA CALL / bonus-play block (HTML).

    An extra call is a *second* strike the whale flagged. It gets its own family
    tag, its own sizing line and its own execution receipt so it is never buried
    in the primary call's prose.
    """
    family = str(call_family or "REGULAR").strip().upper()
    fam_emoji = {"REGULAR": "\U0001f48e", "EXPERIMENTAL": "\U0001f9ea", "LONGSHOT": "\U0001f3af"}.get(
        family, "\U0001f48e"
    )
    try:
        cents = f"{float(entry_cents):.0f}\u00a2"
    except (TypeError, ValueError):
        cents = "n/a"
    try:
        pct = float(alloc_pct)
        pct_text = f"{pct * 100:.0f}%" if pct <= 1.0 else f"{pct:.0f}%"
    except (TypeError, ValueError):
        pct_text = "n/a"

    lines = [
        EXTRA_CALL_HEADER,
        f"{fam_emoji} <b>FAMILY:</b> <b>{_esc(family)} CALL</b>",
        f"\U0001f3af <b>CONTRACT:</b> <b>{_esc(ticker)} ({_esc(str(side).upper())})</b>",
        f"\U0001f4b5 <b>ENTRY:</b> <b>{cents}</b> \u2022 <b>SIZING:</b> <b>{pct_text}</b>",
    ]
    if receipt:
        lines.append(f"\U0001f9fe <b>RECEIPT:</b> <b>{_esc(receipt)}</b>")
    if url:
        lines.append(f'\U0001f517 <a href="{_esc(url)}">Open on Kalshi</a>')
    lines.append(HRULE)
    return sanitize_outbound_text("\n".join(lines))


# --- Ollama tactical blurb (two-phase, non-blocking) -------------------------
DEFAULT_OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")
DEFAULT_OLLAMA_MODEL = os.getenv("OLLAMA_WHALE_MODEL", "qwen2.5-coder:7b")
OLLAMA_TIMEOUT_SEC = 2.5
OLLAMA_MAX_LINES = 2

_OLLAMA_SYSTEM_PROMPT = (
    "You are THE BLACK PEARL tactical desk. Given a Kalshi binary-option "
    "whale call, reply with EXACTLY two short lines. Every word must be bolded "
    "with <b>...</b> and each line must start with one relevant emoji. No "
    "preamble, no markdown headings, no bullet dashes. Mention the strike, the "
    "module family and the risk profile. Maximum 18 words per line."
)


def deterministic_tactical_blurb(
    *,
    ticker: Any,
    side: Any = "yes",
    call_family: Any = "REGULAR",
    entry_cents: Any = None,
    strike_label: Any = "",
) -> str:
    """Instant (zero-I/O) all-bold + emoji tactical line.

    This is phase 1 of the two-phase delivery: it ships with the card in under
    50ms so the operator always has a tactical read immediately, even when the
    local model is cold or offline. Ollama replaces it in phase 2.
    """
    family = str(call_family or "REGULAR").strip().upper()
    fam_emoji = {"REGULAR": "\U0001f48e", "EXPERIMENTAL": "\U0001f9ea", "LONGSHOT": "\U0001f3af"}.get(
        family, "\U0001f48e"
    )
    risk = {
        "REGULAR": "core conviction",
        "EXPERIMENTAL": "feeler / reduced size",
        "LONGSHOT": "high risk / shield armed",
    }.get(family, "core conviction")
    try:
        cents_text = f"{float(entry_cents):.0f}\u00a2"
    except (TypeError, ValueError):
        cents_text = "n/a"
    strike = str(strike_label or ticker or "").strip()
    line1 = (
        f"{fam_emoji} <b>TACTICAL:</b> <b>{_esc(strike)}</b> "
        f"<b>({_esc(str(side).upper())})</b> \u2014 <b>{cents_text} ENTRY</b>"
    )
    line2 = (
        f"\u26a1 <b>PROFILE:</b> <b>{_esc(family)} \u2014 {_esc(risk)}</b> "
        f"\u2022 <b>FAST MOMENTUM ONLY</b>"
    )
    return sanitize_outbound_text(f"{line1}\n{line2}")


def _clean_ollama_reply(raw: Any) -> str:
    """Force the model output into <=2 all-bold + emoji lines, sanitized."""
    text = str(raw or "").strip()
    if not text:
        return ""
    # Drop code fences / markdown the model may wrap around the answer.
    text = re.sub(r"```[a-zA-Z]*", "", text).replace("```", "")
    text = re.sub(r"^\s*[-*\u2022]\s*", "", text, flags=re.MULTILINE)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    kept: list[str] = []
    for line in lines[:OLLAMA_MAX_LINES]:
        # Strip any pre-existing bold tags, then re-bold the whole line.
        line = re.sub(r"</?b>", "", line, flags=re.IGNORECASE).strip()
        if not line:
            continue
        if not line[0].isalnum():
            # Already starts with an emoji/symbol -- keep it as the bullet.
            kept.append(f"<b>{_esc(line)}</b>")
        else:
            kept.append(f"\U0001f9e0 <b>{_esc(line)}</b>")
    if not kept:
        return ""
    return sanitize_outbound_text("\n".join(kept))


async def generate_ollama_blurb(
    *,
    ticker: Any,
    side: Any = "yes",
    call_family: Any = "REGULAR",
    entry_cents: Any = None,
    strike_label: Any = "",
    spot: Any = None,
    timeout: float = OLLAMA_TIMEOUT_SEC,
    base_url: str | None = None,
    model: str | None = None,
) -> str | None:
    """Phase 2: ask local Ollama for a 2-line all-bold + emoji tactical read.

    Hard-capped at ``timeout`` (2.5s default) so a cold or offline model can never
    hold the card hostage. Returns ``None`` on any failure/timeout -- the caller
    simply keeps the deterministic blurb from phase 1.
    """
    try:
        import httpx
    except Exception as exc:  # noqa: BLE001 - optional dependency, never fatal
        logger.warning("opsec: httpx unavailable for Ollama blurb: %s", exc)
        return None

    url = (base_url or DEFAULT_OLLAMA_URL).rstrip("/")
    user_prompt = (
        f"Contract: {ticker}\n"
        f"Side: {str(side).upper()}\n"
        f"Module family: {call_family}\n"
        f"Entry: {entry_cents}c\n"
        f"Strike label: {strike_label}\n"
        f"Spot: {spot}\n"
        "Give the two-line all-bold tactical read now."
    )
    payload = {
        "model": model or DEFAULT_OLLAMA_MODEL,
        "stream": False,
        "messages": [
            {"role": "system", "content": _OLLAMA_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "options": {"temperature": 0.2, "num_predict": 90},
    }
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(f"{url}/api/chat", json=payload)
            if resp.status_code != 200:
                logger.info("opsec: Ollama blurb HTTP %s", resp.status_code)
                return None
            data = resp.json()
        raw = ""
        if isinstance(data, dict):
            message = data.get("message")
            if isinstance(message, dict):
                raw = str(message.get("content") or "")
            if not raw:
                raw = str(data.get("response") or "")
        cleaned = _clean_ollama_reply(raw)
        return cleaned or None
    except Exception as exc:  # noqa: BLE001 - never let the model break the card
        logger.info("opsec: Ollama blurb unavailable (%s)", exc)
        return None


__all__ = [
    "CAUTION_HEADER",
    "CAUTION_LONGSHOT_MAX_CENTS",
    "CAUTION_MINUTES_TO_EXPIRY",
    "CAUTION_SPREAD_CENTS",
    "DEFAULT_OLLAMA_MODEL",
    "DEFAULT_OLLAMA_URL",
    "DUNECALLS_BRAND",
    "DUNECALLS_BRAND_PLAIN",
    "EXTRA_CALL_HEADER",
    "HRULE",
    "LEAK_TOKENS",
    "OLLAMA_TIMEOUT_SEC",
    "assert_zero_discord_leak",
    "deterministic_tactical_blurb",
    "find_discord_leaks",
    "format_caution_banner",
    "format_extra_call_block",
    "generate_ollama_blurb",
    "html_safe_text",
    "safe_outbound",
    "sanitize_outbound_text",
    "sanitize_whale_text",
    "should_show_caution",
]
