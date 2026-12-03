"""Production gates for the 🥇 GLD (gold) lane — shadow-only by default.

The gold quant core lives in :mod:`btc_edge.gold.gold_quant` and the shadow
trainer in :mod:`btc_edge.gold.gold_shadow`. This module adds the HARD live
guards that must pass before GLD can ever trade real money:

1. ``GLD_LIVE_ENABLED`` hard kill switch (default OFF — shadow-only).
2. Session & macro filter (weekend close / off-hours / macro blackout).
3. Oracle-basis logger (spot_xau_at_close vs. Kalshi settlement value) so
   feed-to-oracle alignment is verified over 200+ windows before risking $1.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

GLD_VENUE = "kalshi_gld"

#: Macro blackout windows (UTC): COMEX open 13:20-13:40 UTC (8:20-8:40 AM ET).
MACRO_BLACKOUTS: tuple[tuple[int, int], ...] = ((13 * 60 + 20, 13 * 60 + 40),)


def gld_live_enabled() -> bool:
    """True only when the operator has EXPLICITLY opted GLD into live money."""
    return os.getenv("GLD_LIVE_ENABLED", "false").strip().lower() in {
        "1", "true", "yes", "on",
    }


def gld_shadow_enabled() -> bool:
    """True only when the GLD SHADOW lane is enabled (default OFF).

    No reliable gold spot ticker exists on the current Coinbase/Kraken feeds, so
    ``kalshi_gld`` polling is paused by default to avoid burning API quota. Flip
    ``GLD_SHADOW_ENABLED=true`` only after wiring a real XAU/PAXG feed.
    """
    return os.getenv("GLD_SHADOW_ENABLED", "false").strip().lower() in {
        "1", "true", "yes", "on",
    }


def gld_live_guard(venue: str) -> tuple[bool, str]:
    """Hard gate: return ``(allowed, reason)`` for a venue.

    ``kalshi_gld`` is blocked from any live order unless ``GLD_LIVE_ENABLED=true``.
    Every other venue passes through untouched (the guard is additive, never
    restrictive on the existing BTC/ETH/SOL lanes).
    """
    if str(venue).strip().lower() != GLD_VENUE:
        return True, ""
    if gld_live_enabled():
        return True, ""
    return False, "GLD_LIVE_ENABLED=False — gold lane is shadow-only"


def gld_session_filter(now_utc: datetime | None = None) -> tuple[bool, str]:
    """Session & macro filter for gold quoting (shadow AND live).

    Returns ``(allowed, reason)``. Blocks weekend close (Sat/Sun) and the
    configurable COMEX-open / macro blackout windows so the lane never quotes
    into a low-liquidity or news-driven gap.
    """
    now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if now.weekday() >= 5:  # Saturday / Sunday
        return False, "weekend close"
    minutes = now.hour * 60 + now.minute
    for start, end in MACRO_BLACKOUTS:
        if start <= minutes < end:
            return False, "macro blackout (COMEX open)"
    return True, ""


def log_oracle_basis(
    *,
    spot_xau_at_close: float,
    kalshi_settlement_value: float,
    window_start_ts: int | None = None,
    path: str = "data/gld_oracle_basis.jsonl",
) -> dict[str, Any]:
    """Append one GLD oracle-basis record and return the normalized row.

    ``basis_error = spot_xau_at_close - kalshi_settlement_value`` lets us verify
    feed-to-oracle alignment over 200+ windows before risking a single dollar.
    """
    import json
    from pathlib import Path

    basis_error = float(spot_xau_at_close) - float(kalshi_settlement_value)
    row = {
        "window_start_ts": int(window_start_ts) if window_start_ts is not None else None,
        "spot_xau_at_close": float(spot_xau_at_close),
        "kalshi_settlement_value": float(kalshi_settlement_value),
        "basis_error": basis_error,
        "ts_utc": datetime.now(timezone.utc).isoformat(),
    }
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    except Exception as exc:  # noqa: BLE001 - oracle logging must never block
        logger.warning("gld oracle-basis log failed: %s", exc)
    return row
