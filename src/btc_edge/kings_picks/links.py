"""Kalshi deep-link + Telegram inline-button builders for THE BLACK PEARL signals."""

from __future__ import annotations

import json
import re
from typing import Any

from btc_edge.kings_picks.opsec_formatter import sanitize_whale_text
from btc_edge.kings_picks.signal_parser import KingsSignal, is_flip_exit

TERMINAL_LINK = "https://kalshi.com/combos/15-min/15-min"

#: Fallback series segment when a ticker carries no usable prefix.
DEFAULT_SERIES_SLUG = "kxbtc15m"

# --- payout-tier grading ------------------------------------------------------
# The badge tells the crew what a contract's PRICE implies about its return. A
# 70¢+ favourite pays ~40% or less (a low-earning grind), 40-69¢ is the sweet
# spot, and under 40¢ is a genuine longshot where the whole stake can vanish.
PAYOUT_TIER_LOW = 0.70
PAYOUT_TIER_HIGH = 0.40
TIER_BADGE_LOW = "🥶 Low Earning"
TIER_BADGE_HIGH = "💰 High Earning"
TIER_BADGE_RISKY = "🎲 Risky / Longshot"
TIER_BADGE_UNKNOWN = "—"


def kalshi_terminal_link() -> str:
    """The always-live 15m terminal link."""
    return TERMINAL_LINK


def _price_dollars(price: Any) -> float | None:
    """Normalise a price given as dollars (``0.71``) or cents (``71``)."""
    try:
        value = float(price)
    except (TypeError, ValueError):
        return None
    if value > 1.0:
        value /= 100.0
    return max(0.0, min(1.0, value))


def payout_tier_badge(price: Any) -> str:
    """Payout-tier badge for a contract price / max entry price.

    ``p >= 0.70`` -> 🥶 Low Earning, ``0.40 <= p < 0.70`` -> 💰 High Earning,
    ``p < 0.40`` -> 🎲 Risky / Longshot.

    Emitted as Telegram HTML ``<b>`` rather than Discord ``**`` markdown because
    :func:`btc_edge.kings_picks.opsec_formatter.sanitize_outbound_text` strips
    every ``**``/backtick before the card is sent — ``**Low Earning**`` would
    arrive as plain text, while ``<b>Low Earning</b>`` actually renders bold.
    """
    p = _price_dollars(price)
    if p is None:
        return TIER_BADGE_UNKNOWN
    if p >= PAYOUT_TIER_LOW:
        return TIER_BADGE_LOW
    if p >= PAYOUT_TIER_HIGH:
        return TIER_BADGE_HIGH
    return TIER_BADGE_RISKY


