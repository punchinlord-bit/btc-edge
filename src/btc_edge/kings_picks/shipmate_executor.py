"""Fault-isolated Tier-3 execution fan-out for the Shipmate pool.

Runs AFTER (or alongside) the untouched Tier-1 ADMIN and Tier-2 PARTNER lanes.
Every Shipmate order is wrapped in its own ``try/except`` and collected with
``asyncio.gather(..., return_exceptions=True)`` so a dead key, an empty wallet or
a hung HTTP call can never raise into the whale pipeline or delay Admin/Partner.

The submit path is the SAME ``submit_guaranteed_order`` used by the primary and
partner wallets — same signed-request code, same slippage ladder, same ceiling.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from btc_edge.shipmate_vault import Shipmate, get_shipmate_registry

logger = logging.getLogger(__name__)

#: Per-Shipmate submit deadline. A slow member is abandoned, never awaited.
SHIPMATE_SUBMIT_TIMEOUT_SEC = 25.0


@dataclass
class ShipmateOutcome:
    """One Shipmate's result — always serialisable, never an exception."""

    telegram_id: int
    handle: str
    status: str = "skipped"
    filled: int = 0
    contracts: int = 0
    price_cents: int = 0
    order_id: str | None = None
    error: str = ""

    def summary(self) -> str:
        """Compact one-liner for the consolidated Telegram receipt."""
        if self.status == "filled":
            return (
                f"@{self.handle} (FILLED {self.filled}x @ {self.price_cents}¢)"
                if self.filled
                else f"@{self.handle} (ACKED {self.contracts}x)"
            )
        if self.status == "skipped":
            return f"@{self.handle} (SKIPPED: {self.error or 'no size'})"
        return f"@{self.handle} (ERROR: {self.error or 'unknown'})"


@dataclass
class FanoutResult:
    """Aggregate result of one Shipmate fan-out."""

    outcomes: list[ShipmateOutcome] = field(default_factory=list)

    @property
    def filled_total(self) -> int:
        return sum(o.filled for o in self.outcomes)

    @property
    def errors(self) -> int:
        return sum(1 for o in self.outcomes if o.status == "error")

    def summary_line(self) -> str:
        """``🚢 Shipmates: @Dave (FILLED 12x @ 54¢), @Mike (SKIPPED: Low Bal)``."""
        if not self.outcomes:
            return ""
        parts = ", ".join(o.summary() for o in self.outcomes)
        return f"🚢 Shipmates: {parts}"


def _scaled_contracts(mate: Shipmate, base_contracts: int) -> int:
    """Apply ``scale_pct`` to the Partner base size, never rounding down to 0."""
    try:
        base = int(base_contracts)
    except (TypeError, ValueError):
        base = 0
    if base < 1:
        return 0
    try:
        scaled = int(round(base * float(mate.scale_pct)))
    except (TypeError, ValueError):
        scaled = base
    return max(0, scaled)


async def _available_cash(client: Any) -> float:
    """Best-effort verified cash for a Shipmate's own wallet."""
    provider = getattr(client, "get_verified_liquid_cash", None)
    if provider is not None:
        return float(await provider())
    data = await client.get_balance()
    cents = (data or {}).get("balance")
    if cents is None:
        dollars = (data or {}).get("balance_dollars")
        return float(dollars) if dollars is not None else 0.0
    return float(cents) / 100.0


