"""Regression tests for the Kalshi cancel/reconcile path.

Background — the 2026-11-10 10:01 whale-call failure
----------------------------------------------------
``KXBTC15M-26NOV101015-15`` aborted with::

    ORDER REJECTED (cancel of order 01a1c5fa-... not confirmed
    (status=unknown, cancel_status=none); refusing to retry)

The live log proved the cancel had actually SUCCEEDED::

    POST   /portfolio/events/orders                       -> 201 Created
    GET    /portfolio/orders/{id}                         -> 404   (21ms later)
    DELETE /portfolio/events/orders/{id}?market_ticker=.. -> 200 OK
    GET    /portfolio/orders/{id}                         -> 404
    reconciled: status=unknown cancel_status=none confirmed=False

Two independent defects combined:

1. **Read-after-write 404.** ``GET /portfolio/orders/{id}`` does not know about a
   just-created order for a beat, so the authoritative read returned 404 and the
   reconciliation concluded "indeterminate".
2. **V2 ``*_fp`` field names.** The V2 payload reports counts as fixed-point
   STRINGS (``"fill_count_fp": "3.00"``, ``"remaining_count_fp": "0.00"``) and
   carries no legacy ``filled_count``/``remaining_count`` key at all. The parser
   read only the legacy names, so a FILLED order looked like 0 contracts and a
   fully-cancelled order never showed ``remaining == 0``.

Every one of the 4 reconciliations in the whole log history reported
``status=unknown ... confirmed=False`` — this was systemic, not a one-off.
"""

from __future__ import annotations

import asyncio
from typing import Any

from btc_edge.connectors.kalshi_client import (
    KalshiClient,
    _order_count,
    _order_remaining,
)

# The exact order/payload from the incident.
FAILED_ORDER_ID = "01a1c5fa-a808-7d30-8a5a-f6e79b78a114"
FAILED_TICKER = "KXBTC15M-26NOV101015-15"


class _FakeResponse:
    def __init__(self, code: int) -> None:
        self.status_code = code
        self.text = '{"error":{"code":"not_found","message":"not found"}}'


class _HTTPError(Exception):
    """Minimal stand-in for ``httpx.HTTPStatusError`` (needs ``.response``)."""

    def __init__(self, code: int) -> None:
        super().__init__(f"HTTP {code}")
        self.response = _FakeResponse(code)


class _CancelClient(KalshiClient):
    """Stub client that replays the incident's exact exchange behaviour.

    ``__init__`` deliberately does not call ``super().__init__`` (matching the
    convention in ``test_audit_safety_regressions.py``) — only the overridden
    methods below are exercised.
    """

    def __init__(
        self,
        *,
        cancel_ok: bool = True,
        order_payload: dict[str, Any] | None = None,
        order_404: bool = False,
        resting: list[dict[str, Any]] | None = None,
        resting_raises: bool = False,
        fills: list[dict[str, Any]] | None = None,
    ) -> None:
        self._cancel_ok = cancel_ok
        self._order_payload = order_payload
        self._order_404 = order_404
        self._resting = resting if resting is not None else []
        self._resting_raises = resting_raises
        self._fills = fills if fills is not None else []
        self.order_reads = 0
        self.resting_reads = 0

    async def _cancel_order_for(self, order_id: str, ticker: str | None) -> dict[str, Any]:
        if not self._cancel_ok:
            raise _HTTPError(404)
        # A successful cancel legitimately answers 204 / an empty 200 body.
        return {}

    async def get_order(self, order_id: str) -> dict[str, Any]:
        self.order_reads += 1
        if self._order_404 or self._order_payload is None:
            raise _HTTPError(404)
        return {"order": self._order_payload}

    async def get_orders(
        self, ticker: str | None = None, status: str | None = None
    ) -> dict[str, Any]:
        self.resting_reads += 1
        if self._resting_raises:
            raise RuntimeError("order list unavailable")
        return {"orders": self._resting}

    async def get_fills(self, ticker: str | None = None, limit: int = 100) -> dict[str, Any]:
        return {"fills": self._fills}


# --- Defect 2: the V2 ``*_fp`` field names --------------------------------


def test_order_count_reads_v2_fixed_point_fill_fields():
    """A V2 FILLED order must never be reported as 0 contracts."""
    assert _order_count({"fill_count_fp": "3.00"}) == 3
    assert _order_count({"fill_count_fp": "0.00"}) == 0
    # The legacy shapes must keep working.
    assert _order_count({"filled_count": 2}) == 2
    assert _order_count({"yes_fill_count": 1, "no_fill_count": 4}) == 1
    assert _order_count({}) == 0


