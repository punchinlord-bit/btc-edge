"""Kalshi reconciler: strict AI_LIVE / HUMAN_MANUAL / AI_SHADOW attribution.

Fixes two production problems:

* **Human vs AI collision** — manual Kalshi UI trades were being lumped into the
  bot's win rate and Brier retraining. Every fill is now classified by its
  ``client_order_id``: the bot's orders are prefixed ``AI_v3_``, everything else is
  a human/manual trade.
* **Historical cutoff loss** — settled wins that age past Kalshi's
  ``/historical/cutoff`` and disappear from ``/portfolio/fills`` are recovered by
  also pulling ``/historical/orders`` + ``/historical/fills``.

Produces three separated scoreboards and a Telegram-ready summary.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

AI_PREFIX = "AI_v3_"

#: Bounded lookback for settlement/fill queries (seconds). Ancient settlements
#: (e.g. an expired ``KXBTCD-26NOV3008-*`` contract) must never be re-fetched and
#: re-posted on every reconciler loop or engine restart.
SETTLEMENT_LOOKBACK_S = 120 * 60  # 120 minutes

DEFAULT_CURSOR_DB = "data/settlement_cursor.db"


def _parse_ts(value: Any) -> float | None:
    """Normalize an exchange timestamp (epoch s, epoch ms, ISO string, datetime)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f / 1000.0 if f > 1e12 else f
    try:
        return float(value.timestamp())
    except (AttributeError, ValueError, TypeError):
        pass
    text = str(value).strip()
    if not text:
        return None
    try:
        from datetime import datetime

        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def settlement_ts(s: dict[str, Any]) -> float | None:
    """Best-effort UTC epoch for a settlement row (``None`` when unknown)."""
    for field in (
        "settled_at", "settlement_time", "settled_time", "ts",
        "timestamp", "created_time", "settled_at_ts",
    ):
        ts = _parse_ts(s.get(field))
        if ts is not None:
            return ts
    return None


class SettlementCursorStore:
    """Persisted ``min_ts`` epoch-UTC cursor for settlement/fill queries.

    Survives engine restarts so a bounded lookback never silently resets to ``0``
    (which would re-fetch the entire settlement history on every boot).
    """

    def __init__(self, path: str | Path = DEFAULT_CURSOR_DB) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        with self._lock:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS settlement_cursor ("
                "venue TEXT PRIMARY KEY, min_ts REAL NOT NULL)"
            )
            self._conn.commit()

    def get(self, venue: str) -> float:
        with self._lock:
            row = self._conn.execute(
                "SELECT min_ts FROM settlement_cursor WHERE venue=?", (str(venue),)
            ).fetchone()
        return float(row[0]) if row is not None else 0.0

    def advance(self, venue: str, ts: float) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO settlement_cursor(venue, min_ts) VALUES(?,?) "
                "ON CONFLICT(venue) DO UPDATE SET min_ts=MAX(min_ts, excluded.min_ts)",
                (str(venue), float(ts)),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()





@dataclass
class Bucket:
    name: str  # "AI_LIVE" | "HUMAN_MANUAL" | "AI_SHADOW"
    wins: int = 0
    losses: int = 0
    pnl: float = 0.0
    brier_sum: float = 0.0
    brier_count: int = 0

    @property
    def trades(self) -> int:
        return self.wins + self.losses

    @property
    def win_rate(self) -> float:
        return self.wins / self.trades if self.trades else 0.0

    @property
    def avg_brier(self) -> float | None:
        return self.brier_sum / self.brier_count if self.brier_count else None


@dataclass
class Scoreboard:
    ai_live: Bucket = field(default_factory=lambda: Bucket("AI_LIVE"))
    ai_shadow: Bucket = field(default_factory=lambda: Bucket("AI_SHADOW"))
    human_manual: Bucket = field(default_factory=lambda: Bucket("HUMAN_MANUAL"))

    def get(self, name: str) -> Bucket:
        for b in (self.ai_live, self.ai_shadow, self.human_manual):
            if b.name == name:
                return b
        raise KeyError(name)


def classify_fill(client_order_id: str | None) -> str:
    """Classify a fill into ``AI_LIVE`` or ``HUMAN_MANUAL`` by its client_order_id."""
    if client_order_id and str(client_order_id).startswith(AI_PREFIX):
        return "AI_LIVE"
    return "HUMAN_MANUAL"


def _dollars(value: Any, cents: bool = False) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    return v / 100.0 if cents else v


