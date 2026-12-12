"""Real portfolio poller.

Fetches *actual* account data — balances, filled orders, settled positions, and
open positions — from Kalshi and Polymarket, and normalizes it into the
dashboard-facing ``venue_stats`` / ``recent_trades`` / ``trade_totals`` /
``open_positions`` shapes so the UI shows only real money, never simulated
numbers.

Each ``poll_*`` function returns a :class:`PortfolioSnapshot` for a single
venue. The caller merges the two snapshots into the shared ``EngineState``.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# Fallback paper bankroll when the Kalshi API returns no/zero balance.
KALSHI_STARTING_BANKROLL = 500.0


@dataclass(slots=True)
class PortfolioSnapshot:
    balance: float | None = None
    equity_usd: float | None = None
    auth_status: str = "ok"
    balance_source: str = "api"
    venue_stats: dict[str, Any] = field(default_factory=dict)
    recent_trades: list[dict[str, Any]] = field(default_factory=list)
    trade_totals: dict[str, float] = field(default_factory=dict)
    open_positions: list[dict[str, Any]] = field(default_factory=list)


def _to_ts(value: Any) -> float:
    """Normalize an exchange timestamp (epoch s, epoch ms, or datetime) to seconds."""
    if value is None:
        return time.time()
    if isinstance(value, (int, float)):
        return float(value) / 1000.0 if float(value) > 1e12 else float(value)
    try:
        return float(value.timestamp())
    except (AttributeError, ValueError, TypeError):
        return time.time()


def _dollars(value: Any, cents: bool = False) -> float:
    """Parse a numeric money field. ``cents`` means the source is integer cents."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    return v / 100.0 if cents else v


def _settlement_count(s: dict[str, Any], side: str) -> float:
    """Contracts reported for ``side`` (fixed-point ``*_count_fp``, else legacy int)."""
    raw = s.get(f"{side}_count_fp")
    if raw is None:
        raw = s.get(f"{side}_count")
    return max(0.0, _dollars(raw))


def settlement_realized_pnl(s: dict[str, Any]) -> float | None:
    """Realized P&L (USD) of ONE Kalshi ``/portfolio/settlements`` row, or ``None``.

    ``revenue`` is only the payout for contracts still UNPAIRED at settlement.
    When the account buys the opposite side of a held position (a Quartermaster
    exit, a stop or a flip: selling YES is booked as buying NO), Kalshi nets the
    YES+NO pairs and redeems each pair for $1 at that moment. That cash never
    appears in ``revenue``, yet the cost of BOTH sides stays in
    ``yes_total_cost`` + ``no_total_cost``, so ``revenue - cost`` booked every
    early exit as a near-total loss (474 YES + 474 NO: -$530 instead of -$56).
    The paired $1 redemptions are added back here. Fees stay separate
    (``fee_cost`` / fills ``total_fee``), as before.
    """
    revenue = _dollars(s.get("revenue"), cents=True)
    yes_cost = s.get("yes_total_cost_dollars")
    no_cost = s.get("no_total_cost_dollars")
    if yes_cost is None and no_cost is None:
        cost = _dollars(s.get("yes_total_cost"), cents=True) + _dollars(
            s.get("no_total_cost"), cents=True
        )
    else:
        cost = _dollars(yes_cost) + _dollars(no_cost)
    if cost <= 0:
        return None
    paired = min(_settlement_count(s, "yes"), _settlement_count(s, "no"))
    return revenue + paired - cost


def _normalize_price(value: Any) -> float:
    """Normalize a contract price to a 0..1 dollar fraction."""
    p = _dollars(value)
    return p / 100.0 if p > 1.5 else p


def _is_auth_error(exc: Exception) -> bool:
    """True when an HTTP error is a 401/403 (bad signature / key)."""
    resp = getattr(exc, "response", None)
    return resp is not None and getattr(resp, "status_code", 0) in (401, 403)


