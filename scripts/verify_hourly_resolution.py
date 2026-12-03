"""Dry-run replay: prove a ticker-less HOURLY call resolves to EXACTLY one contract.

Replays five historical ``kings_signals`` rows through the REAL resolver against a
synthetic KXBTCD universe that mirrors production: an identical $100 strike ladder
repeated in TWO hourly windows (2pm and 3pm EST). Zero network, zero money.

Proves three things:

* ``id=63`` still takes the explicit-ticker fast path (untouched).
* ``id IN (150,152,154,156)`` -- the four ticker-less "closes 2pm EST" calls that
  were held as ``ambiguous_strike`` -- now parse their close hour, filter to the
  2pm window, and resolve to the EXACT $100-step strike.
* A ladder missing the called rung ([$65,400, $65,600] for a $65,500 call) returns
  ambiguous instead of snapping to a neighbouring strike.

Usage::

    .venv\\Scripts\\python.exe scripts/verify_hourly_resolution.py
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from btc_edge.kings_picks.contract_resolver import (  # noqa: E402
    _ambiguity_tolerance,
    resolve_live_kalshi_contract,
)
from btc_edge.kings_picks.signal_parser import parse_kings_signal  # noqa: E402

DB = ROOT / "data" / "kings_picks_audit.db"

#: 2026-11-14 2pm EST = 19:00Z, 3pm EST = 20:00Z (the two hourly windows).
WINDOW_2PM = "2026-11-14T19:00:00Z"
WINDOW_3PM = "2026-11-14T20:00:00Z"
#: The clock the four failing calls were parsed at: 1:47pm EST (18:47Z).
NOW_TS = datetime(2026, 11, 14, 18, 47, tzinfo=timezone.utc).timestamp()

checks: list[tuple[bool, str]] = []


def check(ok: bool, label: str) -> None:
    checks.append((bool(ok), label))


def _market(ticker: str, strike: float, close_time: str) -> dict[str, Any]:
    return {
        "ticker": ticker,
        "strike_type": "greater",
        "floor_strike": float(strike),
        "status": "active",
        "close_time": close_time,
        "yes_ask": 0.60,
        "yes_bid": 0.40,
        "no_ask": 0.45,
    }


def _universe(strikes: list[int], close_time: str, prefix: str) -> list[dict[str, Any]]:
    return [_market(f"{prefix}-T{s}", s, close_time) for s in strikes]


class FakeClient:
    """Serves a fixed KXBTCD list; no network, no signing."""

    def __init__(self, markets: list[dict[str, Any]]) -> None:
        self._markets = markets

    async def get_btc_markets(self) -> list[dict[str, Any]]:
        return list(self._markets)

    async def get_market(self, ticker: str) -> dict[str, Any]:
        return next((m for m in self._markets if m["ticker"] == ticker), {})

    async def get_markets(self, ticker: str | None = None) -> dict[str, Any]:
        return {"markets": [m for m in self._markets if m["ticker"] == ticker]}

    async def get_orderbook(self, ticker: str) -> dict[str, Any]:
        return {}


def _row(signal_id: int) -> dict[str, Any]:
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT id, ts, raw_text FROM kings_signals WHERE id=?", (signal_id,)
        ).fetchone()
    finally:
        conn.close()
    return dict(row) if row is not None else {}


async def _run() -> int:
    # -- tolerance invariant -------------------------------------------------
    band = _ambiguity_tolerance(65500.0)
    check(band < 50.0, f"tolerance at $65.5k is < half of $100 ({band:.2f})")
    check(band >= 25.0, f"tolerance keeps a sane floor ({band:.2f})")
    check(
        abs(65500.0 - 65400.0) > band and abs(65500.0 - 65600.0) > band,
        "neighbouring $100 rungs are outside the band",
    )

    # -- (a) explicit ticker fast path is untouched --------------------------
    row_63 = _row(63)
    sig_63 = parse_kings_signal(row_63["raw_text"] or "")
    check(sig_63 is not None and bool(sig_63.ticker), "id=63 parses its explicit ticker")
    if sig_63 is not None and sig_63.ticker:
        client_63 = FakeClient(
            [_market(sig_63.ticker, 75099.99, "2026-11-09T02:00:00Z")]
        )
        ts_63 = float(row_63["ts"])
        res_63 = await resolve_live_kalshi_contract(client_63, sig_63, now_ts=ts_63)
        check(res_63.source == "explicit_ticker", "id=63 resolves via source=explicit_ticker")
        check(
            res_63.ticker == sig_63.ticker and not res_63.ambiguous,
            "id=63 resolves to its own ticker (no ambiguity)",
        )

    # -- (b) the four ticker-less hourly calls -------------------------------
    # Production shape: the SAME $100 ladder in BOTH the 2pm and 3pm windows.
    strikes = list(range(65000, 66100, 100))
    universe = _universe(strikes, WINDOW_2PM, "KXBTCD-26NOV1414") + _universe(
        strikes, WINDOW_3PM, "KXBTCD-26NOV1415"
    )
    client = FakeClient(universe)

    for signal_id in (150, 152, 154, 156):
        row = _row(signal_id)
        sig = parse_kings_signal(row["raw_text"] or "")
        if sig is None or sig.strike_price is None:
            check(False, f"id={signal_id} parses a strike")
            continue
        check(True, f"id={signal_id} parses a strike")
        check(sig.contract_type == "60m", f"id={signal_id} parses as an hourly call")
        check(sig.close_hour_est == 14, f"id={signal_id} parses the 2pm EST close hour")
        # Force the component path so the replay is anchored to the ROW's clock
        # rather than whenever this script happens to run.
        sig.target_close_ts = None
        res = await resolve_live_kalshi_contract(client, sig, now_ts=NOW_TS)
        check(
            res.resolved and not res.ambiguous,
            f"id={signal_id} resolves (no ambiguous_strike)",
        )
        expected = f"KXBTCD-26NOV1414-T{int(sig.strike_price)}"
        check(
            (res.ticker or "").upper() == expected,
            f"id={signal_id} lands on {expected} (got {res.ticker})",
        )
        check(
            (res.ticker or "").startswith("KXBTCD-26NOV1414-"),
            f"id={signal_id} uses the 2pm window, not 3pm",
        )
        check(
            res.price_cents is not None,
            f"id={signal_id} carries a live ask ({res.price_cents})",
        )
        print(
            f"  id={signal_id}: strike ${sig.strike_price:,.0f} -> {res.ticker} "
            f"@ {res.price_cents}c"
        )

    # -- (c) missing rung must NOT snap to a neighbour -----------------------
    row_156 = _row(156)
    sig_c = parse_kings_signal(row_156["raw_text"] or "")
    check(
        sig_c is not None and sig_c.strike_price == 65500.0,
        "synthetic case uses the real $65,500 call",
    )
    if sig_c is not None:
        sig_c.target_close_ts = None
        gap_client = FakeClient(
            _universe([65400, 65600], WINDOW_2PM, "KXBTCD-26NOV1414")
        )
        res_gap = await resolve_live_kalshi_contract(gap_client, sig_c, now_ts=NOW_TS)
        check(res_gap.ambiguous, "a ladder missing $65,500 returns ambiguous")
        check(
            res_gap.ticker in (None, ""),
            f"no ticker is returned for the gap (got {res_gap.ticker})",
        )
        check(
            "65600" not in str(res_gap.ticker or ""),
            "does not snap to the $65,600 neighbour",
        )
        print(f"  gap case: {res_gap.reason}")

    print("\n=== CHECKS ===")
    for ok, label in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}")
    all_ok = all(ok for ok, _ in checks)
    print("\n" + ("HOURLY_RESOLUTION_OK" if all_ok else "HOURLY_RESOLUTION_FAILED"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_run()))