def build_scoreboard(
    fills: list[dict[str, Any]],
    settlements: list[dict[str, Any]],
    shadow_metrics: dict[str, Any] | None = None,
) -> Scoreboard:
    """Build the three separated buckets from fills + settlements + shadow metrics.

    ``fills`` are raw Kalshi fill dicts (each with ``client_order_id``, ``side``,
    ``count`` and ``yes_price`` in cents). ``settlements`` are per-market Kalshi
    settlement dicts carrying ``revenue`` (payout, cents) and the cost basis as
    ``yes_total_cost_dollars`` / ``no_total_cost_dollars``. Human vs AI is separated
    purely by the ``AI_v3_`` prefix on ``client_order_id``.
    """
    sb = Scoreboard()

    # --- AI_SHADOW: from the paper-trading ledger (exact). ---
    if shadow_metrics:
        sb.ai_shadow.wins = int(shadow_metrics.get("wins", 0) or 0)
        sb.ai_shadow.losses = int(shadow_metrics.get("losses", 0) or 0)
        sb.ai_shadow.pnl = float(shadow_metrics.get("shadowPnL", 0.0) or 0.0)
        sb.ai_shadow.brier_sum = float(shadow_metrics.get("brierSum", 0.0) or 0.0)
        sb.ai_shadow.brier_count = int(shadow_metrics.get("count", 0) or 0)

    # --- Aggregate AI vs human notional from fills. ---
    ai_notional = 0.0
    human_notional = 0.0
    for f in fills:
        price = _dollars(f.get("yes_price"), cents=True)
        count = max(0.0, _dollars(f.get("count"), cents=False))
        notional = price * count
        if classify_fill(f.get("client_order_id")) == "AI_LIVE":
            ai_notional += notional
        else:
            human_notional += notional

    # --- Sum each settlement's realized PnL and split by notional share. ---
    total_notional = ai_notional + human_notional
    from btc_edge.execution.portfolio_poller import settlement_realized_pnl

    for s in settlements:
        # Shared with the portfolio poller: adds back the $1 YES+NO pair
        # redemptions Kalshi books when an exit/flip nets a held position.
        pnl = settlement_realized_pnl(s)
        if not pnl:
            continue
        if total_notional <= 0:
            sb.human_manual.pnl += pnl
            sb.human_manual.wins += 1 if pnl > 0 else 0
            sb.human_manual.losses += 1 if pnl < 0 else 0
            continue
        ai_pnl = pnl * (ai_notional / total_notional)
        human_pnl = pnl - ai_pnl
        if abs(ai_pnl) > 1e-9:
            sb.ai_live.pnl += ai_pnl
            sb.ai_live.wins += 1 if ai_pnl > 0 else 0
            sb.ai_live.losses += 1 if ai_pnl < 0 else 0
        if abs(human_pnl) > 1e-9:
            sb.human_manual.pnl += human_pnl
            sb.human_manual.wins += 1 if human_pnl > 0 else 0
            sb.human_manual.losses += 1 if human_pnl < 0 else 0

    return sb


def format_telegram(sb: Scoreboard) -> str:
    """Render the AI's own W/L into a single plain-English line."""
    b = sb.ai_live
    if not b.trades:
        return "🤖 No trades yet — sitting tight."
    pnl = f"{'+' if b.pnl >= 0 else ''}${b.pnl:.2f}"
    return f"🤖 AI so far: {b.wins}W / {b.losses}L · {pnl}"


def ai_live_from_ledger(
    ledger_path: str = "data/trades.jsonl", venue: str = "kalshi"
) -> dict[str, float]:
    """Compute the AI_LIVE bucket from the bot's own settle ledger.

    The ledger is written locally on every settlement and never ages out (unlike
    Kalshi's live /portfolio endpoints, which drop records past their cutoff), so
    this is the authoritative source for the bot's real W/L and PnL.
    """
    import json
    from pathlib import Path

    wins = 0
    losses = 0
    pnl = 0.0
    path = Path(ledger_path)
    if not path.exists():
        return {"wins": 0, "losses": 0, "pnl": 0.0}
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("type") != "settle" or rec.get("venue") != venue:
                continue
            p = float(rec.get("pnl", 0.0) or 0.0)
            if p > 0:
                wins += 1
            elif p < 0:
                losses += 1
            pnl += p
    return {"wins": wins, "losses": losses, "pnl": round(pnl, 2)}


