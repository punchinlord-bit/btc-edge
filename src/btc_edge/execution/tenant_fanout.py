"""Per-tenant Kalshi client cache + isolated Shark fanout handoff.

Each full-tier tenant gets its OWN ``KalshiClient`` built from its OWN encrypted
vault credentials (``tenants.resolve_kalshi_credentials``) — never the admin /
partner / shipmate / kaidonno keys. Clients are cached keyed by ``tenant_id`` and
invalidated when the credential fingerprint changes, so a tenant that re-binds its
keys gets a fresh client without a process restart.

The submit dispatcher routes each actionable Shark signal to the tenant's client
with ``(tenant_id, ticker, signal_id)`` idempotency, bounded rate-limit-safe
dispatch and full fault isolation: one tenant's error / 429 / timeout can never
block ADMIN, PARTNER or another tenant.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

SubmitFn = Callable[..., Awaitable[dict[str, Any]]]

#: SQLite file for per-tenant order attempts / fills / skips / settlements.
DEFAULT_TENANT_FANOUT_DB = "data/tenant_fanout.db"

# --- per-tenant client cache -------------------------------------------------
#: ``user_id -> (credential_fingerprint, KalshiClient)``.
_clients: dict[int, tuple[str, Any]] = {}
_clients_lock = threading.RLock()


def tenant_user_id(account_key: Any) -> int | None:
    """Parse the numeric ``user_id`` out of a ``USER_<id>`` account key."""
    key = str(account_key or "").strip().upper()
    if not key.startswith("USER_"):
        return None
    try:
        return int(key.split("_", 1)[1])
    except (ValueError, IndexError):
        return None


def _credential_fingerprint(user_id: int) -> str | None:
    """A stable hash of the tenant's key id + PEM so cache entries invalidate."""
    try:
        from btc_edge.kings_picks.tenants import resolve_kalshi_credentials

        creds = resolve_kalshi_credentials(user_id)
    except Exception as exc:  # noqa: BLE001 - a broken vault fails closed
        logger.warning("tenant fanout: credential lookup failed for %s: %s", user_id, exc)
        return None
    if creds is None:
        return None
    key_id, pem = creds
    return hashlib.sha256((str(key_id) + "\0" + str(pem)).encode("utf-8")).hexdigest()


