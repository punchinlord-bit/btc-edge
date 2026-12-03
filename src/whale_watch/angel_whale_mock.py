"""Angel Whale Mock — forensic reverse-engineering + shadow-tracking engine.

This module reverse-engineers a signal provider's published call tape (both the
live call feed and the settlement ledger) into structured rows, classifies every
call into one of five algorithmic regimes, stores the result in the Whale Watch
SQLite schema, and replays the historical sequence through several bankroll
sizing rules so the desk can see what a given sizing policy would actually have
produced.

Design contract
---------------
* **Pure parsing.** Every extractor is a module-level pure function returning
  ``None`` on no-match rather than raising, so a malformed message can never
  crash the ingest loop.
* **Idempotent ingest.** Rows are keyed on a deterministic ``signal_uid`` derived
  from the raw text, so replaying the same tape twice never double-counts.
* **OPSEC.** No provider identity string is ever emitted from this module. All
  outbound text goes through
  :func:`btc_edge.kings_picks.opsec_formatter.sanitize_outbound_text`.

Nothing here places an order. It parses, classifies, records and simulates.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator

logger = logging.getLogger(__name__)

# --- regimes -----------------------------------------------------------------
REGIME_A_GRIND = "REGIME_A_GRIND"
REGIME_B_LATE_LOCK = "REGIME_B_LATE_LOCK"
REGIME_C_LONGSHOT = "REGIME_C_LONGSHOT"
REGIME_D_FLIP = "REGIME_D_FLIP"
REGIME_E_HOURLY_SWEEP = "REGIME_E_HOURLY_SWEEP"

REGIMES: tuple[str, ...] = (
    REGIME_A_GRIND,
    REGIME_B_LATE_LOCK,
    REGIME_C_LONGSHOT,
    REGIME_D_FLIP,
    REGIME_E_HOURLY_SWEEP,
)

REGIME_LABEL: dict[str, str] = {
    REGIME_A_GRIND: "A · Early/Mid-Window Momentum Grind",
    REGIME_B_LATE_LOCK: "B · Late-Window Gamma Snipe",
    REGIME_C_LONGSHOT: "C · Late-Window Tail Longshot",
    REGIME_D_FLIP: "D · Mid-Window Stop/Flip",
    REGIME_E_HOURLY_SWEEP: "E · Correlated Hourly Sweep",
}

# Regime boundaries, in seconds before window close.
LATE_LOCK_WINDOW_SEC = 300      # Regime B: <= 5 minutes to close
LONGSHOT_WINDOW_SEC = 420       # Regime C: <= 7 minutes to close
GRIND_WINDOW_SEC = 900          # Regime A: 5-15 minutes to close
LONGSHOT_MAX_CENTS = 30.0       # Regime C: 5c-30c tail zone
SWEEP_BURST_SEC = 120           # Regime E: multi-strike burst window

# Kalshi V2 taker fee schedule, matching ``kalshi_client.KALSHI_TAKER_FEE_RATE``.
KALSHI_TAKER_FEE_RATE = 0.07

# Tags that can appear on a call.
TAG_REGULAR = "REGULAR"
TAG_EXPERIMENTAL = "EXPERIMENTAL"
TAG_LONGSHOT = "LONGSHOT"
TAG_EXPERIMENTAL_LONGSHOT = "EXPERIMENTAL_LONGSHOT"
TAGS: tuple[str, ...] = (
    TAG_REGULAR,
    TAG_EXPERIMENTAL,
    TAG_LONGSHOT,
    TAG_EXPERIMENTAL_LONGSHOT,
)

# Direction tokens mapped to a canonical UP/DOWN side.
_UP_TOKENS = ("UP", "YES", "ABOVE", "LONG", "CALL", "HIGHER", "OVER")
_DOWN_TOKENS = ("DOWN", "NO", "BELOW", "SHORT", "PUT", "LOWER", "UNDER")

# --- regexes -----------------------------------------------------------------
# ``78.5¢`` / ``14.7¢`` / ``78.5c`` / ``78.5 cents``
_ENTRY_SINGLE_RE = re.compile(
    r"(?P<price>\d{1,3}(?:\.\d+)?)\s*(?:¢|â‚¬|c(?:\b|ents?\b)|cents?\b)", re.IGNORECASE
)
# ``60-65¢`` / ``60 - 65 ¢`` / ``5-10c`` / ``70–75¢`` (hyphen or en/em dash)
_ENTRY_RANGE_RE = re.compile(
    r"(?P<low>\d{1,3}(?:\.\d+)?)\s*[-\u2010-\u2015]\s*(?P<high>\d{1,3}(?:\.\d+)?)"
    r"\s*(?:¢|â‚¬|c(?:\b|ents?\b)|cents?\b)",
    re.IGNORECASE,
)
# ``KXBTC15M-26NOV080600-00`` and ``KXBTCD-26NOV0810-T95000``
_TICKER_RE = re.compile(r"\b(?P<ticker>KX[A-Z0-9]+-\d{2}[A-Z]{3}\d{2,}[A-Z0-9.\-]*)\b")
# ``Fills: 20`` / ``Fills 20``
_FILLS_RE = re.compile(r"\bFills?\s*[:=]?\s*(?P<count>\d{1,7})\b", re.IGNORECASE)
# ``14 min before close`` / ``91 s before close`` / ``2m before close``
_TIME_BEFORE_CLOSE_RE = re.compile(
    r"(?P<value>\d{1,3}(?:\.\d+)?)\s*"
    r"(?P<unit>min(?:ute)?s?|m|s|sec(?:ond)?s?)\s*"
    r"(?:before|to)\s*(?:the\s*)?close",
    re.IGNORECASE,
)
# ``Sold 33.7¢`` / ``Closed 9.8¢`` / ``Sold at 53.5c``
_EARLY_EXIT_RE = re.compile(
    r"(?:Sold|Closed|Exit(?:ed)?)\s*(?:at|@)?\s*"
    r"(?P<price>\d{1,3}(?:\.\d+)?)\s*(?:¢|â‚¬|c(?:\b|ents?\b)|cents?\b)",
    re.IGNORECASE,
)
# ``Net P&L: $1,234.56`` / ``+$2,421.72`` / ``-$1,276.14``
_NET_PNL_RE = re.compile(
    r"(?:(?P<sign>[+\-\u2212])?\s*\$?\s*(?P<amount>\d[\d,]*(?:\.\d+)?))"
)
# NOTE: the settlement regexes deliberately do NOT end with ``\b``. ``¢`` is a
# non-word character, so ``(?:¢|c)\b`` never matches "100¢" at end of string —
# the boundary assertion fails between two non-word characters. Matching the
# cents glyph without a trailing boundary is what makes "Settled 100¢" work.
_SETTLED_100_RE = re.compile(
    r"\b(?:settled|won)\b.*?\b100\s*(?:¢|c(?:ents?)?\b)", re.IGNORECASE
)
_SETTLED_0_RE = re.compile(
    r"\b(?:settled|lost)\b.*?\b0\s*(?:¢|c(?:ents?)?\b)", re.IGNORECASE
)
# Timestamp allows an ``a``/``b`` disambiguating suffix (two calls in one minute),
# so no trailing ``\b`` — "20:16b" would otherwise be rejected.
_TS_RE = re.compile(
    r"\b(?P<mm>\d{2})/(?P<dd>\d{2})\s+(?P<hh>\d{2}):(?P<mi>\d{2})(?:\b|(?=[A-Za-z]))"
)
# ``FLIP`` / ``#flip`` — an explicit same-window directional reversal marker.
_FLIP_RE = re.compile(r"#?\bFLIP\b", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Fee + payoff arithmetic
# ---------------------------------------------------------------------------
def fee_cents_per_contract(price_cents: float) -> float:
    """Kalshi V2 taker fee in cents for one contract bought at ``price_cents``.

    The schedule is ``0.07 * p * (1 - p)`` in dollars per contract, so a 50c
    contract costs 1.75c and a 5c contract costs 0.33c. The fee is charged on
    entry and again on an early exit, which is why a stop-out costs more than the
    raw price move suggests.
    """
    try:
        p = float(price_cents) / 100.0
    except (TypeError, ValueError):
        return 0.0
    p = max(0.0, min(1.0, p))
    return KALSHI_TAKER_FEE_RATE * p * (1.0 - p) * 100.0


def net_return_multiplier(
    entry_cents: float, exit_cents: float, *, early_exit: bool = False
) -> float:
    """Net profit/loss per dollar risked, after Kalshi fees.

    A full win (``exit_cents >= 100``) returns ``(100 - entry - fee) / entry``.
    A full loss (``exit_cents <= 0``) returns ``-1.0`` — the whole stake.
    An early exit pays the price difference minus BOTH taker fees, floored at
    ``-1.0`` so a stop-out can never exceed a total loss.
    """
    try:
        entry = float(entry_cents)
        exit_ = float(exit_cents)
    except (TypeError, ValueError):
        return 0.0
    if entry <= 0:
        return 0.0
    if exit_ >= 100.0:
        net = (100.0 - entry) - fee_cents_per_contract(entry)
        return net / entry
    if exit_ <= 0.0:
        return -1.0
    net = (exit_ - entry) - fee_cents_per_contract(entry)
    if early_exit:
        net -= fee_cents_per_contract(exit_)
    return max(-1.0, net / entry)


# ---------------------------------------------------------------------------
# Parsed record
# ---------------------------------------------------------------------------
@dataclass
class ParsedCall:
    """One structured whale call / settlement row."""

    raw_text: str
    source: str = "LIVE"                      # "LIVE" | "LEDGER"
    timestamp: str = ""                       # "MM/DD HH:MM" when present
    ticker: str = ""
    market_type: str = "15M"                  # "15M" | "HOURLY"
    direction: str = ""                       # "UP" | "DOWN"
    entry_min_cents: float = 0.0
    entry_max_cents: float = 0.0
    fills: int = 0
    seconds_before_close: int = 0
    tags: tuple[str, ...] = ()
    early_exit: bool = False
    early_exit_cents: float | None = None
    exit_cents: float | None = None
    net_pnl_dollars: float | None = None
    same_window_flip: bool = False
    regime: str = REGIME_A_GRIND
    outcome: str = "UNSETTLED"                # WIN | LOSS | FLAT | UNSETTLED
    contracts: float = 0.0

    @property
    def entry_mid_cents(self) -> float:
        """Midpoint of the entry bounds (exact price when the call was not a range)."""
        if self.entry_max_cents <= 0 and self.entry_min_cents <= 0:
            return 0.0
        if self.entry_max_cents <= 0:
            return self.entry_min_cents
        return (self.entry_min_cents + self.entry_max_cents) / 2.0

    @property
    def is_range(self) -> bool:
        return abs(self.entry_max_cents - self.entry_min_cents) > 1e-9

    @property
    def signal_uid(self) -> str:
        """Deterministic id so re-ingesting the same tape is idempotent."""
        raw = (
            f"{self.source}|{self.timestamp}|{self.ticker}|"
            f"{self.direction}|{self.raw_text}"
        ).encode()
        return hashlib.sha1(raw).hexdigest()[:24]

    def as_row(self) -> dict[str, Any]:
        """Flatten to a DB row dict."""
        return {
            "signal_uid": self.signal_uid,
            "source": self.source,
            "captured_at": self.timestamp,
            "raw_text": self.raw_text,
            "ticker": self.ticker,
            "market_type": self.market_type,
            "direction": self.direction,
            "entry_min_cents": self.entry_min_cents,
            "entry_max_cents": self.entry_max_cents,
            "entry_mid_cents": self.entry_mid_cents,
            "fills": self.fills,
            "seconds_before_close": self.seconds_before_close,
            "tags": json.dumps(list(self.tags)),
            "early_exit": int(self.early_exit),
            "early_exit_cents": self.early_exit_cents,
            "exit_cents": self.exit_cents,
            "net_pnl_dollars": self.net_pnl_dollars,
            "same_window_flip": int(self.same_window_flip),
            "regime": self.regime,
            "outcome": self.outcome,
            "contracts": self.contracts,
            "created_at": time.time(),
        }


# ---------------------------------------------------------------------------
# Pure parsers — every one returns None/empty on no-match, never raises
# ---------------------------------------------------------------------------
def parse_entry_bounds(text: str) -> tuple[float, float, float] | None:
    """Parse an entry price into ``(min_cents, max_cents, mid_cents)``.

    Handles BOTH published formats:

    * exact entries — ``78.5¢`` / ``14.7c`` -> ``(78.5, 78.5, 78.5)``
    * range entries — ``60-65¢`` / ``5-10c`` -> ``(60.0, 65.0, 62.5)``

    Ranges are matched FIRST so ``60-65¢`` is never misread as the single price
    ``65¢``. Returns ``None`` when no cent price is present.
    """
    if not text:
        return None
    m = _ENTRY_RANGE_RE.search(text)
    if m:
        try:
            low = float(m.group("low"))
            high = float(m.group("high"))
        except ValueError:
            return None
        if high < low:
            low, high = high, low
        return (low, high, (low + high) / 2.0)
    m = _ENTRY_SINGLE_RE.search(text)
    if m:
        try:
            price = float(m.group("price"))
        except ValueError:
            return None
        return (price, price, price)
    return None


def parse_tags(text: str) -> tuple[str, ...]:
    """Extract the call's tier tag(s) in canonical form.

    ``EXPERIMENTAL`` + ``LONGSHOT`` together collapse to
    ``EXPERIMENTAL_LONGSHOT`` so downstream sizing sees one unambiguous tier.
    """
    if not text:
        return (TAG_REGULAR,)
    upper = text.upper()
    has_exp = "EXPERIMENTAL" in upper or "\U0001f9ea" in text
    has_long = "LONGSHOT" in upper or "\U0001f3af" in text
    if has_exp and has_long:
        return (TAG_EXPERIMENTAL_LONGSHOT,)
    if has_long:
        return (TAG_LONGSHOT,)
    if has_exp:
        return (TAG_EXPERIMENTAL,)
    return (TAG_REGULAR,)


def parse_ticker(text: str) -> str:
    """Extract the first Kalshi market ticker from free text."""
    if not text:
        return ""
    m = _TICKER_RE.search(text.upper())
    return m.group("ticker") if m else ""


def market_type_of(ticker: str) -> str:
    """``HOURLY`` for a KXBTCD strike, ``15M`` for a KXBTC15M window."""
    t = str(ticker or "").upper()
    if t.startswith("KXBTCD") or "-T" in t:
        return "HOURLY"
    return "15M"


def parse_direction(text: str) -> str:
    """Map the first direction token in the text to ``UP`` / ``DOWN``.

    ``DOWN`` is checked before ``UP`` because ``DOWN`` contains ``OWN`` but more
    importantly because ``"NO"`` must not shadow a later ``"UP"``.
    """
    upper = " " + str(text or "").upper() + " "
    for token in _DOWN_TOKENS:
        if re.search(rf"\b{token}\b", upper):
            return "DOWN"
    for token in _UP_TOKENS:
        if re.search(rf"\b{token}\b", upper):
            return "UP"
    return ""


def parse_fills(text: str) -> int:
    """Parse ``Fills: 20`` -> 20; 0 when absent."""
    if not text:
        return 0
    m = _FILLS_RE.search(text)
    if not m:
        return 0
    try:
        return int(m.group("count"))
    except ValueError:
        return 0


def parse_seconds_before_close(text: str) -> int:
    """Parse ``14 min before close`` -> 840 and ``91 s before close`` -> 91."""
    if not text:
        return 0
    m = _TIME_BEFORE_CLOSE_RE.search(text)
    if not m:
        return 0
    try:
        value = float(m.group("value"))
    except ValueError:
        return 0
    unit = (m.group("unit") or "").lower()
    seconds = value * 60.0 if unit.startswith("m") else value
    return int(round(seconds))


def parse_early_exit_cents(text: str) -> float | None:
    """Parse ``Sold 33.7¢`` -> 33.7; ``None`` when the call ran to settlement."""
    if not text:
        return None
    m = _EARLY_EXIT_RE.search(text)
    if not m:
        return None
    try:
        return float(m.group("price"))
    except ValueError:
        return None


def parse_net_pnl_dollars(text: str) -> float | None:
    """Parse a signed dollar P&L out of a settlement line.

    Requires a ``$`` marker or an explicit leading sign so a cent price, a fill
    count or a timestamp is never mistaken for money.
    """
    if not text:
        return None
    # Strip tickers FIRST. A ticker like "KXBTC15M-26NOV300946-00" contains the
    # fragments "-26" and "-00", which the loose money regex happily reads as
    # signed dollar amounts. Removing the ticker leaves only real money tokens.
    cleaned = _TICKER_RE.sub(" ", text)
    # Then anchor on the P&L label. A range entry such as "35-40¢" would
    # otherwise be read as the signed amount "-40". Everything that matters sits
    # after the label, so slicing there removes every false positive at once.
    anchor = -1
    upper = cleaned.upper()
    for marker in ("P&L", "PNL", "PROFIT", "NET P"):
        idx = upper.rfind(marker)
        if idx > anchor:
            anchor = idx
    if anchor >= 0:
        cleaned = cleaned[anchor:]
    for m in _NET_PNL_RE.finditer(cleaned):
        token = m.group(0)
        sign = m.group("sign")
        if sign is None and "$" not in token:
            continue
        try:
            amount = float(m.group("amount").replace(",", ""))
        except ValueError:
            continue
        if sign in ("-", "\u2212"):
            amount = -amount
        return amount
    return None


def derive_contracts(
    net_pnl_dollars: float | None, entry_cents: float, exit_cents: float
) -> float:
    """Infer contract count from the ledger's net P&L.

    ``abs(net_pnl) / abs(profit per contract)`` where the per-contract move is
    ``(exit - entry) / 100`` dollars. Returns 0.0 when the inputs are unusable.
    """
    if net_pnl_dollars is None:
        return 0.0
    move = abs(float(exit_cents) - float(entry_cents)) / 100.0
    if move <= 1e-9:
        return 0.0
    return abs(float(net_pnl_dollars)) / move


def classify_regime(
    *,
    tags: Iterable[str] = (),
    entry_mid_cents: float = 0.0,
    seconds_before_close: int = 0,
    market_type: str = "15M",
    early_exit: bool = False,
    same_window_flip: bool = False,
) -> str:
    """Assign exactly one of the five regimes to a call.

    Precedence is deliberate and documented:

    1. ``REGIME_D_FLIP`` — an active exit/stop, or an opposite-direction flip on
       the same window. Behaviour first: a flip is a different trade type
       regardless of its price.
    2. ``REGIME_C_LONGSHOT`` — a longshot tag, or any entry mid ``<= 30c``.
       Safety second: the 15% cap must catch every tail ticket.
    3. ``REGIME_E_HOURLY_SWEEP`` — a KXBTCD hourly ladder leg.
    4. ``REGIME_B_LATE_LOCK`` — entered inside the final 5 minutes.
    5. ``REGIME_A_GRIND`` — everything else (the 5-15 minute momentum grind).
    """
    tagset = {str(t).strip().upper() for t in (tags or ())}
    if same_window_flip or early_exit:
        return REGIME_D_FLIP
    if TAG_LONGSHOT in tagset or TAG_EXPERIMENTAL_LONGSHOT in tagset:
        return REGIME_C_LONGSHOT
    if float(entry_mid_cents or 0.0) <= LONGSHOT_MAX_CENTS:
        return REGIME_C_LONGSHOT
    if str(market_type or "").upper() == "HOURLY":
        return REGIME_E_HOURLY_SWEEP
    if 0 < int(seconds_before_close or 0) <= LATE_LOCK_WINDOW_SEC:
        return REGIME_B_LATE_LOCK
    return REGIME_A_GRIND


def _extract_timestamp(text: str) -> str:
    """Pull the ``MM/DD HH:MM`` stamp from a message header."""
    m = _TS_RE.search(text or "")
    return f"{m.group('mm')}/{m.group('dd')} {m.group('hh')}:{m.group('mi')}" if m else ""


def _outcome_from(exit_cents: float | None, net_pnl: float | None) -> str:
    """WIN / LOSS / FLAT from the settlement price, falling back to the P&L sign."""
    if exit_cents is not None:
        if exit_cents >= 100.0:
            return "WIN"
        if exit_cents <= 0.0:
            return "LOSS"
        return "FLAT"
    if net_pnl is not None:
        if net_pnl > 0:
            return "WIN"
        if net_pnl < 0:
            return "LOSS"
        return "FLAT"
    return "UNSETTLED"


def _settlement_price(text: str, early_exit_cents: float | None) -> float | None:
    """Resolve the exit price: an early sale, else 100c won / 0c lost."""
    if early_exit_cents is not None:
        return early_exit_cents
    if _SETTLED_100_RE.search(text or ""):
        return 100.0
    if _SETTLED_0_RE.search(text or ""):
        return 0.0
    return None


def parse_ledger_entry(text: str) -> ParsedCall | None:
    """Parse one settlement-ledger row into a :class:`ParsedCall`.

    The ledger carries the outcome: a settlement price (100c / 0c) or an early
    ``Sold 33.7¢`` exit, plus the realized dollar P&L from which the contract
    count is inferred. Returns ``None`` when the row has no entry price at all.
    """
    bounds = parse_entry_bounds(text)
    if bounds is None:
        return None
    low, high, mid = bounds
    early = parse_early_exit_cents(text)
    exit_cents = _settlement_price(text, early)
    net_pnl = parse_net_pnl_dollars(text)
    ticker = parse_ticker(text)
    tags = parse_tags(text)
    seconds = parse_seconds_before_close(text)
    mtype = market_type_of(ticker)
    early_flag = early is not None
    # A same-window reversal leg is tagged ``FLIP`` in the tape. It is a distinct
    # trade type even when the reversal itself ran to a clean settlement, so it
    # must not fall through to the Regime B/A buckets.
    flip_flag = bool(_FLIP_RE.search(text or ""))
    outcome = _outcome_from(exit_cents, net_pnl)
    return ParsedCall(
        raw_text=text,
        source="LEDGER",
        timestamp=_extract_timestamp(text),
        ticker=ticker,
        market_type=mtype,
        direction=parse_direction(text),
        entry_min_cents=low,
        entry_max_cents=high,
        fills=parse_fills(text),
        seconds_before_close=seconds,
        tags=tags,
        early_exit=early_flag,
        early_exit_cents=early,
        exit_cents=exit_cents,
        net_pnl_dollars=net_pnl,
        same_window_flip=flip_flag,
        regime=classify_regime(
            tags=tags,
            entry_mid_cents=mid,
            seconds_before_close=seconds,
            market_type=mtype,
            early_exit=early_flag,
            same_window_flip=flip_flag,
        ),
        outcome=outcome,
        contracts=derive_contracts(net_pnl, mid, exit_cents if exit_cents is not None else mid),
    )


def parse_live_call(text: str) -> ParsedCall | None:
    """Parse one live call-feed message into a :class:`ParsedCall`.

    The live feed carries the intent (direction + price + countdown) but no
    outcome, so ``outcome`` stays ``UNSETTLED`` until the ledger row arrives.
    Returns ``None`` when no entry price is present.
    """
    bounds = parse_entry_bounds(text)
    if bounds is None:
        return None
    low, high, mid = bounds
    ticker = parse_ticker(text)
    tags = parse_tags(text)
    seconds = parse_seconds_before_close(text)
    mtype = market_type_of(ticker)
    return ParsedCall(
        raw_text=text,
        source="LIVE",
        timestamp=_extract_timestamp(text),
        ticker=ticker,
        market_type=mtype,
        direction=parse_direction(text),
        entry_min_cents=low,
        entry_max_cents=high,
        fills=parse_fills(text),
        seconds_before_close=seconds,
        tags=tags,
        regime=classify_regime(
            tags=tags,
            entry_mid_cents=mid,
            seconds_before_close=seconds,
            market_type=mtype,
        ),
        outcome="UNSETTLED",
    )


def parse_any(text: str) -> ParsedCall | None:
    """Try the ledger format first (it is a superset), then the live format."""
    ledger = parse_ledger_entry(text)
    if ledger is not None and ledger.exit_cents is not None:
        return ledger
    return parse_live_call(text) or ledger


# ---------------------------------------------------------------------------
# SQLite schema — lives in the SAME Whale Watch database as the rest of the
# shadow-tracking tables, so a single backup captures the whole tape.
# ---------------------------------------------------------------------------
def default_db_path() -> str:
    """Resolve the Angel Whale database path.

    ``ANGEL_WHALE_DB_PATH`` wins, then the shared ``WHALE_WATCH_DB_PATH``, then
    ``data/whale_watch.db`` (where every other repo database lives).
    """
    return (
        os.getenv("ANGEL_WHALE_DB_PATH")
        or os.getenv("WHALE_WATCH_DB_PATH")
        or str(Path("data") / "whale_watch.db")
    )


ANGEL_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS angel_whale_signals (
    signal_uid            TEXT PRIMARY KEY,
    source                TEXT NOT NULL DEFAULT 'LIVE',
    captured_at           TEXT NOT NULL DEFAULT '',
    raw_text              TEXT NOT NULL DEFAULT '',
    ticker                TEXT NOT NULL DEFAULT '',
    market_type           TEXT NOT NULL DEFAULT '15M',
    direction             TEXT NOT NULL DEFAULT '',
    entry_min_cents       REAL NOT NULL DEFAULT 0.0,
    entry_max_cents       REAL NOT NULL DEFAULT 0.0,
    entry_mid_cents       REAL NOT NULL DEFAULT 0.0,
    fills                 INTEGER NOT NULL DEFAULT 0,
    seconds_before_close  INTEGER NOT NULL DEFAULT 0,
    tags                  TEXT NOT NULL DEFAULT '[]',
    early_exit            INTEGER NOT NULL DEFAULT 0,
    early_exit_cents      REAL,
    exit_cents            REAL,
    net_pnl_dollars       REAL,
    same_window_flip      INTEGER NOT NULL DEFAULT 0,
    regime                TEXT NOT NULL DEFAULT 'REGIME_A_GRIND',
    outcome               TEXT NOT NULL DEFAULT 'UNSETTLED',
    contracts             REAL NOT NULL DEFAULT 0.0,
    created_at            REAL NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS ix_angel_signals_regime ON angel_whale_signals (regime);
CREATE INDEX IF NOT EXISTS ix_angel_signals_ticker ON angel_whale_signals (ticker);
CREATE INDEX IF NOT EXISTS ix_angel_signals_captured ON angel_whale_signals (captured_at);

CREATE TABLE IF NOT EXISTS angel_divergence_audit (
    id                        INTEGER PRIMARY KEY AUTOINCREMENT,
    window_ticker             TEXT NOT NULL DEFAULT '',
    event_prefix              TEXT NOT NULL DEFAULT '',
    angel_direction           TEXT NOT NULL DEFAULT '',
    angel_entry_mid_cents     REAL NOT NULL DEFAULT 0.0,
    local_prob                REAL NOT NULL DEFAULT 0.0,
    local_edge                REAL NOT NULL DEFAULT 0.0,
    guard_rejection_reason    TEXT NOT NULL DEFAULT '',
    kalshi_live_ask_at_ingest REAL NOT NULL DEFAULT 0.0,
    slippage_cents            REAL NOT NULL DEFAULT 0.0,
    divergence                TEXT NOT NULL DEFAULT 'AGREE',
    created_at                REAL NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS ix_angel_div_window ON angel_divergence_audit (window_ticker);
CREATE INDEX IF NOT EXISTS ix_angel_div_reason ON angel_divergence_audit (guard_rejection_reason);
"""


