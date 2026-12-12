"""Discord embed cards for the three Black Pearl member streams.

One formatter per card type, shared by the LIVE hooks and the Dec backfill so a
backfilled card is byte-identical in layout to a live one:

* ``live_calls``      -> :func:`whale_call_embed` / :func:`whale_exit_embed`
* ``kraken_live``     -> :func:`kraken_call_embed` / :func:`kraken_flip_embed`
* ``pnl_scorecards``  -> :func:`scorecard_embed` (Whale + Kraken settlements)

Every card is built from PARSED facts (side, ticker, prices, verdict). The
upstream caller's raw text is never echoed, and per-wallet balances / handles
from the Telegram grade card never reach a member channel. Pure module: no
network, no DB — safe to import from the trading loop.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

__all__ = [
    "COLOR_KRAKEN",
    "COLOR_LIVE",
    "COLOR_LOSS",
    "COLOR_NEUTRAL",
    "COLOR_WIN",
    "ScoreFacts",
    "kraken_call_embed",
    "kraken_flip_embed",
    "kraken_score_facts",
    "kalshi_urls",
    "scorecard_embed",
    "score_facts_from_grade_card",
    "score_facts_from_legs",
    "ticker_close_label",
    "ticker_timeframe",
    "whale_call_embed",
    "whale_exit_embed",
]

COLOR_LIVE = 0x00E5FF
COLOR_WIN = 0x22C55E
COLOR_LOSS = 0xEF4444
COLOR_NEUTRAL = 0x8B93A0
COLOR_KRAKEN = 0x9B59B6
COLOR_EXIT = 0xF59E0B

#: Kalshi 15m/hourly tickers carry the Eastern close: ``KXBTC15M-26DEC080045-45``
#: (YY MON DD HHMM) and ``KXBTCD-26DEC0808-T47699.99`` (YY MON DD HH).
_TICKER_RE = re.compile(
    r"^(?P<series>KX[A-Z0-9]+)-(?P<yy>\d{2})(?P<mon>[A-Z]{3})(?P<dd>\d{2})(?P<hh>\d{2})(?P<mm>\d{2})?"
)
_MONTHS = {m: i for i, m in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1)}
#: Kalshi crypto tickers are stamped in US Eastern; December is EST (UTC-5).
_ET = timezone(timedelta(hours=-5), "ET")


def _fmt_ts(ts: float | None) -> str:
    ts = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(ts, _ET).strftime("%b %d · %I:%M %p ET").replace(" 0", " ")


def _iso(ts: float | None) -> str:
    ts = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def ticker_timeframe(ticker: Any) -> str:
    t = str(ticker or "").upper()
    if "15M" in t:
        return "15M"
    if t.startswith("KXBTCD") or t.startswith("KXETHD") or "1H" in t or "60M" in t:
        return "1H"
    return "15M" if not t else "—"


def ticker_close_label(ticker: Any) -> str:
    """``KXBTC15M-26DEC080045-45`` -> ``Dec 8 · 12:45 AM ET`` (empty when unparseable)."""
    m = _TICKER_RE.match(str(ticker or "").upper())
    if not m or m.group("mon") not in _MONTHS:
        return ""
    try:
        dt = datetime(
            2000 + int(m.group("yy")), _MONTHS[m.group("mon")], int(m.group("dd")),
            int(m.group("hh")), int(m.group("mm") or 0), tzinfo=_ET,
        )
    except ValueError:
        return ""
    return dt.strftime("%b %d · %I:%M %p ET").replace(" 0", " ")


def kalshi_urls(ticker: Any, url: str | None = None) -> tuple[str, str]:
    """(exact contract link, always-live series link) — the same links Telegram uses."""
    from btc_edge.kings_picks.links import kalshi_market_link, kalshi_series_link

    tick = str(ticker or "").strip()
    exact = str(url or "").strip() or (kalshi_market_link(tick) if tick else "")
    series = kalshi_series_link(tick) if tick else ""
    return exact, series


def _cents(price: Any) -> int | None:
    if price is None:
        return None
    try:
        p = float(price)
    except (TypeError, ValueError):
        return None
    return int(round(p * 100)) if 0 < p < 1 else int(round(p))


def _tier_label(cents: int | None) -> str:
    if cents is None:
        return "—"
    if cents >= 70:
        return "🥶 Low Earning"
    if cents >= 40:
        return "💰 High Earning"
    return "🎲 Risky / Longshot"


def _side_words(side: Any) -> tuple[str, str]:
    up = str(side or "").strip().lower() in ("yes", "up")
    return ("⬆️ YES · UP", "🟢") if up else ("⬇️ NO · DOWN", "🔴")


def _usd(x: float) -> str:
    if x > 0:
        return f"+${x:,.2f}"
    if x < 0:
        return f"-${abs(x):,.2f}"
    return "$0.00"


def _links_value(exact: str, series: str) -> str:
    parts = []
    if exact:
        parts.append(f"[🔗 Open this contract]({exact})")
    if series:
        parts.append(f"[📈 Live series]({series})")
    return " · ".join(parts) or "—"


def _field(name: str, value: Any, inline: bool = True) -> dict[str, Any]:
    return {"name": name, "value": str(value) if str(value).strip() else "—", "inline": inline}


# --------------------------------------------------------------------------- #
# ⚔️ Black Pearl primary calls
# --------------------------------------------------------------------------- #
def whale_call_embed(
    *,
    ticker: str,
    side: str,
    max_entry: Any,
    asset: str = "BTC",
    url: str | None = None,
    conviction: str | None = None,
    spot: float | None = None,
    strike: float | None = None,
    status: str = "",
    call_tier: str = "STANDARD",
    ts: float | None = None,
) -> dict[str, Any]:
    """The primary-calls card: pick-first headline + structured facts + links."""
    side_label, dot = _side_words(side)
    tf = ticker_timeframe(ticker)
    cap = _cents(max_entry)
    exact, series = kalshi_urls(ticker, url)
    pick = "YES" if dot == "🟢" else "NO"
    title = f"⚔️ BLACK PEARL CALL · {str(asset or 'BTC').upper()} {tf} · {side_label}"
    lines = [f"{dot} **PICK: {pick}**" + (f" · strike ${strike:,.0f}" if strike else "")]
    if cap is not None:
        lines.append(f"💰 **Buy Rate:** {cap}¢ max")
    if str(call_tier or "").upper() == "EXPERIMENTAL":
        lines.append("💣 **Experimental call** — size small")
    if status:
        lines.append(status)
    fields = [
        _field("🏷️ Tier", _tier_label(cap)),
        _field("🎖️ Conviction", str(conviction or "").upper() or "—"),
        _field("⏱️ Closes", ticker_close_label(ticker) or "—"),
        _field("📈 Market", f"`{ticker}`" if ticker else "—"),
    ]
    if spot:
        fields.append(_field("💵 BTC Spot", f"${float(spot):,.2f}"))
    fields.append(_field("🔗 Kalshi", _links_value(exact, series), inline=False))
    embed: dict[str, Any] = {
        "title": title,
        "description": "\n".join(lines),
        "color": COLOR_LIVE,
        "fields": fields,
        "footer": {"text": "🏴‍☠️ The Black Pearl · Primary Calls"},
        "timestamp": _iso(ts),
    }
    if exact:
        embed["url"] = exact
    return embed


def whale_exit_embed(
    *,
    side: str,
    exit_mode: str | None = None,
    exit_lo: Any = None,
    exit_hi: Any = None,
    entry: Any = None,
    ticker: str | None = None,
    asset: str = "BTC",
    contract_type: str = "15m",
    ts: float | None = None,
    band_text: str = "",
) -> dict[str, Any]:
    """Whale exit / partial-close instruction card."""
    side_label, _dot = _side_words(side)
    partial = str(exit_mode or "").lower() == "partial"
    lo, hi = _cents(exit_lo), _cents(exit_hi)
    band = f"{lo}-{hi}¢" if lo is not None and hi is not None and lo != hi else (
        f"{lo or hi}¢" if (lo or hi) is not None else (band_text or "—"))
    tf = "1H" if str(contract_type).lower() in ("60m", "hourly", "1h") else "15M"
    head = "PARTLY CLOSED" if partial else "CLOSED"
    fields = [
        _field("💸 Exit band", band),
        _field("🎯 Entry", f"{entry}" if entry else "—"),
        _field("🧭 Action", "Trim the position" if partial else "Close the position"),
    ]
    if ticker:
        exact, series = kalshi_urls(ticker)
        fields.append(_field("📈 Market", f"`{ticker}`"))
        fields.append(_field("🔗 Kalshi", _links_value(exact, series), inline=False))
    return {
        "title": f"🔔 BLACK PEARL EXIT · {str(asset or 'BTC').upper()} {tf} · {side_label}",
        "description": f"**{head}** — the King is taking profit / reducing risk on this pick.",
        "color": COLOR_EXIT,
        "fields": fields,
        "footer": {"text": "🏴‍☠️ The Black Pearl · Primary Calls"},
        "timestamp": _iso(ts),
    }


# --------------------------------------------------------------------------- #
# 🐙 Kraken live calls
# --------------------------------------------------------------------------- #
def kraken_call_embed(
    *,
    ticker: str,
    side: str,
    entry_cents: int,
    tier: str = "",
    theo_wager: float | None = None,
    theo_contracts: int | None = None,
    scale_in: bool = False,
    ts: float | None = None,
) -> dict[str, Any]:
    side_label, dot = _side_words(side)
    tf = ticker_timeframe(ticker)
    exact, series = kalshi_urls(ticker)
    head = "SCALE-IN" if scale_in else "NEW PICK"
    go = "GO UP" if dot == "🟢" else "GO DOWN"
    sizing = "—"
    if theo_wager:
        sizing = f"${float(theo_wager):,.0f} · {int(theo_contracts or 0)} cts"
    fields = [
        _field("🎯 Direction", f"{dot} {go} ({'YES' if dot == '🟢' else 'NO'})"),
        _field("⏱️ Timeframe", tf),
        _field("🕒 Closes", ticker_close_label(ticker) or "—"),
        _field("💰 Entry", f"{int(entry_cents)}¢"),
        _field("🏷️ Earning tier", str(tier or "").strip() or _tier_label(int(entry_cents))),
        _field("📐 Model sizing", f"{sizing}\n*theoretical*"),
        _field("📈 Ticker", f"`{ticker}`", inline=False),
        _field("🔗 Kalshi", _links_value(exact, series), inline=False),
    ]
    embed: dict[str, Any] = {
        "title": f"🐙 KRAKEN · {head} · {side_label} · {tf}",
        "color": COLOR_KRAKEN,
        "fields": fields,
        "footer": {"text": "🐙 The Black Pearl · Kraken Desk"},
        "timestamp": _iso(ts),
    }
    if exact:
        embed["url"] = exact
    return embed


def kraken_flip_embed(
    *,
    ticker: str,
    closed_side: str,
    exit_cents: int,
    locked_pnl: float,
    new_side: str,
    entry_cents: int,
    contracts: int,
    ts: float | None = None,
) -> dict[str, Any]:
    closed_label, _ = _side_words(closed_side)
    new_label, _ = _side_words(new_side)
    tf = ticker_timeframe(ticker)
    exact, series = kalshi_urls(ticker)
    return {
        "title": f"⚠️ KRAKEN FLIP · PROFIT LOCKED · {tf}",
        "description": f"Closed **{closed_label}** and flipped to **{new_label}** to lock profit.",
        "color": COLOR_KRAKEN,
        "fields": [
            _field("🔒 Closed leg", f"{closed_label} @ {int(exit_cents)}¢"),
            _field("💵 Locked (theo)", _usd(float(locked_pnl))),
            _field("🔄 New leg", f"{new_label} @ {int(entry_cents)}¢ · {int(contracts)} cts"),
            _field("📈 Ticker", f"`{ticker}`", inline=False),
            _field("🔗 Kalshi", _links_value(exact, series), inline=False),
        ],
        "footer": {"text": "🐙 The Black Pearl · Kraken Desk"},
        "timestamp": _iso(ts),
        **({"url": exact} if exact else {}),
    }


# --------------------------------------------------------------------------- #
# 🏆 Settled PnL scorecards
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class ScoreFacts:
    """Everything a settled scorecard shows. ``net_usd`` is the REAL crew net
    (whale) or the theoretical model net (kraken, ``theoretical=True``)."""

    ledger: str            # "whale" | "kraken"
    ticker: str
    side: str
    net_usd: float
    entry_cents: int | None
    exit_label: str        # "Settled 100¢" / "Sold 65¢"
    close_type: str        # "settled" | "early_exit"
    contracts: int = 0
    cost_usd: float = 0.0
    ts: float | None = None
    theoretical: bool = False

    @property
    def verdict(self) -> str:
        if self.net_usd > 0:
            return "WIN"
        if self.net_usd < 0:
            return "LOSS"
        return "PUSH"

    @property
    def roi_pct(self) -> float | None:
        return (self.net_usd / self.cost_usd * 100.0) if self.cost_usd > 0 else None


def scorecard_embed(f: ScoreFacts) -> dict[str, Any]:
    """Compact ledger card: verdict + net headline, market line, 3x2 summary grid."""
    verdict = f.verdict
    icon = {"WIN": "✅", "LOSS": "❌"}.get(verdict, "➖")
    color = {"WIN": COLOR_WIN, "LOSS": COLOR_LOSS}.get(verdict, COLOR_NEUTRAL)
    side_label, _ = _side_words(f.side)
    tf = ticker_timeframe(f.ticker)
    exact, _series = kalshi_urls(f.ticker)
    book = "🐙 Kraken Ledger" if f.ledger == "kraken" else "🐋 Whale Ledger"
    theo = " (theo)" if f.theoretical else ""
    roi = f.roi_pct
    size = "—"
    if f.contracts:
        size = f"{f.contracts} cts" + (f" · ${f.cost_usd:,.2f}" if f.cost_usd else "")
    fields = [
        _field("🎯 Entry", f"{f.entry_cents}¢" if f.entry_cents is not None else "—"),
        _field("🏁 Exit", f.exit_label or "—"),
        _field("📊 ROI", f"{roi:+.1f}%" if roi is not None else "—"),
        _field("📦 Size" + theo, size),
        _field("⏱️ Close", "Early exit" if f.close_type == "early_exit" else "Settled at expiry"),
        _field("🕒 Market closed", ticker_close_label(f.ticker) or "—"),
    ]
    market = f"[`{f.ticker}`]({exact})" if exact else f"`{f.ticker}`"
    embed: dict[str, Any] = {
        "author": {"name": f"{book} · {tf}"},
        "title": f"{icon} {verdict} · {_usd(f.net_usd)}{theo}",
        "description": f"{side_label} · {market}",
        "color": color,
        "fields": fields,
        "footer": {"text": "🏆 The Black Pearl · Settled PnL"
                   + (" · model sizing" if f.theoretical else " · crew net after fees")},
        "timestamp": _iso(f.ts),
    }
    return embed


_MARKET_LINE = re.compile(r"Market:\s*(\S+)\s*\((YES|NO)\s*@\s*(\d+)¢\s*→\s*(\$?)([\d.]+)(¢?)", re.I)
_LEG_LINE = re.compile(r"([+-])\$([\d,.]+)\s*\(([+-]?[\d.]+)%\)\s*\|\s*(\d+)x")
_SOLD_LINE = re.compile(r"Sold[^\d]*(\d+)¢|Early Exit[^\d]*(\d+)¢", re.I)


def score_facts_from_grade_card(
    *, card: str, ticker: str, close_type: str, net_pnl_cents: int, graded_at: float | None,
) -> ScoreFacts | None:
    """Rebuild whale ScoreFacts from the stored ``wager_grade_announcements.card``.

    Only aggregate figures are taken (side, entry, exit, total contracts, cost);
    the per-wallet names and balances are dropped.
    """
    m = _MARKET_LINE.search(card or "")
    side = (m.group(2).lower() if m else "yes")
    entry = int(m.group(3)) if m else None
    exit_dollars: float | None = None
    if m:
        raw_exit = float(m.group(5))
        # "→ $1.00" is dollars; "→ 20¢" is cents.
        exit_dollars = raw_exit / 100.0 if (m.group(6) or not m.group(4)) and raw_exit > 1 else raw_exit
    contracts = 0
    cost = 0.0
    for sign, amt, roi, qty in _LEG_LINE.findall(card or ""):
        net = float(amt.replace(",", "")) * (1 if sign == "+" else -1)
        r = float(roi)
        contracts += int(qty)
        if r:
            cost += abs(net / (r / 100.0))
        elif entry:
            cost += int(qty) * entry / 100.0
    if close_type == "early_exit":
        exit_cents = int(round(exit_dollars * 100)) if exit_dollars is not None else None
        exit_label = f"Sold {exit_cents}¢" if exit_cents is not None else "Early exit"
    else:
        exit_label = "Settled 100¢" if (exit_dollars or 0) >= 1 else "Settled 0¢"
    return ScoreFacts(
        ledger="whale", ticker=ticker, side=side, net_usd=net_pnl_cents / 100.0,
        entry_cents=entry, exit_label=exit_label, close_type=close_type,
        contracts=contracts, cost_usd=round(cost, 2), ts=graded_at,
    )


def score_facts_from_legs(
    *, legs: Any, ticker: str, side: str, close_type: str, market_result: str | None,
    ts: float | None = None,
) -> ScoreFacts:
    """Live whale ScoreFacts straight from the grader's ``WagerLeg`` list."""
    part = [leg for leg in legs if getattr(leg, "contracts", 0) > 0]
    net = sum(int(getattr(leg, "net_pnl_cents", 0)) for leg in legs) / 100.0
    contracts = sum(int(leg.contracts) for leg in part)
    cost = sum(int(getattr(leg, "entry_cost_cents", 0)) for leg in part) / 100.0
    entry = int(part[0].entry_price_cents) if part else None
    if close_type == "early_exit":
        ex = next((leg.exit_price_cents for leg in part if leg.exit_price_cents is not None), None)
        exit_label = f"Sold {int(ex)}¢" if ex is not None else "Early exit"
    else:
        won = str(market_result or "").lower() == str(side or "").lower()
        exit_label = "Settled 100¢" if won else "Settled 0¢"
    return ScoreFacts(
        ledger="whale", ticker=ticker, side=side, net_usd=net, entry_cents=entry,
        exit_label=exit_label, close_type=close_type, contracts=contracts,
        cost_usd=round(cost, 2), ts=ts,
    )


def kraken_score_facts(trade: dict[str, Any]) -> ScoreFacts:
    """Kraken ScoreFacts from a ``squid_trades`` row (theoretical model sizing)."""
    entry = int(trade.get("entry_cents") or 0)
    contracts = int(trade.get("theo_contracts") or 0)
    status = str(trade.get("status") or "").upper()
    pnl = float(trade.get("theo_pnl") or 0.0)
    if status == "CLOSED":
        close_type = "early_exit"
        exit_label = f"Sold {int(trade.get('exit_cents') or 0)}¢"
    else:
        close_type = "settled"
        exit_label = "Settled 100¢" if pnl >= 0 else "Settled 0¢"
    return ScoreFacts(
        ledger="kraken", ticker=str(trade.get("ticker") or ""), side=str(trade.get("side") or ""),
        net_usd=pnl, entry_cents=entry, exit_label=exit_label, close_type=close_type,
        contracts=contracts, cost_usd=round(contracts * entry / 100.0, 2),
        ts=float(trade.get("closed_at") or 0) or None, theoretical=True,
    )
