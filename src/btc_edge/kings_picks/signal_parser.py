"""Signal parser: turn a Discord whale message into a clean ``KingsSignal``.

Handles the real ``#knigts-calls`` rich format — embedded Kalshi link, exact
``Market `TICKER```, ``Entry **NN¢**``, and a ``# ⬆️/⬇️`` direction header — as well
as the legacy free-text format (``BTC 15m YES above $95,000 max 55c``) used by
tests and ``/kings_simulate_call``.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from btc_edge.kings_picks.conviction import parse_conviction

_YES_WORDS = ("yes", "up", "long", "above", "over", "call", ">", "bull", "bullish")
_NO_WORDS = ("no", "down", "short", "below", "under", "put", "<", "bear", "bearish")

#: WORD-BOUNDARY keyword scans. The legacy ``w in lower`` substring test was a
#: false-positive factory: "put" fired on "I put so much on that one", "no" fired
#: on "now"/"know"/"not", "up" fired on "support"/"upload". Any of those turned
#: ordinary whale COMMENTARY into a DOWN/UP signal that the executor then rejected
#: with a WHALE CALL EXECUTION FAILURE alert.
_YES_RE = re.compile(r"\b(?:yes|up|long|above|over|call|bull|bullish)\b|(?<!\w)>(?!\w)")
_NO_RE = re.compile(r"\b(?:no|down|short|below|under|put|bear|bearish)\b|(?<!\w)<(?!\w)")


def _keyword_direction(lowered: str) -> str:
    """Direction from a legacy keyword, matched on WORD BOUNDARIES only.

    Returns ``"yes"`` / ``"no"`` / ``""``. Deliberately conservative — a stray
    keyword inside prose must never become an executable signal.
    """
    if _YES_RE.search(lowered):
        return "yes"
    if _NO_RE.search(lowered):
        return "no"
    return ""

# Experimental-call classification (the "Dropped Bomb" tier).
_CALL_TIER_STANDARD = "STANDARD"
_CALL_TIER_EXPERIMENTAL = "EXPERIMENTAL"

# Position-reducing instructions. ``@Knight`` posts "Partly closed", "Closed",
# "Exit 75-80¢", "cash out", "cut" and "sell" when he takes profit or bails.
# These are NOT new entries: they must reduce whatever the three wallets already
# hold on the active contract. Classified here so the listener routes them to the
# multi-wallet SELL path instead of dropping the message as "no direction".
ACTION_OPEN = "OPEN"
ACTION_EXIT = "EXIT"
EXIT_PARTIAL = "partial"  # "Partly closed" -> sell 50% (rounded up, min 1)
EXIT_FULL = "full"  # "Closed" / "Exit" -> sell 100% of the open quantity

# PARTIAL is matched FIRST: "Partly closed" contains "closed", so a full-exit
# match must never win over a partial close. Word boundaries stop "cut" from
# matching "execute" and "close" from matching "closes 7:45pm".
_EXIT_PARTIAL_RE = re.compile(
    r"\b(?:partly|partially|partial|half)\s+(?:closed?|close|exit(?:ed)?|out|sold|off)\b",
    re.I,
)
_EXIT_FULL_RE = re.compile(
    r"\b(?:closed|close|exit(?:ed)?|cash\s*out|cashout|cut|sold|sell)\b",
    re.I,
)

# EXIT ANCHOR (live-money guard). An exit SELLS every whale wallet's position, so
# a bare exit verb is never enough: members' chat ("Oof started down, sold lost
# 17...", "cut it", "sell now") parsed as a FULL EXIT (kings_signals row 5495).
# Every real whale exit in the audit DB is a structured card ("Closed · DOWN ·
# BTC 15-Minute | Exit: 25-30¢"), so an exit must carry the card's structure OR
# an explicit market reference.
_EXIT_CARD_RE = re.compile(
    r"(?:\b(?:partly\s+|partially\s+)?closed\s*[·•|:]"
    r"|\bexit\s*:\s*\d{1,3}(?:\s*[-–]\s*\d{1,3})?\s*(?:¢|c\b))",
    re.I,
)
_EXIT_MARKET_REF_RE = re.compile(
    r"\b(?:btc|eth|sol|xrp|gold|bitcoin|ethereum|solana|15[- ]?min(?:ute)?s?|15m|hourly"
    r"|1h|60m|kx[a-z0-9]+(?:-[a-z0-9.]+)*)\b",
    re.I,
)


def has_exit_anchor(text: str) -> bool:
    """True when ``text`` carries a whale exit card's structure or names a market."""
    return bool(text) and bool(_EXIT_CARD_RE.search(text) or _EXIT_MARKET_REF_RE.search(text))