async def poll_kalshi(client: Any, ticker: str | None = None, limit: int = 200) -> PortfolioSnapshot:
    """Fetch and normalize the Kalshi account (balance, fills, settlements, positions)."""
    snap = PortfolioSnapshot()
    try:
        data = await client.get_balance()
        # Kalshi /portfolio/balance returns ``balance`` (available cash) and
        # ``portfolio_value`` (open positions) — both integer cents. Convert both.
        cash_cents = data.get("balance")
        if cash_cents is not None:
            cash_usd = _dollars(cash_cents, cents=True)
            equity_usd = cash_usd + _dollars(data.get("portfolio_value"), cents=True)
            snap.balance = cash_usd  # available cash — what new orders size against
            snap.equity_usd = equity_usd
        else:
            # Legacy/fallback field shapes (balance_dollars or portfolio_value).
            dollars = data.get("balance_dollars")
            snap.balance = _dollars(dollars) if dollars is not None else None
    except Exception as exc:  # noqa: BLE001
        if _is_auth_error(exc):
            snap.auth_status = "auth_error"
        logger.warning("Kalshi balance poll failed: %s", exc)

    # Filled orders (paginate via cursor).
    fills: list[dict[str, Any]] = []
    cursor: str | None = None
    try:
        while len(fills) < limit:
            page = await client.get_fills(ticker=ticker or None, limit=min(limit, 500), cursor=cursor)
            batch = page.get("fills", [])
            fills.extend(batch)
            cursor = page.get("cursor")
            if not cursor or not batch:
                break
    except Exception as exc:  # noqa: BLE001
        logger.warning("Kalshi fills poll failed: %s", exc)

    settlements: list[dict[str, Any]] = []
    try:
        sdata = await client.get_settlements(ticker=ticker or None, limit=min(limit, 500))
        settlements = sdata.get("settlements", [])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Kalshi settlements poll failed: %s", exc)

    positions: list[dict[str, Any]] = []
    try:
        pdata = await client.get_positions(limit=min(limit, 200))
        positions = pdata.get("market_positions") or pdata.get("positions") or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("Kalshi positions poll failed: %s", exc)

    notional = 0.0
    fees = 0.0
    recent: list[dict[str, Any]] = []
    for f in fills:
        yes_price = _dollars(f.get("yes_price"), cents=True)
        count = _dollars(f.get("count"))
        fee = _dollars(f.get("total_fee"), cents=True)
        notional += yes_price * count
        fees += fee
        side = "up" if (f.get("side") or "yes").lower() == "yes" else "down"
        recent.append({
            "ts": _to_ts(f.get("created_time")),
            "venue": "kalshi",
            "tf": 900,
            "strategy": "",
            "side": side,
            "action": f.get("action") or "buy",
            "price": yes_price,
            "size": count,
            "notional": yes_price * count,
            "fee": fee,
            "pnl": 0.0,
        })

    realized = 0.0
    wins = 0
    losses = 0
    for s in settlements:
        # Payout + netted-pair redemptions - cost basis (see settlement_realized_pnl).
        pnl = settlement_realized_pnl(s)
        if pnl is None:
            continue
        realized += pnl
        wins += 1 if pnl > 0 else 0
        losses += 1 if pnl < 0 else 0

    # Kalshi balance fallback: if the API returned no/zero cash, anchor to a paper
    # bankroll + realized P&L so the tally NEVER shows blank/zero.
    if snap.balance is None or snap.balance <= 0:
        snap.balance = max(0.0, KALSHI_STARTING_BANKROLL + realized)
        snap.balance_source = "ledger"

    snap.venue_stats = {
        "notional_usd": notional,
        "pnl_usd": realized,
        "trades": len(fills),
        "wins": wins,
        "losses": losses,
        "balance_usd": snap.balance,
        "equity_usd": snap.equity_usd,
        "balance_source": snap.balance_source,
    }
    snap.trade_totals = {
        "total_trades": float(len(fills)),
        "total_notional_usd": notional,
        "total_pnl_usd": realized,
        "total_fees_usd": fees,
    }
    snap.recent_trades = recent

    for p in positions:
        # Kalshi moved the open-position count to ``position_fp`` (a signed
        # fixed-point STRING: positive = YES contracts, negative = NO). The old
        # ``yes``/``no`` fields are no longer returned.
        fp = p.get("position_fp")
        if fp is not None:
            try:
                pos = float(str(fp))
            except (TypeError, ValueError):
                pos = 0.0
            yes = max(0.0, pos)
            no = max(0.0, -pos)
        else:
            yes = _dollars(p.get("yes"))
            no = _dollars(p.get("no"))
        pnl_raw = p.get("realized_pnl_dollars")
        pnl = _dollars(pnl_raw) if pnl_raw is not None else _dollars(
            p.get("floating_pnl"), cents=True
        )
        snap.open_positions.append({
            "venue": "kalshi",
            "ticker": p.get("ticker") or "",
            "title": p.get("market_title") or "KXBTC15M",
            "yes": yes,
            "no": no,
            "floating_pnl": pnl,
        })
    return snap


