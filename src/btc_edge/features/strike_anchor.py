"""Exact, immutable, auditable strike-anchor resolution for the 15m window.

WHY THIS EXISTS
---------------
The strike ("line to beat") was previously derived in ``trading_loop._sync_window``
as ``time_weighted_average(price_history, 60, now)`` evaluated at the moment the
**rollover was detected** — not at the window's true open ``t_0``. That has three
independent drift mechanisms:

1. **Straddling TWAP.** The 60s window is ``[now-60, now]``; when rollover is
   detected at ``t_0 + delta`` the average blends ``60-delta`` seconds of the OLD
   window with ``delta`` seconds of the NEW one. A fast move around the boundary
   shifts the anchor by ``(delta/60) * move``.
2. **Stale carryover.** ``ref = ... or spot``; when the feed gapped at ``t_0`` the
   assignment was skipped entirely, so the *previous* window's anchor kept being
   displayed as the current window's strike.
3. **Restart drift.** ``price_history`` is in-memory, so a mid-window restart
   recomputed the "open" from the restart instant instead of ``t_0``.

This module replaces that with a deterministic resolver that:

* binds strictly to ``t_0`` (exact tick, else last tick at/just-before ``t_0``),
* prefers the venue's own authoritative reference (``floor_strike``) when present,
* **locks** the value for the window (late/duplicate/replayed ticks cannot move it),
* persists the lock so a restart mid-window reuses it instead of recomputing,
* never returns another window's anchor, and
* returns provenance (``window_id``, ``anchor_ts``, ``source``, ``resolution_mode``)
  so every rendered chart is verifiable.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = os.getenv("STRIKE_ANCHOR_DB", "data/strike_anchor.db")

#: A tick within this many seconds of ``t_0`` counts as the exact open print.
EXACT_EPS_SEC = 0.5
#: How far *before* ``t_0`` we will accept a tick when the exact one is missing.
PRIOR_LOOKBACK_SEC = 5.0
#: How far *after* ``t_0`` we will accept the nearest tick (late/gap tolerance).
NEAREST_TOL_SEC = 3.0
#: A tick older than this relative to ``t_0`` is not a trustworthy open print.
STALE_AFTER_SEC = 30.0

__all__ = [
    "DEFAULT_DB_PATH",
    "EXACT_EPS_SEC",
    "NEAREST_TOL_SEC",
    "PRIOR_LOOKBACK_SEC",
    "STALE_AFTER_SEC",
    "AnchorSource",
    "ResolutionMode",
    "StrikeAnchor",
    "StrikeAnchorResolver",
    "StrikeAnchorStore",
    "price_at_t0",
    "window_id_for",
]


class AnchorSource(StrEnum):
    """Where the anchored price came from (ordered by trust, most trusted first)."""

    KALSHI_FLOOR = "kalshi_floor"   # venue's own BRTI-at-open reference
    EXACT_TICK = "exact_tick"       # a tick printed at t_0
    PRIOR_TICK = "prior_tick"       # last tick at/just-before t_0 (gap tolerance)
    NEAREST_TICK = "nearest_tick"   # a tick a few seconds after t_0
    SPOT_FALLBACK = "spot_fallback"  # live spot, no usable tick history


class ResolutionMode(StrEnum):
    """Whether the anchor may be used as the strike."""

    AUTHORITATIVE = "authoritative"  # venue reference — always usable
    LOCKED = "locked"                # resolved from ticks and frozen
    PENDING = "pending"              # not resolvable yet — do NOT use
    STALE = "stale"                  # only old data — do NOT use


def window_id_for(series: str, t0: float) -> str:
    """Stable, collision-free identity for one trading window."""
    return f"{str(series).upper()}:{int(round(float(t0)))}"


@dataclass(frozen=True, slots=True)
class StrikeAnchor:
    """Immutable, provenance-carrying strike anchor for exactly one window."""

    window_id: str
    t0: float
    anchor_price: float | None
    anchor_ts: float | None
    source: AnchorSource | None
    resolution_mode: ResolutionMode
    resolved_at: float
    tick_age_sec: float | None = None
    sample_count: int = 0
    is_locked: bool = False

    @property
    def usable(self) -> bool:
        """True only when the anchor may be shown/drawn as the strike."""
        return (
            self.anchor_price is not None
            and float(self.anchor_price) > 0
            and self.resolution_mode in (ResolutionMode.AUTHORITATIVE, ResolutionMode.LOCKED)
        )

    def as_payload(self) -> dict[str, Any]:
        """JSON-safe provenance block for the chart/terminal/engine telemetry."""
        return {
            "window_id": self.window_id,
            "anchor_price": self.anchor_price,
            "anchor_ts": self.anchor_ts,
            "t0": self.t0,
            "source": self.source.value if self.source else None,
            "resolution_mode": self.resolution_mode.value,
            "resolved_at": self.resolved_at,
            "tick_age_sec": self.tick_age_sec,
            "sample_count": self.sample_count,
            "locked": self.is_locked,
            "usable": self.usable,
        }


def _is_pos(value: Any) -> bool:
    """True for a finite, strictly-positive price (rejects None/0/NaN/inf/str junk)."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return False
    return f > 0.0 and f == f and f != float("inf")


