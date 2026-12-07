"""Pirate-themed Discord Rich Embeds for The Black Pearl ledger settlements.

Replaces the old minimal (title+description-only) ledger posts with clean
Discord Rich Embeds modeled after King's Ledger layout, branded for The Black
Pearl. Every settled position — whether backfilled from the Normal
(``whale_grader_ledger``) or Kraken (``squid_trades``) ledger, or emitted live —
flows through :func:`build_pirate_ledger_embed` so the formatting is identical.

Key behaviours:

* **Phantom-fill suppression** — ``abs(net_pnl) < 0.05`` or ``filled_contracts <= 0``
  returns ``None`` (never post a ``+$0.00`` win). Logs ``SKIP_PHANTOM_SETTLEMENT``.
* **Human-readable contract translation** — :func:`parse_kalshi_ticker` turns a
  Kalshi ticker + side into ``⬆️ ABOVE $46,500 · BTC Hourly`` style text.
* **Rich embed hierarchy** — author header, accent bar color, WIN/LOSS title,
  bold description, three inline fields (Entry / Exit / First fill), footer,
  and an ISO-8601 UTC settlement timestamp.
"""

from __future__ import annotations

import calendar
import logging
import re
import time
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

# --- accent bar colors (Discord integer form) ---------------------------------
KRAKEN_WIN_COLOR = 0xD4AF37   # Doubloon Gold
NORMAL_WIN_COLOR = 0x1ABC9C  # Seafoam Emerald
LOSS_COLOR = 0x992D22        # Blood Crimson

# --- author headers -----------------------------------------------------------
KRAKEN_AUTHOR = "🐙 THE KRAKEN LEDGER"
NORMAL_AUTHOR = "🏴‍☠️ THE BLACK PEARL LEDGER"
CANNONFIRE_SUFFIX = " · CANNONFIRE"

FOOTER_TEXT = "The Black Pearl's position, net of Kalshi fees. Not investment advice."

# Phantom-fill thresholds (see module docstring).
PHANTOM_PNL_ABS = 0.05   # dollars
PHANTOM_MIN_CONTRACTS = 1

#: Kalshi asset codes -> display name.
_ASSET_NAMES: dict[str, str] = {
    "BTC": "BTC",
    "ETH": "ETH",
    "SOL": "SOL",
    "GOLD": "GOLD",
    "GC": "GOLD",
    "AU": "GOLD",
    "XAU": "GOLD",
    "GLD": "GOLD",
}

#: Month code -> calendar month number.
_MONTHS: dict[str, int] = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}

#: ``KX<ASSET>15M-...`` — 15-minute series (no strike).
_15M_RE = re.compile(r"^KX([A-Z]{2,6}?)15M", re.IGNORECASE)
#: ``KX<ASSET>D-...-T<strike>`` / ``-B<strike>`` — hourly strike series.
_HOURLY_RE = re.compile(r"^KX([A-Z]{2,6}?)D-", re.IGNORECASE)
#: Trailing ``-T46499.99`` / ``-B46499.99`` strike marker.
_STRIKE_RE = re.compile(r"-(T|B)(\d+(?:\.\d+)?)$", re.IGNORECASE)
#: Date/time segment ``26NOV240845`` / ``26NOV2409`` (month 3 letters).
_EXPIRY_RE = re.compile(
    r"(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{2})(\d{2})(\d{2})?",
    re.IGNORECASE,
)
def _normalize_side(side: Any) -> str:
    s = str(side or "").strip().lower()
    if s in ("yes", "up", "above", "long"):
        return "yes"
    if s in ("no", "down", "below", "short"):
        return "no"
    return s


def _is_yes(side: Any) -> bool:
    return _normalize_side(side) == "yes"


