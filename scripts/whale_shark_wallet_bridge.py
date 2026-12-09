"""Wallet bridge: connects Whale Shark's injectable hooks to the platform wallet/Kalshi.

Lives in ``scripts/`` (NOT inside the lane package) on purpose: it imports
``kings_picks.wallet_store`` which the lane isolation contract forbids the lane
itself from importing. The lane only ever sees plain callables:

* ``wallet_balance_source`` -> async ``() -> float`` (spendable USD)
* ``order_lookup``          -> async ``(client_order_id) -> dict | None``

FAIL-CLOSED: any error reading the balance returns ``0.0`` (the sizer then skips
every trade) -- never a stale or guessed figure. ``order_lookup`` re-raises so the
engine can tell "order does not exist" (None) from "could not check" (exception).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)


def _cents(payload: Any) -> int | None:
    """Available cash in integer cents from a Kalshi balance payload."""
    if not isinstance(payload, dict):
        return None
    try:
        raw = payload.get("balance")
        if raw is not None:
            return max(0, int(round(float(str(raw).strip()))))
        dollars = payload.get("balance_dollars")
        if dollars is not None:
            return max(0, int(round(float(dollars) * 100)))
    except (TypeError, ValueError):
        return None
    return None


def locked_reserve_fraction(wallet_store: Any, account_key: str | None) -> float:
    """The account's locked-reserve fraction (0..0.95), 0.0 if unknown."""
    if wallet_store is None or not account_key:
        return 0.0
    try:
        cfg = wallet_store.get(account_key)
    except Exception as exc:  # noqa: BLE001 - a wallet-store hiccup must not crash the bridge
        logger.warning("wallet bridge: wallet_store.get failed: %s", exc)
        return 1.0  # unknown reserve -> assume fully locked (fail closed)
    if cfg is None:
        return 0.0
    return min(0.95, max(0.0, float(getattr(cfg, "locked_reserve_pct", 0.0) or 0.0)))


def make_wallet_balance_source(
    kalshi_client: Any, *, wallet_store: Any | None = None, account_key: str | None = None,
) -> Callable[[], Awaitable[float]]:
    """Spendable USD = Kalshi cash x (1 - locked reserve). Fails closed to 0.0."""

    async def _source() -> float:
        try:
            payload = await kalshi_client.get_balance(force=True, strict=True)
            cents = _cents(payload)
            if cents is None:
                logger.error("wallet bridge: unparseable balance payload")
                return 0.0
            reserve = locked_reserve_fraction(wallet_store, account_key)
            return round(cents / 100.0 * (1.0 - reserve), 2)
        except Exception as exc:  # noqa: BLE001 - fail closed
            logger.error("wallet bridge: balance read failed, failing closed: %s", exc)
            return 0.0

    return _source


def make_order_lookup(kalshi_client: Any) -> Callable[[str], Awaitable[dict[str, Any] | None]]:
    """``client_order_id`` -> exchange order (or ``None`` if it does not exist)."""

    async def _lookup(client_order_id: str) -> dict[str, Any] | None:
        return await kalshi_client.get_order_by_client_id(client_order_id)

    return _lookup


__all__ = ["locked_reserve_fraction", "make_order_lookup", "make_wallet_balance_source"]
