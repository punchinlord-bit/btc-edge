"""Deterministic OHLC(V) candle aggregation from genuine observations.

Rules (Section 21 of the terminal spec):

* Each observation is assigned to the bucket ``floor(event_ts / interval)``.
* Open  = the observation with the EARLIEST event time in the bucket.
* High  = the highest observed price; Low = the lowest observed price.
* Close = the observation with the LATEST event time in the bucket.
* Volume = sum of reported trade sizes, or ``None`` when the source reports no
  size (a benchmark index has no volume — we never invent one).

Duplicates are dropped by :meth:`Observation.dedup_key`. Out-of-order and
late events are applied to their own bucket (open/close are decided by event
time, not arrival order). Events older than the retained history are counted
and dropped rather than silently re-creating ancient buckets.

Missing periods are never filled: a bucket exists only if at least one real
observation landed in it. :meth:`CandleSeries.gaps` reports the empty spans so
the UI can show them as gaps.
"""

from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from btc_edge.dead_reckoning.models import Observation, dec_str

#: Supported candle intervals in seconds (5s, 15s, 30s, 1m, 5m, 15m).
INTERVALS: tuple[int, ...] = (5, 15, 30, 60, 300, 900)


@dataclass(slots=True)
class _Bucket:
    start_s: int
    open: Decimal
    open_ts: int
    high: Decimal
    low: Decimal
    close: Decimal
    close_ts: int
    volume: Decimal | None
    count: int
    updated_seq: int
    partial: bool = False  # first live bucket after joining mid-interval
    backfill_only: bool = False  # built entirely from backfilled history

    def to_json(self) -> dict[str, Any]:
        return {
            "time": self.start_s,
            "open": dec_str(self.open),
            "high": dec_str(self.high),
            "low": dec_str(self.low),
            "close": dec_str(self.close),
            "volume": dec_str(self.volume),
            "count": self.count,
            "partial": self.partial,
            "seq": self.updated_seq,
        }


