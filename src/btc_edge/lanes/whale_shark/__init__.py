"""Whale Shark — an ISOLATED, experimental Kalshi 15m BTC model lane.

Hard isolation contract: this package imports NOTHING from ``shark_bot``,
``whale_bot``, ``1h_sniper``, the tenant vault (``kings_picks.tenants``),
``shark_controls``, the per-operator ``*_wallet`` modules, or the shared
``execution.router``. It owns its own config, ledger, guards and execution
adapter. The only cross-module imports are PURE, stateless helpers
(``execution_guards.exact_taker_fee_cents`` / ``DailyDrawdownGuard`` class) and
the shared ``KalshiClient`` transport, which is bound as an instance (never a
shared singleton) and only reachable when the lane is LIVE and not in paper mode.
"""

from __future__ import annotations

from btc_edge.lanes.whale_shark.config import WhaleSharkConfig, load_config
from btc_edge.lanes.whale_shark.execution_adapter import (
    LiveExecutionBlocked,
    WhaleSharkExecutionAdapter,
    WhaleSharkOrder,
)
from btc_edge.lanes.whale_shark.guards import WhaleSharkGuards
from btc_edge.lanes.whale_shark.labels import badge, wrap
from btc_edge.lanes.whale_shark.lane_status import LaneStatus
from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger
from btc_edge.lanes.whale_shark.sizing import (
    SIZE_OK,
    SKIP_SIZE_OR_FEE_FLOOR,
    SizingResult,
    size_position,
)

__all__ = [
    "SIZE_OK",
    "SKIP_SIZE_OR_FEE_FLOOR",
    "LaneStatus",
    "LiveExecutionBlocked",
    "SizingResult",
    "WhaleSharkConfig",
    "WhaleSharkExecutionAdapter",
    "WhaleSharkGuards",
    "WhaleSharkLedger",
    "WhaleSharkOrder",
    "badge",
    "load_config",
    "size_position",
    "wrap",
]
