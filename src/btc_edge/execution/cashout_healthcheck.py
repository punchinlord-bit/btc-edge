"""Startup + periodic credential/balance healthcheck for active Kalshi wallets.

A stale/removed wallet key fails with HTTP ``401``/``403`` on the very first signed
call. That failure must be surfaced BEFORE a market window opens (not discovered
mid-exit), so the operator can fix the key while there is still time. This module
provides a single :func:`check_wallet_auth` that every active account's runner can
call at startup and on a periodic cadence.

The check deliberately does NOT swallow auth failures: a ``401``/``403`` is returned
as a structured, machine-readable result (and logged) so the caller can alert and halt
rather than silently continuing with a wallet that can no longer place OR close an
order.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

#: Status codes that are terminal auth failures (never transient).
AUTH_FAILURE_STATUSES = (401, 403)


class AuthHealth:
    """Structured result of one wallet auth check."""

    def __init__(
        self,
        ok: bool,
        account: str = "",
        reason: str = "",
        http_status: int | None = None,
        balance_cents: int | None = None,
    ) -> None:
        self.ok = ok
        self.account = account
        self.reason = reason
        self.http_status = http_status
        self.balance_cents = balance_cents

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "account": self.account,
            "reason": self.reason,
            "http_status": self.http_status,
            "balance_cents": self.balance_cents,
        }


def _balance_cents(payload: Any) -> int | None:
    """Available cash in integer cents from a Kalshi ``GET /portfolio/balance`` body."""
    if not isinstance(payload, dict):
        return None
    raw = payload.get("balance")
    if raw is not None:
        try:
            return max(0, int(round(float(str(raw).strip()))))
        except (TypeError, ValueError):
            return None
    dollars = payload.get("balance_dollars")
    if dollars is not None:
        try:
            return max(0, int(round(float(dollars) * 100)))
        except (TypeError, ValueError):
            return None
    return None


async def check_wallet_auth(
    client: Any,
    account: str,
    *,
    timeout_s: float = 10.0,
) -> AuthHealth:
    """Verify ``client`` can authenticate and read its balance.

    A successful ``GET /portfolio/balance`` proves the ``KALSHI-ACCESS-KEY`` and
    private-key signature are still valid. Returns :class:`AuthHealth`; never raises —
    the caller decides whether to halt on ``ok=False``.
    """
    import asyncio

    try:
        payload = await asyncio.wait_for(client.get_balance(force=True), timeout=timeout_s)
    except TimeoutError:
        return AuthHealth(False, account, "timeout", None, None)
    except Exception as exc:  # noqa: BLE001 - classify, don't crash the runner
        status = getattr(exc, "status_code", None)
        # httpx.HTTPStatusError carries the code on ``.response.status_code``.
        resp = getattr(exc, "response", None)
        if status is None and resp is not None:
            status = getattr(resp, "status_code", None)
        status = int(status) if status is not None else None
        reason = (
            "auth_failed"
            if status in AUTH_FAILURE_STATUSES
            else f"request_error_{type(exc).__name__}"
        )
        logger.error(
            "wallet auth healthcheck failed for %s (status=%s, reason=%s): %s",
            account, status, reason, exc,
        )
        return AuthHealth(False, account, reason, status, None)

    cents = _balance_cents(payload)
    if cents is None:
        logger.warning(
            "wallet auth healthcheck for %s: authenticated but balance unparseable", account
        )
        return AuthHealth(False, account, "balance_unparseable", 200, None)
    return AuthHealth(True, account, "ok", 200, cents)


def healthcheck_ok(health: AuthHealth) -> bool:
    return bool(health.ok)


__all__ = ["AUTH_FAILURE_STATUSES", "AuthHealth", "check_wallet_auth", "healthcheck_ok"]