class CandleSeries:
    """Candles for one (source, instrument, interval)."""

    def __init__(self, source: str, instrument: str, interval_s: int, max_candles: int = 1500) -> None:
        if interval_s <= 0:
            raise ValueError("interval must be positive")
        self.source = source
        self.instrument = instrument
        self.interval_s = interval_s
        self.max_candles = max_candles
        self._buckets: dict[int, _Bucket] = {}
        self._order: deque[int] = deque()  # sorted bucket starts
        self.dropped_late = 0
        self._oldest_allowed: int | None = None

    # -- ingest -----------------------------------------------------------
    def bucket_start(self, event_ts_ms: int) -> int:
        return (event_ts_ms // 1000 // self.interval_s) * self.interval_s

    def ingest(self, obs: Observation, seq: int, *, partial_if_new: bool = False) -> bool:
        """Apply one (already de-duplicated) observation. Returns True if applied."""
        start = self.bucket_start(obs.event_ts_ms)
        if self._oldest_allowed is not None and start < self._oldest_allowed:
            self.dropped_late += 1
            return False
        b = self._buckets.get(start)
        size = obs.size
        if b is None:
            b = _Bucket(
                start_s=start,
                open=obs.price,
                open_ts=obs.event_ts_ms,
                high=obs.price,
                low=obs.price,
                close=obs.price,
                close_ts=obs.event_ts_ms,
                volume=size,
                count=1,
                updated_seq=seq,
                partial=partial_if_new,
                backfill_only=obs.quality == "backfill",
            )
            self._insert(start, b)
            return True
        if obs.event_ts_ms < b.open_ts:
            b.open, b.open_ts = obs.price, obs.event_ts_ms
        if obs.event_ts_ms >= b.close_ts:
            b.close, b.close_ts = obs.price, obs.event_ts_ms
        if obs.price > b.high:
            b.high = obs.price
        if obs.price < b.low:
            b.low = obs.price
        if size is not None:
            b.volume = size if b.volume is None else b.volume + size
        if obs.quality != "backfill":
            b.backfill_only = False
        b.count += 1
        b.updated_seq = seq
        return True

    def seed_complete(
        self, start_s: int, o: Decimal, h: Decimal, low: Decimal, c: Decimal, volume: Decimal | None, seq: int
    ) -> bool:
        """Insert a complete historical candle from an official OHLC endpoint.

        Only fills a bucket that holds no live observations yet; a live bucket is
        never overwritten by a REST snapshot (that would mix two constructions).
        """
        if start_s % self.interval_s:
            return False
        if start_s in self._buckets:
            return False
        if not (low <= o <= h and low <= c <= h):
            return False  # malformed candle — reject, never repair
        b = _Bucket(
            start_s,
            o,
            start_s * 1000,
            h,
            low,
            c,
            start_s * 1000 + self.interval_s * 1000 - 1,
            volume,
            0,
            seq,
            backfill_only=True,
        )
        self._insert(start_s, b)
        return True

    def _insert(self, start: int, b: _Bucket) -> None:
        self._buckets[start] = b
        if not self._order or start > self._order[-1]:
            self._order.append(start)
        else:
            # out-of-order bucket creation (late event / backfill): keep sorted
            items = sorted(self._order)
            import bisect

            bisect.insort(items, start)
            self._order = deque(items)
        while len(self._order) > self.max_candles:
            old = self._order.popleft()
            self._buckets.pop(old, None)
            self._oldest_allowed = self._order[0] if self._order else None

    # -- read ---------------------------------------------------------------
    def __len__(self) -> int:
        return len(self._order)

    def get(self, start_s: int) -> _Bucket | None:
        return self._buckets.get(start_s)

    def candles(
        self, since_s: int | None = None, until_s: int | None = None, updated_after_seq: int | None = None
    ) -> list[dict[str, Any]]:
        out = []
        for start in self._order:
            if since_s is not None and start < since_s:
                continue
            if until_s is not None and start > until_s:
                break
            b = self._buckets[start]
            if updated_after_seq is not None and b.updated_seq <= updated_after_seq:
                continue
            out.append(b.to_json())
        return out

    def gaps(self, since_s: int | None = None) -> list[list[int]]:
        """Empty spans ``[first_missing_start, last_missing_start]`` between candles."""
        out: list[list[int]] = []
        prev: int | None = None
        for start in self._order:
            if since_s is not None and start < since_s:
                prev = start
                continue
            if prev is not None and start - prev > self.interval_s:
                out.append([prev + self.interval_s, start - self.interval_s])
            prev = start
        return out

    def has_volume(self) -> bool:
        return any(self._buckets[s].volume is not None for s in self._order)


class CandleBook:
    """All candle series for all sources, with global de-duplication.

    ``ingest`` returns False for duplicates; every applied observation bumps a
    monotonically increasing sequence so streaming clients can ask for "every
    candle updated after seq N" instead of re-sending whole histories.
    """

    def __init__(
        self, intervals: Iterable[int] = INTERVALS, max_candles: int = 1500, dedup_capacity: int = 200_000
    ) -> None:
        self.intervals = tuple(intervals)
        self.max_candles = max_candles
        self._series: dict[tuple[str, str, int], CandleSeries] = {}
        self._seen: OrderedDict[tuple[Any, ...], None] = OrderedDict()
        self._dedup_capacity = dedup_capacity
        self._live_started: dict[tuple[str, str, int], int] = {}
        self.seq = 0
        self.duplicates = 0
        self.rejected = 0

    def series(self, source: str, instrument: str, interval_s: int) -> CandleSeries:
        key = (source, instrument, interval_s)
        s = self._series.get(key)
        if s is None:
            s = CandleSeries(source, instrument, interval_s, self.max_candles)
            self._series[key] = s
        return s

    def has(self, source: str, instrument: str, interval_s: int) -> bool:
        return (source, instrument, interval_s) in self._series

    def ingest(self, obs: Observation) -> bool:
        key = obs.dedup_key()
        if key in self._seen:
            self.duplicates += 1
            return False
        self._seen[key] = None
        if len(self._seen) > self._dedup_capacity:
            self._seen.popitem(last=False)
        self.seq += 1
        applied = False
        for iv in self.intervals:
            s = self.series(obs.source, obs.instrument, iv)
            skey = (obs.source, obs.instrument, iv)
            partial = False
            if obs.quality != "backfill" and skey not in self._live_started:
                # The first LIVE bucket for this series started before we joined,
                # unless an earlier backfill already populated it.
                start = s.bucket_start(obs.event_ts_ms)
                self._live_started[skey] = start
                existing = s.get(start)
                partial = existing is None and (obs.event_ts_ms // 1000) > start
            applied = s.ingest(obs, self.seq, partial_if_new=partial) or applied
        if not applied:
            self.rejected += 1
        return applied

    def seed_complete(
        self, source: str, instrument: str, interval_s: int, rows: Iterable[dict[str, Any]]
    ) -> int:
        """Seed complete historical candles (e.g. Coinbase REST OHLCV)."""
        s = self.series(source, instrument, interval_s)
        n = 0
        for r in rows:
            self.seq += 1
            if s.seed_complete(
                int(r["time"]), r["open"], r["high"], r["low"], r["close"], r.get("volume"), self.seq
            ):
                n += 1
        return n