class AngelWhaleStore:
    """SQLite-backed forensic tape for parsed whale calls + local divergence.

    Every write is idempotent: ``angel_whale_signals`` is keyed on the parsed
    row's deterministic ``signal_uid``, so replaying the same tape twice updates
    in place instead of double-counting a call.
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path or default_db_path()).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()

    # -- plumbing ---------------------------------------------------------
    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """WAL-mode write transaction with a 30s busy timeout."""
        conn = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _ensure_schema(self) -> None:
        with self.transaction() as conn:
            conn.executescript(ANGEL_SCHEMA_SQL)

    def table_names(self) -> list[str]:
        with self.transaction() as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
        return [r["name"] for r in rows]

    # -- writes -----------------------------------------------------------
    def record_signal(self, call: ParsedCall) -> bool:
        """Insert or update one parsed call. Returns True when a NEW row landed."""
        row = call.as_row()
        columns = ", ".join(row.keys())
        placeholders = ", ".join("?" for _ in row)
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT 1 FROM angel_whale_signals WHERE signal_uid=?",
                (row["signal_uid"],),
            ).fetchone()
            conn.execute(
                f"INSERT OR REPLACE INTO angel_whale_signals ({columns}) "  # noqa: S608
                f"VALUES ({placeholders})",
                tuple(row.values()),
            )
            return existing is None

    def ingest_tape(self, texts: Iterable[str], *, source: str = "LEDGER") -> dict[str, int]:
        """Parse and store many raw messages. Returns per-outcome counters."""
        stats = {"parsed": 0, "skipped": 0, "new": 0, "updated": 0}
        for text in texts:
            call = parse_ledger_entry(text) if source == "LEDGER" else parse_live_call(text)
            if call is None:
                stats["skipped"] += 1
                continue
            stats["parsed"] += 1
            if self.record_signal(call):
                stats["new"] += 1
            else:
                stats["updated"] += 1
        return stats

    def record_divergence(
        self,
        *,
        window_ticker: str,
        event_prefix: str = "",
        angel_direction: str = "",
        angel_entry_mid_cents: float = 0.0,
        local_prob: float = 0.0,
        local_edge: float = 0.0,
        guard_rejection_reason: str = "",
        kalshi_live_ask_at_ingest: float = 0.0,
        divergence: str = "",
    ) -> int:
        """Log one window's angel-vs-local comparison; returns the row id.

        ``slippage_cents`` is derived, not supplied: the gap between the price the
        provider published and the ask actually available when we ingested the
        call. A positive number means we would have paid MORE than the tape says.
        """
        slip = 0.0
        if kalshi_live_ask_at_ingest > 0 and angel_entry_mid_cents > 0:
            slip = float(kalshi_live_ask_at_ingest) - float(angel_entry_mid_cents)
        if not divergence:
            if guard_rejection_reason:
                divergence = "LOCAL_BLOCKED"
            elif abs(float(local_edge)) < 0.02 and local_prob > 0:
                divergence = "AGREE"
            elif not local_prob:
                divergence = "ANGEL_ONLY"
            else:
                divergence = "DIVERGE"
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO angel_divergence_audit ("
                "window_ticker, event_prefix, angel_direction, angel_entry_mid_cents, "
                "local_prob, local_edge, guard_rejection_reason, kalshi_live_ask_at_ingest, "
                "slippage_cents, divergence, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    str(window_ticker).upper(),
                    str(event_prefix).upper(),
                    str(angel_direction).upper(),
                    float(angel_entry_mid_cents),
                    float(local_prob),
                    float(local_edge),
                    str(guard_rejection_reason),
                    float(kalshi_live_ask_at_ingest),
                    slip,
                    str(divergence).upper(),
                    time.time(),
                ),
            )
            return int(cur.lastrowid or 0)

    # -- reads ------------------------------------------------------------
    def list_signals(
        self,
        *,
        regime: str | None = None,
        settled_only: bool = False,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Return parsed signals, newest first, as plain dicts."""
        sql = "SELECT * FROM angel_whale_signals WHERE 1=1"
        params: list[Any] = []
        if regime:
            sql += " AND regime = ?"
            params.append(str(regime).upper())
        if settled_only:
            sql += " AND outcome IN ('WIN','LOSS','FLAT')"
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(int(limit))
        with self.transaction() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["tags"] = json.loads(item.get("tags") or "[]")
            except (TypeError, ValueError):
                item["tags"] = []
            out.append(item)
        return out

    def regime_stats(self, *, settled_only: bool = True) -> dict[str, dict[str, Any]]:
        """Per-regime win rate and net P&L from the stored tape.

        ``win_rate`` is computed on settled rows only. ``expectancy_dollars`` is
        the mean net P&L per settled call — the number that matters for sizing,
        because Regime C wins rarely but wins enormously.
        """
        # Win/loss is scored on the SIGN OF REALIZED P&L, not on the settlement
        # price. An early stop-out that still banks a small profit is a win even
        # though its exit price sits between 0c and 100c. ``flats`` counts those
        # mid-window exits separately so the W/L split stays honest.
        sql = (
            "SELECT regime, "
            "COUNT(*) AS settled, "
            "SUM(CASE WHEN net_pnl_dollars > 0 THEN 1 ELSE 0 END) AS wins, "
            "SUM(CASE WHEN net_pnl_dollars <= 0 THEN 1 ELSE 0 END) AS losses, "
            "SUM(CASE WHEN early_exit = 1 THEN 1 ELSE 0 END) AS flats, "
            "COALESCE(SUM(net_pnl_dollars),0.0) AS pnl "
            "FROM angel_whale_signals"
        )
        if settled_only:
            sql += " WHERE outcome IN ('WIN','LOSS','FLAT')"
        sql += " GROUP BY regime"
        stats: dict[str, dict[str, Any]] = {}
        with self.transaction() as conn:
            rows = conn.execute(sql).fetchall()
        for row in rows:
            regime = str(row["regime"] or REGIME_A_GRIND)
            settled = int(row["settled"] or 0)
            pnl = float(row["pnl"] or 0.0)
            stats[regime] = {
                "regime": regime,
                "label": REGIME_LABEL.get(regime, regime),
                "wins": int(row["wins"] or 0),
                "losses": int(row["losses"] or 0),
                "flats": int(row["flats"] or 0),
                "settled": settled,
                "net_pnl": round(pnl, 2),
                "win_rate": round((int(row["wins"] or 0) / settled) if settled else 0.0, 4),
                "expectancy_dollars": round((pnl / settled) if settled else 0.0, 4),
            }
        return stats

    def slippage_stats(self, *, min_samples: int = 1) -> dict[str, Any]:
        """Aggregate ingest slippage: how much worse we paid than the tape claimed.

        A positive ``avg_slippage_cents`` means the live Kalshi ask sat ABOVE the
        published entry — the provider's fill price was not achievable for us.
        ``by_regime`` splits it so Regime C (5c-30c) can be judged separately from
        Regime A/B, where a 2c gap is far more damaging in relative terms.
        """
        sql = (
            "SELECT a.slippage_cents AS slip, s.regime AS regime "
            "FROM angel_divergence_audit a "
            "LEFT JOIN angel_whale_signals s ON s.ticker = a.window_ticker "
            "WHERE a.kalshi_live_ask_at_ingest > 0"
        )
        with self.transaction() as conn:
            rows = conn.execute(sql).fetchall()

        def _agg(values: list[float]) -> dict[str, Any]:
            if not values:
                return {
                    "samples": 0,
                    "avg_slippage_cents": 0.0,
                    "max_slippage_cents": 0.0,
                }
            return {
                "samples": len(values),
                "avg_slippage_cents": round(sum(values) / len(values), 3),
                "max_slippage_cents": round(max(values), 3),
            }

        by_regime: dict[str, list[float]] = {}
        for row in rows:
            key = str(row["regime"] or "UNKNOWN")
            by_regime.setdefault(key, []).append(float(row["slip"] or 0.0))

        overall = _agg([float(r["slip"] or 0.0) for r in rows])
        overall["by_regime"] = {
            regime: _agg(vals)
            for regime, vals in sorted(by_regime.items())
            if len(vals) >= min_samples
        }
        return overall

    def top_rejection_reasons(self, *, limit: int = 10) -> list[dict[str, Any]]:
        """The guards that most often blocked a whale call we should have taken."""
        sql = (
            "SELECT guard_rejection_reason AS reason, COUNT(*) AS n, "
            "COALESCE(AVG(slippage_cents),0.0) AS avg_slip "
            "FROM angel_divergence_audit "
            "WHERE guard_rejection_reason <> '' "
            "GROUP BY guard_rejection_reason "
            "ORDER BY n DESC LIMIT ?"
        )
        with self.transaction() as conn:
            rows = conn.execute(sql, (int(limit),)).fetchall()
        return [
            {
                "reason": str(r["reason"]),
                "count": int(r["n"] or 0),
                "avg_slippage_cents": round(float(r["avg_slip"] or 0.0), 3),
            }
            for r in rows
        ]

    def divergence_summary(self) -> dict[str, int]:
        """Counts per divergence verdict — how often we agreed with the whale."""
        with self.transaction() as conn:
            rows = conn.execute(
                "SELECT divergence, COUNT(*) AS n FROM angel_divergence_audit "
                "GROUP BY divergence ORDER BY n DESC"
            ).fetchall()
        return {str(r["divergence"] or "UNKNOWN"): int(r["n"] or 0) for r in rows}


