"""Strongly-typed data models for the Quartermaster.

Everything here is a plain dataclass with ``slots=True`` so the state machine,
persistence layer, and tests share ONE schema. No dict-of-dicts, no implicit
typing.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional


class QuartermasterState(str, Enum):
    """Position/order lifecycle states."""

    EVALUATING = "EVALUATING"
    STALKING_DIP = "STALKING_DIP"
    SUBMITTING_ENTRY = "SUBMITTING_ENTRY"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    ACTIVE_MANAGED = "ACTIVE_MANAGED"
    BAILOUT_EXITING = "BAILOUT_EXITING"
    PROFIT_EXITING = "PROFIT_EXITING"
    SETTLED = "SETTLED"
    CANCELED = "CANCELED"
    REJECTED_SKIPPED = "REJECTED_SKIPPED"


#: Terminal states — a position/order in any of these is no longer managed.
TERMINAL_STATES: frozenset[QuartermasterState] = frozenset(
    {
        QuartermasterState.SETTLED,
        QuartermasterState.CANCELED,
        QuartermasterState.REJECTED_SKIPPED,
    }
)


class DecisionKind(str, Enum):
    """What the Quartermaster decided to do for a signal."""

    BYPASSED = "BYPASSED"
    PREFLIGHT_REJECTED = "PREFLIGHT_REJECTED"
    AI_VETOED = "AI_VETOED"
    ENTER_IMMEDIATELY = "ENTER_IMMEDIATELY"
    STALK_DIP = "STALK_DIP"
    ENTRY_PLACED = "ENTRY_PLACED"
    PARTIAL_FILL = "PARTIAL_FILL"
    FILLED = "FILLED"
    INVALIDATION_ABORT = "INVALIDATION_ABORT"
    STALK_TIMEOUT = "STALK_TIMEOUT"
    BAILOUT_EXIT = "BAILOUT_EXIT"
    PROFIT_EXIT = "PROFIT_EXIT"
    SETTLED = "SETTLED"


@dataclass(slots=True)
class SignalEvent:
    """An incoming King's prediction."""

    signal_id: str
    received_at_ms: int
    ticker: str
    side: str  # "yes" | "no"
    reference_price_cents: int
    raw_note: str = ""
    underlying_symbol: str = ""
    strike_price: Optional[float] = None
    contract_expires_at_ms: int = 0

    def __post_init__(self) -> None:
        self.signal_id = str(self.signal_id or "").strip()
        self.ticker = str(self.ticker or "").strip().upper()
        self.side = str(self.side or "").strip().lower()
        if self.side not in ("yes", "no"):
            raise ValueError(f"side must be 'yes' or 'no', got {self.side!r}")
        self.reference_price_cents = int(self.reference_price_cents)
        if not 1 <= self.reference_price_cents <= 99:
            raise ValueError(
                f"reference_price_cents must be 1..99, got {self.reference_price_cents}"
            )
        self.raw_note = str(self.raw_note or "")
        self.underlying_symbol = str(self.underlying_symbol or "").upper()
        self.contract_expires_at_ms = int(self.contract_expires_at_ms or 0)

    def seconds_to_expiry(self, now_ms: int) -> int:
        if self.contract_expires_at_ms <= 0:
            return 0
        return max(0, int((self.contract_expires_at_ms - now_ms) / 1000))

    def seconds_since_signal(self, now_ms: int) -> int:
        return max(0, int((now_ms - self.received_at_ms) / 1000))


