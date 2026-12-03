"""Replay the 1H sniper funnel end-to-end against LIVE Kalshi data (read-only).

Exercises the real engine code paths — ``_fetch_markets`` (status=open +
pagination + single expiry window), ``_build_model_state`` (horizon from the
contract's settlement time), ``strike_band_pct`` and ``evaluate`` — and prints
the resulting decision plus the per-strike funnel so you can see exactly which
gate rejects what.
"""

from __future__ import annotations

import asyncio
import json
import math
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from btc_edge.connectors.kalshi_client import (  # noqa: E402
    KalshiClient,
    build_kalshi_signer_from_env,
)
from btc_edge.execution.hourly_sniper_engine import (  # noqa: E402
    ENTRY_WINDOW_END_SEC,
    ENTRY_WINDOW_START_SEC,
    MAX_SECONDS_TO_EXPIRY,
    MAX_SPREAD_CENTS,
    MIN_SECONDS_TO_EXPIRY,
    YES_ASK_MAX_CENTS,
    YES_ASK_MIN_CENTS,
    HourlySniperEngine,
    _quote_cents,
    select_optimal_hourly_strike,
    strike_band_pct,
)
from btc_edge.features.regime import realized_vol_from_prices  # noqa: E402

LIVE_BASE = "https://external-api.kalshi.com/trade-api/v2"
SECONDS_PER_YEAR = 31557600.0


def _get_json(url: str) -> object:
    req = urllib.request.Request(url, headers={"User-Agent": "btc-edge-diagnose/1.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310
        return json.load(resp)


def spot_and_candles() -> tuple[float, list[tuple[float, float]]]:
    """Public BTC spot + last ~2h of 1-minute closes (Coinbase, no auth)."""
    spot = float(_get_json("https://api.coinbase.com/v2/prices/BTC-USD/spot")["data"]["amount"])
    try:
        rows = _get_json(
            "https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=60"
        )
        candles = [(float(r[0]), float(r[4])) for r in rows]  # (ts, close)
        candles.sort(key=lambda r: r[0])
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING candle fetch failed ({exc}); using flat spot history")
        now = time.time()
        candles = [(now - 3600 + i * 60, spot) for i in range(60)]
    return spot, candles


async def main() -> int:
    spot, candles = spot_and_candles()
    print(f"BTC spot (Coinbase): ${spot:,.2f}   candles={len(candles)}")

    signer = build_kalshi_signer_from_env()
    if signer is None:
        print("FAIL no Kalshi signer (env keys missing)")
        return 1
    client = KalshiClient(signer=signer, base_url=LIVE_BASE)

    engine = HourlySniperEngine(kalshi_client=client)
    now = time.time()

    markets = await engine._fetch_markets()
    expiry = engine._active_expiry_ts
    print(f"active strikes in nearest window: {len(markets)}")
    if expiry:
        print(
            "window expiry: "
            f"{time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime(expiry))} "
            f"({(expiry - now) / 3600.0:.2f}h from now)"
        )
    if not markets:
        print("FAIL still zero active markets -> engine can only log FLAT")
        return 1

    # Mirror the engine's own model-state construction (same vol scaling).
    rvol = realized_vol_from_prices([p for _, p in candles], sample_hz=1.0 / 60.0)
    sigma = rvol / math.sqrt(SECONDS_PER_YEAR) if rvol > 0 else 0.0
    model_state = engine._build_model_state(spot, candles, now)
    if model_state.sigma_1h <= 0 < sigma:
        model_state.sigma_1h = sigma

    band = strike_band_pct(model_state)
    print(
        f"annualized rvol={rvol:.2%}  1h-sigma={model_state.sigma_1h:.3e}  "
        f"t_rem={model_state.t_rem_1h / 3600.0:.2f}h  band=+/-{band:.2%}"
    )
    print(
        f"legacy wall-clock gate was :{ENTRY_WINDOW_START_SEC/60:.0f}-:"
        f"{ENTRY_WINDOW_END_SEC/60:.0f}; now t_rem in "
        f"({MIN_SECONDS_TO_EXPIRY:.0f}s, {MAX_SECONDS_TO_EXPIRY/3600:.1f}h]"
    )
    print(
        f"gates: ask=[{YES_ASK_MIN_CENTS:.0f}c,{YES_ASK_MAX_CENTS:.0f}c]  "
        f"spread<={MAX_SPREAD_CENTS:.0f}c"
    )

    counts: dict[str, int] = {}
    rows = []
    for m in markets:
        st = str(m.get("strike_type") or m.get("type") or "greater").strip().lower()
        strike = m.get("floor_strike") if st in ("above", "greater", "over", ">") else m.get("cap_strike")
        if strike is None:
            counts["no_strike"] = counts.get("no_strike", 0) + 1
            continue
        strike = float(strike)
        dist = abs(strike - spot) / spot
        ask = _quote_cents(m, "yes_ask")
        bid = _quote_cents(m, "yes_bid")
        gate = "ok"
        if dist > band:
            gate = "band"
        elif ask is None or bid is None:
            gate = "no_quote"
        elif not (YES_ASK_MIN_CENTS <= ask <= YES_ASK_MAX_CENTS):
            gate = "price"
        elif (ask - bid) > MAX_SPREAD_CENTS:
            gate = "spread"
        counts[gate] = counts.get(gate, 0) + 1
        if gate != "band":
            rows.append(
                f"  {str(m.get('ticker'))[:32]:<32} K={strike:>9,.0f} "
                f"dist={dist:6.2%} bid={(f'{bid:.0f}c' if bid is not None else '-'):>5} "
                f"ask={(f'{ask:.0f}c' if ask is not None else '-'):>5} -> {gate}"
            )

    print("\nstrikes inside the band (band-rejected rows omitted):")
    for row in rows[:25]:
        print(row)
    print("\nfunnel counts:", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))

    cand = select_optimal_hourly_strike(markets, spot, model_state)
    if cand is None:
        print("select_optimal_hourly_strike -> no candidate")
    else:
        print(
            f"best candidate: {cand.ticker} K={cand.strike:,.0f} side={cand.side} "
            f"ask={cand.yes_ask_cents:.0f}c spread={cand.spread_cents:.0f}c "
            f"p={cand.p_side:.3f} implied={cand.implied:.3f} "
            f"edge={cand.edge:+.3f} ev={cand.ev_cents:.2f}c score={cand.score:.2f}"
        )

    decision = engine.evaluate(
        model_state=model_state, markets=markets, p_15m=0.55, edge_15m=0.03
    )
    print(
        f"\nDECISION: {decision.action}  reason={decision.reason or '-'}  "
        f"tier={decision.tier} contracts={decision.contracts} "
        f"notional=${decision.notional_dollars:.2f}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