# ---------------------------------------------------------------------------
# Historical tape — 75 settled rows, Oct 30 to Nov 8 2026, verbatim in the
# provider's own ledger wording. Kept as RAW TEXT on purpose: the verification
# suite re-parses these strings, so any regex regression fails loudly instead of
# silently drifting from the source.
# ---------------------------------------------------------------------------
LEDGER_TAPE: tuple[str, ...] = (
    # ---- Oct 30 (16 rows) -------------------------------------------------
    "10/30 09:46 DOWN KXBTC15M-26NOV300946-00 63¢ Fills: 14 14 min before close Settled 100¢ Net P&L: +$566.63",
    "10/30 10:16 DOWN KXBTC15M-26NOV301016-00 76.2¢ Fills: 20 12 min before close Settled 100¢ Net P&L: +$700.95",
    "10/30 10:46 UP KXBTC15M-26NOV301046-00 84¢ Fills: 20 5 min before close Settled 100¢ Net P&L: +$254.82",
    "10/30 16:01 UP KXBTC15M-26NOV301601-00 70.7¢ Fills: 20 13 min before close Settled 100¢ Net P&L: +$503.90",
    "10/30 17:01 DOWN KXBTC15M-26NOV301701-00 69¢ Fills: 20 13 min before close Settled 100¢ Net P&L: +$1,052.00",
    "10/30 17:16 UP KXBTC15M-26NOV301716-00 73¢ Fills: 20 13 min before close Sold 13¢ Net P&L: -$1,276.14",
    "10/30 18:46 UP KXBTC15M-26NOV301846-00 79¢ Fills: 20 11 min before close Settled 100¢ Net P&L: +$428.15",
    "10/30 19:01 DOWN KXBTC15M-26NOV301901-00 85¢ Fills: 20 2 min before close Settled 100¢ Net P&L: +$335.39",
    "10/30 19:31 DOWN KXBTC15M-26NOV301931-00 22¢ 🎯 LONGSHOT Fills: 20 91 s before close Settled 0¢ Net P&L: -$887.85",
    "10/30 20:31a UP KXBTC15M-26NOV302031-00 66¢ FLIP Fills: 20 13 min before close Sold 53.5¢ Net P&L: -$283.23",
    "10/30 20:31b DOWN KXBTC15M-26NOV302031-00 43¢ FLIP Fills: 20 4 min before close Settled 100¢ Net P&L: +$2,421.72",
    "10/30 21:01 UP KXBTC15M-26NOV302101-00 75¢ Fills: 20 11 min before close Settled 100¢ Net P&L: +$476.88",
    "10/30 21:16a UP KXBTC15M-26NOV302116-00 73.8¢ FLIP Fills: 20 13 min before close Sold 33.7¢ Net P&L: -$1,478.85",
    "10/30 21:16b DOWN KXBTC15M-26NOV302116-00 68¢ FLIP Fills: 20 3 min before close Settled 100¢ Net P&L: +$535.84",
    "10/30 21:31 UP KXBTC15M-26NOV302131-00 66¢ Fills: 20 13 min before close Sold 9.8¢ Net P&L: -$1,018.17",
    "10/30 21:46 UP KXBTC15M-26NOV302146-00 79¢ Fills: 20 9 min before close Settled 100¢ Net P&L: +$395.61",
    # ---- Oct 31 - Nov 1 (7 rows) ------------------------------------------
    "10/31 19:16 UP KXBTC15M-26NOV311916-00 82.1¢ Fills: 20 5 min before close Settled 0¢ Net P&L: -$1,913.88",
    "11/01 07:16 DOWN KXBTC15M-26NOV010716-00 53.4¢ Fills: 20 2 min before close Settled 0¢ Net P&L: -$1,994.54",
    "11/01 09:16 UP KXBTC15M-26NOV010916-00 53.6¢ 🧪 EXPERIMENTAL Fills: 20 5 min before close Settled 100¢ Net P&L: +$1,167.80",
    "11/01 09:46 UP KXBTC15M-26NOV010946-00 70¢ Fills: 20 3 min before close Settled 100¢ Net P&L: +$408.94",
    "11/01 10:46 UP KXBTC15M-26NOV011046-00 68¢ Fills: 20 7 min before close Settled 0¢ Net P&L: -$1,045.58",
    "11/01 11:16 DOWN KXBTC15M-26NOV011116-00 62.8¢ 🧪 EXPERIMENTAL Fills: 20 7 min before close Settled 100¢ Net P&L: +$889.53",
    "11/01 20:01 DOWN KXBTC15M-26NOV012001-00 48.8¢ Fills: 20 100 s before close Settled 100¢ Net P&L: +$985.54",
    # ---- Nov 2 - Nov 3 (5 rows) --------------------------------------------
    "11/02 10:46 UP KXBTC15M-26NOV021046-00 14.7¢ 🧪 🎯 EXPERIMENTAL LONGSHOT Fills: 20 2 min before close Settled 100¢ Net P&L: +$3,268.36",
    "11/02 20:01 UP KXBTC15M-26NOV022001-00 27.2¢ 🎯 LONGSHOT Fills: 20 99 s before close Settled 100¢ Net P&L: +$5,800.71",
    "11/02 20:16 DOWN KXBTC15M-26NOV022016-00 34¢ Fills: 20 4 min before close Settled 0¢ Net P&L: -$978.53",
    "11/03 21:31 DOWN KXBTC15M-26NOV032131-00 79.3¢ Fills: 20 11 min before close Settled 100¢ Net P&L: +$401.14",
    "11/03 23:01 UP KXBTC15M-26NOV032301-00 75¢ Fills: 20 10 min before close Settled 100¢ Net P&L: +$443.71",
    # ---- Nov 4 (6 rows) ----------------------------------------------------
    "11/04 10:16 UP KXBTC15M-26NOV041016-00 72¢ Fills: 20 13 min before close Settled 100¢ Net P&L: +$504.15",
    "11/04 11:31 UP KXBTC15M-26NOV041131-00 75¢ Fills: 20 10 min before close Settled 100¢ Net P&L: +$472.38",
    "11/04 17:46 UP KXBTC15M-26NOV041746-00 70-75¢ Fills: 20 10 min before close Settled 100¢ Net P&L: +$1,639.04",
    "11/04 20:16a UP KXBTC15M-26NOV042016-00 60-65¢ FLIP Fills: 20 4 min before close Sold 67.5¢ Net P&L: -$147.41",
    "11/04 20:16b DOWN KXBTC15M-26NOV042016-00 35-40¢ FLIP Fills: 20 4 min before close Settled 100¢ Net P&L: +$13,140.47",
    "11/04 21:16 UP KXBTC15M-26NOV042116-00 70-75¢ Fills: 20 9 min before close Settled 100¢ Net P&L: +$1,577.60",
    # ---- Nov 5 (17 rows) — includes the 3-leg Regime E hourly sweep at 11:01
    "11/05 10:04 DOWN KXBTCD-26NOV0810-T95000 80-85¢ Fills: 20 3 min before close Settled 100¢ Net P&L: +$828.38",
    "11/05 10:31 DOWN KXBTC15M-26NOV051031-00 85-90¢ Fills: 20 5 min before close Settled 100¢ Net P&L: +$604.56",
    "11/05 10:46 DOWN KXBTC15M-26NOV051046-00 75-80¢ Fills: 20 2 min before close Settled 100¢ Net P&L: +$1,339.51",
    "11/05 11:01a DOWN KXBTC15M-26NOV051101-00 60-65¢ Fills: 20 14 min before close Settled 100¢ Net P&L: +$1,998.06",
    "11/05 11:01b DOWN KXBTCD-26NOV0811-T94000 70-75¢ Fills: 20 14 min before close Settled 100¢ Net P&L: +$637.68",
    "11/05 11:01c DOWN KXBTCD-26NOV0811-T93000 60-65¢ Fills: 20 14 min before close Settled 100¢ Net P&L: +$1,491.45",
    "11/05 11:01d DOWN KXBTCD-26NOV0811-T92000 50-55¢ Fills: 20 14 min before close Settled 100¢ Net P&L: +$895.43",
    "11/05 12:31 DOWN KXBTC15M-26NOV051231-00 65-70¢ Fills: 20 13 min before close Settled 100¢ Net P&L: +$1,822.27",
    "11/05 13:31 UP KXBTC15M-26NOV051331-00 60-65¢ Fills: 20 3 min before close Settled 100¢ Net P&L: +$1,082.68",
    "11/05 16:16 DOWN KXBTC15M-26NOV051616-00 85-90¢ Fills: 20 9 min before close Settled 100¢ Net P&L: +$665.93",
    "11/05 17:31 DOWN KXBTC15M-26NOV051731-00 80-85¢ Fills: 20 6 min before close Settled 100¢ Net P&L: +$1,118.64",
    "11/05 18:01a DOWN KXBTC15M-26NOV051801-00 75-80¢ Fills: 20 12 min before close Settled 100¢ Net P&L: +$1,416.76",
    "11/05 18:01b DOWN KXBTCD-26NOV0818-T91000 55-60¢ Fills: 20 11 min before close Settled 0¢ Net P&L: -$28.23",
    "11/05 18:01c DOWN KXBTCD-26NOV0818-T90000 65-70¢ Fills: 20 6 min before close Settled 100¢ Net P&L: +$1,329.28",
    "11/05 19:31 UP KXBTC15M-26NOV051931-00 70-75¢ Fills: 20 14 min before close Settled 100¢ Net P&L: +$1,577.60",
    "11/05 21:16 DOWN KXBTC15M-26NOV052116-00 75-80¢ Fills: 20 6 min before close Settled 0¢ Net P&L: -$4,811.40",
    "11/05 23:03 DOWN KXBTCD-26NOV0823-T89000 60-65¢ Fills: 20 2 min before close Settled 0¢ Net P&L: -$1,096.98",
    # ---- Nov 6 (12 rows) — the 10:16 flip into a 5-10c tail is the biggest win
    "11/06 10:03 DOWN KXBTCD-26NOV0806-T88000 80-85¢ Fills: 20 4 min before close Settled 100¢ Net P&L: +$58.03",
    "11/06 10:16a DOWN KXBTC15M-26NOV061016-00 80-85¢ FLIP Fills: 20 11 min before close Sold 92.5¢ Net P&L: +$571.76",
    "11/06 10:16b UP KXBTC15M-26NOV061016-00 5-10¢ FLIP 🧪 🎯 EXPERIMENTAL LONGSHOT Fills: 20 3 min before close Settled 100¢ Net P&L: +$31,819.26",
    "11/06 10:46 DOWN KXBTC15M-26NOV061046-00 75-80¢ Fills: 20 14 min before close Settled 0¢ Net P&L: -$4,823.55",
    "11/06 15:16 DOWN KXBTC15M-26NOV061516-00 15-20¢ 🧪 🎯 EXPERIMENTAL LONGSHOT Fills: 20 7 min before close Settled 100¢ Net P&L: +$20,589.65",
    "11/06 16:16 UP KXBTC15M-26NOV061616-00 45-50¢ Fills: 20 15 min before close Settled 100¢ Net P&L: +$8,595.56",
    "11/06 17:31 UP KXBTC15M-26NOV061731-00 65-70¢ Fills: 20 11 min before close Settled 100¢ Net P&L: +$1,945.80",
    "11/06 17:46 UP KXBTC15M-26NOV061746-00 70-75¢ Fills: 20 2 min before close Settled 100¢ Net P&L: +$3,218.63",
    "11/06 18:16 DOWN KXBTC15M-26NOV061816-00 65-70¢ 🧪 EXPERIMENTAL Fills: 20 2 min before close Settled 100¢ Net P&L: +$6,637.61",
    "11/06 20:01 DOWN KXBTC15M-26NOV062001-00 65-70¢ 🧪 EXPERIMENTAL Fills: 20 2 min before close Settled 100¢ Net P&L: +$5,592.02",
    "11/06 21:01 DOWN KXBTC15M-26NOV062101-00 45-50¢ 🧪 EXPERIMENTAL Fills: 20 4 min before close Settled 0¢ Net P&L: -$14,880.84",
    "11/06 23:31 DOWN KXBTC15M-26NOV062331-00 55-60¢ 🧪 EXPERIMENTAL Fills: 20 4 min before close Settled 100¢ Net P&L: +$2,461.88",
    # ---- Nov 7 (5 rows) ----------------------------------------------------
    "11/07 05:31 UP KXBTC15M-26NOV070531-00 35-40¢ 🧪 EXPERIMENTAL Fills: 20 3 min before close Settled 0¢ Net P&L: -$7,655.65",
    "11/07 06:31 UP KXBTC15M-26NOV070631-00 50-55¢ 🧪 EXPERIMENTAL Fills: 20 2 min before close Settled 0¢ Net P&L: -$10,746.07",
    "11/07 17:31 DOWN KXBTC15M-26NOV071731-00 15-20¢ 🎯 LONGSHOT Fills: 20 2 min before close Settled 100¢ Net P&L: +$81,683.84",
    "11/07 17:46 UP KXBTC15M-26NOV071746-00 50-55¢ Fills: 20 15 min before close Settled 100¢ Net P&L: +$2,988.54",
    "11/07 18:16 UP KXBTC15M-26NOV071816-00 85-90¢ Fills: 20 1 min before close Settled 100¢ Net P&L: +$1,142.93",
    # ---- Nov 8 (7 rows) ----------------------------------------------------
    "11/08 01:16 UP KXBTC15M-26NOV080116-00 35-40¢ Fills: 20 6 min before close Settled 0¢ Net P&L: -$8,007.87",
    "11/08 02:31 UP KXBTC15M-26NOV080231-00 35-40¢ Fills: 20 8 min before close Settled 0¢ Net P&L: -$2,020.05",
    "11/08 02:46 DOWN KXBTC15M-26NOV080246-00 25-30¢ 🎯 LONGSHOT Fills: 20 9 min before close Settled 0¢ Net P&L: -$10,123.81",
    "11/08 03:46 DOWN KXBTC15M-26NOV080346-00 40-45¢ Fills: 20 8 min before close Settled 0¢ Net P&L: -$4,810.27",
    "11/08 04:01 UP KXBTC15M-26NOV080401-00 55-60¢ Fills: 20 8 min before close Settled 100¢ Net P&L: +$13,772.88",
    "11/08 04:31 DOWN KXBTC15M-26NOV080431-00 60-65¢ Fills: 20 6 min before close Settled 100¢ Net P&L: +$8,489.01",
    "11/08 06:01 DOWN KXBTC15M-26NOV080601-00 55-60¢ Fills: 20 1 min before close Settled 100¢ Net P&L: +$1,675.57",
)