# ---------------------------------------------------------------------------
# P&L RECAP GATE (live-money guard).
#
# After every settled position the whale posts a past-tense SUMMARY of the CLOSED
# contract, e.g.
#
#   "WIN +$220.16 · ABOVE $65,700 · BTC Hourly · Entry 70-75¢ · Exit · Settled
#    100¢ · First fill 9:49 AM · 11 min before close · The King's position, net of
#    Kalshi fees. Not investment advice."
#
# That recap legitimately contains ``Exit`` and ``close``, so ``_EXIT_FULL_RE``
# matched it and the listener fired a FULL-LIQUIDATION fan-out on the CURRENTLY
# ACTIVE contract — a recap of a closed hourly market was about to sell the live
# 15m book. A recap is a REPORT, never an order: it is neither an entry nor an
# exit, so it is rejected outright before any parsing happens.
_RECAP_RE = re.compile(
    r"(?:"
    r"\bwin\b\s*\+?\s*\$"          # "WIN +$220.16"
    r"|\bloss\b\s*-?\s*\$"         # "LOSS -$1,066.28"
    r"|\bsettled\b"                # "Settled 100¢"
    r"|\bfirst\s+fill\b"           # "First fill 9:49 AM"
    r"|net\s+of\s+kalshi\s+fees"   # recap footer — "The King's POSITION, net of…"
    r"|\bp\s*&\s*l\b"              # "P&L"
    r"|\b\d+\s*min(?:ute)?s?\s+before\s+close\b"  # "11 min before close"
    r")",
    re.I,
)
# DELIBERATELY NOT A MARKER: "Not investment advice." Every real ``@THE BLACK PEARL``
# ENTRY call ends with that disclaimer, so treating it as a recap would block the
# entries this gate exists to protect. The recap is distinguished by its PAST-TENSE
# settlement facts instead — "Settled 100¢", "First fill …", "min before close",
# "net of Kalshi fees" (an entry says "The King's FILL price", a recap says
# "The King's POSITION, net of Kalshi fees").


def is_pnl_recap(text: str) -> bool:
    """True when ``text`` is a settled-position P&L recap, not a live order.

    Recaps describe a CLOSED position in the past tense and contain the words
    ``Exit``/``close``, so they must never be classified as an exit instruction
    (nor parsed as a fresh entry). See ``_RECAP_RE``.
    """
    if not text:
        return False
    return bool(_RECAP_RE.search(text))


# Word tokens matched with a word boundary (so "exp" won't match "expensive").
_EXPERIMENTAL_WORD_TOKENS = (
    "experimental",
    "lotto",
    "test",
    "degen",
    "risky",
    "speculative",
    "feeler",
    "exp",
)
# Multi-word phrases matched as substrings (case-insensitive).
_EXPERIMENTAL_PHRASES = ("small size", "high risk", "high-risk", "lottery", "yolo")
# Emoji / bare markers matched as raw substrings.
_EXPERIMENTAL_MARKERS = ("💣",)
_EXPERIMENTAL_WORD_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(w) for w in _EXPERIMENTAL_WORD_TOKENS) + r")\b",
    re.IGNORECASE,
)


def classify_call_tier(text: str) -> str:
    """Classify a whale call as ``STANDARD`` or ``EXPERIMENTAL``.

    EXPERIMENTAL triggers on case-insensitive markers such as ``experimental``,
    ``exp``, ``lotto``, ``test``, ``degen``, ``risky``, ``small size``,
    ``speculative``, ``high risk``, ``feeler``, or ``💣``. Everything else is a
    normal-conviction STANDARD call.
    """
    if not text or not text.strip():
        return _CALL_TIER_STANDARD
    lowered = text.casefold()
    for phrase in _EXPERIMENTAL_PHRASES:
        if phrase in lowered:
            return _CALL_TIER_EXPERIMENTAL
    for marker in _EXPERIMENTAL_MARKERS:
        if marker in text:
            return _CALL_TIER_EXPERIMENTAL
    if _EXPERIMENTAL_WORD_RE.search(text):
        return _CALL_TIER_EXPERIMENTAL
    return _CALL_TIER_STANDARD