@dataclass(slots=True)
class WalletQuartermasterConfig:
    """Per-wallet Quartermaster settings (independently toggleable)."""

    wallet_id: str
    enabled: bool = False
    dip_stalking_enabled: bool = False
    ai_validation_enabled: bool = False
    dead_money_bailout_enabled: bool = False
    early_profit_lock_enabled: bool = False
    max_slippage_cents: int = 3
    target_dip_discount_cents: int = 4
    stalk_timeout_sec: float = 45.0
    min_seconds_to_expiry_to_enter: int = 90
    invalidation_price_cents: int = 80
    bailout_bid_cents: int = 20
    bailout_min_hold_sec: float = 5.0
    early_take_profit_cents: int = 94
    max_contracts_per_signal: int = 100
    ai_timeout_ms: int = 1500
    ai_fail_open: bool = True

    def __post_init__(self) -> None:
        self.wallet_id = str(self.wallet_id or "").strip()
        self.max_slippage_cents = max(0, int(self.max_slippage_cents))
        self.target_dip_discount_cents = max(0, int(self.target_dip_discount_cents))
        self.stalk_timeout_sec = max(0.0, float(self.stalk_timeout_sec))
        self.min_seconds_to_expiry_to_enter = max(0, int(self.min_seconds_to_expiry_to_enter))
        self.invalidation_price_cents = max(1, min(99, int(self.invalidation_price_cents)))
        self.bailout_bid_cents = max(1, min(99, int(self.bailout_bid_cents)))
        self.bailout_min_hold_sec = max(0.0, float(self.bailout_min_hold_sec))
        self.early_take_profit_cents = max(1, min(99, int(self.early_take_profit_cents)))
        self.max_contracts_per_signal = max(1, int(self.max_contracts_per_signal))
        self.ai_timeout_ms = max(1, int(self.ai_timeout_ms))

    def target_buy_price_cents(self, current_ask_cents: int) -> int:
        """The dip target: ``current_ask - target_dip_discount_cents``, floored at 1."""
        return max(1, int(current_ask_cents) - int(self.target_dip_discount_cents))

    def target_buy_ceiling_cents(self, reference_price_cents: int) -> int:
        """Never enter above this ask: reference + allowed slippage."""
        return min(99, int(reference_price_cents) + int(self.max_slippage_cents))

    def to_dict(self) -> dict[str, Any]:
        return {
            "wallet_id": self.wallet_id,
            "enabled": self.enabled,
            "dip_stalking_enabled": self.dip_stalking_enabled,
            "ai_validation_enabled": self.ai_validation_enabled,
            "dead_money_bailout_enabled": self.dead_money_bailout_enabled,
            "early_profit_lock_enabled": self.early_profit_lock_enabled,
            "max_slippage_cents": self.max_slippage_cents,
            "target_dip_discount_cents": self.target_dip_discount_cents,
            "stalk_timeout_sec": self.stalk_timeout_sec,
            "min_seconds_to_expiry_to_enter": self.min_seconds_to_expiry_to_enter,
            "invalidation_price_cents": self.invalidation_price_cents,
            "bailout_bid_cents": self.bailout_bid_cents,
            "bailout_min_hold_sec": self.bailout_min_hold_sec,
            "early_take_profit_cents": self.early_take_profit_cents,
            "max_contracts_per_signal": self.max_contracts_per_signal,
            "ai_timeout_ms": self.ai_timeout_ms,
            "ai_fail_open": self.ai_fail_open,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WalletQuartermasterConfig":
        d = data if isinstance(data, dict) else {}
        return cls(
            wallet_id=str(d.get("wallet_id") or ""),
            enabled=bool(d.get("enabled", False)),
            dip_stalking_enabled=bool(d.get("dip_stalking_enabled", False)),
            ai_validation_enabled=bool(d.get("ai_validation_enabled", False)),
            dead_money_bailout_enabled=bool(d.get("dead_money_bailout_enabled", False)),
            early_profit_lock_enabled=bool(d.get("early_profit_lock_enabled", False)),
            max_slippage_cents=int(d.get("max_slippage_cents", 3)),
            target_dip_discount_cents=int(d.get("target_dip_discount_cents", 4)),
            stalk_timeout_sec=float(d.get("stalk_timeout_sec", 45.0)),
            min_seconds_to_expiry_to_enter=int(d.get("min_seconds_to_expiry_to_enter", 90)),
            invalidation_price_cents=int(d.get("invalidation_price_cents", 80)),
            bailout_bid_cents=int(d.get("bailout_bid_cents", 20)),
            bailout_min_hold_sec=float(d.get("bailout_min_hold_sec", 5.0)),
            early_take_profit_cents=int(d.get("early_take_profit_cents", 94)),
            max_contracts_per_signal=int(d.get("max_contracts_per_signal", 100)),
            ai_timeout_ms=int(d.get("ai_timeout_ms", 1500)),
            ai_fail_open=bool(d.get("ai_fail_open", True)),
        )


@dataclass(slots=True)
class OrderRecord:
    """One order the Quartermaster placed (for idempotency + reconciliation)."""

    order_id: str = ""
    client_order_id: str = ""
    signal_id: str = ""
    wallet_id: str = ""
    ticker: str = ""
    side: str = ""
    action: str = "buy"
    requested_qty: int = 0
    filled_qty: int = 0
    price_cents: int = 0
    status: str = ""
    created_at_ms: int = 0
    # Exit classification + entry basis so the Executive Pulse can report real
    # take-profit / stop-loss counts and a realized "net saved/locked" dollar
    # figure (exit - entry) * qty instead of hardcoded "n/a".
    reason_code: str = ""
    entry_price_cents: int = 0


@dataclass(slots=True)
class PositionRecord:
    """A tracked open position the Quartermaster supervises."""

    signal_id: str = ""
    wallet_id: str = ""
    ticker: str = ""
    side: str = ""
    state: QuartermasterState = QuartermasterState.EVALUATING
    requested_qty: int = 0
    filled_qty: int = 0
    avg_entry_cents: int = 0
    entry_client_order_id: str = ""
    entry_order_id: str = ""
    filled_at_ms: int = 0
    last_updated_ms: int = 0

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES


@dataclass(slots=True)
class AIValidationResult:
    """The parsed + validated DeepSeek verdict."""

    valid: bool = False
    confidence: float = 0.0
    suggested_max_cents: Optional[int] = None
    reason: str = ""
    source: str = ""
    raw: str = ""

    def __post_init__(self) -> None:
        try:
            self.confidence = max(0.0, min(1.0, float(self.confidence)))
        except (TypeError, ValueError):
            self.confidence = 0.0
        if self.suggested_max_cents is not None:
            self.suggested_max_cents = max(1, min(99, int(self.suggested_max_cents)))


@dataclass(slots=True)
class Decision:
    """The outcome of one Quartermaster decision step."""

    kind: DecisionKind
    wallet_id: str = ""
    signal_id: str = ""
    state: QuartermasterState = QuartermasterState.EVALUATING
    reason: str = ""
    qty: int = 0
    price_cents: int = 0
    order_id: str = ""
    client_order_id: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "wallet_id": self.wallet_id,
            "signal_id": self.signal_id,
            "state": self.state.value,
            "reason": self.reason,
            "qty": self.qty,
            "price_cents": self.price_cents,
            "order_id": self.order_id,
            "client_order_id": self.client_order_id,
        }


__all__ = [
    "AIValidationResult",
    "Decision",
    "DecisionKind",
    "OrderRecord",
    "PositionRecord",
    "QuartermasterState",
    "SignalEvent",
    "TERMINAL_STATES",
    "WalletQuartermasterConfig",
]



