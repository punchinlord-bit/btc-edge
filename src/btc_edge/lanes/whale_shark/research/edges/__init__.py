"""Whale Shark research edges (offline backtest only)."""

from btc_edge.lanes.whale_shark.research.edges.base import (
    EdgeAvailability,
    EdgeSignal,
    normalize_side,
)
from btc_edge.lanes.whale_shark.research.edges.edge1_leadlag import LeadLagEdge
from btc_edge.lanes.whale_shark.research.edges.edge2_maker_spread import (
    MakerSpreadEdge,
)
from btc_edge.lanes.whale_shark.research.edges.edge3_option_iv import OptionIVEdge
from btc_edge.lanes.whale_shark.research.edges.edge4_cross_venue import (
    CrossVenueEdge,
)
from btc_edge.lanes.whale_shark.research.edges.edge5_late_window import (
    LateWindowConfluenceEdge,
)

ALL_EDGES = (
    LeadLagEdge,
    MakerSpreadEdge,
    OptionIVEdge,
    CrossVenueEdge,
    LateWindowConfluenceEdge,
)

__all__ = [
    "ALL_EDGES",
    "CrossVenueEdge",
    "EdgeAvailability",
    "EdgeSignal",
    "LateWindowConfluenceEdge",
    "LeadLagEdge",
    "MakerSpreadEdge",
    "OptionIVEdge",
    "normalize_side",
]