def classify_exit_action(text: str) -> tuple[str, str | None]:
    """Classify a whale message as an OPEN call or a position-reducing EXIT.

    Returns ``(action, exit_mode)``:

    * ``(ACTION_OPEN, None)`` — no exit marker; the message is a new entry.
    * ``(ACTION_EXIT, EXIT_PARTIAL)`` — "Partly closed" / "Partial exit" / "Half
      closed". The executor sells 50% of each wallet's open quantity.
    * ``(ACTION_EXIT, EXIT_FULL)`` — "Closed" / "Exit" / "cash out" / "cut" /
      "sell" without a "partly". The executor sells 100% of the open quantity.

    PARTIAL is evaluated first because "Partly closed" also contains "closed".
    """
    if not text or not text.strip():
        return ACTION_OPEN, None
    # A settled-position P&L recap is a REPORT, not an order. Checked FIRST so a
    # recap's "Exit"/"close" wording can never liquidate the live book.
    if is_pnl_recap(text):
        return ACTION_OPEN, None
    # No card structure and no market named: chat, never an order to sell.
    if not has_exit_anchor(text):
        return ACTION_OPEN, None
    if _EXIT_PARTIAL_RE.search(text):
        return ACTION_EXIT, EXIT_PARTIAL
    if _EXIT_FULL_RE.search(text):
        return ACTION_EXIT, EXIT_FULL
    return ACTION_OPEN, None


# Explicit switch markers that turn an exit into a FLIP/SWITCH (exit + move to the
# other side). A plain "Closed" / "Partly closed" / "Closed 4:15 PM" carries none
# of these, so it stays a straight close. "Closed, switching to UP", "flipped to
# DOWN", "now going the other way" all match.
_SWITCH_MARKER_RE = re.compile(
    r"\b(?:switch|switching|switched|flip|flipped|reverse|reversal|now\s+going"
    r"|going\s+up|going\s+down|change\s+to|changed\s+to|instead|opposite)\b",
    re.I,
)


def is_flip_exit(signal: "KingsSignal") -> bool:
    """True when an EXIT signal is a FLIP/SWITCH (exit + move to the other side).

    A plain "Closed" / "Partly closed" / "Closed 4:15 PM" is a straight close (or
    half-close) — no flip. The flip is signalled by an explicit switch marker
    ("Closed, switching to UP", "flipped to DOWN"). The exit still SELLS the held
    position either way; the flag only changes how the alert is branded (🔄 vs 💸)
    so the operator can see the switch.
    """
    return (
        str(getattr(signal, "action", "") or "").upper() == ACTION_EXIT
        and bool(_SWITCH_MARKER_RE.search(getattr(signal, "raw_text", "") or ""))
    )


def _caller_handle(raw: str) -> str | None:
    """The bare @Handle heading a whale post (``@Knight`` / ``@THE BLACK PEARL``).

    Discord role/user mentions (``<@&...>`` / ``<@...>``) are excluded by the
    regex's ``(?<!<)`` guard, so only a genuine caller handle is returned.
    """
    if not raw:
        return None
    m = _CALLER_RE.search(raw)
    return "@" + m.group(1) if m else None

# A price token: "$90,000", "$90k", "90,000", "90500", "90.5k".
_NUMBER = r"\d[\d,]*\.?\d*"
_PRICE = rf"(?:\$\s*)?{_NUMBER}\s*[kK]?"

# Exact Kalshi ticker. Three shapes appear in the wild:
#   * ``Market `KXBTCD-26NOV0523-T75699.99` `` — the backtick-wrapped card form.
#   * ``Market\nKXBTC15M-26NOV081745-45`` — the real Discord card renders the
#     ticker on its own line with NO backticks. The backtick-only pattern missed
#     EVERY live 15m call (``ticker`` came back ``None``, so the listener could
#     never pin the exact contract and held the call as ``ambiguous_strike``).
#   * ``Market: KXBTC15M-26NOV231215-15`` — the v2.4.0 Tampermonkey bridge
#     flattens embed FIELDS as ``name: value``, so the ticker arrives after a
#     COLON. ``[\s:]*`` accepts the colon so this form resolves too.
# The ``KX`` prefix is required so ``Market`` never captures "15-minute" as a
# ticker, and ``\d{4,6}`` covers the hourly (``26NOV0818``) and 15m
# (``26NOV081745``) date/hour/minute stamps alike.
_TICKER = re.compile(
    r"Market[\s:]*`?(?P<t>KX[A-Z0-9]+-\d{2}[A-Z]{3}\d{4,6}(?:-[A-Z]?\d+(?:\.\d+)?)?)`?",
    re.I,
)