def parse_kalshi_ticker(ticker: Any, side: Any) -> str:
    """Translate a Kalshi ticker + side into a human-readable contract string.

    Examples::

        parse_kalshi_ticker("KXBTC15M-26DEC061330-30", "yes")
        # -> "⬆️ UP · BTC 15-Minute"
        parse_kalshi_ticker("KXBTCD-26DEC0613-T46499.99", "yes")
        # -> "⬆️ ABOVE $46,500 · BTC Hourly"
        parse_kalshi_ticker("KXBTCD-26DEC0613-T46499.99", "no")
        # -> "⬇️ BELOW $46,500 · BTC Hourly"
    """
    t = str(ticker or "").strip().upper()
    if not t:
        return ""
    is_yes = _is_yes(side)

    m15 = _15M_RE.match(t)
    if m15:
        asset = _ASSET_NAMES.get(m15.group(1).upper(), m15.group(1).upper())
        direction = "UP" if is_yes else "DOWN"
        arrow = "⬆️" if is_yes else "⬇️"
        return f"{arrow} {direction} · {asset} 15-Minute"

    mh = _HOURLY_RE.match(t)
    asset = _ASSET_NAMES.get(mh.group(1).upper(), mh.group(1).upper()) if mh else "BTC"

    strike = _STRIKE_RE.search(t)
    if strike:
        strike_type = strike.group(1).upper()
        rounded = int(round(float(strike.group(2))))
        label = f"${rounded:,}"
        # ``T`` = greater-than contract (YES wins above), ``B`` = less-than
        # (YES wins below). The arrow/word follows the side the bet wins on.
        is_above = (strike_type == "T") == is_yes
        word = "ABOVE" if is_above else "BELOW"
        arrow = "⬆️" if word == "ABOVE" else "⬇️"
        return f"{arrow} {word} {label} · {asset} Hourly"

    direction = "UP" if is_yes else "DOWN"
    arrow = "⬆️" if is_yes else "⬇️"
    return f"{arrow} {direction} · {asset} Hourly"


def parse_ticker_expiry(ticker: Any) -> float | None:
    """Extract the contract expiration epoch (UTC) from a Kalshi ticker."""
    m = _EXPIRY_RE.search(str(ticker or "").upper())
    if not m:
        return None
    try:
        year = 2000 + int(m.group(1))
        month = _MONTHS[m.group(2)]
        day = int(m.group(3))
        hour = int(m.group(4))
        minute = int(m.group(5)) if m.group(5) else 0
        return calendar.timegm((year, month, day, hour, minute, 0, 0, 0, 0))
    except (KeyError, ValueError, OverflowError):
        return None


def _to_epoch(ts: Any) -> float | None:
    """Normalize an epoch float or ISO-8601 (UTC) string to epoch seconds."""
    if ts is None or ts == "":
        return None
    if isinstance(ts, (int, float)):
        return float(ts)
    s = str(ts).strip()
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return calendar.timegm(time.strptime(s, fmt))
        except (ValueError, OverflowError):
            continue
    return None


def _iso8601(ts: float | None) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    except (ValueError, OverflowError, OSError):
        return ""


def _est_time(ts: float | None) -> str:
    """Format an epoch as ``3:30 AM`` (EST / UTC-5), portable, no leading zero."""
    if not ts:
        return ""
    est = float(ts) - 5 * 3600  # EST = UTC-5 (fixed offset, no DST)
    return time.strftime("%I:%M %p", time.gmtime(est)).lstrip("0")


def _format_entry(entry_cents: int, low: int | None, high: int | None) -> str:
    lo = low if low is not None else entry_cents
    hi = high if high is not None else entry_cents
    if lo and hi and int(lo) != int(hi):
        return f"{int(lo)}–{int(hi)}¢"
    if entry_cents and int(entry_cents) > 0:
        return f"{int(entry_cents)}¢"
    return "n/a"


def _format_exit(exit_cents: int | None, win: bool, settled_early: bool) -> str:
    if exit_cents is not None:
        ec = int(exit_cents)
        if ec >= 100:
            return "Settled 100¢"
        if ec <= 0:
            return "Settled 0¢"
        return f"Exited {ec}¢"
    if settled_early:
        return "Exited early"
    return "Settled 100¢" if win else "Settled 0¢"


def _format_first_fill(first_fill_ts: float | None, close_ts: float | None) -> str:
    if not first_fill_ts:
        return "n/a"
    est = _est_time(first_fill_ts)
    if not est:
        return "n/a"
    if close_ts and float(close_ts) > float(first_fill_ts):
        mins = int((float(close_ts) - float(first_fill_ts)) / 60)
        return f"{est} · {mins} min before close"
    return f"{est} EST"
def is_phantom(net_pnl: Any, filled_contracts: Any) -> bool:
    """True when a settlement is a ``$0.00`` phantom fill and must be suppressed."""
    try:
        pnl = float(net_pnl)
    except (TypeError, ValueError):
        pnl = 0.0
    try:
        contracts = int(filled_contracts)
    except (TypeError, ValueError):
        contracts = 0
    return abs(pnl) < PHANTOM_PNL_ABS or contracts < PHANTOM_MIN_CONTRACTS