# ---------------------------------------------------------------------------
# Shadow bankroll simulator
# ---------------------------------------------------------------------------
SIM_MODE_COMPOUND = "COMPOUND"
SIM_MODE_FLAT = "FLAT"
SIM_MODE_REGIME = "REGIME"

# Regime-aware allocation used by SIM_MODE_REGIME. Deliberately tight on the
# longshot tier: Regime C carries the entire upside of the tape but also its
# worst single loss, so it is capped at 15% even when compounding.
REGIME_ALLOC_PCT: dict[str, float] = {
    REGIME_A_GRIND: 0.25,
    REGIME_B_LATE_LOCK: 0.25,
    REGIME_C_LONGSHOT: 0.15,
    REGIME_D_FLIP: 0.25,
    REGIME_E_HOURLY_SWEEP: 0.25,
}
LONGSHOT_ALLOC_CAP_PCT = 0.15


@dataclass
class SimulationResult:
    """Outcome of replaying the historical tape under one sizing rule."""

    mode: str
    initial_cash: float
    final_balance: float
    peak_balance: float
    wager_pct: float
    trades: int = 0
    wins: int = 0
    losses: int = 0
    ruined: bool = False
    equity_curve: list[float] = field(default_factory=list)
    regime_breakdown: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def net_profit(self) -> float:
        return round(self.final_balance - self.initial_cash, 2)

    @property
    def return_pct(self) -> float:
        if self.initial_cash <= 0:
            return 0.0
        return round((self.final_balance / self.initial_cash - 1.0) * 100.0, 2)

    @property
    def win_rate(self) -> float:
        settled = self.wins + self.losses
        return round((self.wins / settled) * 100.0, 2) if settled else 0.0

    @property
    def max_drawdown_pct(self) -> float:
        """Worst peak-to-trough fall, as a positive percentage of the peak."""
        peak = 0.0
        worst = 0.0
        for value in self.equity_curve:
            peak = max(peak, value)
            if peak > 0:
                worst = max(worst, (peak - value) / peak)
        return round(worst * 100.0, 2)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "initial_cash": round(self.initial_cash, 2),
            "final_balance": round(self.final_balance, 2),
            "peak_balance": round(self.peak_balance, 2),
            "net_profit": self.net_profit,
            "return_pct": self.return_pct,
            "max_drawdown_pct": self.max_drawdown_pct,
            "wager_pct": self.wager_pct,
            "trades": self.trades,
            "wins": self.wins,
            "losses": self.losses,
            "win_rate": self.win_rate,
            "ruined": self.ruined,
        }


