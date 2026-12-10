"""Normalized market observations and decimal-safe helpers.

Every number that reaches the terminal is attributable: an :class:`Observation`
records the source, instrument, the source's own event timestamp, our local
receipt timestamp, an optional sequence/trade id, the price as an exact
``Decimal`` and (only when the source reports one) the traded size.

All timestamps are integer milliseconds since the Unix epoch (UTC).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Any

#: Canonical source identifiers. They are shown verbatim in the UI so a value is
#: never ambiguous about where it came from.
SOURCE_BRTI = "BRTI"  # CF Benchmarks Bitcoin Real-Time Index via Kalshi passthrough
SOURCE_COINBASE = "COINBASE"  # Coinbase Exchange BTC-USD public feed
SOURCE_KALSHI = "KALSHI"  # Kalshi contract quotes (dollars per contract, 0..1)

QUALITY_LIVE = "live"
QUALITY_BACKFILL = "backfill"
QUALITY_LATE = "late"

CENT = Decimal("0.01")


def now_ms() -> int:
    return int(time.time() * 1000)


def to_decimal(value: Any) -> Decimal | None:
    """Parse a price/size into an exact Decimal; ``None`` for anything invalid.

    Floats are routed through ``str`` so ``0.1`` stays ``0.1``. Non-finite values
    (NaN/Infinity) are rejected — they are never valid market data.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        d = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            d = Decimal(text)
        except (InvalidOperation, ValueError):
            return None
    if not d.is_finite():
        return None
    return d


def dec_str(value: Decimal | None, places: int | None = None) -> str | None:
    """Serialize a Decimal for JSON as a string (never a lossy float)."""
    if value is None:
        return None
    if places is not None:
        value = value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)
    return format(value, "f")


def parse_iso_ms(value: Any) -> int | None:
    """Parse an ISO-8601 timestamp (``Z`` or offset) to epoch milliseconds."""
    if not value:
        return None
    try:
        text = str(value).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp() * 1000)


def iso_from_ms(ms: int | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class Observation:
    """One genuine price observation from one identified source."""

    source: str
    instrument: str
    event_ts_ms: int
    receipt_ts_ms: int
    price: Decimal
    size: Decimal | None = None
    seq: int | None = None
    trade_id: str | None = None
    quality: str = QUALITY_LIVE
    contract_ticker: str | None = None

    def dedup_key(self) -> tuple[Any, ...]:
        """Identity used to drop duplicate deliveries of the same observation.

        Prefers an exchange trade id, then a sequence number, then the
        (event time, price) pair — the latter is how a 1 Hz index tick is
        uniquely identified (the CF frame carries no id).
        """
        if self.trade_id is not None:
            return (self.source, self.instrument, "t", self.trade_id)
        if self.seq is not None:
            return (self.source, self.instrument, "s", self.seq)
        return (self.source, self.instrument, "e", self.event_ts_ms, self.price)


def validate_btc_price(price: Decimal | None) -> bool:
    """Sanity bound for a BTC-USD print. Rejects zero/negative/absurd values.

    The bound is deliberately wide (it is a corruption check, not a filter on
    market moves): anything at or below $100 or above $100,000,000 is treated as
    a malformed message.
    """
    return price is not None and Decimal("100") < price < Decimal("100000000")


def validate_contract_price(price: Decimal | None) -> bool:
    """Kalshi binary contract prices are dollars in [0, 1]."""
    return price is not None and Decimal("0") <= price <= Decimal("1")


@dataclass(slots=True)
class ReferenceValue:
    """A latest value from a feed, carried with both timestamps."""

    source: str
    value: Decimal
    event_ts_ms: int
    receipt_ts_ms: int
    extra: dict[str, Any] = field(default_factory=dict)

    def to_json(self, now: int | None = None) -> dict[str, Any]:
        now = now if now is not None else now_ms()
        return {
            "source": self.source,
            "value": dec_str(self.value),
            "eventTs": self.event_ts_ms,
            "receiptTs": self.receipt_ts_ms,
            "ageMs": max(0, now - self.receipt_ts_ms),
            "transitMs": self.receipt_ts_ms - self.event_ts_ms,
            **self.extra,
        }