def _fmt_usd(value: Any) -> str:
    """``$95,000`` / ``$66,899.99`` — a trailing ``.00`` is dropped for readability."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    text = f"{number:,.2f}"
    if text.endswith(".00"):
        text = text[:-3]
    return f"${text}"


def kalshi_series_slug(ticker: Any) -> str:
    """The Kalshi SERIES path segment for a contract ticker.

    Kalshi's public market URL is ``/markets/<series>/<ticker>``. The series is
    the ticker's prefix BEFORE the first ``-``::

        KXBTCD-26NOV1323-T66899.99   -> kxbtcd
        KXBTC15M-26NOV132000-T95000  -> kxbtc15m

    Hardcoding ``kxbtc15m`` sent every HOURLY (``KXBTCD``) link to a 15-minute
    series page that does not contain the contract — a dead link for the
    operator exactly when they need to open the pick.
    """
    text = str(ticker or "").strip().lower()
    if not text:
        return DEFAULT_SERIES_SLUG
    head = text.split("-", 1)[0].strip()
    return head or DEFAULT_SERIES_SLUG


def _strike_from_ticker(ticker: Any) -> float | None:
    """Pull the strike out of a ticker's trailing ``-T…`` suffix.

    ``KXBTCD-26NOV2411-T59499.99`` -> ``59499.99`` and
    ``KXBTC15M-26NOV132000-T95000`` -> ``95000``. Returns ``None`` when the
    ticker carries no numeric strike suffix (so a bare ``-26NOV132000`` minute
    tail is never misread as a strike).
    """
    m = re.search(r"-T\s*(\d[\d,]*\.?\d*)\s*$", str(ticker or "").strip(), re.IGNORECASE)
    if m is None:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def _strike_direction_label(signal: KingsSignal, ticker: str) -> str:
    """Scannable strike + direction suffix for the PICK line.

    Hourly (KXBTCD) is an above/below market, 15m (KXBTC15M) is up/down, so the
    wording follows the series: ``YES (59,500 Above)`` / ``NO (59,500 Below)``
    for hourly, and ``YES (95,000 Up)`` / ``NO (95,000 Down)`` for 15m. The
    strike is read from the parsed ``strike_price`` first and falls back to the
    ticker's ``-T…`` suffix. Returns ``""`` when no strike resolves, so the card
    degrades to a bare ``YES``/``NO`` instead of showing a bogus level.
    """
    strike = getattr(signal, "strike_price", None)
    if strike is None:
        strike = _strike_from_ticker(ticker)
    try:
        strike = float(strike)
    except (TypeError, ValueError):
        return ""
    if not (0.0 < strike < 1_000_000.0):
        return ""
    side = str(getattr(signal, "side", "") or "yes").strip().lower()
    is_up = side in ("yes", "up", "long", "above", "over", "call", "bull", "bullish")
    if kalshi_series_slug(ticker) == "kxbtc15m":
        direction = "Up" if is_up else "Down"
    else:
        direction = "Above" if is_up else "Below"
    return f"({int(round(strike)):,} {direction})"


def _kalshi_market_slug(series: str) -> str:
    """The Kalshi MARKET slug for a series (from the whale's real deep links)."""
    return (
        "bitcoin-price-up-down"
        if str(series).strip().lower() == "kxbtc15m"
        else "bitcoin-price-abovebelow"
    )


def kalshi_market_link(ticker: str) -> str:
    """Exact contract market link: ``/markets/<series>/<slug>/<event_ticker>``.

    Kalshi's REAL deep link (the whale's own "Open on Kalshi" button) is THREE
    segments: the lowercase series, the market slug, then the EVENT ticker
    (lowercase, WITHOUT the trailing minute ``-15`` / strike ``-T…`` suffix). The
    single- and two-segment forms both "Something went wrong" on Kalshi.
    """
    text = str(ticker or "").strip()
    if not text:
        return TERMINAL_LINK
    series = kalshi_series_slug(text)
    slug = _kalshi_market_slug(series)
    event = text.rsplit("-", 1)[0].lower()
    return f"https://kalshi.com/markets/{series}/{slug}/{event}"


def kalshi_series_link(ticker: Any) -> str:
    """The always-live MARKET page for a series (``/markets/<series>/<slug>``).

    This lists every current/next open event in the market, so a manual trader
    whose specific contract already finalized can still open Kalshi and pick the
    live window.
    """
    series = kalshi_series_slug(ticker)
    return f"https://kalshi.com/markets/{series}/{_kalshi_market_slug(series)}"



def kalshi_link(signal: KingsSignal | None, ticker: str) -> str:
    """The exact deep link: the whale's embedded URL when present, else the ticker URL.

    The whale's own "Open on Kalshi" URL is ALREADY the correct three-segment
    form (``/markets/<series>/<slug>/<event_ticker>``), so it is used VERBATIM.
    Only when no embedded URL was captured do we derive it from the ticker.
    """
    embedded = ""
    if signal is not None:
        embedded = str(getattr(signal, "url", "") or "").strip()
    if embedded:
        return embedded
    return kalshi_market_link(ticker)


_KALSHI_MARKET_URL_RE = re.compile(
    r"^(?P<base>https?://(?:www\.)?kalshi\.com/markets/)"
    r"(?:(?:[^/?#\s]+)/)?(?P<ticker>[^/?#\s]+)",
    re.IGNORECASE,
)


def _repair_kalshi_series(url: str, ticker: Any) -> str | None:
    """Rewrite a Kalshi ``/markets/`` URL to the canonical single-segment form.

    Accepts BOTH the legacy two-segment ``/markets/<series>/<ticker>`` and the
    current single-segment ``/markets/<ticker>`` and always emits the single
    segment using the RESOLVED ticker so a whale-posted broken/stale URL still
    opens the exact contract the bot resolved instead of bouncing to the
    homepage. Returns ``None`` when the URL is not a Kalshi market URL at all,
    so the caller keeps it verbatim.
    """
    match = _KALSHI_MARKET_URL_RE.match(str(url or "").strip())
    if match is None:
        return None
    resolved = str(ticker or "").strip() or match.group("ticker")
    return f"{match.group('base')}{resolved.upper()}"


def dunecalls_bet_callback(signal: KingsSignal, ticker: str) -> str:
    """Callback payload for the one-tap ``Place $2.00 Bet Now`` button."""
    return json.dumps(
        {
            "action": "dunecalls_bet",
            "side": signal.side,
            "ticker": ticker,
            "max_entry": signal.max_entry_price,
        }
    )


def kalshi_buttons(ticker: str, signal: KingsSignal | None = None) -> dict[str, Any]:
    """Two inline buttons: open the contract, and (optionally) one-tap a $2 bet."""
    rows: list[list[dict[str, Any]]] = [
        [{"text": "🔗 Click Here to Match Rate on Kalshi", "url": kalshi_link(signal, ticker)}],
        [{"text": "📈 Open Live Series (always works)", "url": kalshi_series_link(ticker)}],
    ]
    if signal is not None:
        rows.append(
            [{"text": "🎯 Place $2.00 Bet Now", "callback_data": dunecalls_bet_callback(signal, ticker)}]
        )
    return {"inline_keyboard": rows}


def signal_summary(signal: KingsSignal, ticker: str, spot: float | None) -> str:
    """Sectioned summary: side/strike/cap, tier, market, spot and the exact link.

    This used to cram every fact onto ONE pipe-separated line
    (``🐋 THE BLACK PEARL YES strike 95,500 max 0.70 | KXBTCD-… | BTC $95,123``), which
    wrapped mid-value on a phone and read as a wall. It is now one fact per line
    with a blank separator before the link, so the card is scannable.
    """
    side = str(getattr(signal, "side", "") or "yes").strip().upper()
    pick = f"🎯 PICK: {side}"
    strike_label = _strike_direction_label(signal, ticker)
    if strike_label:
        pick = f"{pick} {strike_label}"
    max_price = getattr(signal, "max_entry_price", None)
    cap_cents = int(round(float(max_price) * 100)) if max_price is not None else 0
    return "\n".join(
        [
            pick,
            f"💰 Buy Rate: {cap_cents}¢ max",
            f"🏷️ Tier: {payout_tier_badge(max_price)}",
            f"📈 Market: {ticker}",
            f"💵 BTC Spot: {_fmt_usd(spot)}",
            "",
            f"🔗 {kalshi_link(signal, ticker)}",
        ]
    )


def dunecalls_vault_card(
    signal: KingsSignal,
    ticker: str,
    *,
    spot: float | None = None,
    status_line: str | None = None,
    footer: str | None = None,
    url: str | None = None,
) -> str:
    """The un-squished 🐋 THE BLACK PEARL VAULT card.

    Renders exactly::

        ━━━━━━━━━━━━━━━━━━━━
        🎯 Signal: YES | Strike $95,000 (Max 70¢)
        🏷️ Tier: 💰 <b>High Earning</b>
        📈 Market: <code>KXBTCD-26NOV1323-T66899.99</code>
        💵 BTC Spot: $95,123

        🔗 https://kalshi.com/markets/kxbtcd/kxbtcd-26nov1323-t66899.99

        ⏸️ 1H WHALE LANE OFF — NOT auto-traded, no order placed.
        👆 Tap the link or button below to open this exact contract.

    The ``🐋 THE BLACK PEARL VAULT`` brand line is NOT included: the outbound firewall
    (``sanitize_outbound_text(..., brand=True)``) prepends it, so emitting it here
    would duplicate the header.

    Every value is a PARSED fact — the whale's raw Discord text is never echoed.
    """
    side = str(getattr(signal, "side", "") or "yes").strip().upper()
    pick = f"🎯 PICK: {side}"
    strike_label = _strike_direction_label(signal, ticker)
    if strike_label:
        pick = f"{pick} {strike_label}"
    max_price = getattr(signal, "max_entry_price", None)
    cap_cents = int(round(float(max_price) * 100)) if max_price is not None else 0
    lines = [
        "━━━━━━━━━━━━━━━━━━━━━━",
        pick,
        f"💰 Buy Rate: {cap_cents}¢ max",
        f"🏷️ Tier: {payout_tier_badge(max_price)}",
        f"📈 Market: {ticker}",
        f"💵 BTC Spot: {_fmt_usd(spot)}",
        "",
        f"🔗 {url or kalshi_link(signal, ticker)}",
    ]
    if status_line:
        lines.extend(["", status_line])
    lines.append(
        footer or "👆 Tap the link or button below to open this exact contract."
    )
    return "\n".join(lines)



# Operator-facing labels for the internal skip/reject reasons. The same mapping is
# used by the group card and the Admin DM so a paused wallet reads "Bot OFF" in
# both places instead of leaking the raw ``wallet_paused`` enum to the operator.
REASON_LABELS: dict[str, str] = {
    "wallet_paused": "Bot OFF",
    "bot_disabled": "Bot OFF",
    "ticker_lease_held": "ticker lease held by another engine",
    "locked_bankroll_insufficient": "locked vault floor leaves no spendable cash",
    "contract_unresolved": "contract reference unresolved",
    "standard_tier_primary_only": "standard tier — PARTNER only takes bombs",
    "hourly_whale_disabled": "1H Whale toggle is OFF (15m only)",
    "insufficient_cash": "insufficient unlocked cash",
    "zero_contracts": "sizing produced 0 contracts",
    # Market-condition rejections. These are NOT wallet problems: the wallet has
    # the cash, the CONTRACT is no longer tradable at the whale's stated price.
    # Labelling them "insufficient cash" sent the operator chasing an empty
    # wallet that actually held $40.03.
    "live ask exceeds whale slippage cap": "live ask already exceeded the whale's entry cap",
    "missing valid whale entry cap": "whale call carried no usable entry cap",
    "invalid or crossed orderbook": "orderbook crossed / invalid",
    "non-finite quote": "orderbook quote was non-finite",
    "orderbook has no quotes": "orderbook had no resting quotes",
    "no live equity (balance=0)": "Kalshi reported zero live equity",
    "no open KXBTC15M market": "no open KXBTC15M market",
}


def human_reason(reason: Any) -> str:
    """Map an internal skip/reject reason to the operator-facing label."""
    text = str(reason or "").strip()
    if not text:
        return "skipped"
    return REASON_LABELS.get(text, text)


def short_order_id(order_id: Any, limit: int = 16) -> str:
    """A display-safe Kalshi order id: verbatim when short, ellipsised when long.

    A blind ``str(order_id)[:12]`` chopped ``PARTNER-oid-1`` down to
    ``PARTNER-oid-`` — a dangling hyphen the operator cannot look up. Short ids
    are therefore kept whole and only genuinely long ids (Kalshi's UUIDs) are
    truncated, with an explicit ellipsis so nobody mistakes it for the full id.
    """
    text = str(order_id or "").strip()
    if not text:
        return ""
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def _tenant_label(account_key: Any) -> str:
    """A display label for a full-tier tenant account key (``USER_<id>``).

    Resolves the tenant's username from the tenant vault so the receipt reads
    ``🦈 CALLEDTOCLOSE (@Calledtoclose)`` instead of a raw ``USER_7769875447``.
    Falls back to the raw key when the vault is unavailable.
    """
    key = str(account_key or "").strip().upper()
    if not key.startswith("USER_"):
        return key
    uid = key.split("_", 1)[1]
    if not uid.isdigit():
        return key
    try:
        from btc_edge.kings_picks.tenants import get_tenant_registry

        profile = get_tenant_registry().get(int(uid))
        if profile is not None:
            handle = str(profile.username or "").strip().lstrip("@") or f"user_{profile.user_id}"
            return f"🦈 {handle.upper()} (@{handle})"
    except Exception:  # noqa: BLE001 - cosmetic label only
        pass
    return key


def _receipt_line(account: str, outcome: Any, vault: str = "") -> str:
    """One per-account execution receipt line for the whale card."""
    # The third wallet renders with its handle so the operator can tell the static
    # @l1lmanss lane apart from the dynamic Tier-3 pool at a glance. Applied BEFORE
    # every branch below so a SHIPMATE FILLED / SKIPPED / REJECTED line always
    # carries the label.
    if str(account).strip().upper() == "SHIPMATE":
        account = "⚓ SHIPMATE (@l1lmanss)"
    if str(account).strip().upper() == "SKUBYCX":
        account = "🦈 SKUBYCX (@skubycx)"
    if not isinstance(outcome, dict):
        return f"⏸️ {account}: SKIPPED (no result)"
    status = str(outcome.get("status") or "").strip().lower()
    contracts = outcome.get("contracts")
    side = str(outcome.get("side") or "").upper()
    try:
        price_cents = int(round(float(outcome.get("price") or 0.0) * 100))
    except (TypeError, ValueError):
        price_cents = 0
    order_id = outcome.get("order_id")
    # NO leading ``#``. ``sanitize_outbound_text`` runs this line through
    # ``_INLINE_CHANNEL_RE`` (``#\\s*[A-Za-z][A-Za-z0-9_]*[-_]...``), which is there
    # to scrub Discord ``#kings-calls`` handles — but it also matched
    # ``#ADMIN-oid-1`` and deleted the whole order id, leaving the operator with a
    # useless ``(Order )`` on the receipt. ``Order ADMIN-oid-1`` survives intact.
    oid_text = short_order_id(order_id)
    oid = f" (Order {oid_text})" if oid_text else ""
    try:
        count = int(contracts or 0)
    except (TypeError, ValueError):
        count = 0

    if status in ("executed", "filled", "partial"):
        label = "PARTIAL" if status == "partial" else "FILLED"
        return f"✅ {account}: {label} {count}x {side} @ {price_cents}¢{oid}{vault}"
    if status == "placed":
        return f"✅ {account}: RESTING {count}x {side} @ {price_cents}¢{oid}{vault}"
    if status in ("skipped", "disabled", "paused"):
        # Prefer the dollar-accurate reason ("Insufficient unlocked cash ($0.00
        # available for 82c contract)") over the generic enum label, so a zero-size
        # skip is never opaque.
        explicit = str(outcome.get("error") or "").strip()
        if explicit.upper().startswith("SKIPPED:"):
            reason = explicit.split(":", 1)[1].strip() or "skipped"
        else:
            reason = human_reason(outcome.get("reason") or outcome.get("error") or "skipped")
        return f"⏸️ {account}: SKIPPED ({reason})"
    if status in ("error", "unfilled", "rejected"):
        err = _raw_error_text(outcome)
        return f"⚠️ {account}: ORDER REJECTED ({err})"
    return f"⏸️ {account}: {status or 'skipped'}"


def _raw_error_text(outcome: dict[str, Any]) -> str:
    """The MOST specific error text available from a lane's result dict.

    A blind ``(unknown error)`` is what made the 8:51 PM ADMIN failure
    undiagnosable. The real reason is almost always sitting in one of these keys,
    so every one of them is probed — plus the raw Kalshi body — before giving up.
    """
    # Nested Kalshi envelopes FIRST: ``{"error": {"code": ..., "message": ...}}``.
    # Reading the flat keys first would return the dict's repr and bury the message.
    for key in ("error", "response", "detail"):
        nested = outcome.get(key)
        if isinstance(nested, dict):
            for inner in ("message", "error", "code", "type", "details", "reason"):
                text = str(nested.get(inner) or "").strip()
                if text and not isinstance(nested.get(inner), dict):
                    return text[:200]
    for key in ("error", "reason", "message", "detail", "error_message", "code"):
        raw_value = outcome.get(key)
        if isinstance(raw_value, dict):
            continue
        text = str(raw_value or "").strip()
        if text and text.lower() not in {"unknown error", "none", "null"}:
            return text[:200]
    try:
        raw = str(outcome).strip()
    except Exception:  # noqa: BLE001 - a formatter must never raise
        raw = ""
    if raw and raw not in {"{}", "{'status': 'error'}"}:
        return raw[:200]
    return "no error detail returned by the exchange"


def shipmate_summary_line(shipmates: Any) -> str:
    """Compact ``🚢 Shipmates: …`` line appended to the existing trade alert.

    Accepts the ``result["shipmates"]`` block the dual executor produces (a dict
    with ``summary``/``outcomes``) or a pre-rendered string. Returns ``""`` when
    the Tier-3 pool is empty so the card is byte-identical for Admin/Partner-only
    runs — no extra message, no spam.
    """
    if not shipmates:
        return ""
    if isinstance(shipmates, str):
        return shipmates.strip()
    if not isinstance(shipmates, dict):
        return ""
    summary = str(shipmates.get("summary") or "").strip()
    if summary:
        return summary
    outcomes = shipmates.get("outcomes") or []
    parts: list[str] = []
    for item in outcomes:
        if not isinstance(item, dict):
            continue
        handle = str(item.get("handle") or "").lstrip("@") or "member"
        status = str(item.get("status") or "skipped")
        if status == "filled":
            filled = item.get("filled") or 0
            cents = item.get("price_cents") or 0
            parts.append(f"@{handle} (FILLED {filled}x @ {cents}¢)")
        elif status == "error":
            parts.append(f"@{handle} (ERROR: {str(item.get('error') or 'unknown')[:60]})")
        else:
            parts.append(f"@{handle} (SKIPPED: {str(item.get('error') or 'no size')[:60]})")
    if not parts:
        return ""
    return "🚢 Shipmates: " + ", ".join(parts)


def dual_execution_receipt(
    primary: Any,
    partner: Any = None,
    vault_pct: float = 40.0,
    shipmates: Any = None,
    shipmate: Any = None,
    kaidonno: Any = None,
    skubycx: Any = None,
    tenants: Any = None,
) -> str:
    """Render ALL execution lanes' live receipts for the whale card.

    Every account shows either a real fill/resting order with its contract count,
    price and order id, or the EXACT reason it skipped/failed. A failed entry is
    never silent. ``shipmate`` is the STATIC third wallet (@l1lmanss); its line is
    emitted only when that lane was configured, so a dual-wallet deployment keeps
    a byte-identical card. ``shipmates`` is the DYNAMIC Tier-3 pool and renders as
    one consolidated ``🚢 Shipmates: …`` line (never one message per member).
    ``skubycx`` (single outcome, legacy) and ``tenants`` (``{account_key: outcome}``
    for every full-tier tenant) are rendered like every other partner lane so the
    operator sees each tenant's outcome on the same card.
    """
    vault = f" [🔒 {vault_pct:.0f}% Vault Protected]" if vault_pct > 0 else ""
    lines = [_receipt_line("ADMIN", primary), _receipt_line("PARTNER", partner, vault)]
    if isinstance(shipmate, dict):
        lines.append(_receipt_line("SHIPMATE", shipmate, vault))
    if isinstance(kaidonno, dict):
        lines.append(_receipt_line("KAIDONNO", kaidonno, vault))
    # Backward-compat single tenant outcome.
    if isinstance(skubycx, dict):
        lines.append(_receipt_line("SKUBYCX", skubycx, vault))
    # Multi-tenant outcomes (``{account_key: outcome}``).
    if isinstance(tenants, dict):
        for account_key, outcome in tenants.items():
            lines.append(_receipt_line(_tenant_label(account_key), outcome, vault))
    summary = shipmate_summary_line(shipmates)
    if summary:
        lines.append(summary)
    return "\n".join(lines)


def _exit_direction_label(side: Any) -> str:
    """``⬆️ UP`` / ``⬇️ DOWN`` / ``""`` from a side token."""
    s = str(side or "").strip().lower()
    if s in ("yes", "up", "long", "above", "over", "call", "bull", "bullish"):
        return "⬆️ UP"
    if s in ("no", "down", "short", "below", "under", "put", "bear", "bearish"):
        return "⬇️ DOWN"
    return ""


def _exit_market_label(signal: Any, ticker: str) -> str:
    """``BTC 15-Minute`` / ``BTC Hourly`` (or the ticker) for the exit receipt."""
    ct = str(getattr(signal, "contract_type", "") or "").strip().lower()
    if ct in ("60m", "hourly", "1h", "60 min"):
        return "BTC Hourly"
    if ct == "15m":
        return "BTC 15-Minute"
    return ticker or "BTC 15-Minute"


def _exit_timestamp(signal: Any) -> str:
    ts = getattr(signal, "timestamp", None)
    if not ts:
        return ""
    try:
        from datetime import datetime

        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _exit_entry_label(signal: Any) -> str:
    entry = getattr(signal, "max_entry_price", None)
    if entry is None:
        return ""
    try:
        return f"{int(round(float(entry) * 100))}¢"
    except (TypeError, ValueError):
        return ""


def _exit_band_label(signal: Any) -> str:
    lo = getattr(signal, "exit_price_lo", None)
    hi = getattr(signal, "exit_price_hi", None)
    if lo is None or hi is None:
        return ""
    try:
        lo_c = int(round(float(lo) * 100))
        hi_c = int(round(float(hi) * 100))
    except (TypeError, ValueError):
        return ""
    return f"{lo_c}¢" if lo_c == hi_c else f"{lo_c}-{hi_c}¢"


def format_exit_receipt(result: Any, signal: Any = None) -> str:
    """Render a POSITION SOLD Telegram alert with directional indicators + emojis.

    ``result`` is the ``execute_exit_signal`` payload; ``signal`` supplies the
    caller, direction, entry/exit prices and timestamp for the alert header. A
    failed exit is still announced (never silent) with the exact per-wallet reason.
    """
    if not isinstance(result, dict):
        return "💸 POSITION SOLD\n⚠️ No exit result returned."
    mode = str(result.get("exit_mode") or "full").strip().lower()
    side = str(result.get("side") or getattr(signal, "side", None) or "").strip()
    is_flip = bool(result.get("is_flip")) or (
        signal is not None and is_flip_exit(signal)
    )
    direction = _exit_direction_label(side)
    ticker = str(result.get("ticker") or "").strip()
    market = _exit_market_label(signal, ticker)
    caller = str(result.get("caller") or getattr(signal, "caller", None) or "").strip()
    ts = _exit_timestamp(signal)

    if is_flip:
        header = "🔄 POSITION SOLD — FLIP/SWITCH"
    elif mode == "partial":
        header = "💸 PARTIAL POSITION SOLD"
    else:
        header = "💸 POSITION SOLD"

    lines: list[str] = [header]
    if direction:
        dot = "🟢" if direction == "⬆️ UP" else "🔴"
        lines.append(f"{dot} {direction}")
    lines.append(f"📊 Market: {market}")
    if caller:
        lines.append(f"📣 Caller: {caller}")
    entry_label = _exit_entry_label(signal)
    exit_label = _exit_band_label(signal)
    if entry_label or exit_label:
        line = "💰 "
        if entry_label:
            line += f"Entry {entry_label}"
        if exit_label:
            line += ("  →  " if entry_label else "") + f"Exit {exit_label}"
        lines.append(line)
    if ticker:
        lines.append(f"🎯 Contract: `{ticker}`")
    status = str(result.get("status") or "").strip().lower()
    if status in ("skipped", "error"):
        lines.append(f"⚠️ Exit not executed: {human_reason(result.get('reason') or status)}")
    for account in ("ADMIN", "PARTNER", "SHIPMATE", "KAIDONNO"):
        leg = result.get(account.lower())
        if leg is None:
            continue
        lines.append(_receipt_line(account, leg))
    # Full-tier tenant lanes (``USER_<id>``) render their OWN exit outcome.
    for key, leg in result.items():
        if not str(key).startswith("user_"):
            continue
        if not isinstance(leg, dict):
            continue
        lines.append(_receipt_line(_tenant_label(key.upper()), leg))
    if ts:
        lines.append(f"🕐 {ts}")
    return "\n".join(lines)


def format_group_roster(
    primary: Any,
    partner: Any = None,
    *,
    shipmate: Any = None,
    kaidonno: Any = None,
    skubycx: Any = None,
    tenants: Any = None,
    ambiguous_user: str | None = None,
) -> str:
    """ONE compact per-account execution roster for the GROUP whale card.

    The group feed gets a single scannable block per Whale Call instead of a wall
    of per-wallet receipt lines::

        ✅ Entered: @Admin ($1.20 @ 75¢), @Partner ($0.80 @ 75¢)
        ⏳ Needs Manual Pick (Sent to DM): @User (Ambiguous Strike)

    ``ambiguous_user`` is only set when the strike could not be resolved to ONE
    live contract; the interactive selector is NEVER posted to the group — it is
    routed to that user's Private DM and the group only sees this notice.
    Returns an empty string when no account produced an actionable line, so the
    caller can append it unconditionally.
    """
    entered: list[str] = []

    def _add(handle: str, outcome: Any) -> None:
        if not isinstance(outcome, dict):
            return
        status = str(outcome.get("status") or "").strip().lower()
        if status not in {"executed", "filled", "partial", "placed"}:
            return
        try:
            count = int(outcome.get("contracts") or 0)
        except (TypeError, ValueError):
            count = 0
        try:
            price_cents = int(round(float(outcome.get("price") or 0.0) * 100))
        except (TypeError, ValueError):
            price_cents = 0
        try:
            wager = float(outcome.get("wager_usd") or 0.0)
        except (TypeError, ValueError):
            wager = 0.0
        if wager <= 0.0 and count > 0 and price_cents > 0:
            wager = count * price_cents / 100.0
        entered.append(f"{handle} (${wager:.2f} @ {price_cents}¢)")

    _add("@Admin", primary)
    _add("@Partner", partner)
    _add("@Shipmate", shipmate)
    _add("@Kaidonno", kaidonno)
    _add("@Skubycx", skubycx)
    if isinstance(tenants, dict):
        for account_key, outcome in tenants.items():
            _add(_tenant_label(account_key), outcome)

    lines: list[str] = []
    if entered:
        lines.append("✅ Entered: " + ", ".join(entered))
    if ambiguous_user:
        lines.append(
            f"⏳ Needs Manual Pick (Sent to DM): {ambiguous_user} "
            "(Ambiguous Strike)"
        )
    return "\n".join(lines)


#: ``disabled`` reasons that are an EXPECTED steady state (the lane was never
#: wired up with credentials / not enabled) — NOT a failure. These must not page
#: the Admin DM when the enabled wallets already filled. ``wallet_paused`` (Bot
#: OFF) is deliberately ABSENT: a configured-but-paused wallet is a real failure.
_NOT_FAILURE_REASONS = frozenset(
    {
        "partner_not_configured",
        "shipmate_not_configured",
        "kaidonno_not_configured",
        "skubycx_not_configured",
        "lane_not_enabled",
    }
)


def execution_failures(
    primary: Any,
    partner: Any = None,
    shipmate: Any = None,
    kaidonno: Any = None,
    skubycx: Any = None,
    tenants: Any = None,
) -> list[str]:
    """Return a human-readable failure reason per account that did NOT trade.

    ``None`` means "nothing to report" (a genuine fill/resting order). A skipped
    or rejected account always yields a reason so the Admin DM can never miss a
    failed entry. A never-configured lane (``*_not_configured`` /
    ``lane_not_enabled``) is not a failure and is omitted. ``tenants`` is the
    ``{account_key: outcome}`` map of every full-tier tenant.
    """
    out: list[str] = []

    def _check(account: str, outcome: Any) -> None:
        if not isinstance(outcome, dict):
            return
        status = str(outcome.get("status") or "").strip().lower()
        if status in ("executed", "filled", "partial", "placed"):
            return
        if status == "disabled" and str(outcome.get("reason") or "").strip().lower() in _NOT_FAILURE_REASONS:
            return
        reason = human_reason(outcome.get("error") or outcome.get("reason") or status or "unknown")
        out.append(f"{account}: {reason}")

    _check("ADMIN", primary)
    _check("PARTNER", partner)
    _check("SHIPMATE", shipmate)
    _check("KAIDONNO", kaidonno)
    _check("SKUBYCX", skubycx)
    if isinstance(tenants, dict):
        for account_key, outcome in tenants.items():
            _check(_tenant_label(account_key), outcome)
    return out


def royal_whale_alert(
    signal: KingsSignal,
    ticker: str,
    wager_usd: float,
    contracts: int,
    fill_price: float,
    order_status: str,
    order_id: str | None = None,
    partner: Any = None,
    *,
    call_family: str | None = None,
    shipmates: Any = None,
    shipmate: Any = None,
    kaidonno: Any = None,
    skubycx: Any = None,
    tenants: Any = None,
) -> str:
    """The high-visibility 🔥⚡ THE BLACK PEARL Telegram blast for a confirmed whale interception.

    ``call_family`` (``REGULAR`` / ``EXPERIMENTAL`` / ``LONGSHOT``) drives the
    badge in the header. It WINS over the legacy ``call_tier`` label so a 27¢
    longshot can never be advertised as a "⭐ STANDARD" royal wager.

    The card is rebuilt from the PARSED signal only — ``signal.raw_text`` is
    never echoed — and the finished string is passed through
    :func:`btc_edge.kings_picks.opsec_formatter.sanitize_whale_text` so no source
    channel name, role mention, Discord markdown or invite URL can survive.
    """
    side = signal.side.upper()
    strike = f"{signal.strike_price:,.0f}" if signal.strike_price is not None else "—"
    max_price_cents = int(round((signal.max_entry_price or 0.0) * 100))
    fill_cents = int(round(fill_price * 100))
    status = order_status
    if order_id:
        status = f"{order_status} (id {short_order_id(order_id)})"
    # NEVER advertise "$0.00 (0 contracts @ 82¢)" as a placed wager. A zero-size
    # call is a SKIP, and the receipt line directly below carries the real reason.
    sizing = (
        f"${wager_usd:.2f} ({contracts} contracts @ {fill_cents}¢)"
        if int(contracts or 0) >= 1
        else "⏸️ NO ORDER SUBMITTED — sizing produced 0 contracts (reason below)"
    )
    # Reconstruct the primary outcome dict so the SAME receipt formatter renders
    # both wallets identically (ADMIN from the primary args, PARTNER as passed).
    outcome_primary = {
        "status": order_status,
        "contracts": contracts,
        "side": signal.side,
        "price": fill_price,
        "order_id": order_id,
    }
    call_tier = getattr(signal, "call_tier", "STANDARD") or "STANDARD"
    family = str(call_family or "").strip().upper()
    if family == "LONGSHOT":
        tier_badge = "🎯 LONGSHOT"
    elif family == "EXPERIMENTAL" or call_tier == "EXPERIMENTAL":
        tier_badge = "🧪 EXPERIMENTAL"
    else:
        tier_badge = "⭐ STANDARD"
    # NATIVE TEMPLATE — parsed facts ONLY. The whale's raw Discord message is
    # never echoed back out: it carried the source channel name, role mentions,
    # markdown and invite links. Rebuilding from the parsed signal means there is
    # no raw_text dump to scrub, and the card reads as native THE BLACK PEARL prose.
    contract_type = str(getattr(signal, "contract_type", "") or "").strip().lower()
    window = "60m" if contract_type in ("60m", "hourly") else "15m"
    asset = str(getattr(signal, "asset", "") or "BTC").strip().upper() or "BTC"
    lines = [
        f"🔥⚡ [{tier_badge}] THE BLACK PEARL WIZARDS AUTO WAGER POSTED! ⚡🔥",
        "💣👑 ALL NORMAL BOTS STANDING DOWN — ROYAL WAGER DEPLOYED! 👑💣",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"🎯 Parsed Play: {asset} {side} @ Strike {strike} (Max Entry: {max_price_cents}¢)",
        f"🏷️ Payout Tier: {payout_tier_badge(signal.max_entry_price)}",
        f"📜 Kalshi Contract: {ticker}",
        f"💰 Royal Wager Sizing: {sizing}",
        f"⚙️ Baseline Engine: ⏸️ PREEMPTED (Auto-resumes next {window} candle)",
        f"✅ Execution Status: {status}",
        "🏦 Live Execution Receipt:",
        dual_execution_receipt(
            primary=outcome_primary,
            partner=partner,
            shipmates=shipmates,
            shipmate=shipmate,
            kaidonno=kaidonno,
            skubycx=skubycx,
            tenants=tenants,
        ),
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"🔗 {kalshi_link(signal, ticker)}",
        "🔥⚡ LET'S RIDE THE WHALE! ⚡🔥",
    ]
    # Record the emitted group call so the settlement watcher can grade it. Only a
    # REAL order (contracts >= 1) is recorded — a skipped/filtered call is never
    # emitted as a play and must not pollute the settlement matching.
    if int(contracts or 0) >= 1:
        try:
            from btc_edge.grader_scorecard import get_emitted_call_tracker

            raw_side = str(signal.side).strip().lower()
            side_norm = (
                "yes"
                if raw_side in ("yes", "up", "long", "above", "over", "call", "bull", "bullish")
                else "no"
            )
            get_emitted_call_tracker().record(
                ticker=ticker,
                side=side_norm,
                entry_cents=max_price_cents,
                timeframe="1H" if window == "60m" else "15m",
                family=f"{family or 'REGULAR'} CALL",
            )
        except Exception:  # noqa: BLE001 - recording must never break the card send
            pass
    # Zero-leak firewall at the source: every royal card leaves this builder
    # scrubbed (no channel/server token, no mention, no markdown, no invite URL).
    return sanitize_whale_text("\n".join(line for line in lines if line is not None))


def royal_buttons(ticker: str, url: str | None = None) -> dict[str, Any]:
    """Buttons for the royal blast: open contract + force-resume baseline."""
    resume_callback = json.dumps({"action": "dunecalls_resume"})
    return {
        "inline_keyboard": [
            [{"text": "🔗 Click Here to Match Rate on Kalshi", "url": url or kalshi_market_link(ticker)}],
            [{"text": "📈 Open Live Series (always works)", "url": kalshi_series_link(ticker)}],
            [{"text": "🔄 Force Resume Baseline Early", "callback_data": resume_callback}],
        ]
    }


def manual_pick_buttons(ticker: str, signal: KingsSignal | None = None) -> dict[str, Any]:
    """ONE deep-link button that opens the exact contract — for a DISABLED lane.

    Used by the 1H hourly whale notice that still reaches the group while the
    lane is OFF. It deliberately carries **no** ``dunecalls_bet`` callback: the
    lane is disabled, so the group must never be offered a one-tap automated
    order. The button only opens the specific pick the Discord call named
    (the whale's own embedded URL when present, else the exact ticker market).
    """
    return {
        "inline_keyboard": [
            [{"text": "🔗 Open This Pick on Kalshi", "url": kalshi_link(signal, ticker)}],
        ]
    }