def _wager_for(
    *,
    mode: str,
    balance: float,
    initial_cash: float,
    wager_pct: float,
    regime: str,
) -> float:
    """Stake for the next call under the requested sizing rule."""
    if mode == SIM_MODE_FLAT:
        # Non-compounding: always risk the same slice of the ORIGINAL bankroll.
        return max(0.0, initial_cash * wager_pct)
    if mode == SIM_MODE_REGIME:
        pct = REGIME_ALLOC_PCT.get(regime, 0.25)
        if regime == REGIME_C_LONGSHOT:
            pct = min(pct, LONGSHOT_ALLOC_CAP_PCT)
        return max(0.0, balance * pct)
    # SIM_MODE_COMPOUND (default)
    return max(0.0, balance * wager_pct)


def simulate_bankroll_curve(
    initial_cash: float = 100.0,
    wager_pct: float = 0.60,
    mode: str = SIM_MODE_COMPOUND,
    calls: Iterable[ParsedCall] | None = None,
    *,
    ruin_floor: float = 1.0,
) -> SimulationResult:
    """Replay the historical call sequence under one sizing rule.

    ``mode`` selects the rule:

    * ``COMPOUND`` — risk ``wager_pct`` of the CURRENT balance on every call.
    * ``FLAT``     — risk ``wager_pct`` of the INITIAL cash on every call.
    * ``REGIME``   — regime-aware allocation (25% grind/late-lock/flip/sweep,
      15% longshot), which is the only rule that survives the Regime C tail
      without letting one 15c ticket take the whole account.

    Kalshi fees are applied per contract via :func:`net_return_multiplier`, so a
    "win" at 63c nets ``(100 - 63 - 1.63) / 63`` per dollar rather than the
    naive 37/63. A total loss returns exactly ``-1.0``.

    ``ruin_floor`` stops the replay when the balance falls below it — the run is
    flagged ``ruined`` and the curve is truncated rather than going negative.
    """
    tape = list(calls) if calls is not None else [c for c in map(parse_ledger_entry, LEDGER_TAPE) if c]
    mode = str(mode or SIM_MODE_COMPOUND).upper()
    balance = float(initial_cash)
    peak = balance
    equity = [balance]
    wins = 0
    losses = 0
    ruined = False
    regime_breakdown: dict[str, dict[str, Any]] = {}

    for call in tape:
        if call.exit_cents is None:
            continue
        bucket = regime_breakdown.setdefault(
            call.regime,
            {
                "label": REGIME_LABEL.get(call.regime, call.regime),
                "wins": 0,
                "losses": 0,
                "net_pnl": 0.0,
            },
        )
        wager = _wager_for(
            mode=mode,
            balance=balance,
            initial_cash=float(initial_cash),
            wager_pct=float(wager_pct),
            regime=call.regime,
        )
        # A stake can never exceed the cash actually available.
        wager = min(wager, balance)
        if wager <= 0:
            ruined = True
            break
        mult = net_return_multiplier(
            call.entry_mid_cents,
            call.exit_cents,
            early_exit=bool(call.early_exit),
        )
        pnl = wager * mult
        balance += pnl
        peak = max(peak, balance)
        equity.append(balance)
        bucket["net_pnl"] = round(bucket["net_pnl"] + pnl, 2)
        if pnl > 0:
            wins += 1
            bucket["wins"] += 1
        else:
            losses += 1
            bucket["losses"] += 1
        if balance < ruin_floor:
            ruined = True
            break

    return SimulationResult(
        mode=mode,
        initial_cash=float(initial_cash),
        final_balance=round(balance, 2),
        peak_balance=round(peak, 2),
        wager_pct=float(wager_pct),
        trades=len(equity) - 1,
        wins=wins,
        losses=losses,
        ruined=ruined,
        equity_curve=[round(v, 2) for v in equity],
        regime_breakdown=regime_breakdown,
    )