def test_order_remaining_reads_v2_fixed_point_remaining_field():
    """``None`` (never-said) must stay distinct from a real ``0``."""
    assert _order_remaining({"remaining_count_fp": "0.00"}) == 0
    assert _order_remaining({"remaining_count_fp": "2.00"}) == 2
    assert _order_remaining({"remaining_count": 5}) == 5
    assert _order_remaining({}) is None


# --- Defect 1: read-after-write 404 on the authoritative read -------------


def test_successful_cancel_with_by_id_404_is_confirmed_off_book():
    """THE INCIDENT: cancel HTTP 200 + by-id 404 + not in resting list.

    The exchange accepted the cancel and the order is provably absent from the
    book, so the unfilled remainder may be retried. Before the fix this raised
    ``RuntimeError(... refusing to retry)`` and the whole whale call was dropped.
    """
    client = _CancelClient(cancel_ok=True, order_404=True, resting=[])

    recon = asyncio.run(
        client.reconcile_order(FAILED_ORDER_ID, FAILED_TICKER, requested_count=3)
    )

    assert recon.cancel_confirmed is True, "a 2xx cancel + off-book order must confirm"
    assert recon.filled_complete is False
    assert recon.filled_count == 0
    assert recon.remaining_unfilled_count == 3
    # The by-id read must have been retried to ride out the propagation lag.
    assert client.order_reads == 3
    assert client.resting_reads == 1


def test_resting_order_is_never_confirmed_even_after_2xx_cancel():
    """SAFETY: if the order is still on the book, never confirm -> no duplicate."""
    client = _CancelClient(
        cancel_ok=True,
        order_404=True,
        resting=[{"order_id": FAILED_ORDER_ID, "status": "resting"}],
    )

    recon = asyncio.run(
        client.reconcile_order(FAILED_ORDER_ID, FAILED_TICKER, requested_count=3)
    )

    assert recon.cancel_confirmed is False
    assert recon.filled_complete is False


def test_unreadable_resting_list_is_treated_as_unknown_not_gone():
    """SAFETY: a failed list lookup must NOT look like proof the order is gone."""
    client = _CancelClient(cancel_ok=True, order_404=True, resting_raises=True)

    recon = asyncio.run(
        client.reconcile_order(FAILED_ORDER_ID, FAILED_TICKER, requested_count=3)
    )

    assert recon.cancel_confirmed is False


def test_failed_cancel_never_confirms_even_when_order_is_absent():
    """SAFETY: a non-2xx cancel means we could not cancel -> never retry."""
    client = _CancelClient(cancel_ok=False, order_404=True, resting=[])

    recon = asyncio.run(
        client.reconcile_order(FAILED_ORDER_ID, FAILED_TICKER, requested_count=3)
    )

    assert recon.cancel_confirmed is False


# --- Real V2 payloads end-to-end ------------------------------------------


def test_real_canceled_v2_payload_confirms():
    """The exact payload the incident order returns today (status=canceled)."""
    client = _CancelClient(
        cancel_ok=True,
        order_payload={
            "order_id": FAILED_ORDER_ID,
            "ticker": FAILED_TICKER,
            "status": "canceled",
            "initial_count_fp": "3.00",
            "fill_count_fp": "0.00",
            "remaining_count_fp": "0.00",
        },
    )

    recon = asyncio.run(
        client.reconcile_order(FAILED_ORDER_ID, FAILED_TICKER, requested_count=3)
    )

    assert recon.cancel_confirmed is True
    assert recon.filled_count == 0
    assert recon.remaining_unfilled_count == 3
    # A clean by-id read must not fall through to the resting-list lookup.
    assert client.resting_reads == 0


def test_real_filled_v2_payload_reports_filled_not_unfilled():
    """SAFETY: a FILLED V2 order must be a fill, never an 'unfilled' retry."""
    client = _CancelClient(
        cancel_ok=False,
        order_payload={
            "order_id": FAILED_ORDER_ID,
            "ticker": FAILED_TICKER,
            "status": "executed",
            "initial_count_fp": "3.00",
            "fill_count_fp": "3.00",
            "remaining_count_fp": "0.00",
        },
    )

    recon = asyncio.run(
        client.reconcile_order(FAILED_ORDER_ID, FAILED_TICKER, requested_count=3)
    )

    assert recon.filled_complete is True
    assert recon.filled_count == 3
    assert recon.remaining_unfilled_count == 0
    assert recon.cancel_confirmed is True

