"""Per-feed connection health with honest state reporting.

States: LIVE, DELAYED, STALE, RECONNECTING, UNAVAILABLE, CLOSED, DEMO.

A feed is LIVE only while it is connected AND its last valid observation is
younger than ``delayed_after_s``. Thresholds are set per feed from its expected
update cadence (BRTI ≈ 1 Hz, Coinbase heartbeat ≈ 1 Hz, Kalshi REST poll ≈ 1 s).
A disconnected or stale feed can never report LIVE.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from btc_edge.dead_reckoning.models import now_ms

LIVE = "LIVE"
DELAYED = "DELAYED"
STALE = "STALE"
RECONNECTING = "RECONNECTING"
UNAVAILABLE = "UNAVAILABLE"
CLOSED = "CLOSED"
DEMO = "DEMO"

CONN_IDLE = "idle"
CONN_CONNECTING = "connecting"
CONN_CONNECTED = "connected"
CONN_RECONNECTING = "reconnecting"
CONN_UNAVAILABLE = "unavailable"


@dataclass(slots=True)
class FeedHealth:
    name: str
    label: str
    delayed_after_s: float
    stale_after_s: float
    connection: str = CONN_IDLE
    last_valid_receipt_ms: int | None = None
    last_valid_event_ms: int | None = None
    last_message_ms: int | None = None
    reconnect_attempts: int = 0
    last_error: str | None = None
    unavailable_reason: str | None = None
    demo: bool = False
    messages: int = 0
    rejected: int = 0
    transit_samples: list[int] = field(default_factory=list)

    def mark_connecting(self, reconnect: bool = False) -> None:
        self.connection = CONN_RECONNECTING if reconnect else CONN_CONNECTING
        if reconnect:
            self.reconnect_attempts += 1

    def mark_connected(self) -> None:
        self.connection = CONN_CONNECTED
        self.unavailable_reason = None
        self.last_error = None

    def mark_error(self, error: str) -> None:
        self.last_error = error[:300]
        if self.connection != CONN_UNAVAILABLE:
            self.connection = CONN_RECONNECTING

    def mark_unavailable(self, reason: str) -> None:
        self.connection = CONN_UNAVAILABLE
        self.unavailable_reason = reason[:300]

    def mark_message(self, receipt_ms: int | None = None) -> None:
        self.last_message_ms = receipt_ms if receipt_ms is not None else now_ms()
        self.messages += 1

    def mark_valid(self, event_ms: int, receipt_ms: int) -> None:
        self.last_valid_event_ms = event_ms
        self.last_valid_receipt_ms = receipt_ms
        self.reconnect_attempts = 0
        self.transit_samples.append(receipt_ms - event_ms)
        if len(self.transit_samples) > 600:
            del self.transit_samples[: len(self.transit_samples) - 600]

    def state(self, now: int | None = None) -> str:
        if self.demo:
            return DEMO
        if self.connection == CONN_UNAVAILABLE:
            return UNAVAILABLE
        now = now if now is not None else now_ms()
        if self.connection == CONN_IDLE:
            return UNAVAILABLE  # not started
        if self.connection in (CONN_RECONNECTING, CONN_CONNECTING):
            return RECONNECTING
        if self.last_valid_receipt_ms is None:
            return STALE
        age_s = (now - self.last_valid_receipt_ms) / 1000.0
        if age_s <= self.delayed_after_s:
            return LIVE
        if age_s <= self.stale_after_s:
            return DELAYED
        return STALE

    def median_transit_ms(self) -> int | None:
        if not self.transit_samples:
            return None
        s = sorted(self.transit_samples[-120:])
        return s[len(s) // 2]

    def to_json(self, now: int | None = None) -> dict[str, Any]:
        now = now if now is not None else now_ms()
        age = None if self.last_valid_receipt_ms is None else max(0, now - self.last_valid_receipt_ms)
        return {
            "name": self.name,
            "label": self.label,
            "state": self.state(now),
            "connection": self.connection,
            "lastValidReceiptTs": self.last_valid_receipt_ms,
            "lastValidEventTs": self.last_valid_event_ms,
            "ageMs": age,
            "delayedAfterMs": int(self.delayed_after_s * 1000),
            "staleAfterMs": int(self.stale_after_s * 1000),
            "reconnectAttempts": self.reconnect_attempts,
            "lastError": self.last_error,
            "unavailableReason": self.unavailable_reason,
            "medianTransitMs": self.median_transit_ms(),
            "messages": self.messages,
            "rejected": self.rejected,
        }