def simulate_all_modes(
    initial_cash: float = 100.0, calls: Iterable[ParsedCall] | None = None
) -> dict[str, SimulationResult]:
    """Run the three sizing rules the brief asks for, on one shared tape."""
    tape = list(calls) if calls is not None else []
    return {
        "COMPOUND_60": simulate_bankroll_curve(
            initial_cash, 0.60, SIM_MODE_COMPOUND, tape or None
        ),
        "FLAT_60": simulate_bankroll_curve(initial_cash, 0.60, SIM_MODE_FLAT, tape or None),
        "REGIME_AWARE": simulate_bankroll_curve(
            initial_cash, 0.60, SIM_MODE_REGIME, tape or None
        ),
    }


# ---------------------------------------------------------------------------
# OPSEC — scrub the provider's brand strings before anything reaches Telegram
# ---------------------------------------------------------------------------
# The source tape names the provider repeatedly. None of those names may appear
# in a Telegram message, so every outbound string passes through this mapping.
OPSEC_FORBIDDEN: tuple[str, ...] = (
    "King's Ledger",
    "KingsBets",
    "KnightsBets",
    "Knight",
    "King",
)
OPSEC_ALIAS = "ANGEL_WHALE"


def opsec_clean(text: str) -> str:
    """Replace every provider brand string with the internal alias.

    Longest-first ordering matters: "King's Ledger" must be replaced before
    "King", otherwise the shorter pattern would mangle the longer one.
    """
    out = str(text or "")
    for term in OPSEC_FORBIDDEN:
        out = re.sub(re.escape(term), OPSEC_ALIAS, out, flags=re.IGNORECASE)
    return out