def realized_rr_from_ledger(
    ledger_path: str = "data/trades.jsonl", venue: str = "kalshi"
) -> dict[str, float]:
    """Compute the realized reward:risk ratio (avg_win / |avg_loss|) from the ledger.

    Returns ``{"avg_win", "avg_loss", "rr_ratio"}``; ``rr_ratio`` is ``None`` when
    there isn't at least one win AND one loss to divide.
    """
    import json
    from pathlib import Path

    wins: list[float] = []
    losses: list[float] = []
    path = Path(ledger_path)
    if not path.exists():
        return {"avg_win": 0.0, "avg_loss": 0.0, "rr_ratio": None}
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("type") != "settle" or rec.get("venue") != venue:
                continue
            p = float(rec.get("pnl", 0.0) or 0.0)
            if p > 0:
                wins.append(p)
            elif p < 0:
                losses.append(p)
    avg_win = (sum(wins) / len(wins)) if wins else 0.0
    avg_loss = (sum(losses) / len(losses)) if losses else 0.0
    rr = (avg_win / abs(avg_loss)) if (wins and losses and avg_loss != 0) else None
    return {
        "avg_win": round(avg_win, 4),
        "avg_loss": round(avg_loss, 4),
        "rr_ratio": round(rr, 3) if rr is not None else None,
    }


def human_manual_from_file(path: str = "data/manual_trades.jsonl") -> dict[str, float]:
    """Read the operator's manually-entered Kalshi UI trades.

    Because Kalshi's live /portfolio endpoints drop records past their cutoff (and
    the /historical endpoints are unavailable on this host), the operator's own UI
    trades are reconciled from a local, never-aging JSONL file. Each line is either
    ``{"won": true, "pnl": 5.0}`` (payout is assumed $1 if ``pnl`` is omitted) or a
    plain ``{"pnl": 5.0}`` (positive = win, negative = loss).
    """
    import json
    from pathlib import Path

    wins = 0
    losses = 0
    pnl = 0.0
    p = Path(path)
    if not p.exists():
        return {"wins": 0, "losses": 0, "pnl": 0.0}
    with p.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "pnl" in rec and rec["pnl"] is not None:
                pv = float(rec["pnl"])
            else:
                won = bool(rec.get("won", False))
                pv = float(rec.get("payout", 1.0) if won else (rec.get("cost", 0.0) or -1.0))
            if pv > 0:
                wins += 1
            elif pv < 0:
                losses += 1
            pnl += pv
    return {"wins": wins, "losses": losses, "pnl": round(pnl, 2)}


def parse_fills_cutoff(payload: Any) -> float | None:
    """Epoch seconds from a ``/historical/cutoff`` payload (fills/trades key first).

    Accepts epoch seconds, epoch ms or ISO-8601 strings; ``None`` when nothing
    parseable is present (the caller then skips the historical path entirely).
    """
    if not isinstance(payload, dict):
        return None

    def _ts(v: Any) -> float | None:
        if isinstance(v, (int, float)) and v > 0:
            return float(v) / 1000.0 if v > 1e11 else float(v)
        if isinstance(v, str) and v.strip():
            from datetime import datetime

            try:
                return datetime.fromisoformat(v.strip().replace("Z", "+00:00")).timestamp()
            except ValueError:
                try:
                    return _ts(float(v))
                except ValueError:
                    return None
        return None

    flat = dict(payload)
    for k in ("cutoff", "historical_cutoff"):
        if isinstance(flat.get(k), dict):
            flat.update(flat.pop(k))
    preferred = [v for k, v in flat.items() if any(t in k.lower() for t in ("fill", "trade"))]
    for v in preferred + list(flat.values()):
        t = _ts(v)
        if t is not None:
            return t
    return None


