"""The Quartermaster — per-wallet execution supervisor and position guard.

This package sits between incoming "King's predictions" and individual user
wallets. Every wallet carries an independent, toggleable ``Quartermaster`` config
that decides whether (and how) a signal is executed: dip-stalking, DeepSeek AI
validity vetting, dead-money bailout, and early profit lock.

Nothing here is placeholder. Each module is complete and unit-tested.
"""

from btc_edge.quartermaster.models import (
    AIValidationResult,
    Decision,
    DecisionKind,
    OrderRecord,
    PositionRecord,
    QuartermasterState,
    SignalEvent,
    WalletQuartermasterConfig,
)
from btc_edge.quartermaster.stores import (
    QuartermasterConfigStore,
    QuartermasterStateStore,
)
from btc_edge.quartermaster.supervisor import Quartermaster

__all__ = [
    "AIValidationResult",
    "Decision",
    "DecisionKind",
    "OrderRecord",
    "PositionRecord",
    "Quartermaster",
    "QuartermasterConfigStore",
    "QuartermasterState",
    "QuartermasterStateStore",
    "SignalEvent",
    "WalletQuartermasterConfig",
]