def price_at_t0(
    ticks: Iterable[tuple[float, float]],
    t0: float,
    *,
    exact_eps: float = EXACT_EPS_SEC,
    prior_lookback: float = PRIOR_LOOKBACK_SEC,
    nearest_tol: float = NEAREST_TOL_SEC,
) -> tuple[float | None, float | None, AnchorSource | None, int, ResolutionMode]:
    """Pick the price printed at ``t0`` from raw ``(ts, price)`` ticks.

    Deterministic precedence — **exact print -> last tick at/just before ``t0`` ->
    nearest tick just after ``t0``**. It never averages across the boundary and
    never extrapolates from a distant tick, so the result is the *open print*
    rather than a blend of pre- and post-``t0`` prices.

    Returns ``(price, ts, source, sample_count, mode)``. ``mode`` is ``PENDING``/
    ``STALE`` (i.e. unusable as a strike) when no tick is close enough to ``t0``.
    """
    pts = sorted((float(ts), float(p)) for ts, p in ticks if _is_pos(p))
    if not pts:
        return None, None, None, 0, ResolutionMode.PENDING

    # 1) a print at t0 itself
    exact = [(ts, p) for ts, p in pts if abs(ts - t0) <= exact_eps]
    if exact:
        ts, p = min(exact, key=lambda x: abs(x[0] - t0))
        return p, ts, AnchorSource.EXACT_TICK, len(pts), ResolutionMode.LOCKED

    # 2) the last print at/just before t0 (clock skew + short gaps)
    prior = [(ts, p) for ts, p in pts if t0 - prior_lookback <= ts <= t0]
    if prior:
        ts, p = prior[-1]
        return p, ts, AnchorSource.PRIOR_TICK, len(pts), ResolutionMode.LOCKED

    # 3) the first print shortly after t0 (late tick / brief feed gap)
    after = [(ts, p) for ts, p in pts if t0 < ts <= t0 + nearest_tol]
    if after:
        ts, p = min(after, key=lambda x: x[0])
        return p, ts, AnchorSource.NEAREST_TICK, len(pts), ResolutionMode.LOCKED

    # 4) nothing near t0 -> unusable. Report the nearest print for diagnostics.
    ts, p = min(pts, key=lambda x: abs(x[0] - t0))
    source = AnchorSource.PRIOR_TICK if ts < t0 else AnchorSource.NEAREST_TICK
    mode = ResolutionMode.STALE if ts < t0 else ResolutionMode.PENDING
    return p, ts, source, len(pts), mode


