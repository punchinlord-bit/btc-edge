"""Dry-run trace: prove an @Knight exit post triggers the 3-wallet sell path.

Feeds the exact production string through the REAL parser and the REAL
``DualKalshiExecutor.execute_exit_signal`` fan-out (fake Kalshi clients, zero
network, zero money), then prints the per-wallet sell decisions.

The Knight post says "Partly closed", but the Whale/Knight lane MUST liquidate
100% of the held contracts (4 of 4 — never ceil(4/2) == 2) on ADMIN, PARTNER and
SHIPMATE, as a ``reduce_only`` immediate-or-cancel sell. A repeat post of the
SAME contract inside the 60s cooldown must be a no-op.

Usage::

    .venv\\Scripts\\python.exe scripts/verify_exit_signal.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from btc_edge.kings_picks.dual_executor import (  # noqa: E402
    ADMIN_ACCOUNT_KEY,
    PARTNER_ACCOUNT_KEY,
    SHIPMATE_ACCOUNT_KEY,
    DualKalshiExecutor,
)
from btc_edge.kings_picks.signal_parser import (  # noqa: E402
    ACTION_EXIT,
    EXIT_PARTIAL,
    parse_kings_signal,
)

KNIGHT_EXIT = (
    "@Knight Partly closed · UP · BTC 15-Minute Exit 75-80¢ "
    "Entry 65-70¢ Closed 7:14 PM"
)

# A 15m BTC contract the three wallets already hold 4 YES contracts of.
ACTIVE_TICKER = "KXBTC15M-26NOV132000-T95000"
HELD = 4


#: Live-book payload in Kalshi's v2 shape: ``yes_dollars`` is the YES bid ladder,
#: and a NO bid at ``p`` is a YES ask at ``1 - p``. Best bid = 74¢, best ask = 75¢.
#: Returning a REAL payload (not a stub object) is what exercises the
#: marketable-limit branch instead of the exit-band fallback.
FAKE_BOOK: dict[str, Any] = {
    "orderbook_fp": {
        "yes_dollars": [["0.74", "500.00"]],
        "no_dollars": [["0.25", "500.00"]],
    }
}


class _FakeClient:
    """Minimal Kalshi client: reports one held position and records the sell."""

    def __init__(self, label: str) -> None:
        self.label = label
        self.sells: list[dict[str, Any]] = []

    async def get_positions(self, limit: int = 200) -> dict[str, Any]:
        return {
            "market_positions": [
                {
                    "ticker": ACTIVE_TICKER,
                    "yes": HELD,
                    "no": 0,
                    "market_title": "BTC 15m",
                }
            ]
        }

    async def get_orderbook(self, ticker: str) -> dict[str, Any]:
        return FAKE_BOOK

    async def create_order(
        self,
        ticker: str,
        side: str,
        action: str,
        count: int,
        price: float,
        **kwargs: Any,
    ) -> dict[str, Any]:
        self.sells.append(
            {
                "ticker": ticker,
                "side": side,
                "action": action,
                "count": count,
                "price": round(float(price), 4),
                "order_type": kwargs.get("order_type"),
                "reduce_only": kwargs.get("reduce_only"),
            }
        )
        return {
            "order": {
                "order_id": f"{self.label}-{len(self.sells)}",
                "status": "filled",
                "fill_count": count,
                "yes_price": int(round(price * 100)),
                "side": side,
                "action": action,
                "ticker": ticker,
            }
        }


async def _run() -> int:
    signal = parse_kings_signal(KNIGHT_EXIT)
    if signal is None:
        print("FAIL: parser dropped the exit signal")
        return 1

    print("=== PARSER TRACE ===")
    print(f"raw            : {KNIGHT_EXIT}")
    print(f"action         : {signal.action}")
    print(f"exit_mode      : {signal.exit_mode}")
    print(f"side           : {signal.side!r}")
    print(f"asset          : {signal.asset}")
    print(f"contract_type  : {signal.contract_type}")
    print(f"ticker         : {signal.ticker}")
    print(f"exit band      : {signal.exit_price_lo} .. {signal.exit_price_hi}")
    print(f"max_entry      : {signal.max_entry_price}")

    checks = [
        (signal.action == ACTION_EXIT, "action is EXIT"),
        (signal.exit_mode == EXIT_PARTIAL, "exit_mode is partial"),
        (signal.side == "yes", "direction is UP -> yes"),
        (signal.contract_type == "15m", "timeframe is 15-Minute -> 15m"),
        (signal.exit_price_lo == 0.75 and signal.exit_price_hi == 0.80, "exit band 75-80c"),
    ]
    for ok, label in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}")

    clients = {
        ADMIN_ACCOUNT_KEY: _FakeClient("ADMIN"),
        PARTNER_ACCOUNT_KEY: _FakeClient("PARTNER"),
        SHIPMATE_ACCOUNT_KEY: _FakeClient("SHIPMATE"),
    }

    executor = DualKalshiExecutor.__new__(DualKalshiExecutor)
    executor._exit_clients_override = clients  # injected for the dry run only
    executor._exit_active_ticker_override = ACTIVE_TICKER

    result = await executor.execute_exit_signal(signal)

    print("\n=== 3-WALLET SELL PATH ===")
    print(f"ticker         : {result.get('ticker')}")
    print(f"exit_mode      : {result.get('exit_mode')}")
    for account in (ADMIN_ACCOUNT_KEY, PARTNER_ACCOUNT_KEY, SHIPMATE_ACCOUNT_KEY):
        leg = result.get(account.lower()) or result.get(account) or {}
        print(f"{account:<9}: {leg}")

    print("\n=== ORDERS TRANSMITTED (per wallet) ===")
    total = 0
    for account, client in clients.items():
        print(f"{account:<9}: {client.sells}")
        total += len(client.sells)

    # The parser says "partial", but the Whale/Knight lane MUST liquidate 100%:
    # 4 of 4 held contracts on every wallet — never ceil(4/2) == 2.
    expect_count = HELD

    # --- COOLDOWN: a rapid LedgerAPP embed edit must NOT double-sell ----------
    repeat = await executor.execute_exit_signal(signal)
    cooldown_ok = (
        repeat.get("status") == "skipped"
        and repeat.get("reason") == "exit_cooldown_active"
        and all(len(c.sells) == 1 for c in clients.values())
    )
    print("\n=== REPEAT POST (same ticker, inside the 60s cooldown) ===")
    print(f"status        : {repeat.get('status')} / {repeat.get('reason')}")
    print(f"cooldown left : {repeat.get('cooldown_remaining_s')}s")
    print(f"orders now    : { {k: len(v.sells) for k, v in clients.items()} }")
    print(f"  [{'PASS' if cooldown_ok else 'FAIL'}] repeat post blocked by 60s cooldown")

    all_ok = (
        all(ok for ok, _ in checks)
        and total == 3
        and all(c.sells and c.sells[0]["action"] == "sell" for c in clients.values())
        and all(c.sells[0]["count"] == expect_count for c in clients.values())
        and all(c.sells[0]["reduce_only"] is True for c in clients.values())
        and all(
            c.sells[0]["order_type"] == "immediate_or_cancel" for c in clients.values()
        )
        # 74¢ best bid - 3¢ = 71¢: proves the marketable-limit rule (not the band).
        and all(c.sells[0]["price"] == 0.71 for c in clients.values())
        and all(0.05 <= c.sells[0]["price"] <= 0.75 for c in clients.values())
    )
    print("\n" + ("EXIT_PATH_OK" if all_ok else "EXIT_PATH_FAILED"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_run()))