# Embedded Kalshi deep link: ``[↗️ Open on Kalshi](<URL>)``.
_URL = re.compile(r"\[[^\]]*\]\(\s*<?(?P<u>https?://kalshi\.com/[^\s>)]+)", re.I)
# Raw (un-markdowned) Kalshi deep link — the v2.4.0 bridge flattens the embed so
# the URL may arrive as a bare ``https://kalshi.com/markets/…`` line.
_URL_RAW = re.compile(r"(?P<u>https?://kalshi\.com/markets/[^\s>)\]]+)", re.I)

# Entry price: ``Entry **63.6¢**``, ``Entry 63.6c``, or the whale's BAND form
# ``Entry 70-75¢``. A band means "the King filled inside 70-75¢" — the
# executable cap is the TOP of the band, so the bot can never pay more than the
# whale did. ``_ENTRY_CENTS`` / ``_ENTRY_FRACTION`` remain as legacy fallbacks.
_ENTRY = re.compile(
    r"Entry\s*\*{0,2}\s*(?P<e>\d+(?:\.\d+)?)\s*(?:[-\u2013]\s*(?P<hi>\d+(?:\.\d+)?))?\s*[,\s]*[¢cC]",
    re.I,
)

# LAST-RESORT prose band. The Firefox DOM bridge can capture a TRUNCATED card: the
# structured ``Entry\n70-75¢`` field has not rendered yet, leaving only the prose
# "…Potential profit on $1,000 at the King's 70-75,¢ entry, before fees". The
# bridge also injects a ``,`` separator between tokens ("70-75,¢"). Without this
# fallback the call carries NO actionable anchor and the chatter gate drops a REAL
# entry as ``unparseable`` — silently, with no Telegram ping.
# Anchored on "King's" so no other band in the message can be mistaken for the cap.
_ENTRY_BAND_LOOSE = re.compile(
    r"King[\u2019']?s\s+(?P<e>\d{1,2}(?:\.\d+)?)\s*[-\u2013]\s*(?P<hi>\d{1,2}(?:\.\d+)?)\s*[,\s]*[¢cC]",
    re.I,
)

# Exit band: ``Exit 75-80¢`` / ``Exit at 75-80c`` / ``exit 75¢``. Only the
# ``Exit``-prefixed form is matched on purpose — a bare ``65-70¢`` band belongs to
# ``Entry`` and must never be mistaken for the whale's exit target.
_EXIT_RANGE = re.compile(
    r"Exit\s*(?:at\s*)?(?P<lo>\d{1,2}(?:\.\d+)?)\s*(?:[-–—]\s*(?P<hi>\d{1,2}(?:\.\d+)?))?\s*[¢cC]",
    re.I,
)

# A caller handle: ``@Knight`` / ``@THE BLACK PEARL``. Excludes Discord role/user
# mentions (``<@&...>`` / ``<@...>``) via the ``(?<!<)`` guard, so only a bare
# ``@Handle`` is captured. ``@l1lmanss`` / ``@knowthyself777`` (the mirror-wallet
# handles) are the same shape, so the caller is whatever handle heads the post.
_CALLER_RE = re.compile(r"(?<!<)@([A-Za-z][A-Za-z0-9_.]{0,30})\b")

# Strike in the header: ``# ⬇️ No · $75,700``.
_STRIKE_DOT = re.compile(r"·\s*\$?(?P<s>\d[\d,]*\.?\d*)")

