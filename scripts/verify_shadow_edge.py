"""Re-score the existing shadow ledger with fee + slippage (READ-ONLY report).

Reads ``data/brain_state.json`` and prints the TRUE post-fee win rate, average
entry price, and realized net edge per contract — using the taker fee curve plus a
1.5c slippage buffer — for (a) all approved settled trades and (b) the tradable
band ``[0.10, 0.72]``. Synthetic ``no_ask=1.0`` records are excluded.

Usage::

    .venv\\Scripts\\python.exe scripts/verify_shadow_edge.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from btc_edge.ml.shadow_brain_store import (  # noqa: E402
    SLIPPAGE_BUFFER,
    aggregate_regime_rollups,
    is_tradable,
    net_pnl_per_contract,
)

STATE = ROOT / "data" / "brain_state.json"


def _entry(trade: dict) -> float | None:
    try:
        entry = float(trade.get("entry_price"))
    except (TypeError, ValueError):
        return None
    # Exclude synthetic / untradable asks (e.g. a 1.0 no_ask placeholder).
    return entry if 0.0 < entry < 1.0 else None


def _report(label: str, trades: list[dict]) -> None:
    n = len(trades)
    wins = sum(1 for t in trades if t.get("won"))
    avg_entry = sum(_entry(t) for t in trades) / max(1, n)
    edge = sum(
        net_pnl_per_contract(bool(t.get("won")), _entry(t))
        for t in trades
    ) / max(1, n)
    print(
        f"  {label:<28} n={n:>4}  win={wins}/{n} ({wins / max(1, n) * 100:5.1f}%)  "
        f"avg_entry={avg_entry:.3f}  realized_edge={edge:+.4f}/contract"
    )


def main() -> int:
    state = json.load(open(STATE, encoding="utf-8"))
    ledger = state.get("ledger", [])
    print(f"total ledger records: {len(ledger)}")

    settled = [t for t in ledger if t.get("status") == "SETTLED" and t.get("won") is not None]
    approved = [t for t in settled if t.get("approved") and _entry(t) is not None]
    tradable = [t for t in approved if is_tradable(_entry(t))]
    print(
        f"settled={len(settled)}  approved(SHADOW, real ask)={len(approved)}  "
        f"tradable[0.10-0.72]={len(tradable)}"
    )
    print(f"\n=== post-fee numbers (taker fee curve + {SLIPPAGE_BUFFER * 100:.0f}c slippage) ===")
    _report("all approved (real ask)", approved)
    _report("tradable band [0.10-0.72]", tradable)

    print("\n=== per-venue rollups (regime=unknown for pre-regime records) ===")
    for row in aggregate_regime_rollups(ledger):
        print(
            f"  {row['venue']:<12} n={row['samples']:>4} "
            f"win_rate={row['wins'] / max(1, row['samples']) * 100:.1f}%  "
            f"avg_entry={row['avg_entry_price']:.3f}  realized_edge={row['realized_net_edge']:+.4f}  "
            f"tradable={row['tradable_samples']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
