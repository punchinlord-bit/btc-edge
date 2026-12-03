"""Verify dual-wallet routing and fault isolation (no network, no orders).

Every DUNECALLS whale call must reach BOTH wallets — that is the production
contract this script locks down ("alerts posted, zero orders" regression).

Checks:
  1. STANDARD tier  -> BOTH wallets fire on the same contract/price.
  2. EXPERIMENTAL   -> BOTH wallets fire on the same contract/price.
  3. Partner raises -> primary still executes (fault isolation).
  4. Partner sizing respects its own allocation + hard USD cap.
  5. ``execute`` returns the listener-compatible PRIMARY outcome dict.
  6. Disabled partner -> no client constructed, ``disabled`` surfaced.

Run::

    python scripts/verify_dual_executor.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from btc_edge.kings_picks.dual_executor import (  # noqa: E402
    DualKalshiExecutor,
    PartnerConfig,
    call_tier_of,
)
from btc_edge.kings_picks.partner_executor import PartnerExecutor  # noqa: E402
from btc_edge.kings_picks.partner_state import PartnerState  # noqa: E402
from btc_edge.kings_picks.signal_parser import KingsSignal  # noqa: E402

PASS, FAIL = "PASS", "FAIL"
failures = 0


class _StubStateStore:
    """Partner bot state double so this script never reads/writes real state."""

    def __init__(self, enabled: bool = True, max_bet_usd: float = 250.0) -> None:
        self._state = PartnerState(enabled=enabled, max_bet_usd=max_bet_usd)

    def get(self) -> PartnerState:
        return self._state


def check(cond: bool, label: str) -> None:
    global failures
    if cond:
        print(f"{PASS} {label}")
    else:
        failures += 1
        print(f"{FAIL} {label}")


class _StubClient:
    """Records submitted orders; optionally explodes on demand."""

    def __init__(self, *, balance_cents: int = 50_000, explode: bool = False) -> None:
        self.orders: list[dict] = []
        self.balance_cents = balance_cents
        self.explode = explode

    async def get_balance(self) -> dict:
        return {"balance": self.balance_cents, "portfolio_value": 0}

    async def get_markets(self, ticker: str | None = None) -> dict:
        return {
            "markets": [
                {
                    "ticker": ticker or "KXBTCD-26NOV0817-T75500",
                    "yes_ask_dollars": 0.55,
                    "yes_bid_dollars": 0.54,
                }
            ]
        }

    async def get_btc_markets(self) -> list[dict]:
        return (await self.get_markets()).get("markets", [])

    async def get_orderbook(self, ticker: str) -> dict:
        return {"orderbook_fp": {"yes": [[0.54, 100]], "no": [[0.45, 100]]}}

    async def get_verified_liquid_cash(self) -> float:
        """Partner planning REQUIRES a verified liquid-cash snapshot."""
        return self.balance_cents / 100.0

    async def submit_guaranteed_order(self, **kwargs) -> dict:
        if self.explode:
            raise RuntimeError("partner exchange down")
        self.orders.append(kwargs)
        return {
            "order": {
                "order_id": "stub-1",
                "status": "executed",
                "filled_count": kwargs["count"],
            }
        }


def _signal(raw: str) -> KingsSignal:
    return KingsSignal(
        raw_text=raw,
        asset="BTC",
        side="yes",
        strike_price=75_500.0,
        max_entry_price=0.55,
        contract_type="60m",
        ticker="KXBTCD-26NOV0817-T75500",
    )


STANDARD = "BTC 15m YES above $75,500 max 55c"
EXPERIMENTAL = "BTC 15m YES above $75,500 max 55c - experimental degen play"


def _dual(
    primary: _StubClient, partner: _StubClient, *, enabled: bool = True
) -> DualKalshiExecutor:
    """Build a dual executor whose PARTNER state is stubbed (never the real file)."""
    dual = DualKalshiExecutor(
        primary_client=primary,
        partner_config=PartnerConfig(enabled=enabled, alloc_pct=0.10),
        partner_client=partner,
    )
    # Pin the partner's own state so the script is hermetic (no data/*.json reads).
    dual._get_partner_executor()
    PartnerExecutor._get_state_store = lambda self: _StubStateStore()  # noqa: SLF001
    return dual


async def main() -> int:
    print(f"tier(STANDARD)      = {call_tier_of(_signal(STANDARD))}")
    print(f"tier(EXPERIMENTAL)  = {call_tier_of(_signal(EXPERIMENTAL))}")

    # 1. STANDARD -> BOTH wallets fire (the whale pipeline must reach both)
    primary, partner = _StubClient(), _StubClient()
    dual = _dual(primary, partner)
    res = await dual.execute_whale_signal(_signal(STANDARD))
    check(res["primary"].get("status") in ("executed", "placed"), "STANDARD: primary executed")
    check(
        res["partner"].get("status") in ("filled", "acknowledged"),
        "STANDARD: partner executed",
    )
    check(len(primary.orders) == 1 and len(partner.orders) == 1, "STANDARD: both wallets sent")

    # 2. EXPERIMENTAL -> both wallets, same contract
    primary, partner = _StubClient(), _StubClient()
    dual = _dual(primary, partner)
    res = await dual.execute_whale_signal(_signal(EXPERIMENTAL))
    check(res["primary"].get("status") in ("executed", "placed"), "EXPERIMENTAL: primary executed")
    check(
        res["partner"].get("status") in ("filled", "acknowledged"),
        "EXPERIMENTAL: partner executed",
    )
    check(len(primary.orders) == 1 and len(partner.orders) == 1, "EXPERIMENTAL: both wallets sent")
    check(
        primary.orders[0]["ticker"] == partner.orders[0]["ticker"],
        "EXPERIMENTAL: same contract on both wallets",
    )

    # 3. Partner failure must not affect the primary
    primary, partner = _StubClient(), _StubClient(explode=True)
    dual = _dual(primary, partner)
    res = await dual.execute_whale_signal(_signal(EXPERIMENTAL))
    check(
        res["primary"].get("status") in ("executed", "placed"),
        "fault isolation: primary unaffected",
    )
    check(res["partner"]["status"] == "unfilled", "fault isolation: partner error reported")

    # 4. Partner sizing honours its own allocation + $250 cap
    primary, partner = _StubClient(balance_cents=1_000_000), _StubClient(balance_cents=1_000_000)
    dual = _dual(primary, partner)
    await dual.execute_whale_signal(_signal(EXPERIMENTAL))
    notional = partner.orders[0]["count"] * partner.orders[0]["price"]
    check(notional <= 250.0 + 1e-6, f"partner wager capped at $250 (got ${notional:.2f})")

    # 5. Listener-compatible flat outcome
    primary, partner = _StubClient(), _StubClient()
    dual = _dual(primary, partner)
    flat = await dual.execute(_signal(EXPERIMENTAL))
    check("status" in flat and "primary" not in flat, "execute(): returns flat primary outcome")
    check("partner" in flat, "execute(): partner receipt attached")

    # 6. Disabled partner never builds a client
    dual = DualKalshiExecutor(
        primary_client=_StubClient(), partner_config=PartnerConfig(enabled=False)
    )
    res = await dual.execute_whale_signal(_signal(EXPERIMENTAL))
    check(res["partner"]["status"] == "disabled", "disabled partner: reported disabled")
    check(dual._partner_executor is None, "disabled partner: no client constructed")

    print("\nRESULT:", "dual-wallet routing OK" if failures == 0 else f"{failures} check(s) failed")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
