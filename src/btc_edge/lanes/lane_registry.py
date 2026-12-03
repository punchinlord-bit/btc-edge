"""Central lane registry: maps every asset lane to its series ticker, execution
venue, and sizing bounds, so the Telegram dispatcher, market discovery loops, and
order-action handler all share one source of truth for hourly (KXBTCD/KXETHD),
15-minute (KXBTC15M), and DEX (SOL/XRP) lanes.
"""

from __future__ import annotations

from dataclasses import dataclass

from btc_edge.lanes.lane import LaneTag

# Kalshi series tickers per lane (hourly + 15m). DEX lanes have no series ticker;
# they address a liquidity-pair mint/address instead.
SERIES_FOR_LANE: dict[str, str] = {
    LaneTag.BTC_15M: "KXBTC15M",
    LaneTag.BTC_1H: "KXBTCD",
    LaneTag.ETH_1H: "KXETHD",
}

# Hard per-trade USD bounds per lane. DEX learning lanes stay in the $0.10-$0.40
# sandbox; hourly/15m use standard (unbounded here — sized by the shared Kelly
# allocator + venue minimums).
MIN_STAKE_FOR_LANE: dict[str, float] = {
    LaneTag.SOL_DEX: 0.10,
    LaneTag.XRP_DEX: 0.10,
}
MAX_STAKE_FOR_LANE: dict[str, float] = {
    LaneTag.SOL_DEX: 0.40,
    LaneTag.XRP_DEX: 0.40,
}


@dataclass(frozen=True, slots=True)
class LaneSpec:
    tag: str
    venue: str            # "kalshi" | "dex"
    asset: str            # BTC | ETH | SOL | XRP
    timeframe: str        # "15m" | "1h" | "dex"
    series: str = ""      # Kalshi series ticker ("" for DEX lanes)


_LANES: dict[str, LaneSpec] = {
    LaneTag.BTC_15M: LaneSpec(LaneTag.BTC_15M, "kalshi", "BTC", "15m", "KXBTC15M"),
    LaneTag.BTC_1H: LaneSpec(LaneTag.BTC_1H, "kalshi", "BTC", "1h", "KXBTCD"),
    LaneTag.ETH_1H: LaneSpec(LaneTag.ETH_1H, "kalshi", "ETH", "1h", "KXETHD"),
    LaneTag.SOL_DEX: LaneSpec(LaneTag.SOL_DEX, "dex", "SOL", "dex"),
    LaneTag.XRP_DEX: LaneSpec(LaneTag.XRP_DEX, "dex", "XRP", "dex"),
}


def lane_tag_for(asset: str, timeframe: str) -> str:
    """Map an (asset, timeframe) pair to its canonical lane tag.

    ``asset`` is BTC/ETH/SOL/XRP; ``timeframe`` is ``15m``, ``1h``, or ``dex``.
    Unknown combinations fall back to ``[BTC-15M]``.
    """
    a = str(asset).strip().upper()
    tf = str(timeframe).strip().lower()
    if tf == "dex":
        if a == "SOL":
            return LaneTag.SOL_DEX
        if a == "XRP":
            return LaneTag.XRP_DEX
        return LaneTag.SOL_DEX
    if tf == "1h":
        if a == "BTC":
            return LaneTag.BTC_1H
        if a == "ETH":
            return LaneTag.ETH_1H
        return LaneTag.BTC_1H
    return LaneTag.BTC_15M


def spec_for(tag: str) -> LaneSpec:
    return _LANES.get(tag, _LANES[LaneTag.BTC_15M])


def sizing_bounds(tag: str) -> tuple[float, float]:
    """Return (min_stake_usd, max_stake_usd) for a lane. DEX lanes are bounded;
    kalshi lanes return (0.0, inf) so they fall through to the shared allocator."""
    lo = MIN_STAKE_FOR_LANE.get(tag, 0.0)
    hi = MAX_STAKE_FOR_LANE.get(tag, float("inf"))
    return lo, hi


def is_dex_lane(tag: str) -> bool:
    return spec_for(tag).venue == "dex"


def build_order_callback(lane: str, ticker: str, side: str) -> str:
    """JSON callback payload carrying the exact lane, contract ticker/mint, and side.

    The button's ``callback_data`` is this compact JSON so the order-action handler
    can route the click to the correct execution lane without any ambiguity.
    """
    import json

    return json.dumps({"lane": str(lane), "ticker": str(ticker), "side": str(side).upper()})


def parse_order_callback(payload: str) -> dict[str, str]:
    """Parse a callback payload back into {lane, ticker, side}; empty on malformed."""
    import json

    try:
        data = json.loads(payload)
    except (json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(v, (str, int, float))}

