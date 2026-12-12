"""SKUBYCX (@skubycx) execution wallet — tenant-vault-backed Kalshi credentials.

Unlike the STATIC lanes (PARTNER / SHIPMATE / KAIDONNO) which read ``KALSHI_*_*``
from ``.env``, the full-access tenant ``@skubycx`` (6141174343) resolves its OWN
key id + private key from the encrypted tenant vault (``data/tenants.db``) via
:func:`btc_edge.kings_picks.tenants.resolve_kalshi_credentials`. This guarantees
strict per-user credential isolation: skubycx never inherits the admin / partner /
shipmate / kaidonno keys, and vice-versa.

The module mirrors :mod:`btc_edge.kings_picks.kaidonno_wallet` so skubycx has the
exact same build-client + fetch-balance surface as every other execution wallet,
just sourced from the tenant vault instead of ``.env``.
"""

from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

DEMO_BASE_URL = "https://external-api.demo.kalshi.co/trade-api/v2"
LIVE_BASE_URL = "https://external-api.kalshi.com/trade-api/v2"

#: Canonical full-access tenant (mirrors ``tenants.SKUBCYCX_USER_ID`` / rbac).
SKUBYCX_USER_ID = 6141174343
SKUBYCX_USERNAME = "skubycx"


def _base_url() -> str:
    """Mirror the primary account's environment (demo vs live)."""
    raw = os.getenv("KALSHI_USE_DEMO")
    if raw is None:
        try:
            from btc_edge.config import get_settings

            use_demo = bool(get_settings().kalshi_use_demo)
        except Exception:  # noqa: BLE001 - config must never break execution
            use_demo = False
    else:
        use_demo = raw.strip().lower() in {"true", "1", "yes", "on"}
    return DEMO_BASE_URL if use_demo else LIVE_BASE_URL


def build_tenant_client(user_id: Any) -> Any | None:
    """Build an isolated KalshiClient for ``user_id`` from its OWN vault creds.

    Returns ``None`` when the tenant has no bound/verified credentials (so callers
    fail closed and never fall back to another operator's keys).
    """
    try:
        from btc_edge.kings_picks.tenants import resolve_kalshi_credentials
        from btc_edge.connectors.kalshi_client import KalshiClient, KalshiSigner
    except Exception as exc:  # noqa: BLE001 - deps must never crash the caller
        logger.warning("tenant client deps unavailable: %s", exc)
        return None
    try:
        creds = resolve_kalshi_credentials(user_id)
    except Exception as exc:  # noqa: BLE001 - a broken vault fails closed
        logger.warning("tenant credential lookup failed for %s: %s", user_id, exc)
        return None
    if creds is None:
        logger.warning("tenant %s has no verified keys (KEYS_PENDING)", user_id)
        return None
    key_id, pem = creds
    try:
        return KalshiClient(
            signer=KalshiSigner(key_id, pem), base_url=_base_url(),
            account_label=f"USER_{user_id}",
        )
    except Exception as exc:  # noqa: BLE001 - a bad key must not raise
        logger.warning("tenant client build failed for %s: %s", user_id, exc)
        return None


def build_skubycx_client() -> Any | None:
    """Build an isolated KalshiClient bound to @skubycx's own vault credentials."""
    return build_tenant_client(SKUBYCX_USER_ID)


class _TenantStateView:
    """A minimal ``KaidonnoState``-shaped view over a full-tier tenant profile.

    The base ``KaidonnoWalletExecutor`` reads ``state.enabled`` /
    ``state.max_bet_usd`` / ``state.normal_alloc_pct`` /
    ``state.experimental_alloc_pct``. This view maps those onto the tenant's
    ``AutonomousWagerConfig`` so a full-tier tenant inherits the identical sizing
    path without a bespoke state file.
    """

    def __init__(self, profile: Any) -> None:
        self._profile = profile

    @property
    def enabled(self) -> bool:
        return bool(getattr(getattr(self._profile, "wager", None), "armed", False))

    @property
    def max_bet_usd(self) -> float:
        return float(getattr(getattr(self._profile, "wager", None), "max_position_usd", 0.0) or 0.0)

    @property
    def normal_alloc_pct(self) -> float:
        return 0.50

    @property
    def experimental_alloc_pct(self) -> float:
        return 0.25


class _TenantStateStore:
    """A ``KaidonnoStateStore``-shaped shim that reads a tenant from the vault."""

    def __init__(self, user_id: int) -> None:
        self.user_id = int(user_id)

    def get(self) -> _TenantStateView:
        from btc_edge.kings_picks.tenants import TenantProfile, get_tenant_registry

        profile = get_tenant_registry().get(self.user_id)
        if profile is None:
            # Missing tenant -> fail closed (disarmed).
            profile = TenantProfile(user_id=self.user_id, username="")
        return _TenantStateView(profile)


def build_skubycx_executor(
    client: Any | None = None,
    wallet_config_store: Any = None,
    score_store: Any = None,
    user_id: int | None = None,
) -> Any:
    """Build a ``KaidonnoWalletExecutor`` subclass configured for the @skubycx lane.

    Overrides ONLY the account-specific seams (``ACCOUNT_KEY`` / ``ACCOUNT_ID`` /
    ``_build_client`` / ``_get_state_store``), so @skubycx inherits the entire
    fault-isolated planning / sizing / submission path unchanged while resolving
    its OWN credentials from the encrypted tenant vault.
    """
    from btc_edge.kings_picks.kaidonno_wallet import KaidonnoWalletExecutor

    uid = int(user_id or SKUBYCX_USER_ID)

    class _SkubycxLane(KaidonnoWalletExecutor):
        ACCOUNT_KEY = f"USER_{uid}"
        # Per-tenant UNIQUE lease namespace. The old code hardcoded
        # ``SKUBYCX_ACCOUNT_ID`` ("kalshi-skubycx") for EVERY tenant, so two
        # tenants firing the same whale call collided on the ticker lease and the
        # second was rejected with "ticker lease held by another engine" — a real
        # money bug that silently blocked e.g. Calledtoclose while skubycx filled.
        ACCOUNT_ID = f"kalshi-tenant-{uid}"

        def _build_client(self) -> Any | None:
            return build_tenant_client(uid)

        def _get_state_store(self) -> _TenantStateStore:
            if self._state_store is None:
                self._state_store = _TenantStateStore(uid)
            return self._state_store

    return _SkubycxLane(
        client=client,
        wallet_config_store=wallet_config_store,
        score_store=score_store,
    )


async def skubycx_fetch_balance(client: Any | None) -> tuple[float, float]:
    """Return ``(equity, cash)`` for the @skubycx wallet (0.0, 0.0 on failure)."""
    if client is None:
        return 0.0, 0.0
    try:
        data = await client.get_balance()
        cash_cents = data.get("balance")
        if cash_cents is not None:
            cash = float(cash_cents) / 100.0
            equity = cash + (float(data.get("portfolio_value") or 0) / 100.0)
            return equity, cash
        dollars = data.get("balance_dollars")
        if dollars is not None:
            return float(dollars), float(dollars)
    except Exception as exc:  # noqa: BLE001 - a balance read must never raise
        logger.error("Failed to fetch skubycx balance: %s", exc)
    return 0.0, 0.0


__all__ = [
    "DEMO_BASE_URL",
    "LIVE_BASE_URL",
    "SKUBYCX_USERNAME",
    "SKUBYCX_USER_ID",
    "build_skubycx_client",
    "build_skubycx_executor",
    "build_tenant_client",
    "skubycx_fetch_balance",
]