def tenant_client(user_id: int) -> tuple[Any | None, str]:
    """Return ``(client, reason)`` for a tenant, cached + invalidated on cred change.

    ``reason`` is ``""`` on success or a structured skip reason on failure, so the
    caller can record it verbatim instead of logging an opaque exception.
    """
    try:
        from btc_edge.kings_picks.tenants import (
            ROLE_SHIPMATE_FULL,
            get_tenant_registry,
            is_live_ready,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("tenant fanout: tenant deps unavailable: %s", exc)
        return None, "deps_unavailable"

    try:
        profile = get_tenant_registry().get(int(user_id))
    except Exception as exc:  # noqa: BLE001
        logger.error("tenant fanout: registry lookup failed for %s: %s", user_id, exc)
        return None, "registry_error"
    if profile is None:
        return None, "not_registered"
    if getattr(profile, "role", "") != ROLE_SHIPMATE_FULL:
        return None, "not_full_tier"
    if not bool(getattr(getattr(profile, "wager", None), "armed", False)):
        return None, "not_armed"
    if not is_live_ready(user_id):
        return None, "keys_missing"

    fingerprint = _credential_fingerprint(user_id)
    if fingerprint is None:
        return None, "keys_missing"

    with _clients_lock:
        cached = _clients.get(user_id)
        if cached is not None and cached[0] == fingerprint:
            return cached[1], ""
        try:
            from btc_edge.kings_picks.skubycx_wallet import build_tenant_client

            client = build_tenant_client(user_id)
        except Exception as exc:  # noqa: BLE001 - one tenant never blocks the rest
            logger.error("tenant fanout: client build failed for %s: %s", user_id, exc)
            return None, "client_build_failed"
        if client is None:
            return None, "client_build_failed"
        _clients[user_id] = (fingerprint, client)
        logger.info("tenant fanout: cached client for tenant %s", user_id)
        return client, ""


def invalidate_tenant_client(user_id: int) -> None:
    """Drop a tenant's cached client (e.g. after a credential re-bind)."""
    with _clients_lock:
        _clients.pop(int(user_id), None)


# --- idempotency + persistence ----------------------------------------------
_TENANT_FANOUT_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS tenant_fanout_orders (
        tenant_id INTEGER NOT NULL,
        ticker TEXT NOT NULL,
        signal_id TEXT NOT NULL,
        side TEXT NOT NULL,
        count INTEGER NOT NULL,
        price_cents INTEGER NOT NULL,
        status TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        order_id TEXT,
        filled_count INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        settled_at REAL,
        settlement_status TEXT,
        net_pnl_cents INTEGER,
        PRIMARY KEY (tenant_id, ticker, signal_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_tenant_fanout_tenant "
    "ON tenant_fanout_orders(tenant_id, created_at)",
    "CREATE TABLE IF NOT EXISTS tenant_fanout_flip_claims ("
    "claim_key TEXT PRIMARY KEY, claimed_at REAL NOT NULL)",
)


class TenantFanoutStore:
    """SQLite ledger for per-tenant Shark order attempts / fills / skips / settlements.

    The composite primary key ``(tenant_id, ticker, signal_id)`` IS the idempotency
    guarantee: ``record_attempt`` uses ``INSERT OR IGNORE`` and returns ``False`` on
    a duplicate, so a replayed signal tick can never double-submit a tenant.
    """

    def __init__(self, path: str | Path = DEFAULT_TENANT_FANOUT_DB) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            for statement in _TENANT_FANOUT_SCHEMA:
                self._conn.execute(statement)
            self._conn.commit()

    def record_attempt(
        self,
        *,
        tenant_id: int,
        ticker: str,
        signal_id: str,
        side: str,
        count: int,
        price_cents: int,
        status: str,
        reason: str = "",
        order_id: str | None = None,
        filled_count: int = 0,
    ) -> bool:
        """Persist an attempt. Returns ``False`` when ``(tenant_id, ticker, signal_id)``
        already exists (a duplicate signal tick — the caller must skip it)."""
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO tenant_fanout_orders "
                "(tenant_id, ticker, signal_id, side, count, price_cents, status, "
                "reason, order_id, filled_count, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    int(tenant_id),
                    str(ticker).strip().upper(),
                    str(signal_id or ""),
                    str(side),
                    int(count),
                    int(price_cents),
                    str(status),
                    str(reason)[:200],
                    str(order_id) if order_id else None,
                    int(filled_count or 0),
                    time.time(),
                ),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def claim(self, key: str) -> bool:
        """Atomic idempotency claim for an arbitrary string key.

        ``INSERT OR IGNORE`` on a primary-keyed table makes the claim atomic, so
        concurrent flip fanouts / retries can never double-execute. Returns
        ``True`` on first claim, ``False`` when the key is already claimed.
        """
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO tenant_fanout_flip_claims (claim_key, claimed_at) "
                "VALUES (?,?)",
                (str(key), time.time()),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def release(self, key: str) -> bool:
        """Drop an idempotency claim so a FAILED/unconfirmed attempt can retry.

        The claim must stay sticky for a *completed* flip leg / accepted order, but
        a failed or unconfirmed order submission (network error, ``filled == 0``,
        rejected) must NOT permanently consume the key — otherwise a re-delivered
        signal can never be retried. Returns ``True`` if a claim was removed.
        """
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM tenant_fanout_flip_claims WHERE claim_key=?", (str(key),)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def settle(
        self,
        *,
        tenant_id: int,
        ticker: str,
        signal_id: str,
        settlement_status: str,
        net_pnl_cents: int | None = None,
    ) -> bool:
        """Stamp the settlement outcome on an existing attempt row."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE tenant_fanout_orders SET settlement_status=?, net_pnl_cents=?, "
                "settled_at=? WHERE tenant_id=? AND ticker=? AND signal_id=?",
                (
                    str(settlement_status),
                    int(net_pnl_cents) if net_pnl_cents is not None else None,
                    time.time(),
                    int(tenant_id),
                    str(ticker).strip().upper(),
                    str(signal_id or ""),
                ),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_store: TenantFanoutStore | None = None
_store_lock = threading.RLock()


def get_tenant_fanout_store() -> TenantFanoutStore:
    """Process-wide tenant fanout ledger."""
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = TenantFanoutStore()
    return _store


# --- submit dispatcher ------------------------------------------------------
def _tenant_tree_entry_gate(account: str, owner_lane: str) -> tuple[bool, str]:
    """``(allowed, reason)`` from the unified tenant tree for one tenant BUY."""
    try:
        from btc_edge.accounts.tenant_tree import LANE_KRAKEN, LANE_SHARK, may_open_new_entry
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.error("tenant tree unavailable; blocking tenant entry: %s", exc)
        return False, "tenant_tree_unavailable"
    lane = LANE_KRAKEN if str(owner_lane).lower() == "kraken" else LANE_SHARK
    return may_open_new_entry(account, lane)


async def tenant_submit(
    account_key: Any,
    ticker: str,
    side: str,
    count: int,
    price: float,
    *,
    maker_only: bool = False,
    client_order_id: str | None = None,
    signal_id: str = "",
    p_win: float | None = None,
    min_edge: float = 0.0,
    owner_lane: str = "shark",
    flip: bool = False,
) -> dict[str, Any]:
    """Route ONE Shark/Kraken BUY to a tenant's OWN client (fully fault-isolated).

    Never raises: a missing tenant, missing keys, a disabled wallet, or a network
    error all return a structured ``{status, reason}`` dict instead of aborting the
    fanout. ``SHARK_TEST_MODE=1`` is applied upstream in ``risk_gate`` (1 contract).

    ``owner_lane`` (``"shark"`` default, ``"kraken"`` from the Kraken copy-bot)
    keys the shared cross-lane DIRECTIONAL lease on this tenant's wallet, so a
    paying tenant can never be self-hedged by two lanes on one ticker. A refusal
    returns ``{"status": "skipped", "reason": "SKIP:..."}``. ``flip=True`` is
    only for a verified sell-and-flip (replaces this lane's own pre-flip leg).
    """
    from btc_edge.execution.exposure_lock import (
        acquire_directional_lease,
        release_directional_lease_if_unfilled,
    )

    account = str(account_key or "").strip().upper()
    user_id = tenant_user_id(account)
    if user_id is None:
        return {"status": "skipped", "reason": "not_tenant", "account": account}

    # Unified tenant tree: a NEW entry needs an active, auto-trade tier entitled
    # to this lane with verified wallet auth. Fails CLOSED (an unreadable tree or
    # a tenant missing from it never buys). ``tenant_exit`` is never gated.
    tree_ok, tree_reason = _tenant_tree_entry_gate(account, owner_lane)
    if not tree_ok:
        logger.info("tenant submit blocked by tenant tree: %s %s (%s)", account, owner_lane, tree_reason)
        return {"status": "skipped", "reason": tree_reason, "account": account, "tenant_id": user_id}

    client, reason = tenant_client(user_id)
    if client is None:
        return {"status": "skipped", "reason": reason, "account": account, "tenant_id": user_id}

    dir_owner, dir_reason = acquire_directional_lease(
        account, str(ticker), side, owner_lane, flip=flip
    )
    if dir_owner is None:
        logger.info("tenant submit skipped: %s on %s %s (%s)", dir_reason, account, ticker, owner_lane)
        return {
            "status": "skipped",
            "reason": dir_reason,
            "account": account,
            "tenant_id": user_id,
        }

    try:
        resp = await client.submit_guaranteed_order(
            ticker=str(ticker),
            side="yes" if str(side).lower() in ("up", "yes") else "no",
            action="buy",
            count=int(count),
            price=float(price),
            maker_first=bool(maker_only),
            client_order_id=client_order_id,
            lane="shark",
            min_edge=float(min_edge),
            p_win=p_win,
            bypass_exposure_cap=False,
        )
    except Exception as exc:  # noqa: BLE001 - fault isolation per tenant
        # Explicit 4xx only; a timeout / 5xx keeps the lease (may have filled).
        release_directional_lease_if_unfilled(account, str(ticker), dir_owner, exc=exc)
        return {"status": "error", "reason": str(exc)[:160], "account": account, "tenant_id": user_id}

    # Release the directional lease ONLY on a confirmed zero fill.
    release_directional_lease_if_unfilled(account, str(ticker), dir_owner, resp=resp)
    order = (resp.get("order") or resp) if isinstance(resp, dict) else {}
    order_id = order.get("order_id")
    status = str(order.get("status") or "").lower()
    filled = 0
    for key in ("filled_count", "filled_contracts", "yes_fill_count", "no_fill_count"):
        try:
            filled = int(order.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if filled:
            break
    return {
        "status": status or "placed",
        "account": account,
        "tenant_id": user_id,
        "order_id": order_id,
        "filled_count": filled,
        "resp": resp if isinstance(resp, dict) else {},
    }


async def tenant_exit(
    account_key: Any,
    ticker: str,
    side: str,
    count: int,
    price: float,
    *,
    client_order_id: str | None = None,
    signal_id: str = "",
) -> dict[str, Any]:
    """Route ONE reduce-only SELL (exit) to a tenant's OWN client.

    Flattens the tenant's held contracts on ``ticker``/``side`` with
    ``reduce_only=True`` + ``order_type="ioc"`` (``immediate_or_cancel``) so a thin
    book can never leave the tenant stuck holding a partial/opposite position and
    can never accidentally open a fresh long. Fault-isolated: never raises.
    """
    account = str(account_key or "").strip().upper()
    user_id = tenant_user_id(account)
    if user_id is None:
        return {"status": "skipped", "reason": "not_tenant", "account": account}

    client, reason = tenant_client(user_id)
    if client is None:
        return {"status": "skipped", "reason": reason, "account": account, "tenant_id": user_id}

    try:
        resp = await client.create_order(
            ticker=str(ticker),
            side="yes" if str(side).lower() in ("up", "yes") else "no",
            action="sell",
            count=int(count),
            price=float(price),
            order_type="ioc",
            reduce_only=True,
            client_order_id=client_order_id,
        )
    except Exception as exc:  # noqa: BLE001 - fault isolation per tenant
        return {"status": "error", "reason": str(exc)[:160], "account": account, "tenant_id": user_id}

    order = (resp.get("order") or resp) if isinstance(resp, dict) else {}
    order_id = order.get("order_id")
    status = str(order.get("status") or "").lower()
    filled = 0
    for key in ("filled_count", "filled_contracts", "yes_fill_count", "no_fill_count"):
        try:
            filled = int(order.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if filled:
            break
    return {
        "status": status or "placed",
        "account": account,
        "tenant_id": user_id,
        "order_id": order_id,
        "filled_count": filled,
        "resp": resp if isinstance(resp, dict) else {},
    }


async def tenant_position(account_key: Any, ticker: str, side: str) -> int:
    """Fault-isolated held-contract reader for a tenant's closing side.

    Queries the tenant's OWN client ``get_positions()`` and sums the currently
    held contract count for ``ticker``/``side`` (Kalshi V2 reports a signed
    fixed-point ``position_fp`` string: positive = YES, negative = NO; legacy
    ``yes``/``no`` integer fields are also honoured). Returns ``int >= 0``.

    Raises on failure (missing tenant / keys / network / malformed payload) so the
    caller can ABORT the flip for that tenant only — never block the rest.
    """
    user_id = tenant_user_id(account_key)
    if user_id is None:
        raise ValueError("not_tenant")
    client, reason = tenant_client(user_id)
    if client is None:
        raise RuntimeError(reason or "no_client")

    data = await client.get_positions(limit=200)
    positions = (data or {}).get("market_positions") or (data or {}).get("positions") or []
    want_yes = str(side or "yes").strip().lower() in ("yes", "up")
    target = str(ticker or "").strip().upper()
    total = 0
    for p in positions:
        if str(p.get("ticker") or "").strip().upper() != target:
            continue
        fp = p.get("position_fp")
        if fp is not None:
            try:
                pos = float(str(fp))
            except (TypeError, ValueError):
                pos = 0.0
            qty = int(max(0.0, pos)) if want_yes else int(max(0.0, -pos))
        else:
            try:
                qty = int(float(p.get("yes") or 0)) if want_yes else int(float(p.get("no") or 0))
            except (TypeError, ValueError):
                qty = 0
        total += max(0, qty)
    return total


def build_tenant_submit(
    *,
    signal_id: str = "",
    p_win: float | None = None,
    min_edge: float = 0.0,
) -> SubmitFn:
    """Build a ``submit_shark_fanout``-compatible ``SubmitFn`` that routes tenants.

    ADMIN / PARTNER are handled by their own dedicated lanes; this dispatcher only
    resolves ``USER_<id>`` account keys to per-tenant clients.
    """

    async def _submit(
        account_key: Any,
        ticker: str,
        side: str,
        count: int,
        price: float,
        *,
        maker_only: bool = False,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        return await tenant_submit(
            account_key,
            ticker,
            side,
            count,
            price,
            maker_only=maker_only,
            client_order_id=client_order_id,
            signal_id=signal_id,
            p_win=p_win,
            min_edge=min_edge,
        )

    return _submit


__all__ = [
    "SubmitFn",
    "TenantFanoutStore",
    "build_tenant_submit",
    "get_tenant_fanout_store",
    "invalidate_tenant_client",
    "tenant_client",
    "tenant_exit",
    "tenant_position",
    "tenant_submit",
    "tenant_user_id",
]