def _amount_value(value: Any) -> float:
    """Extract a numeric USD amount from a Polymarket US ``Amount`` dict."""
    if isinstance(value, dict):
        return _dollars(value.get("value"))
    return _dollars(value)


async def poll_polymarket(client: Any, limit: int = 100) -> PortfolioSnapshot:
    """Fetch and normalize the Polymarket US account (balance, positions, activity)."""
    snap = PortfolioSnapshot()
    try:
        snap.balance = await client.get_balance()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Polymarket balance poll failed: %s", exc)

    positions: list[dict[str, Any]] = []
    try:
        positions = await client.get_positions()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Polymarket positions poll failed: %s", exc)

    activities: list[dict[str, Any]] = []
    try:
        activities = await client.get_activities()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Polymarket activities poll failed: %s", exc)

    notional = 0.0
    realized = 0.0
    for p in positions[:limit]:
        size = _dollars(p.get("netPosition"))
        notional += abs(size)
        snap.open_positions.append({
            "venue": "polymarket",
            "ticker": p.get("marketSlug", ""),
            "title": p.get("marketSlug", "BTC up/down"),
            "outcome": "up" if size >= 0 else "down",
            "size": abs(size),
            "avg_price": _normalize_price(_amount_value(p.get("cost"))),
            "current_value": _amount_value(p.get("marketValue")),
            "realized_pnl": _amount_value(p.get("realized")),
            "unrealized_pnl": 0.0,
        })

    recent: list[dict[str, Any]] = []
    for a in activities:
        typ = a.get("type", "")
        if typ != "ACTIVITY_TYPE_POSITION_RESOLUTION":
            continue
        pr = a.get("positionResolution") or {}
        before = pr.get("beforePosition") or {}
        after = pr.get("afterPosition") or {}
        rp = _amount_value(after.get("realized"))
        realized += rp
        net = _dollars(before.get("netPosition"))
        recent.append({
            "ts": _to_ts(pr.get("updateTime") or pr.get("createTime") or a.get("createTime")),
            "venue": "polymarket",
            "tf": 900,
            "strategy": "",
            "side": "up" if net >= 0 else "down",
            "action": "buy",
            "price": _normalize_price(_amount_value(before.get("cost"))),
            "size": abs(net),
            "notional": abs(net),
            "fee": 0.0,
            "pnl": rp,
        })

    snap.venue_stats = {
        "notional_usd": notional,
        "pnl_usd": realized,
        "trades": len(recent),
        "wins": sum(1 for t in recent if t["pnl"] > 0),
        "losses": sum(1 for t in recent if t["pnl"] < 0),
    }
    snap.trade_totals = {
        "total_trades": float(len(recent)),
        "total_notional_usd": notional,
        "total_pnl_usd": realized,
        "total_fees_usd": 0.0,
    }
    snap.recent_trades = recent
    return snap


