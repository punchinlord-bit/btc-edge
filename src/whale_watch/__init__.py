"""Whale Watch: Kalshi 15-minute BTC whale-intelligence engine.

Discovers high-PnL traders on the Kalshi social leaderboard and KXBTC15M
comment threads, resolves their outbound OSINT links (Discord / Telegram /
Twitter / signal subscriptions), persists everything to a SQLite (WAL) store,
and exposes a shadow arbiter that computes a PnL-weighted whale conviction bias
per active contract with a 3-way OFF / SHADOW / ACTIVE toggle and an automatic
kill-switch that zeroes out whales on a cold streak.
"""

from __future__ import annotations

from whale_watch.arbiter_sync import (
    CONSECUTIVE_LOSS_QUARANTINE,
    NET_EDGE_WINDOW,
    ArbiterMode,
    WhaleArbiter,
    WhaleBias,
    parse_arbiter_mode,
    shadow_pnl,
    weighted_bias,
    whale_weight,
)
from whale_watch.auto_executor import (
    AutoExecConfig,
    AutoExecutor,
    AutoOrder,
    ExecutionReceipt,
    compute_edge,
    load_auto_exec_config,
)
from whale_watch.database import (
    CommentRecord,
    SettlementRecord,
    SignalRecord,
    WhaleRecord,
    WhaleWatchDatabase,
    compute_reputation_score,
    normalize_win_rate,
)
from whale_watch.link_resolver import (
    KNOWN_HIGH_CONVICTION_GROUPS,
    ResolvedLinks,
    classify_direction,
    classify_membership_seller,
    match_high_conviction,
    normalize_side,
    resolve_links,
)
from whale_watch.signal_listener import SignalListener
from whale_watch.telegram_notifier import TelegramNotifier, format_execution_alert
from whale_watch.ticker_resolver import (
    MarketTarget,
    resolve_kalshi_market,
    resolve_kalshi_market_async,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    # database
    "WhaleWatchDatabase",
    "WhaleRecord",
    "CommentRecord",
    "SignalRecord",
    "SettlementRecord",
    "compute_reputation_score",
    "normalize_win_rate",
    # link resolver
    "resolve_links",
    "ResolvedLinks",
    "KNOWN_HIGH_CONVICTION_GROUPS",
    "match_high_conviction",
    "classify_membership_seller",
    "classify_direction",
    "normalize_side",
    # arbiter
    "WhaleArbiter",
    "WhaleBias",
    "ArbiterMode",
    "parse_arbiter_mode",
    "whale_weight",
    "weighted_bias",
    "shadow_pnl",
    "CONSECUTIVE_LOSS_QUARANTINE",
    "NET_EDGE_WINDOW",
    # ticker resolver
    "MarketTarget",
    "resolve_kalshi_market",
    "resolve_kalshi_market_async",
    # auto executor
    "AutoExecutor",
    "AutoOrder",
    "ExecutionReceipt",
    "AutoExecConfig",
    "load_auto_exec_config",
    "compute_edge",
    # signal listener
    "SignalListener",
    # telegram notifier
    "TelegramNotifier",
    "format_execution_alert",
]
