"""Maker-order sweeper + startup resting-order reconciliation.

Two production safety passes over resting ``post_only`` orders:

* :func:`reconcile_resting_orders` — run ONCE at startup to cancel any orphaned
  resting orders left behind by a crash/reboot (``GET /portfolio/orders`` with
  ``status=resting``, then cancel each).
* :func:`sweep_tracked_orders` — run periodically to cancel tracked resting
  orders whose :func:`btc_edge.kings_picks.account_guards.maker_sweep_decision`
  fires (near expiry / signal flip / account disabled).

Both are fault-isolated: an auth error, a missing account, or an already-closed
``404`` on cancel is logged and never raises into the caller.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from btc_edge.kings_picks.account_guards import RestingMakerTracker

logger = logging.getLogger(__name__)

DecideFn = Callable[[str, str], tuple[bool, str]]


async def reconcile_resting_orders(
    client: Any, *, account_id: str = "", tracker: RestingMakerTracker | None = None
) -> int:
    """Cancel all resting orders for one account (startup orphan cleanup).

    Returns the number of orders cancelled. Never raises: a credential error, a
    network blip, or an empty order list all resolve to a clean ``0`` / log line.
    """
    try:
        payload = await client.get_orders(status="resting")
    except Exception as exc:  # noqa: BLE001 - startup must not crash on auth/network
        logger.warning("maker reconcile: get_orders failed for %s: %s", account_id, exc)
        return 0
    orders = payload.get("orders") if isinstance(payload, dict) else None
    if not isinstance(orders, list):
        orders = []
    cancelled = 0
    for order in orders:
        if not isinstance(order, dict):
            continue
        order_id = order.get("order_id") or order.get("id")
        ticker = order.get("ticker")
        if not order_id:
            continue
        try:
            await client.cancel_order(str(order_id), ticker=ticker)
            cancelled += 1
            logger.info("maker reconcile: cancelled resting %s", order_id)
        except Exception as exc:  # noqa: BLE001 - an already-closed 404 is not fatal
            logger.info("maker reconcile: cancel %s skipped: %s", order_id, exc)
    return cancelled


async def sweep_tracked_orders(
    client: Any,
    *,
    tracker: RestingMakerTracker,
    account_id: str,
    decide: DecideFn,
) -> int:
    """Cancel tracked resting orders where ``decide(ticker, order_id)`` is truthy.

    ``decide`` returns ``(should_cancel, reason)``. The order id is popped from
    the tracker whether the cancel succeeded or the order was already gone, so a
    dead entry can never be retried forever.
    """
    cancelled = 0
    for ticker, order_id in tracker.iter_account(account_id):
        try:
            should, reason = decide(ticker, order_id)
        except Exception as exc:  # noqa: BLE001 - a bad decide callback must not loop
            logger.warning("maker sweep: decide failed for %s: %s", order_id, exc)
            continue
        if not should:
            continue
        try:
            await client.cancel_order(order_id, ticker=ticker)
            tracker.pop(account_id, ticker)
            cancelled += 1
            logger.info("maker sweep: cancelled %s (%s)", order_id, reason)
        except Exception as exc:  # noqa: BLE001 - already-closed 404 is not fatal
            tracker.pop(account_id, ticker)
            logger.info("maker sweep: %s already gone (%s): %s", order_id, reason, exc)
    return cancelled
