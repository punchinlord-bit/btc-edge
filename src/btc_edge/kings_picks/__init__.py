"""KingsPicks: Discord whale-follow bridge with a Telegram on/off toggle.

When ``KINGS_PICKS_ACTIVE`` is set, the baseline 15m strategy stands aside and order
routing is diverted exclusively to the KingsPicks whale-follow engine.
"""

from btc_edge.kings_picks.audit import WhaleAlphaLogger
from btc_edge.kings_picks.executor import (
    KalshiExecutor,
    KingsRisk,
    baseline_allocation,
    contracts_from_usd,
    fetch_equity,
    kings_wager,
)
from btc_edge.kings_picks.grader import KingsPicksGrader
from btc_edge.kings_picks.links import (
    kalshi_buttons,
    kalshi_market_link,
    kalshi_terminal_link,
    royal_buttons,
    royal_whale_alert,
    signal_summary,
)
from btc_edge.kings_picks.signal_parser import KingsSignal, parse_kings_signal
from btc_edge.kings_picks.sound import play_sound
from btc_edge.kings_picks.state import (
    KINGS_PICKS_ACTIVE,
    KINGS_PREEMPTION,
    KingsPicksConfig,
    KingsPicksController,
    KingsPreemption,
    baseline_pct_bounds,
    get_kings_config,
    kings_picks_active,
    set_kings_config,
)

__all__ = [
    "KINGS_PICKS_ACTIVE",
    "KINGS_PREEMPTION",
    "KingsPicksController",
    "KingsPicksConfig",
    "KingsPreemption",
    "kings_picks_active",
    "baseline_pct_bounds",
    "get_kings_config",
    "set_kings_config",
    "KingsSignal",
    "parse_kings_signal",
    "WhaleAlphaLogger",
    "KingsPicksGrader",
    "play_sound",
    "KalshiExecutor",
    "KingsRisk",
    "baseline_allocation",
    "kings_wager",
    "contracts_from_usd",
    "fetch_equity",
    "kalshi_buttons",
    "kalshi_market_link",
    "kalshi_terminal_link",
    "royal_buttons",
    "royal_whale_alert",
    "signal_summary",
]