async def _execute_one(
    mate: Shipmate,
    base_plan: dict[str, Any],
    *,
    tier: str,
    hard_max_cents: int,
) -> ShipmateOutcome:
    """Place one Shipmate's order. NEVER raises — always returns an outcome."""
    outcome = ShipmateOutcome(
        telegram_id=mate.telegram_id, handle=mate.handle or str(mate.telegram_id)
    )
    try:
        client = get_shipmate_registry().client_for(mate)

        price = float(base_plan.get("price") or 0.0)
        if not 0 < price < 1:
            outcome.error = "invalid price"
            return outcome

        contracts = _scaled_contracts(mate, int(base_plan.get("contracts") or 0))
        if contracts < 1:
            outcome.error = "scale rounds to 0"
            return outcome

        cash = await _available_cash(client)
        if cash <= 0:
            outcome.error = "Low Bal"
            return outcome
        affordable = int(cash // price)
        if affordable < 1:
            outcome.error = "Low Bal"
            return outcome
        contracts = min(contracts, affordable)
        outcome.contracts = contracts
        outcome.price_cents = max(1, min(99, int(round(price * 100))))

        # Chase the full accepted ceiling (never the 6c default) so a Tier-3
        # shipmate fills at the moment like the static wallets, instead of
        # "no liquidity within 6 cents slippage cap" on a moving book.
        _t3_cap = max(int(hard_max_cents), outcome.price_cents)
        _t3_chase = max(1, _t3_cap - outcome.price_cents)

        resp = await asyncio.wait_for(
            client.submit_guaranteed_order(
                ticker=str(base_plan.get("ticker") or ""),
                side="yes" if base_plan.get("side") == "yes" else "no",
                action="buy",
                count=contracts,
                price=price,
                maker_first=False,
                hard_max_price_cents=_t3_cap,
                max_slippage_cents=_t3_chase,
                lane="whale",
                bypass_exposure_cap=True,
            ),
            timeout=SHIPMATE_SUBMIT_TIMEOUT_SEC,
        )
        order = resp.get("order") if isinstance(resp, dict) else None
        order = (
            order
            if isinstance(order, dict)
            else (resp if isinstance(resp, dict) else {})
        )
        outcome.order_id = order.get("order_id")
        for key in ("filled_count", "yes_fill_count", "no_fill_count"):
            try:
                value = int(order.get(key) or 0)
            except (TypeError, ValueError):
                value = 0
            if value:
                outcome.filled = value
                break
        outcome.status = "filled" if outcome.filled > 0 else "skipped"
        if outcome.status == "skipped":
            outcome.error = "acknowledged but 0 filled"
        logger.info(
            "shipmate %s order %s for %s: %s filled",
            mate.handle,
            outcome.status,
            base_plan.get("ticker"),
            outcome.filled,
        )
    except TimeoutError:
        outcome.status = "error"
        outcome.error = f"timeout after {SHIPMATE_SUBMIT_TIMEOUT_SEC:.0f}s"
        logger.warning("shipmate %s submit timed out", mate.handle)
    except Exception as exc:  # noqa: BLE001 - Tier-3 must never propagate
        outcome.status = "error"
        outcome.error = f"{type(exc).__name__}: {str(exc)[:120]}"
        logger.warning("shipmate %s submit failed: %s", mate.handle, outcome.error)
    return outcome


def _filter_by_tenant_tree(
    targets: list[Any], *, is_whale: bool, result: FanoutResult
) -> list[Any]:
    """Keep only pool members the unified tenant tree entitles to a NEW entry.

    Fails CLOSED: an unreadable tree or a member absent from it never trades.
    Each skip is appended to ``result`` so the receipt shows the reason.
    """
    lane = "kings" if is_whale else "shark"
    try:
        from btc_edge.accounts.tenant_tree import get_tenant_tree

        tree = get_tenant_tree()
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.error("shipmate fanout: tenant tree unavailable (%s); skipping all", exc)
        tree = None
    allowed: list[Any] = []
    for mate in targets:
        reason = "tenant_tree_unavailable"
        if tree is not None:
            try:
                node = tree.get_by_telegram(mate.telegram_id)
            except Exception as exc:  # noqa: BLE001 - fail closed
                logger.error("shipmate fanout: tree lookup failed: %s", exc)
                node = None
            if node is None:
                reason = "tenant_not_in_tree"
            else:
                ok, reason = node.may_open_new_entry(lane)
                if ok:
                    allowed.append(mate)
                    continue
        result.outcomes.append(
            ShipmateOutcome(
                telegram_id=mate.telegram_id,
                handle=mate.handle or str(mate.telegram_id),
                status="skipped",
                error=reason,
            )
        )
    return allowed


async def fanout_shipmates(
    base_plan: dict[str, Any],
    *,
    tier: str,
    timeframe: str = "15m",
    is_whale: bool = True,
    hard_max_price_cents: int | None = None,
) -> FanoutResult:
    """Execute the call across every eligible Shipmate concurrently.

    ``base_plan`` is the shared member plan (ticker/side/price/contracts). Each
    Shipmate's size is ``contracts * scale_pct``, clamped by their own cash.
    A failure in one member NEVER affects another or the Admin.

    Every target must ALSO be entitled in the unified tenant tree (looked up by
    its Telegram id): a pool member missing from the tree, or paused / expired /
    revoked / Tier-1 there, is reported as skipped and never transmits.
    """
    result = FanoutResult()
    try:
        targets = get_shipmate_registry().get_execution_targets(timeframe, is_whale)
    except Exception as exc:  # noqa: BLE001 - a broken registry = no Shipmates
        logger.error("shipmate fanout: registry unavailable (%s); skipping", exc)
        return result
    if not targets:
        return result
    targets = _filter_by_tenant_tree(targets, is_whale=is_whale, result=result)
    if not targets:
        return result

    price = float(base_plan.get("price") or 0.0)
    ceiling = hard_max_price_cents
    if ceiling is None:
        try:
            ceiling = max(1, min(99, int(round(price * 100))))
        except (TypeError, ValueError):
            ceiling = 1

    tasks = [
        _execute_one(mate, base_plan, tier=tier, hard_max_cents=int(ceiling))
        for mate in targets
    ]
    settled = await asyncio.gather(*tasks, return_exceptions=True)
    for mate, item in zip(targets, settled, strict=False):
        if isinstance(item, ShipmateOutcome):
            result.outcomes.append(item)
            continue
        # Defensive: gather(return_exceptions=True) already caught it.
        detail = f"{type(item).__name__}: {str(item)[:120]}"
        logger.warning("shipmate %s raised out of band: %s", mate.handle, detail)
        result.outcomes.append(
            ShipmateOutcome(
                telegram_id=mate.telegram_id,
                handle=mate.handle or str(mate.telegram_id),
                status="error",
                error=detail,
            )
        )
    return result


__all__ = [
    "SHIPMATE_SUBMIT_TIMEOUT_SEC",
    "FanoutResult",
    "ShipmateOutcome",
    "fanout_shipmates",
]
