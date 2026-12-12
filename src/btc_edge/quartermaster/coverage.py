"""Dynamic Quartermaster Sentinel coverage from the unified tenant tree.

The Sentinel used to watch a hardcoded ``{"ADMIN", "SHIPMATE"}`` map, so every
other synced member wallet (skubycx, the tenant-vault members, ...) had NO exit
protection. :func:`make_sentinel_clients_fn` returns a zero-arg callable the
Sentinel refreshes every few minutes; it yields ``wallet_id -> KalshiClient`` for

* ``ADMIN`` (the engine's own client), and
* every tenant-tree node whose tier carries ``has_quartermaster`` and whose wallet
  credentials are verified (``wallet_auth_ok`` and a real credential source).

Coverage deliberately does NOT require ``get_eligible_tenants`` (the NEW-entry
gate): exits are never lifecycle-gated (``tenant_tree.may_exit``), so a paused or
expired member keeps exit protection for positions it already holds. Whether the
Sentinel actually acts on a covered wallet is still the member's own opt-in
(``qm_config.enabled`` + bailout / profit-lock toggles), and the crypto-series
allowlist + owned-position check apply to every wallet.

Clients are built once per wallet and reused; a builder failure simply leaves that
wallet uncovered (fail closed - never another operator's keys).
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable

logger = logging.getLogger(__name__)

ClientBuilder = Callable[[Any], Any]

_VAULT_ID_RE = re.compile(r"^USER_(\d+)$")


def sentinel_wallet_ids(store: Any = None) -> list[str]:
    """Tenant ids (excluding ADMIN) that the Sentinel should protect."""
    try:
        from btc_edge.accounts.tenant_tree import CRED_NONE, get_tenant_tree

        nodes = (store or get_tenant_tree()).list_all()
    except Exception as exc:  # noqa: BLE001 - fail closed: ADMIN-only coverage
        logger.error("sentinel coverage: tenant tree unreadable: %s", exc)
        return []
    out: list[str] = []
    for node in nodes:
        if node.is_admin:
            continue
        if not node.capabilities.has_quartermaster:
            continue
        if not node.wallet_auth_ok or str(node.credential_source) == CRED_NONE:
            continue
        out.append(str(node.tenant_id).strip().upper())
    return out


def _default_build(tenant_id: str, node_source: str | None = None) -> Any | None:
    """Build an isolated client for ``tenant_id`` from ITS OWN credentials."""
    del node_source
    tid = tenant_id.upper()
    try:
        if tid == "SHIPMATE":
            from btc_edge.kings_picks.shipmate_wallet import build_shipmate_client

            return build_shipmate_client()
        if tid == "KAIDONNO":
            from btc_edge.kings_picks.kaidonno_wallet import build_kaidonno_client

            return build_kaidonno_client()
        m = _VAULT_ID_RE.match(tid)
        if m:
            from btc_edge.kings_picks.skubycx_wallet import build_tenant_client

            return build_tenant_client(int(m.group(1)))
    except Exception as exc:  # noqa: BLE001 - one bad wallet never breaks coverage
        logger.warning("sentinel coverage: client build failed for %s: %s", tid, exc)
        return None
    logger.info("sentinel coverage: no client builder for %s; uncovered", tid)
    return None


def make_sentinel_clients_fn(
    admin_client: Any,
    *,
    prebuilt: dict[str, Any] | None = None,
    store: Any = None,
    builder: Callable[[str], Any] | None = None,
) -> Callable[[], dict[str, Any]]:
    """Return a callable producing the CURRENT ``wallet -> client`` coverage map."""
    cache: dict[str, Any] = {k.upper(): v for k, v in (prebuilt or {}).items() if v is not None}
    build = builder or _default_build

    def clients() -> dict[str, Any]:
        out: dict[str, Any] = {"ADMIN": admin_client}
        for tid in sentinel_wallet_ids(store):
            if tid not in cache:
                client = build(tid)
                if client is None:
                    continue
                cache[tid] = client
            out[tid] = cache[tid]
        return out

    return clients


__all__ = ["make_sentinel_clients_fn", "sentinel_wallet_ids"]