class StrikeAnchorStore:
    """Durable store of resolved anchors; ``INSERT OR IGNORE`` makes rows immutable."""

    def __init__(self, path: str = DEFAULT_DB_PATH) -> None:
        parent = Path(path).parent
        if str(parent):
            parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS strike_anchors ("
            " window_id TEXT PRIMARY KEY, t0 REAL, anchor_price REAL, anchor_ts REAL,"
            " source TEXT, resolution_mode TEXT, resolved_at REAL, tick_age_sec REAL,"
            " sample_count INTEGER, locked INTEGER DEFAULT 0)"
        )
        self._conn.commit()

    def get(self, window_id: str) -> StrikeAnchor | None:
        row = self._conn.execute(
            "SELECT * FROM strike_anchors WHERE window_id=?", (str(window_id),)
        ).fetchone()
        if row is None:
            return None
        data = dict(row)
        src = data.get("source")
        mode = data.get("resolution_mode")
        return StrikeAnchor(
            window_id=str(data["window_id"]),
            t0=float(data["t0"]),
            anchor_price=data.get("anchor_price"),
            anchor_ts=data.get("anchor_ts"),
            source=AnchorSource(src) if src else None,
            resolution_mode=ResolutionMode(mode) if mode else ResolutionMode.PENDING,
            resolved_at=float(data.get("resolved_at") or 0.0),
            tick_age_sec=data.get("tick_age_sec"),
            sample_count=int(data.get("sample_count") or 0),
            is_locked=bool(data.get("locked")),
        )

    def put(self, anchor: StrikeAnchor) -> bool:
        """Persist ``anchor`` once. An existing window row is never overwritten."""
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO strike_anchors(window_id, t0, anchor_price, anchor_ts,"
            " source, resolution_mode, resolved_at, tick_age_sec, sample_count, locked)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                anchor.window_id,
                anchor.t0,
                anchor.anchor_price,
                anchor.anchor_ts,
                anchor.source.value if anchor.source else None,
                anchor.resolution_mode.value,
                anchor.resolved_at,
                anchor.tick_age_sec,
                anchor.sample_count,
                1 if anchor.is_locked else 0,
            ),
        )
        self._conn.commit()
        return bool(cur.rowcount)

    def count(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) FROM strike_anchors").fetchone()[0])

    def close(self) -> None:
        self._conn.close()