def _fmt_money(value: float) -> str:
    """Signed dollar string with thousands separators."""
    sign = "-" if value < 0 else "+"
    return f"{sign}${abs(value):,.2f}"


def build_angel_audit_report(
    store: AngelWhaleStore | None = None,
    *,
    title: str = "ANGEL WHALE AUDIT",
) -> str:
    """Build the Telegram-ready forensic digest.

    Reports, per regime: sample count, win rate and net P&L; then average ingest
    slippage in cents; then the guards that most often blocked a whale call we
    should have taken. Every string is passed through :func:`opsec_clean` so no
    provider brand name can leak into the channel.
    """
    store = store or AngelWhaleStore()
    stats = store.regime_stats()
    slip = store.slippage_stats()
    reasons = store.top_rejection_reasons(limit=5)
    summary = store.divergence_summary()

    lines: list[str] = [f"*{title}*", ""]

    if not stats:
        lines.append("No settled calls on the tape yet.")
    else:
        lines.append("*Win rate by regime*")
        for regime in REGIMES:
            row = stats.get(regime)
            if not row:
                continue
            settled = row["settled"]
            # Show mid-window stop-outs explicitly: a Regime D flip leg can end
            # FLAT at 33.7c and still be a booked loss, so "W/L" alone would hide
            # the real shape of the regime.
            flat_txt = f"/{row['flats']}F" if row.get("flats") else ""
            lines.append(
                f"  {REGIME_LABEL.get(regime, regime)}: "
                f"{row['wins']}W/{row['losses']}L{flat_txt} "
                f"({row['win_rate'] * 100:.1f}%) "
                f"{_fmt_money(row['net_pnl'])}"
            )
            if settled:
                lines.append(
                    f"    expectancy {_fmt_money(row['expectancy_dollars'])}/call "
                    f"across {settled} settled"
                )

    total_pnl = round(sum(r["net_pnl"] for r in stats.values()), 2)
    total_settled = sum(r["settled"] for r in stats.values())
    lines.extend(["", f"*Tape total*: {_fmt_money(total_pnl)} across {total_settled} settled calls"])

    # -- slippage ---------------------------------------------------------
    lines.extend(["", "*Average slippage (cents)*"])
    if slip.get("samples"):
        lines.append(
            f"  all regimes: {slip['avg_slippage_cents']:+.2f}c avg "
            f"(worst {slip['max_slippage_cents']:+.2f}c, n={slip['samples']})"
        )
        for regime, row in slip.get("by_regime", {}).items():
            lines.append(
                f"  {REGIME_LABEL.get(regime, regime)}: "
                f"{row['avg_slippage_cents']:+.2f}c avg "
                f"(worst {row['max_slippage_cents']:+.2f}c, n={row['samples']})"
            )
    else:
        lines.append("  no priced ingest samples yet")

    # -- guard rejections --------------------------------------------------
    lines.extend(["", "*Top guard rejections*"])
    if reasons:
        for row in reasons:
            lines.append(
                f"  {row['reason']}: {row['count']}x "
                f"(avg slip {row['avg_slippage_cents']:+.2f}c)"
            )
    else:
        lines.append("  no rejections logged")

    if summary:
        lines.extend(["", "*Divergence verdicts*"])
        for verdict, count in summary.items():
            lines.append(f"  {verdict}: {count}")

    return opsec_clean("\n".join(lines))