# Legacy free-text strike / entry (kept for tests + simulate). The ``btc``
# pattern carries a ``(?<![A-Z0-9])`` guard so a stray ``KXBTC15M`` ticker can
# never be misread as "BTC15" -> a $15 strike (which then held every 15m call as
# ambiguous when the ticker regex failed).
_STRIKE_PATTERNS = (
    re.compile(rf"(?:strike|above|over|below|under|target|at)\s*(?P<s>{_PRICE})", re.I),
    re.compile(rf"(?<![A-Z0-9])(?:btc|bitcoin)\s*(?:price\s*)?(?:at\s*)?(?P<s>{_PRICE})", re.I),
)
_ENTRY_FRACTION = re.compile(r"(?:max|entry|<=|≤|at most|limit|cap)\s*(?P<e>0?\.\d{1,3})", re.I)
_ENTRY_CENTS = re.compile(r"(?:max|entry|<=|≤|at most|limit|cap)\s*(?P<e>\d{1,2})\s*c\b", re.I)


def _to_float(value: str) -> float:
    """Normalize a price token ('90k', '90,500', '90.5k') to a float."""
    v = value.replace(",", "").replace("$", "").strip()
    if v.lower().endswith("k"):
        return float(v[:-1]) * 1000.0
    return float(v)


# ---------------------------------------------------------------------------
# STATED CLOSE TIME — "closes 2pm EST" / "closes 2:00 PM EST".
#
# A ticker-less HOURLY whale call names its EXPIRY in prose but not its contract.
# The KXBTCD list repeats the same $100 strike ladder in EVERY hourly window, so a
# strike alone can never identify the contract: the resolver must know WHICH window
# the call meant. These patterns recover it. Nothing is ever inferred when the text
# does not state it (see ``parse_kings_signal`` step 5b).
# ---------------------------------------------------------------------------
_CLOSE_AMPM_RE = re.compile(
    r"closes?\s*(?:at\s*)?(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>[ap])\s*\.?\s*m\b",
    re.I,
)
#: 24-hour form requires a COLON, so "closes in 6 minutes" can never match.
_CLOSE_24H_RE = re.compile(r"closes?\s*(?:at\s*)?(?P<h>\d{1,2}):(?P<m>\d{2})(?!\d)", re.I)

#: How far in the PAST a stated close may be and still be usable. Anything older is
#: a stale/replayed message and must never be silently re-anchored to tomorrow.
STALE_CLOSE_GRACE_S = 900.0


def _eastern_tzinfo():
    """America/New_York when tzdata is available, else a fixed EST offset."""
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("America/New_York")
    except Exception:  # noqa: BLE001 - tzdata can be absent on a bare Windows build
        from datetime import timedelta, timezone

        return timezone(timedelta(hours=-5))


def est_wall_clock_epoch(
    hour: int, minute: int = 0, now_ts: float | None = None
) -> float | None:
    """Epoch seconds for THIS Eastern day's ``hour:minute``, or ``None``.

    Handles EST/EDT for free (zoneinfo), and returns ``None`` when the instant is
    more than :data:`STALE_CLOSE_GRACE_S` in the past so a replayed message can
    never re-anchor to TOMORROW's expiry window.
    """
    try:
        hour = int(hour) % 24
        minute = int(minute) % 60
    except (TypeError, ValueError):
        return None
    now = float(now_ts) if now_ts is not None else time.time()
    try:
        from datetime import datetime

        local = datetime.fromtimestamp(now, _eastern_tzinfo())
        candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        epoch = float(candidate.timestamp())
    except Exception:  # noqa: BLE001 - a clock/zone failure must never guess
        return None
    if epoch - now < -STALE_CLOSE_GRACE_S:
        return None
    return epoch