class StrikeAnchorResolver:
    """Resolve a window's strike anchor exactly once, then lock it forever.

    Precedence (most authoritative first):

    1. **existing lock** for this ``window_id`` (memory, then durable store) —
       makes restarts/duplicates/replays idempotent;
    2. **venue reference** ``kalshi_floor`` (BRTI at open, how the series settles);
    3. the tick printed **at ``t_0``**;
    4. the last tick at/just before ``t_0`` (clock skew / short gap);
    5. the first tick just after ``t_0`` (late tick);
    6. live ``spot`` if it is fresh;
    7. otherwise ``PENDING``/``STALE`` — explicitly **not** usable as a strike.

    Invariants: the returned ``window_id`` always equals the requested one (no
    cross-window carryover), and a locked window can never change value.
    """

    def __init__(
        self,
        *,
        store: StrikeAnchorStore | None = None,
        exact_eps: float = EXACT_EPS_SEC,
        prior_lookback: float = PRIOR_LOOKBACK_SEC,
        nearest_tol: float = NEAREST_TOL_SEC,
        stale_after: float = STALE_AFTER_SEC,
        now_fn: Any = None,
    ) -> None:
        self._store = store
        self.exact_eps = float(exact_eps)
        self.prior_lookback = float(prior_lookback)
        self.nearest_tol = float(nearest_tol)
        self.stale_after = float(stale_after)
        self._now = now_fn or time.time
        self._locks: dict[str, StrikeAnchor] = {}
        self.resolutions = 0
        self.lock_hits = 0

    def get(self, window_id: str) -> StrikeAnchor | None:
        """The locked anchor for ``window_id``, if any (memory, then durable store)."""
        wid = str(window_id)
        if wid in self._locks:
            return self._locks[wid]
        if self._store is not None:
            rec = self._store.get(wid)
            if rec is not None and rec.is_locked:
                self._locks[wid] = rec
                return rec
        return None

    def _lock(self, anchor: StrikeAnchor) -> StrikeAnchor:
        self._locks[anchor.window_id] = anchor
        if self._store is not None:
            self._store.put(anchor)
        return anchor

    def resolve(
        self,
        *,
        series: str = "KXBTC15M",
        t0: float,
        ticks: Iterable[tuple[float, float]] = (),
        kalshi_floor: Any = None,
        spot: Any = None,
        spot_ts: float | None = None,
        now: float | None = None,
    ) -> StrikeAnchor:
        """Resolve (or return the already-locked) anchor for the window opening at ``t0``."""
        now_ts = float(self._now() if now is None else now)
        wid = window_id_for(series, t0)

        # 1) already locked (memory or durable) -> idempotent, ignores late/dup ticks.
        existing = self.get(wid)
        if existing is not None:
            self.lock_hits += 1
            return existing
        self.resolutions += 1

        # 2) the venue's own reference at open — authoritative and immutable.
        if _is_pos(kalshi_floor):
            return self._lock(StrikeAnchor(
                window_id=wid, t0=float(t0), anchor_price=float(kalshi_floor),
                anchor_ts=float(t0), source=AnchorSource.KALSHI_FLOOR,
                resolution_mode=ResolutionMode.AUTHORITATIVE, resolved_at=now_ts,
                tick_age_sec=0.0, sample_count=0, is_locked=True,
            ))

        # 3-5) the actual print at t0 — never a boundary-straddling average.
        price, ts, source, samples, mode = price_at_t0(
            ticks, float(t0), exact_eps=self.exact_eps,
            prior_lookback=self.prior_lookback, nearest_tol=self.nearest_tol,
        )
        if price is not None and mode is ResolutionMode.LOCKED:
            return self._lock(StrikeAnchor(
                window_id=wid, t0=float(t0), anchor_price=float(price), anchor_ts=ts,
                source=source, resolution_mode=ResolutionMode.LOCKED, resolved_at=now_ts,
                tick_age_sec=round(float(t0) - float(ts if ts is not None else t0), 3),
                sample_count=samples, is_locked=True,
            ))

        # 6) fresh live spot as a last resort — meaningful ONLY close to t0, otherwise
        #    it is not an open print at all and must not be presented as the strike.
        near_open = abs(now_ts - float(t0)) <= self.stale_after
        if _is_pos(spot) and near_open and (
            spot_ts is None or (now_ts - float(spot_ts)) <= self.stale_after
        ):
            return self._lock(StrikeAnchor(
                window_id=wid, t0=float(t0), anchor_price=float(spot), anchor_ts=now_ts,
                source=AnchorSource.SPOT_FALLBACK, resolution_mode=ResolutionMode.LOCKED,
                resolved_at=now_ts, tick_age_sec=round(now_ts - float(t0), 3),
                sample_count=samples, is_locked=True,
            ))

        # 7) unusable — report why, but do NOT lock (a later tick may resolve it).
        return StrikeAnchor(
            window_id=wid, t0=float(t0), anchor_price=price, anchor_ts=ts, source=source,
            resolution_mode=mode, resolved_at=now_ts,
            tick_age_sec=(round(float(t0) - float(ts), 3) if ts is not None else None),
            sample_count=samples, is_locked=False,
        )

    def stats(self) -> dict[str, Any]:
        """Resolver telemetry (how often a lock was reused vs a fresh resolution)."""
        return {
            "locks": len(self._locks),
            "resolutions": self.resolutions,
            "lock_hits": self.lock_hits,
            "persisted": self._store.count() if self._store is not None else 0,
        }