__all__ = [
    # regimes
    "REGIME_A_GRIND",
    "REGIME_B_LATE_LOCK",
    "REGIME_C_LONGSHOT",
    "REGIME_D_FLIP",
    "REGIME_E_HOURLY_SWEEP",
    "REGIMES",
    "REGIME_LABEL",
    "REGIME_ALLOC_PCT",
    "LONGSHOT_ALLOC_CAP_PCT",
    "LATE_LOCK_WINDOW_SEC",
    "LONGSHOT_WINDOW_SEC",
    "GRIND_WINDOW_SEC",
    "LONGSHOT_MAX_CENTS",
    "SWEEP_BURST_SEC",
    "KALSHI_TAKER_FEE_RATE",
    # tags
    "TAG_REGULAR",
    "TAG_EXPERIMENTAL",
    "TAG_LONGSHOT",
    "TAG_EXPERIMENTAL_LONGSHOT",
    "TAGS",
    # arithmetic
    "fee_cents_per_contract",
    "net_return_multiplier",
    # record + parsers
    "ParsedCall",
    "parse_entry_bounds",
    "parse_tags",
    "parse_ticker",
    "market_type_of",
    "parse_direction",
    "parse_fills",
    "parse_seconds_before_close",
    "parse_early_exit_cents",
    "parse_net_pnl_dollars",
    "derive_contracts",
    "classify_regime",
    "parse_ledger_entry",
    "parse_live_call",
    "parse_any",
    # storage
    "default_db_path",
    "ANGEL_SCHEMA_SQL",
    "AngelWhaleStore",
    "LEDGER_TAPE",
    # simulation
    "SIM_MODE_COMPOUND",
    "SIM_MODE_FLAT",
    "SIM_MODE_REGIME",
    "SimulationResult",
    "simulate_bankroll_curve",
    "simulate_all_modes",
    # ops + reporting
    "OPSEC_FORBIDDEN",
    "OPSEC_ALIAS",
    "opsec_clean",
    "build_angel_audit_report",
]


def _main() -> None:  # pragma: no cover - manual smoke run
    """Parse the tape, ingest it, and print the forensic breakdown."""
    store = AngelWhaleStore()
    print("db:", store.path)
    print("tables:", store.table_names())
    print("ingest:", store.ingest_tape(LEDGER_TAPE))
    print("ingest again (idempotency check):", store.ingest_tape(LEDGER_TAPE))
    print()
    for mode in (SIM_MODE_COMPOUND, SIM_MODE_FLAT, SIM_MODE_REGIME):
        r = simulate_bankroll_curve(100.0, 0.60, mode)
        print(
            f"{mode:14s} final=${r.final_balance:>12,.2f}  "
            f"peak=${r.peak_balance:>12,.2f}  "
            f"DD={r.max_drawdown_pct:>6.2f}%  "
            f"{r.wins}W/{r.losses}L  ruined={r.ruined}"
        )
    print()
    print(build_angel_audit_report(store))


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    _main()