@dataclass(slots=True)
class KingsSignal:
    asset: str = "BTC"
    contract_type: str = "15m"  # "15m" | "60m" (hourly)
    side: str = "yes"  # "yes" | "no"
    strike_price: float | None = None
    max_entry_price: float | None = None  # 0..1 fraction (YES contract price cap)
    ticker: str | None = None  # exact Kalshi contract ticker (when present)
    url: str | None = None  # exact Kalshi deep link (when present)
    raw_text: str = ""
    timestamp: float = field(default_factory=time.time)
    #: The call's STATED hourly close ("closes 2pm EST") as epoch seconds, plus the
    #: Eastern wall-clock components so the resolver can re-anchor against its own
    #: ``now_ts`` rather than trusting a parse-time clock.
    target_close_ts: float | None = None
    close_hour_est: int | None = None
    close_minute_est: int | None = None
    source: str = "discord"
    call_tier: str = "STANDARD"  # "STANDARD" | "EXPERIMENTAL"
    p_win: float | None = None  # 0..1 whale-stated win probability (None = unknown)
    #: Optional per-source calibration: the SIGNAL SOURCE's observed win rate (0..1)
    #: and the number of settled samples behind it. When missing/zero-history the
    #: sizing path falls back to the price-bucket empirical win rate (never NaN).
    source_win_rate: float | None = None
    source_samples: int = 0
    # Position-reducing instruction (the whale's "Partly closed" / "Closed" /
    # "Exit 75-80¢"). ``action="OPEN"`` keeps every legacy caller byte-identical.
    action: str = ACTION_OPEN  # "OPEN" | "EXIT"
    exit_mode: str | None = None  # "partial" | "full" when action == "EXIT"
    exit_price_lo: float | None = None  # 0..1 lower bound of the exit band
    exit_price_hi: float | None = None  # 0..1 upper bound of the exit band
    caller: str | None = None  # the @Handle that posted the call (e.g. "@Knight")
    conviction: str | None = None  # King's tier: BRONZE/SILVER/GOLD/PLATINUM (None = none)


def _header_direction(raw: str) -> str | None:
    """Direction from the rich header (``# ⬇️ No`` / ``# ⬆️ Up`` / ``# ⬇️ Down``)."""
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("#") and not s.startswith("##") and not s.startswith("###"):
            low = s.lower()
            if re.search(r"\b(no|down|short|below|under)\b", low):
                return "no"
            if re.search(r"\b(yes|up|long|above|over)\b", low):
                return "yes"
    return None