def build_pirate_ledger_embed(
    *,
    source: str,
    ticker: str,
    side: str,
    net_pnl: float,
    filled_contracts: int,
    entry_cents: int = 0,
    entry_cents_low: int | None = None,
    entry_cents_high: int | None = None,
    exit_cents: int | None = None,
    settled_early: bool = False,
    first_fill_ts: float | None = None,
    close_ts: float | None = None,
    settled_ts: float | None = None,
) -> dict[str, Any] | None:
    """Build a pirate-themed rich embed for one settlement, or ``None`` (phantom).

    Returns ``None`` (and logs ``SKIP_PHANTOM_SETTLEMENT``) for ``$0.00`` phantom
    fills and zero-contract rows, so a ``+$0.00`` win is never posted to Discord.
    """
    if is_phantom(net_pnl, filled_contracts):
        logger.warning(
            "SKIP_PHANTOM_SETTLEMENT ticker=%s side=%s net_pnl=%.4f filled=%d",
            ticker, side, float(net_pnl), int(filled_contracts),
        )
        return None

    is_kraken = str(source).lower() == "kraken"
    win = float(net_pnl) >= 0

    author = KRAKEN_AUTHOR if is_kraken else NORMAL_AUTHOR
    if not win:
        author += CANNONFIRE_SUFFIX

    win_color = KRAKEN_WIN_COLOR if is_kraken else NORMAL_WIN_COLOR
    color = win_color if win else LOSS_COLOR

    sign = "+" if win else "-"
    title = f"{'WIN' if win else 'LOSS'} {sign}${abs(float(net_pnl)):.2f}"
    description = f"**{parse_kalshi_ticker(ticker, side)}**"

    embed: dict[str, Any] = {
        "author": {"name": author},
        "color": color,
        "title": title,
        "description": description,
        "fields": [
            {
                "name": "Entry",
                "value": _format_entry(entry_cents, entry_cents_low, entry_cents_high),
                "inline": True,
            },
            {
                "name": "Exit",
                "value": _format_exit(exit_cents, win, settled_early),
                "inline": True,
            },
            {
                "name": "First fill",
                "value": _format_first_fill(first_fill_ts, close_ts),
                "inline": True,
            },
        ],
        "footer": {"text": FOOTER_TEXT},
    }

    ts = _iso8601(settled_ts)
    if ts:
        embed["timestamp"] = ts
    return embed


def normal_ledger_embed(r: dict[str, Any]) -> dict[str, Any] | None:
    """Build a pirate embed from a ``whale_grader_ledger`` (Normal desk) row."""
    ticker = str(r.get("ticker") or "")
    side = _normalize_side(r.get("side"))
    pnl_cents = int(r.get("admin_pnl_cents") or 0)
    contracts = int(r.get("admin_contracts") or 0)
    entry = int(r.get("entry_price_cents") or 0)
    settled_early = bool(r.get("settled_early"))
    return build_pirate_ledger_embed(
        source="normal",
        ticker=ticker,
        side=side,
        net_pnl=pnl_cents / 100.0,
        filled_contracts=contracts,
        entry_cents=entry,
        settled_early=settled_early,
        first_fill_ts=None,
        close_ts=parse_ticker_expiry(ticker),
        settled_ts=_to_epoch(r.get("graded_at")),
    )


def kraken_ledger_embed(t: dict[str, Any]) -> dict[str, Any] | None:
    """Build a pirate embed from a ``squid_trades`` (Kraken desk) row."""
    ticker = str(t.get("ticker") or "")
    side = _normalize_side(t.get("side"))
    pnl = float(t.get("theo_pnl") or 0.0)
    contracts = int(t.get("theo_contracts") or 0)
    entry = int(t.get("entry_cents") or 0)
    exit_cents = t.get("exit_cents")
    if exit_cents is not None:
        try:
            exit_cents = int(exit_cents)
        except (TypeError, ValueError):
            exit_cents = None
    opened = t.get("opened_at")
    first_fill = float(opened) if opened else None
    closed = t.get("closed_at")
    closed_epoch = float(closed) if closed else None
    return build_pirate_ledger_embed(
        source="kraken",
        ticker=ticker,
        side=side,
        net_pnl=pnl,
        filled_contracts=contracts,
        entry_cents=entry,
        exit_cents=exit_cents,
        first_fill_ts=first_fill,
        close_ts=closed_epoch or parse_ticker_expiry(ticker),
        settled_ts=closed_epoch,
    )


__all__ = [
    "CANNONFIRE_SUFFIX",
    "FOOTER_TEXT",
    "KRAKEN_AUTHOR",
    "KRAKEN_WIN_COLOR",
    "LOSS_COLOR",
    "NORMAL_AUTHOR",
    "NORMAL_WIN_COLOR",
    "PHANTOM_MIN_CONTRACTS",
    "PHANTOM_PNL_ABS",
    "build_pirate_ledger_embed",
    "is_phantom",
    "kraken_ledger_embed",
    "normal_ledger_embed",
    "parse_kalshi_ticker",
    "parse_ticker_expiry",
]