class KalshiReconciler:
    """Fetches live + historical Kalshi records and builds the attribution report."""

    def __init__(self, client: Any, cursor_store: Any = None) -> None:
        self.client = client
        self.cursor = cursor_store if cursor_store is not None else SettlementCursorStore()

    #: How long a /historical/cutoff answer is reused, and how long the historical
    #: path stays off after the endpoint answers 404 (negative cache).
    CUTOFF_TTL_S = 3600.0
    HISTORICAL_OFF_AFTER_404_S = 6 * 3600.0

    async def _historical_fills_cutoff(self) -> float | None:
        """Epoch seconds before which fills live ONLY under /historical/fills.

        ``GET /historical/cutoff`` is consulted (cached 1h) BEFORE any historical
        fills call. ``None`` = unknown -> the caller skips the historical path.
        """
        now = time.time()
        cached = getattr(self, "_cutoff_cache", None)
        if cached is not None and now - cached[1] < self.CUTOFF_TTL_S:
            return cached[0]
        if now < getattr(self, "_historical_off_until", 0.0):
            return None
        get_cutoff = getattr(self.client, "get_historical_cutoff", None)
        if get_cutoff is None:
            return None
        try:
            payload = await get_cutoff()
        except Exception as exc:  # noqa: BLE001
            self._historical_off_until = now + self.HISTORICAL_OFF_AFTER_404_S
            import logging

            logging.getLogger("reconciler").info(
                "reconciler: /historical/cutoff unavailable (%s); historical fills off for %.0fh",
                exc, self.HISTORICAL_OFF_AFTER_404_S / 3600)
            return None
        cutoff = parse_fills_cutoff(payload)
        self._cutoff_cache = (cutoff, now)
        return cutoff

    async def fetch_fills(self, ticker: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        """Recent fills from ``GET /portfolio/fills``; ``/historical/fills`` only
        when the lookback actually reaches past ``/historical/cutoff``.

        ``ticker`` may be a MARKET ticker (``KXBTC15M-26DEC120115-15``) or a SERIES
        (``KXBTC15M``). Kalshi's ``ticker`` filter is market-level, so a series is
        fetched unfiltered and matched by prefix client-side (the old code sent
        ``ticker=KXBTC15M`` to /historical/fills -> 1,391 x 404 in 24h).
        """
        import logging

        log = logging.getLogger("reconciler")
        series = ticker if ticker and "-" not in str(ticker) else None
        market = None if series else ticker
        fills: list[dict[str, Any]] = []
        cursor: str | None = None
        # Bounded lookback: never page unbounded fill history on every loop.
        min_ts = max(self.cursor.get("kalshi_fills"), time.time() - SETTLEMENT_LOOKBACK_S)
        pages = 0
        while len(fills) < limit and pages < 20:
            pages += 1
            try:
                page = await self.client.get_fills(
                    ticker=market, limit=min(limit, 500), cursor=cursor, min_ts=int(min_ts)
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("reconciler live fills failed: %s", exc)
                break
            batch = page.get("fills", []) or []
            fills.extend(batch)
            cursor = page.get("cursor")
            if not cursor or not batch:
                break
        # Historical fills (pre-cutoff) ONLY when the lookback crosses the cutoff.
        cutoff = await self._historical_fills_cutoff()
        if cutoff is not None and min_ts < cutoff:
            try:
                hist = await self.client.get_historical_fills(ticker=market, limit=min(limit, 500))
                fills.extend(hist.get("fills", []) or [])
            except Exception as exc:  # noqa: BLE001 - historical endpoint may be absent
                if "404" in str(exc):
                    self._historical_off_until = time.time() + self.HISTORICAL_OFF_AFTER_404_S
                log.warning("reconciler historical fills failed: %s", exc)
        if series:
            prefix = str(series).upper() + "-"
            fills = [f for f in fills
                     if str(f.get("ticker") or f.get("market_ticker") or "").upper().startswith(prefix)]
        self.cursor.advance("kalshi_fills", time.time() - 60.0)
        return fills

    async def fetch_settlements(self, ticker: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        import logging

        log = logging.getLogger("reconciler")
        now = time.time()
        # PERSISTED min_ts cursor + bounded lookback: ancient settlements (e.g. an
        # expired ``KXBTCD-26NOV3008-*`` contract) never re-enter the scorecard path.
        min_ts = max(self.cursor.get("kalshi_settlements"), now - SETTLEMENT_LOOKBACK_S)
        settlements: list[dict[str, Any]] = []
        try:
            resp = await self.client.get_settlements(ticker=ticker, limit=min(limit, 500))
            for s in resp.get("settlements", []) or []:
                ts = settlement_ts(s)
                if ts is None or ts >= min_ts:
                    settlements.append(s)
            self.cursor.advance("kalshi_settlements", now - 60.0)
        except Exception as exc:  # noqa: BLE001
            log.warning("reconciler settlements failed: %s", exc)
        return settlements

    async def reconcile(
        self,
        ticker: str | None = None,
        shadow_metrics: dict[str, Any] | None = None,
        ai_live_metrics: dict[str, Any] | None = None,
        human_metrics: dict[str, Any] | None = None,
    ) -> Scoreboard:
        fills = await self.fetch_fills(ticker)
        settlements = await self.fetch_settlements(ticker)
        sb = build_scoreboard(fills, settlements, shadow_metrics)
        # Override AI_LIVE with the bot's own ledger (authoritative, never ages out).
        if ai_live_metrics:
            sb.ai_live.wins = int(ai_live_metrics.get("wins", 0) or 0)
            sb.ai_live.losses = int(ai_live_metrics.get("losses", 0) or 0)
            sb.ai_live.pnl = float(ai_live_metrics.get("pnl", 0.0) or 0.0)
        # Override HUMAN_MANUAL with the operator's manually-entered trades (since the
        # live/historical API can't recover them).
        if human_metrics:
            sb.human_manual.wins = int(human_metrics.get("wins", 0) or 0)
            sb.human_manual.losses = int(human_metrics.get("losses", 0) or 0)
            sb.human_manual.pnl = float(human_metrics.get("pnl", 0.0) or 0.0)
        return sb