def parse_kings_signal(text: str) -> KingsSignal | None:
    """Parse an unstructured whale message into a ``KingsSignal`` (or None).

    Fails open to ``None`` only when there is no directional content at all.
    """
    if not text or not text.strip():
        return None
    raw = text.strip()
    # 0) P&L RECAP GATE — a settled-position summary is NEVER an executable signal.
    #    It is neither an entry nor an exit, so it is rejected BEFORE the ticker,
    #    entry-price and exit regexes can turn "Exit · Settled 100¢ · First fill"
    #    into a full-liquidation order on the currently active contract.
    if is_pnl_recap(raw):
        return None
    lower = raw.lower()

    # 1) Exact ticker + deep link (rich format).
    ticker: str | None = None
    m = _TICKER.search(raw)
    if m:
        ticker = m.group("t").upper()
    url: str | None = None
    m = _URL.search(raw)
    if m:
        url = m.group("u")
    else:
        m = _URL_RAW.search(raw)
        if m:
            url = m.group("u")

    # 2) Entry price (rich ``Entry **63.6¢**`` / band ``Entry 70-75¢``, else
    #    legacy max-entry). A band resolves to its TOP — the executable cap must
    #    never exceed what the whale actually paid. Values above 1.0 are cents.
    max_entry: float | None = None
    m = _ENTRY.search(raw)
    if m:
        try:
            lo = float(m.group("e"))
            hi_group = m.group("hi")
            top = max(lo, float(hi_group)) if hi_group else lo
            max_entry = top / 100.0 if top > 1.0 else top
        except (TypeError, ValueError):
            max_entry = None
    if max_entry is None:
        for pat in (_ENTRY_FRACTION, _ENTRY_CENTS):
            m = pat.search(raw)
            if m:
                try:
                    v = float(m.group("e"))
                except ValueError:
                    continue
                max_entry = v / 100.0 if pat is _ENTRY_CENTS else v
                break
    if max_entry is None:
        # LAST-RESORT: recover the cap from the whale's PROSE band when the
        # structured "Entry <band>¢" field was truncated away by the DOM bridge.
        # Recovering the cap is what keeps the call actionable — without an anchor
        # the chatter gate below drops it and the operator is never pinged.
        m = _ENTRY_BAND_LOOSE.search(raw)
        if m:
            try:
                lo = float(m.group("e"))
                hi_group = m.group("hi")
                top = max(lo, float(hi_group)) if hi_group else lo
                max_entry = top / 100.0 if top > 1.0 else top
            except (TypeError, ValueError):
                max_entry = None

    # 2b) Exit/close instruction. A "Partly closed / Closed / Exit 75-80¢" post is
    #     a POSITION-REDUCING order for contracts the three wallets already hold,
    #     not a new entry. Classified before the direction gate so an exit with no
    #     direction header is never dropped as "no directional content".
    action, exit_mode = classify_exit_action(raw)
    exit_price_lo: float | None = None
    exit_price_hi: float | None = None
    m = _EXIT_RANGE.search(raw)
    if m:
        try:
            lo_raw = float(m.group("lo"))
            hi_raw = float(m.group("hi")) if m.group("hi") else lo_raw
            exit_price_lo = lo_raw / 100.0 if lo_raw > 1.0 else lo_raw
            exit_price_hi = hi_raw / 100.0 if hi_raw > 1.0 else hi_raw
            # Defend against "Exit 80-75¢" typos: the band is always lo <= hi.
            if exit_price_hi < exit_price_lo:
                exit_price_lo, exit_price_hi = exit_price_hi, exit_price_lo
        except (TypeError, ValueError):
            exit_price_lo = exit_price_hi = None

    # 3) Direction (rich header first, then legacy keywords).
    header_side = _header_direction(raw)
    side = header_side
    keyword_side = ""
    if side is None:
        keyword_side = _keyword_direction(lower)
        if keyword_side:
            side = keyword_side
        elif action == ACTION_EXIT:
            # "Closed" / "cash out" with no direction: the executor resolves the
            # held side from the live positions instead of guessing a contract.
            side = ""
        else:
            return None

    # 4) Strike (rich ``· $75,700`` first, then legacy patterns — but NEVER parse a
    #    strike out of a rich message's ticker, e.g. "KXBTC15M" → 15).
    strike: float | None = None
    m = _STRIKE_DOT.search(raw)
    if m:
        try:
            strike = _to_float(m.group("s"))
        except ValueError:
            strike = None
    if strike is None and ticker is None:
        for pat in _STRIKE_PATTERNS:
            m = pat.search(raw)
            if m:
                try:
                    strike = _to_float(m.group("s"))
                except ValueError:
                    strike = None
                if strike is not None:
                    break

    # 5) Market type (hourly vs 15m).
    contract_type = "15m"
    if "hourly" in lower or " 1h" in lower or "60m" in lower or "60 min" in lower:
        contract_type = "60m"

    # 5b) STATED CLOSE TIME. A ticker-less hourly call names its expiry in prose
    #     ("closes 2pm EST"). Recorded as BOTH the Eastern wall-clock components and
    #     an absolute epoch, so the resolver can re-anchor against its own ``now_ts``
    #     (and the replay check can re-derive it from a historical timestamp).
    close_hour_est: int | None = None
    close_minute_est: int | None = None
    _close = _CLOSE_AMPM_RE.search(raw)
    if _close:
        _h12 = int(_close.group("h")) % 12
        close_hour_est = _h12 + (12 if _close.group("ap").lower() == "p" else 0)
        close_minute_est = int(_close.group("m") or 0)
    else:
        _close = _CLOSE_24H_RE.search(raw)
        if _close:
            _h24 = int(_close.group("h"))
            _mi = int(_close.group("m"))
            if 0 <= _h24 <= 23 and 0 <= _mi <= 59:
                close_hour_est, close_minute_est = _h24, _mi
    target_close_ts: float | None = None
    if close_hour_est is not None:
        target_close_ts = est_wall_clock_epoch(close_hour_est, close_minute_est or 0)
    if contract_type == "60m" and target_close_ts is None:
        # No stated hour on a 1H call. The ONLY unambiguous reading is the current
        # active top-of-the-hour expiry — there is exactly one such window, so this
        # is a reading, not a guess. Never applied to a 15m call, and never applied
        # when the text named a specific hour that failed to parse.
        try:
            import math as _math

            target_close_ts = float(_math.ceil(time.time() / 3600.0) * 3600)
        except Exception:  # noqa: BLE001 - a clock failure must never guess
            target_close_ts = None

    # 6) CHATTER GATE — a bare direction keyword is NOT a tradeable call.
    #
    # A real King call always carries an ACTIONABLE ANCHOR: an entry cap
    # ("Entry 55-60¢"), a strike ("$75,700"), an exact ticker, or the Kalshi deep
    # link. Commentary ("I put so much on that one") carries none of them, so it
    # must be ignored at parse time instead of becoming a signal that fails with
    # "missing valid whale entry cap" and alarms the group.
    if action == ACTION_OPEN and keyword_side and side in ("yes", "no"):
        actionable = (
            max_entry is not None
            or strike is not None
            or ticker is not None
            or url is not None
        )
        if not actionable:
            return None

    return KingsSignal(
        asset="BTC",
        contract_type=contract_type,
        side=side,
        strike_price=strike,
        max_entry_price=max_entry,
        ticker=ticker,
        url=url,
        raw_text=raw,
        target_close_ts=target_close_ts,
        close_hour_est=close_hour_est,
        close_minute_est=close_minute_est,
        call_tier=classify_call_tier(raw),
        action=action,
        exit_mode=exit_mode,
        exit_price_lo=exit_price_lo,
        exit_price_hi=exit_price_hi,
        caller=_caller_handle(raw),
        conviction=parse_conviction(raw),
    )


