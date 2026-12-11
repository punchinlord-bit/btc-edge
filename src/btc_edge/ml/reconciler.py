"""Reconcile orphaned micro-fills against the OFFICIAL Kalshi API.

A fill is persisted to ``bot_trades`` as ``status='filled'`` the moment it is
placed, but settlement only runs on the in-memory ``self._open`` ledger. An
engine restart before the 15m window settles orphans those fills. This module
reconciles them against Kalshi's definitive market ``result`` (``GET
/markets/{ticker}``), never against a proxy or inferred outcome:

* settled       — the exchange returned a definitive ``result`` (yes/no).
* unreconciled  — market still open / API error / no definitive result.
                  These rows are STRICTLY EXCLUDED from training & net-EV.

There is NO BTC-beta proxy anywhere in this module.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

DEFAULT_BRAIN_DB = Path("data/btc_15m_brain.db")

#: Legacy flat fee rate (fraction of notional). Only used when a caller passes
#: ``fee_rate`` explicitly; the default is the venue's real taker fee.
DEFAULT_FEE_RATE = 0.015

# venue -> Kalshi 15m series ticker prefix.
_SERIES = {
    "kalshi": "KXBTC15M",
    "kalshi_eth": "KXETH15M",
    "kalshi_sol": "KXSOL15M",
    "kalshi_gld": "KXGOLD15M",
}

_EASTERN = timezone(timedelta(hours=-5))


def ticker_for(venue: str, window_start_ts: int) -> str | None:
    """Construct the Kalshi 15m market ticker for a venue's window close.

    ``window_start_ts`` is the window-open epoch; the ticker encodes the LOCAL
    Eastern close clock (``KXETH15M-26NOV131630-30`` -> close 16:30).
    """
    series = _SERIES.get(str(venue).strip().lower())
    if series is None:
        return None
    close = datetime.fromtimestamp(int(window_start_ts) + 900, tz=_EASTERN)
    stamp = close.strftime("%y%b%d%H%M").upper()
    return f"{series}-{stamp}-{close.strftime('%M')}"


def _payoff(dir_: str, result: str) -> float:
    """$1.00 if the held side matches the settled ``yes``/``no`` result."""
    d = str(dir_).strip().lower()
    # Kalshi "result": "yes" == the YES (up) contract won.
    outcome = "up" if str(result).strip().lower() == "yes" else "down"
    return 1.0 if d == outcome else 0.0


def _mark_unreconciled(conn: sqlite3.Connection, trade_id: str, dry_run: bool) -> None:
    if not dry_run:
        conn.execute(
            "UPDATE bot_trades SET status='unreconciled' WHERE trade_id=?",
            (trade_id,),
        )


async def reconcile_orphaned_async(
    db_path: Path | str = DEFAULT_BRAIN_DB,
    *,
    client: Any = None,
    fee_rate: float | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Reconcile orphaned fills against Kalshi's official market result.

    Returns ``{total, settled, unreconciled, wins, losses, net_ev_usd}`` where
    ``net_ev_usd`` is computed ONLY over definitively-settled rows.
    """
    if client is None:
        from btc_edge.connectors.kalshi_client import KalshiClient

        client = KalshiClient(
            signer=None, base_url="https://external-api.kalshi.com/trade-api/v2"
        )

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT trade_id, venue, dir, entry_cents, contracts, window_start_ts "
        "FROM bot_trades WHERE status='filled' AND settled_pnl_usd IS NULL"
    ).fetchall()

    summary: dict[str, Any] = {
        "total": len(rows), "settled": 0, "unreconciled": 0,
        "wins": 0, "losses": 0, "net_ev_usd": 0.0,
    }
    for r in rows:
        ticker = ticker_for(r["venue"], int(r["window_start_ts"]))
        if ticker is None:
            _mark_unreconciled(conn, r["trade_id"], dry_run)
            summary["unreconciled"] += 1
            continue
        try:
            market = await client.get_market(ticker)
        except Exception:  # noqa: BLE001 - API error -> unreconciled, never guess
            _mark_unreconciled(conn, r["trade_id"], dry_run)
            summary["unreconciled"] += 1
            continue
        result = str((market or {}).get("result") or "").strip().lower()
        # Kalshi marks settled markets `status="finalized"` (not "settled"); the
        # DEFINITIVE settlement is the `result` field ("yes"/"no").
        if result not in ("yes", "no"):
            _mark_unreconciled(conn, r["trade_id"], dry_run)
            summary["unreconciled"] += 1
            continue
        entry = float(r["entry_cents"] or 0) / 100.0
        contracts = float(r["contracts"] or 0)
        if fee_rate is None:
            from btc_edge.backtest.fee_models import taker_fee

            fee = taker_fee(str(r["venue"] or "kalshi"), contracts, entry)
        else:
            fee = fee_rate * entry * contracts
        pnl = (_payoff(r["dir"], result) - entry) * contracts - fee
        won = 1 if pnl > 0 else 0
        summary["settled"] += 1
        summary["wins"] += won
        summary["losses"] += 1 - won
        summary["net_ev_usd"] += pnl
        if not dry_run:
            conn.execute(
                "UPDATE bot_trades SET status='settled', settled_pnl_usd=?, won=? WHERE trade_id=?",
                (pnl, won, r["trade_id"]),
            )
    if not dry_run:
        conn.commit()
    conn.close()
    return summary


def _main() -> int:
    import asyncio
    import sys

    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    s = asyncio.run(reconcile_orphaned_async())
    print("Orphaned micro-fill reconciliation (OFFICIAL Kalshi API):")
    print(f"  total        : {s['total']}")
    print(f"  settled      : {s['settled']}  (wins {s['wins']} / losses {s['losses']})")
    print(f"  unreconciled : {s['unreconciled']}")
    print(f"  NET EV       : ${s['net_ev_usd']:+.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())

