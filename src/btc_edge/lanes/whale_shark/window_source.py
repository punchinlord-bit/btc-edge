"""Paper-only live ``window_source`` for :class:`WhaleSharkRunner`.

Joins the open Kalshi ``KXBTC15M`` window snapshot with spot + whale features
into the exact ``window_row`` dict the default ``LateWindowConfluenceEdge`` (and
:meth:`WhaleSharkStrategyLoop.process_window`) expects.

DESIGN CONTRACT (read this before wiring a new feed):

* ``window_id`` is the **window-open timestamp** aligned to the 15m boundary —
  ``(int(now) // 900) * 900`` — matching ``clean_rows.window_id`` and
  ``knights_ledger_signals.window_id``. It is NOT ``int(now // 900)`` (that is a
  different, index-style convention used elsewhere).
* The produced ``window_row`` carries: ``window_id``, ``asset``, ``ts``,
  ``market_mid``, ``outcome``, ``whale_side``, ``whale_n``, ``ticker``, ``spot``,
  ``gross_edge_cents`` and ``conviction`` (the King's tier of the whale signal
  that set ``whale_side``, via the shared ``kings_picks.conviction`` parser, or
  ``None``). See :data:`WINDOW_ROW_KEYS`.

FAIL-CLOSED vs SOFT features:

* **Kalshi (HARD gate).** No market / empty book (no mid) / wrong-window /
  stale ``[open_time, close_time)`` => ``__call__`` returns ``None`` (abstain)
  with an explicit reason in ``status()``. The Kalshi market *is* the window —
  without it there is nothing to trade, so it must never be fabricated.
* **Spot (SOFT feature).** Included as ``spot`` (``float | None``). A missing
  spot is NOT a hard abstain here because the strategy loop's own stale-feed
  kill-switch (:meth:`WhaleSharkLiveFeeds.feeds_fresh`) is the authoritative
  spot gate and runs immediately before any order. Defense-in-depth, not
  double-gating.
* **Whale (SOFT feature).** ``whale_side`` + ``whale_n``. An empty / down whale
  feed yields ``whale_n == 0`` and the default edge abstains naturally (no
  confluence). ``whale_ok`` in ``status()`` distinguishes "feed down" (provider
  returned ``None``) from "no signal for this window" (``[]``).

``outcome`` is set to ``0`` (a pending placeholder) — the realized outcome is
unknown live and is only ever consumed by the offline backtest harness, never
by a live decision. ``gross_edge_cents`` defaults to ``0.0``, which cleanly
size-skips rather than inventing an edge; wire a real research-derived value if
the operator wants paper fills.

NOTHING here places an order or mutates shared state. It is pure, injectable
join + validation logic, so it is unit-testable without any network transport.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from btc_edge.kings_picks.conviction import parse_conviction
from btc_edge.lanes.whale_shark.config import KINGS_AUDIT_DB
from btc_edge.lanes.whale_shark.research.edges.base import normalize_side

logger = logging.getLogger(__name__)

#: 15-minute KXBTC15M window (seconds).
WINDOW_SECONDS = 900

#: Clock-skew tolerance when matching a market's ``open_time`` to ``window_id``
#: (seconds). Kalshi windows are aligned to the 15m boundary, but settlement
#: stamps can jitter by a few seconds across venues.
WINDOW_ALIGN_TOLERANCE_S = 5.0

#: Keys present in every successfully-joined window row.
WINDOW_ROW_KEYS: tuple[str, ...] = (
    "window_id",
    "asset",
    "ts",
    "market_mid",
    "outcome",
    "whale_side",
    "whale_n",
    "ticker",
    "spot",
    "gross_edge_cents",
    "conviction",
)


def window_open_ts(now: float, seconds: int = WINDOW_SECONDS) -> int:
    """The window-open timestamp containing ``now`` (aligned to ``seconds``)."""
    return (int(now) // int(seconds)) * int(seconds)


def _parse_ts(value: Any) -> float | None:
    """Parse a Kalshi ISO timestamp to epoch seconds (``None`` on failure)."""
    if not value:
        return None
    try:
        from datetime import datetime

        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def _to_probability(value: Any) -> float | None:
    """Normalize a market price to [0, 1] (accepts 0-1 or 0-100 cents)."""
    if value in (None, ""):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if 0.0 <= f <= 1.0:
        return f
    if 1.0 < f <= 100.0:
        return f / 100.0
    return None


def market_mid(market: dict[str, Any] | None) -> float | None:
    """Kalshi mid in [0, 1] from bid/ask (preferred) else last price.

    Reads ``*_dollars`` first (0..1), then the raw cent fields (``yes_bid`` /
    ``yes_ask`` / ``last_price``). Returns ``None`` when the book is empty.
    """
    if not isinstance(market, dict):
        return None
    bid = _to_probability(market.get("yes_bid_dollars") or market.get("yes_bid"))
    ask = _to_probability(market.get("yes_ask_dollars") or market.get("yes_ask"))
    if bid is not None and ask is not None:
        return (bid + ask) / 2.0
    return _to_probability(
        market.get("last_price_dollars") or market.get("last_price")
    )


def market_quotes(market: dict[str, Any] | None) -> tuple[float | None, float | None]:
    """The REAL YES ``(bid, ask)`` in [0, 1] (``None`` when a side is empty)."""
    if not isinstance(market, dict):
        return None, None
    return (
        _to_probability(market.get("yes_bid_dollars") or market.get("yes_bid")),
        _to_probability(market.get("yes_ask_dollars") or market.get("yes_ask")),
    )


@dataclass(slots=True)
class WindowSourceStatus:
    """Feed-status + last-abstain reason, safe to poll from a status endpoint."""

    ready: bool = False
    reason: str = ""
    window_id: int | None = None
    kalshi_ok: bool = False
    spot_ok: bool = False
    whale_ok: bool = False
    market_mid: float | None = None
    spot: float | None = None
    whale_n: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "reason": self.reason,
            "window_id": self.window_id,
            "kalshi_ok": self.kalshi_ok,
            "spot_ok": self.spot_ok,
            "whale_ok": self.whale_ok,
            "market_mid": self.market_mid,
            "spot": self.spot,
            "whale_n": self.whale_n,
        }


#: async (now) -> market dict | None
KalshiProvider = Callable[[float], Awaitable[dict[str, Any] | None]]
#: () -> float | None
SpotProvider = Callable[[], float | None]
#: (window_id) -> list[{"side","ts"}] | None
WhaleProvider = Callable[[int], list[dict[str, Any]] | None]


class WhaleSharkWindowSource:
    """Join Kalshi window + spot + whale features into a ``window_row`` (or abstain)."""

    def __init__(
        self,
        *,
        kalshi_provider: KalshiProvider | None = None,
        spot_provider: SpotProvider | None = None,
        whale_provider: WhaleProvider | None = None,
        asset: str = "BTC",
        gross_edge_cents: float = 0.0,
        now_fn: Callable[[], float] = time.time,
        window_seconds: int = WINDOW_SECONDS,
        align_tolerance_s: float = WINDOW_ALIGN_TOLERANCE_S,
    ) -> None:
        self.kalshi_provider = kalshi_provider
        self.spot_provider = spot_provider
        self.whale_provider = whale_provider
        self.asset = str(asset or "BTC").upper()
        self.gross_edge_cents = float(gross_edge_cents)
        self.now_fn = now_fn
        self.window_seconds = int(window_seconds)
        self.align_tolerance_s = float(align_tolerance_s)
        self._status = WindowSourceStatus()

    # -- status ---------------------------------------------------------------
    @property
    def last_reason(self) -> str:
        """The most recent abstain/ready reason (read by the runner)."""
        return self._status.reason

    def status(self) -> dict[str, Any]:
        """The feed-status snapshot for telemetry / the ADMIN card."""
        return self._status.to_dict()

    def _abstain(self, reason: str) -> None:
        self._status.ready = False
        self._status.reason = reason

    # -- join -----------------------------------------------------------------
    async def __call__(self, now: float | None = None) -> dict[str, Any] | None:
        now = float(now if now is not None else self.now_fn())
        window_id = window_open_ts(now, self.window_seconds)
        self._status = WindowSourceStatus(window_id=window_id)

        # 1) Kalshi window snapshot — HARD gate.
        market = await self._fetch_market(now)
        if market is None:
            self._abstain("kalshi_missing")
            return None
        ticker, _open_ts, _close_ts = self._validate_market(market, now, window_id)
        if ticker is None:
            return None  # _validate_market already set the reason
        mid = market_mid(market)
        if mid is None:
            self._abstain("kalshi_empty_book")
            return None
        self._status.kalshi_ok = True
        self._status.market_mid = mid

        # 2) Spot feature — SOFT.
        spot = self._fetch_spot()
        self._status.spot = spot
        self._status.spot_ok = spot is not None

        # 3) Whale feature — SOFT.
        whale_side, whale_n, whale_ok, conviction = self._fetch_whale(window_id)
        self._status.whale_n = whale_n
        self._status.whale_ok = whale_ok

        self._status.ready = True
        self._status.reason = "ready"
        yes_bid, yes_ask = market_quotes(market)
        return {
            "window_id": window_id,
            "asset": self.asset,
            "ts": now,
            "market_mid": mid,
            # Real top-of-book (YES terms) so paper fills price off the live book
            # instead of a synthetic mid +/- 1c quote.
            "yes_bid": yes_bid,
            "yes_ask": yes_ask,
            "outcome": 0,  # pending placeholder — consumed only by offline backtest
            "whale_side": whale_side,
            "whale_n": whale_n,
            "ticker": ticker,
            "spot": spot,
            "gross_edge_cents": self.gross_edge_cents,
            "conviction": conviction,
        }

    async def _fetch_market(self, now: float) -> dict[str, Any] | None:
        if self.kalshi_provider is None:
            return None
        try:
            return await self.kalshi_provider(now)
        except Exception as exc:  # noqa: BLE001 - transport failure must abstain, not raise
            logger.debug("whale_shark window_source: kalshi provider failed: %s", exc)
            return None

    def _validate_market(
        self, market: dict[str, Any], now: float, window_id: int
    ) -> tuple[str | None, float | None, float | None]:
        """Return ``(ticker, open_ts, close_ts)`` or abstain (ticker ``None``)."""
        ticker = str(market.get("ticker") or "").strip().upper() or None
        open_ts = _parse_ts(market.get("open_time"))
        close_ts = _parse_ts(market.get("close_time"))
        if ticker is None:
            self._abstain("kalshi_no_ticker")
            return None, None, None
        if open_ts is None or close_ts is None:
            self._abstain("kalshi_no_window_time")
            return None, open_ts, close_ts
        # Wrong window: the market's open boundary must align with ``window_id``.
        if abs(open_ts - float(window_id)) > self.align_tolerance_s:
            self._abstain("kalshi_window_mismatch")
            return None, open_ts, close_ts
        # Stale / future: now must fall inside the market's tradable window.
        if not (open_ts <= now < close_ts):
            self._abstain("kalshi_window_stale")
            return None, open_ts, close_ts
        return ticker, open_ts, close_ts

    def _fetch_spot(self) -> float | None:
        if self.spot_provider is None:
            return None
        try:
            value = self.spot_provider()
        except Exception as exc:  # noqa: BLE001
            logger.debug("whale_shark window_source: spot provider failed: %s", exc)
            return None
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def _fetch_whale(
        self, window_id: int
    ) -> tuple[str | None, int, bool, str | None]:
        """Return ``(whale_side, whale_n, whale_ok, conviction)`` for ``window_id``.

        ``conviction`` is taken from the SAME (latest sided) signal that sets
        ``whale_side`` so a tier can never be attached to the opposite call.
        """
        if self.whale_provider is None:
            return None, 0, False, None
        try:
            signals = self.whale_provider(window_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("whale_shark window_source: whale provider failed: %s", exc)
            return None, 0, False, None
        if signals is None:
            return None, 0, False, None  # feed unavailable
        ordered = sorted(signals, key=lambda s: float(s.get("ts") or 0.0))
        side: str | None = None
        conviction: str | None = None
        for sig in reversed(ordered):
            side = normalize_side(sig.get("side"))
            if side is not None:
                conviction = parse_conviction(sig.get("conviction"))
                break
        return side, len(ordered), True, conviction


__all__ = [
    "KINGS_OPTIONAL_COLUMNS",
    "KINGS_REQUIRED_COLUMNS",
    "KalshiProvider",
    "SpotProvider",
    "WhaleProvider",
    "WINDOW_ROW_KEYS",
    "WINDOW_SECONDS",
    "WhaleSharkWindowSource",
    "WindowSourceStatus",
    "build_window_source",
    "live_whale_provider",
    "market_mid",
    "is_whale_entry_row",
    "read_kings_signals",
    "window_open_ts",
]


#: ``kings_signals`` columns the whale feature cannot work without.
KINGS_REQUIRED_COLUMNS: tuple[str, ...] = ("ts", "asset", "contract_type", "side")
#: Optional columns, selected only when present (``conviction`` is a later
#: migration; ``raw_text`` is the flattened Discord message body; ``outcome`` /
#: ``error`` classify the row so non-entry rows can be filtered).
KINGS_OPTIONAL_COLUMNS: tuple[str, ...] = ("conviction", "raw_text", "outcome", "error")
#: ``kings_signals`` outcomes that are NOT whale entry directions: the bridge's
#: pre-parse ``claimed`` placeholder, ``unparseable`` chat, ``exit`` instructions
#: and ``shadow`` watch-only rows.
KINGS_NON_ENTRY_OUTCOMES: frozenset[str] = frozenset(
    {"claimed", "unparseable", "exit", "shadow"}
)


def is_whale_entry_row(row: dict[str, Any]) -> bool:
    """True only for a directional whale ENTRY row.

    Rejects non-entry outcomes, the legacy unparseable rows (written before the
    Wave 2 fix as ``outcome='skipped'`` + ``error='unparseable'`` with a defaulted
    ``side='yes'``) and any row without a recognisable side. A legacy DB without
    ``outcome`` / ``error`` columns simply has those keys absent (NULL) and is
    judged on ``side`` alone.
    """
    outcome = str(row.get("outcome") or "").strip().lower()
    if outcome in KINGS_NON_ENTRY_OUTCOMES:
        return False
    if str(row.get("error") or "").strip().lower() == "unparseable":
        return False
    return normalize_side(row.get("side")) is not None


def read_kings_signals(
    db_path: str | Path = KINGS_AUDIT_DB, limit: int = 500
) -> list[dict[str, Any]] | None:
    """Newest-first ``kings_signals`` rows, opened STRICTLY read-only.

    The schema is checked with ``PRAGMA table_info`` first and only columns
    that exist are selected, so an unmigrated DB (no ``conviction`` column)
    reads cleanly instead of raising ``no such column``. Never migrates or
    writes. Returns ``None`` when the store is missing/unreadable or lacks a
    required column (feed down).
    """
    try:
        uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        logger.debug("whale_shark window_source: audit DB open failed: %s", exc)
        return None
    try:
        present = {str(r[1]) for r in conn.execute("PRAGMA table_info(kings_signals)")}
        if not set(KINGS_REQUIRED_COLUMNS) <= present:
            logger.debug("whale_shark window_source: kings_signals missing required columns")
            return None
        # Column names come only from the fixed whitelists above (no user input).
        cols = [c for c in (*KINGS_REQUIRED_COLUMNS, *KINGS_OPTIONAL_COLUMNS) if c in present]
        rows = conn.execute(
            f"SELECT {', '.join(cols)} FROM kings_signals ORDER BY rowid DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(zip(cols, r)) for r in rows]
    except sqlite3.Error as exc:
        logger.debug("whale_shark window_source: whale audit read failed: %s", exc)
        return None
    finally:
        conn.close()


def live_whale_provider(
    asset: str = "BTC", db_path: str | Path = KINGS_AUDIT_DB
) -> WhaleProvider:
    """Whale-feature provider backed by the live whale audit log (``kings_signals``).

    Maps each audit row's signal timestamp to its 15m window (``window_open_ts``)
    and returns the BTC 15m signals for ``window_id``. Returns ``[]`` when there
    are none and ``None`` only when the audit store is unreachable, so the
    window source can distinguish "no confluence" from "feed down". Reads via
    :func:`read_kings_signals` (read-only, schema-checked): the lane never opens
    the audit log writable and never triggers its migrations.
    """
    target_asset = str(asset or "BTC").upper()

    def _provider(window_id: int) -> list[dict[str, Any]] | None:
        rows = read_kings_signals(db_path, limit=500)
        if rows is None:
            return None
        out: list[dict[str, Any]] = []
        for row in rows:
            if str(row.get("asset") or "").upper() != target_asset:
                continue
            ctype = str(row.get("contract_type") or "").strip()
            if ctype and ctype != "15m":
                continue
            ts = float(row.get("ts") or 0.0)
            if ts <= 0.0:
                continue
            if window_open_ts(ts) != int(window_id):
                continue
            if not is_whale_entry_row(row):
                continue
            side = normalize_side(row.get("side"))
            if side is not None:
                # Prefer the audit ``conviction`` column; fall back to the
                # flattened bridge ``raw_text`` via the STRICT parser (explicit
                # ``Conviction: GOLD`` framing only — "SOL/GOLD" is not a tier).
                conviction = parse_conviction(row.get("conviction")) or parse_conviction(
                    row.get("raw_text")
                )
                out.append({"side": side, "ts": ts, "conviction": conviction})
        return out

    return _provider


def build_window_source(
    *,
    kalshi_client: Any = None,
    spot_source: SpotProvider | None = None,
    whale_source: WhaleProvider | None = None,
    asset: str = "BTC",
    series_ticker: str = "KXBTC15M",
    gross_edge_cents: float = 0.0,
) -> WhaleSharkWindowSource:
    """Build a paper-only live window source wired to real (read-only) feeds.

    ``kalshi_client`` is a :class:`~btc_edge.connectors.kalshi_client.KalshiClient`
    (or any object with ``get_series_markets``). ``spot_source`` is a zero-arg
    callable returning the BTC spot anchor (Coinbase/Kraken). ``whale_source``
    defaults to :func:`live_whale_provider` reading the whale audit log. All
    providers are read-only and injectable for tests.
    """

    async def _kalshi_provider(now: float) -> dict[str, Any] | None:
        if kalshi_client is None:
            return None
        from btc_edge.connectors.kalshi_client import resolve_btc_15m_market

        markets = await kalshi_client.get_series_markets(series_ticker)
        return resolve_btc_15m_market(markets, now_ts=now)

    return WhaleSharkWindowSource(
        kalshi_provider=_kalshi_provider,
        spot_provider=spot_source,
        whale_provider=whale_source if whale_source is not None else live_whale_provider(asset),
        asset=asset,
        gross_edge_cents=gross_edge_cents,
    )