_DISCORD_MENTION_RE = re.compile(r"<@[&!]?\d+>")
_DISCORD_TIMESTAMP_RE = re.compile(r"<t:\d+:[A-Za-z]>")
_MARKDOWN_LINK_RE = re.compile(r"\[[^\]]*\]\(<[^>]*>\)")
# Pure CTA/note/stat boilerplate lines to drop from a clean summary.
_BOILERPLATE_RE = re.compile(
    r"^(?:"
    r"tap\b|fills?\b|closes?\b|filled\b|"
    r"open on kalshi\b|"
    r"\+?\$\s*[\d,]+"        # profit line "+$342"
    r"|potential profit\b|"
    r"↗️|✅"
    r")",
    re.I,
)


# The Firefox DOM bridge hands us Discord's ``textContent``, so an embed arrives as
# its field values joined by `` · `` AND its own commas. A repeated embed therefore
# shows up twice verbatim, and each ``·`` / ``,`` separator arrives as its own
# segment. These are the exact artefacts that made the Admin DM read
# ``"@Knight · Up · , · 15-minute market · closes 7:45pm EST · , · ..."`` twice over.
_WHALE_SEPARATOR_RE = re.compile(r"\s*·\s*|\r?\n")
_SEPARATOR_ONLY = frozenset({",", ";", "·", "|", "-", "—", "•", ":", "."})


def clean_whale_text(raw: str) -> str:
    """Return a compact, human-readable version of a raw Discord whale message.

    Strips role/user mentions (``<@&...>``), Discord timestamps (``<t:...:R>``),
    markdown links / bold / backticks / ``#`` headings, the zero-width space, and
    pure CTA/note/stat boilerplate, leaving only the meaningful signal text
    joined with `` · ``.

    Also collapses the DOM-bridge artefacts: the bridge forwards Discord's
    ``textContent``, so the same embed often arrives twice and every field
    separator (``·`` / ``,``) arrives as a standalone segment. Duplicate and
    separator-only segments are dropped, so the "Raw Whale Call" line in the
    Admin DM echoes the call exactly ONCE instead of twice.
    """
    if not raw:
        return ""
    text = raw.replace("\u200b", " ")
    text = _DISCORD_MENTION_RE.sub("", text)
    text = _DISCORD_TIMESTAMP_RE.sub("", text)
    text = _MARKDOWN_LINK_RE.sub("", text)
    text = text.replace("**", "").replace("`", "")

    out: list[str] = []
    seen: set[str] = set()
    for piece in _WHALE_SEPARATOR_RE.split(text):
        piece = piece.strip()
        # A bare separator (``,`` / ``·``) is bridge noise, never signal text.
        if piece in _SEPARATOR_ONLY:
            continue
        piece = re.sub(r"^#+\s*", "", piece)
        piece = re.sub(r"^-#\s*", "", piece)
        piece = re.sub(r"^[,;:]+\s*", "", piece)
        piece = re.sub(r"\s*[,;:]+$", "", piece)
        piece = re.sub(r"\s+", " ", piece).strip()
        if not piece:
            continue
        if _BOILERPLATE_RE.match(piece):
            continue
        # The bridge emits the whole embed twice; keep only the first copy.
        key = piece.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(piece)
    return " · ".join(out)

