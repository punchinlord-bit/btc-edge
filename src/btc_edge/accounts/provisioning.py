"""Autonomous paid-member provisioning behind an HMAC-signed portal webhook.

The checkout portal (a Cloudflare Worker) POSTs one JSON event per payment
lifecycle change. This module:

1. verifies the request: ``HMAC-SHA256(secret, f"{timestamp}.{raw_body}")``,
   hex, compared with :func:`hmac.compare_digest`, timestamp within
   :data:`MAX_SKEW_SEC`. A missing secret fails CLOSED (the endpoint answers
   503 and provisions nothing);
2. rejects replays: every ``event_id`` and every ``(payment_id, event_type)``
   pair is processed at most once, and a retry returns the original outcome;
3. applies the lifecycle (provision / upgrade / renew / revoke) to the unified
   tenant tree and the tenant vault, idempotently;
4. for a buyer whose Telegram id is not known yet, issues a single-use, signed
   activation token for ``https://t.me/<bot>?start=<token>``. The Telegram
   ``from.id`` that redeems it is bound to the paid node.

Trading stays OFF for every new member until their own Kalshi wallet passes
the auth healthcheck (``TenantTreeStore.record_wallet_auth``). A revocation
blocks new entries but never deletes credentials, so open positions can always
be exited. Nothing here logs or returns secrets.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from btc_edge.accounts.tenant_tree import (
    ADMIN_TELEGRAM_ID,
    ADMIN_TENANT_ID,
    MEMBER_TIERS,
    ROLE_PARTNER,
    STATUS_ACTIVE,
    STATUS_EXPIRED,
    STATUS_PENDING_SETUP,
    STATUS_REVOKED,
    TIER_1_SIGNALS,
    TIER_2_AUTOMATION,
    TIER_3_LIFETIME,
    TenantNode,
    TenantTreeStore,
    get_tenant_tree,
)

logger = logging.getLogger(__name__)
security_log = logging.getLogger("btc_edge.security")

WEBHOOK_SECRET_ENV = "BLACKPEARL_PORTAL_WEBHOOK_SECRET"
SIGNATURE_HEADER = "X-BlackPearl-Signature"
TIMESTAMP_HEADER = "X-BlackPearl-Timestamp"
SIGNATURE_SCHEME = "v1"
MAX_SKEW_SEC = 300
MAX_BODY_BYTES = 16_384
ACTIVATION_TTL_SEC = 7 * 86400

EVENT_PROVISIONED = "member.provisioned"
EVENT_UPGRADED = "member.upgraded"
EVENT_RENEWED = "member.renewed"
EVENT_REVOKED = "member.revoked"
EVENT_TYPES = frozenset({EVENT_PROVISIONED, EVENT_UPGRADED, EVENT_RENEWED, EVENT_REVOKED})

#: Minimum charge per tier (cents). A payment below the tier price is refused.
TIER_PRICE_CENTS: dict[str, int] = {
    TIER_1_SIGNALS: 5_000,
    TIER_2_AUTOMATION: 15_000,
    TIER_3_LIFETIME: 49_800,
}
#: Tenant-vault ``plan_tier`` spelling for each tree tier.
VAULT_PLAN_FOR_TIER: dict[str, str] = {
    TIER_1_SIGNALS: "picks",
    TIER_2_AUTOMATION: "full",
    TIER_3_LIFETIME: "lifetime",
}

_ID_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,128}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16}\.[A-Za-z0-9_-]{22}$")


class WebhookRejected(Exception):
    """A request the endpoint must refuse. ``status_code`` is the HTTP answer."""

    def __init__(self, status_code: int, reason: str) -> None:
        super().__init__(reason)
        self.status_code = status_code
        self.reason = reason


class ActivationFailed(Exception):
    """A ``/start <token>`` that cannot be redeemed (reason is internal only)."""


def webhook_secret() -> str:
    return str(os.getenv(WEBHOOK_SECRET_ENV, "") or "").strip()


def _mask(value: Any) -> str:
    text = str(value or "")
    return f"…{text[-4:]}" if text else "-"


# ---------------------------------------------------------------------------
# 1) request authentication
# ---------------------------------------------------------------------------


def sign(secret: str, timestamp: str, raw_body: bytes) -> str:
    """The signature header value for ``raw_body`` (used by tests + the Worker)."""
    mac = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode() + raw_body, hashlib.sha256)
    return f"{SIGNATURE_SCHEME}={mac.hexdigest()}"


def verify_webhook(
    raw_body: bytes,
    timestamp: str | None,
    signature: str | None,
    *,
    secret: str | None = None,
    now: float | None = None,
) -> None:
    """Raise :class:`WebhookRejected` unless the request is authentic and fresh."""
    secret = webhook_secret() if secret is None else secret
    if not secret:
        security_log.error("portal webhook refused: %s is not configured", WEBHOOK_SECRET_ENV)
        raise WebhookRejected(503, "webhook_disabled")
    if len(raw_body) > MAX_BODY_BYTES:
        raise WebhookRejected(413, "body_too_large")
    ts_text = str(timestamp or "").strip()
    if not ts_text.isdigit():
        raise WebhookRejected(401, "bad_timestamp")
    now = time.time() if now is None else now
    if abs(now - int(ts_text)) > MAX_SKEW_SEC:
        security_log.warning("portal webhook refused: timestamp outside %ss window", MAX_SKEW_SEC)
        raise WebhookRejected(401, "stale_timestamp")
    expected = sign(secret, ts_text, raw_body)
    if not hmac.compare_digest(expected.encode(), str(signature or "").strip().encode()):
        security_log.warning("portal webhook refused: bad signature")
        raise WebhookRejected(401, "bad_signature")


# ---------------------------------------------------------------------------
# 2) replay ledger + activation tokens (stored beside the tenant tree)
# ---------------------------------------------------------------------------

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS provisioning_events (
        event_id TEXT PRIMARY KEY,
        payment_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        tenant_id TEXT NOT NULL DEFAULT '',
        outcome_json TEXT NOT NULL,
        received_at REAL NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_provisioning_payment
        ON provisioning_events(payment_id, event_type)
    """,
    """
    CREATE TABLE IF NOT EXISTS activation_tokens (
        nonce TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        expires_at REAL NOT NULL,
        used_at REAL,
        used_by INTEGER
    )
    """,
)


class ProvisioningStore:
    """Replay ledger + activation tokens in the tenant-tree SQLite file (WAL)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as conn:
            for stmt in _SCHEMA:
                conn.execute(stmt)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def seen(self, event_id: str, payment_id: str, event_type: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT outcome_json FROM provisioning_events WHERE event_id = ? "
                "OR (payment_id = ? AND event_type = ?)",
                (event_id, payment_id, event_type),
            ).fetchone()
        return json.loads(row["outcome_json"]) if row else None

    def record(self, event_id: str, payment_id: str, event_type: str, tenant_id: str,
               outcome: dict[str, Any]) -> bool:
        """Persist the outcome once. ``False`` when a concurrent retry won the race."""
        try:
            with self._lock, self._connect() as conn:
                conn.execute(
                    "INSERT INTO provisioning_events VALUES (?, ?, ?, ?, ?, ?)",
                    (event_id, payment_id, event_type, tenant_id,
                     json.dumps(outcome, sort_keys=True), time.time()),
                )
            return True
        except sqlite3.IntegrityError:
            return False

    def store_token(self, nonce: str, tenant_id: str, expires_at: float) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO activation_tokens (nonce, tenant_id, expires_at) VALUES (?, ?, ?)",
                (nonce, tenant_id, expires_at),
            )

    def claim_token(self, nonce: str, telegram_user_id: int, now: float) -> str:
        """Atomically mark a token used; returns its tenant id or raises."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT tenant_id, expires_at, used_at FROM activation_tokens WHERE nonce = ?",
                (nonce,),
            ).fetchone()
            if row is None:
                raise ActivationFailed("unknown_token")
            if row["used_at"] is not None:
                raise ActivationFailed("token_already_used")
            if float(row["expires_at"]) <= now:
                raise ActivationFailed("token_expired")
            cur = conn.execute(
                "UPDATE activation_tokens SET used_at = ?, used_by = ? "
                "WHERE nonce = ? AND used_at IS NULL",
                (now, int(telegram_user_id), nonce),
            )
            if cur.rowcount != 1:
                raise ActivationFailed("token_already_used")
            return str(row["tenant_id"])

    def release_token(self, nonce: str) -> None:
        """Re-open a claimed token after a failed bind (so the buyer can retry)."""
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE activation_tokens SET used_at = NULL, used_by = NULL WHERE nonce = ?",
                (nonce,),
            )


_stores: dict[str, ProvisioningStore] = {}
_stores_lock = threading.Lock()


def get_provisioning_store(tree: TenantTreeStore | None = None) -> ProvisioningStore:
    path = str((tree or get_tenant_tree()).path)
    with _stores_lock:
        store = _stores.get(path)
        if store is None:
            store = _stores[path] = ProvisioningStore(path)
        return store


def reset_provisioning_store() -> None:
    with _stores_lock:
        _stores.clear()


# ---------------------------------------------------------------------------
# 3) signed activation tokens: ``<nonce16>.<sig22>`` (fits Telegram's 64)
# ---------------------------------------------------------------------------


def _token_sig(secret: str, nonce: str) -> str:
    mac = hmac.new(secret.encode("utf-8"), f"activate.{nonce}".encode(), hashlib.sha256)
    return base64.urlsafe_b64encode(mac.digest()).decode().rstrip("=")[:22]


def issue_activation_token(tenant_id: str, *, secret: str, store: ProvisioningStore,
                           now: float | None = None) -> str:
    nonce = secrets.token_urlsafe(12)[:16]
    now = time.time() if now is None else now
    store.store_token(nonce, tenant_id, now + ACTIVATION_TTL_SEC)
    return f"{nonce}.{_token_sig(secret, nonce)}"


def looks_like_activation_token(text: Any) -> bool:
    return bool(_TOKEN_RE.match(str(text or "").strip()))


# ---------------------------------------------------------------------------
# 4) lifecycle
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ProvisionResult:
    status: str
    tenant_id: str = ""
    tier: str = ""
    event_type: str = ""
    activation_token: str | None = None
    admin_alert: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def response(self) -> dict[str, Any]:
        """The JSON body returned to the portal (no secrets beyond the token)."""
        body: dict[str, Any] = {"status": self.status, "tenant_id": self.tenant_id,
                                "tier": self.tier, "event_type": self.event_type}
        if self.activation_token:
            body["activation_token"] = self.activation_token
        return body


def _parse_event(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise WebhookRejected(400, "body_not_object")
    event_id = str(payload.get("event_id") or "")
    payment_id = str(payload.get("payment_id") or "")
    event_type = str(payload.get("event_type") or "")
    if not _ID_RE.match(event_id) or not _ID_RE.match(payment_id):
        raise WebhookRejected(400, "bad_ids")
    if event_type not in EVENT_TYPES:
        raise WebhookRejected(400, "bad_event_type")
    tier = str(payload.get("tier") or "")
    if event_type != EVENT_REVOKED and tier not in MEMBER_TIERS:
        raise WebhookRejected(400, "bad_tier")
    tg_raw = payload.get("telegram_user_id")
    telegram_user_id: int | None = None
    if tg_raw not in (None, ""):
        try:
            telegram_user_id = int(tg_raw)
        except (TypeError, ValueError):
            raise WebhookRejected(400, "bad_telegram_user_id") from None
        if telegram_user_id <= 0:
            raise WebhookRejected(400, "bad_telegram_user_id")
    customer_ref = str(payload.get("customer_ref") or "")
    if customer_ref and not _ID_RE.match(customer_ref):
        raise WebhookRejected(400, "bad_customer_ref")
    if telegram_user_id is None and not customer_ref:
        raise WebhookRejected(400, "missing_member_reference")
    expires_raw = payload.get("expires_at")
    expires_at: float | None = None
    if expires_raw not in (None, "", 0):
        try:
            expires_at = float(expires_raw)
        except (TypeError, ValueError):
            raise WebhookRejected(400, "bad_expires_at") from None
    if tier == TIER_3_LIFETIME:
        expires_at = None  # lifetime never expires
    amount_raw = payload.get("amount_cents", 0)
    try:
        amount_cents = int(amount_raw)
    except (TypeError, ValueError):
        raise WebhookRejected(400, "bad_amount") from None
    paid = event_type in (EVENT_PROVISIONED, EVENT_UPGRADED, EVENT_RENEWED)
    if paid and amount_cents < TIER_PRICE_CENTS[tier]:
        raise WebhookRejected(422, "amount_below_tier_price")
    return {
        "event_id": event_id, "payment_id": payment_id, "event_type": event_type,
        "tier": tier, "telegram_user_id": telegram_user_id, "customer_ref": customer_ref,
        "expires_at": expires_at, "amount_cents": amount_cents,
    }


def _find_node(tree: TenantTreeStore, ev: dict[str, Any]) -> TenantNode | None:
    if ev["telegram_user_id"] is not None:
        node = tree.get_by_telegram(ev["telegram_user_id"])
        if node is not None:
            return node
    ref = ev["customer_ref"]
    if ref:
        for node in tree.list_all():
            if node.payment_ref == ref and node.tenant_id != ADMIN_TENANT_ID:
                return node
    return None


def _sync_vault(node: TenantNode, tier: str, expires_at: float | None) -> None:
    """Mirror a BOUND member's plan into the tenant vault (console + key binding)."""
    if node.telegram_user_id is None or not node.tenant_id.startswith("USER_"):
        return
    from btc_edge.kings_picks.tenants import get_tenant_registry

    registry = get_tenant_registry()
    uid = int(node.telegram_user_id)
    if registry.get(uid) is None:
        registry.register_shipmate_full(uid, node.handle or f"user_{uid}")
    registry.set_plan(uid, VAULT_PLAN_FOR_TIER[tier], TIER_PRICE_CENTS[tier],
                      int(expires_at or 0))


def _lapse_vault(node: TenantNode, now: float) -> None:
    """Mirror a revoke into the vault's expiry. Credentials are KEPT (exits)."""
    if node.telegram_user_id is None:
        return
    try:
        from btc_edge.kings_picks.tenants import get_tenant_registry

        registry = get_tenant_registry()
        if registry.get(int(node.telegram_user_id)) is not None:
            registry.set_membership_expiry(int(node.telegram_user_id), int(now))
    except Exception as exc:  # noqa: BLE001 - the tree revoke already blocks entries
        logger.warning("vault lapse after revoke failed for %s: %s", node.tenant_id, exc)


def _status_after_payment(node: TenantNode, tier: str) -> str:
    if node.status in (STATUS_REVOKED, STATUS_EXPIRED) or node.status == STATUS_PENDING_SETUP:
        if tier == TIER_1_SIGNALS or node.wallet_auth_ok:
            return STATUS_ACTIVE
        return STATUS_PENDING_SETUP
    return node.status


def process_event(
    payload: Any,
    *,
    secret: str,
    tree: TenantTreeStore | None = None,
    store: ProvisioningStore | None = None,
    now: float | None = None,
) -> ProvisionResult:
    """Apply ONE verified portal event. Idempotent; never raises for a replay."""
    ev = _parse_event(payload)
    tree = tree or get_tenant_tree()
    store = store or get_provisioning_store(tree)
    now = time.time() if now is None else now

    prior = store.seen(ev["event_id"], ev["payment_id"], ev["event_type"])
    if prior is not None:
        logger.info("portal event %s replayed; returning the original outcome",
                    _mask(ev["event_id"]))
        return ProvisionResult(status="duplicate", tenant_id=prior.get("tenant_id", ""),
                               tier=prior.get("tier", ""), event_type=ev["event_type"],
                               activation_token=prior.get("activation_token"))

    node = _find_node(tree, ev)
    if ev["telegram_user_id"] == ADMIN_TELEGRAM_ID or (node is not None and node.is_admin):
        security_log.warning("portal event refused: it names the admin root")
        raise WebhookRejected(403, "admin_not_managed")
    tier = ev["tier"]
    token: str | None = None

    if ev["event_type"] == EVENT_REVOKED:
        if node is None:
            result = ProvisionResult(status="ignored", event_type=ev["event_type"],
                                     extra={"reason": "unknown_member"})
        else:
            node = tree.update(node.tenant_id, event="portal_revoked", status=STATUS_REVOKED,
                               trading_enabled=False,
                               status_reason=f"portal revoke {_mask(ev['payment_id'])}") or node
            _lapse_vault(node, now)
            result = ProvisionResult(status="revoked", tenant_id=node.tenant_id, tier=node.tier,
                                     event_type=ev["event_type"])
    elif node is None:
        if ev["event_type"] != EVENT_PROVISIONED:
            raise WebhookRejected(409, "member_not_provisioned")
        ref = ev["customer_ref"] or ev["payment_id"]
        if ev["telegram_user_id"] is not None:
            tenant_id = f"USER_{ev['telegram_user_id']}"
        else:
            digest = hashlib.sha256(ref.encode()).hexdigest()[:12].upper()
            tenant_id = f"PENDING_{digest}"
        node, _created = tree.insert_if_absent(
            tenant_id=tenant_id, role=ROLE_PARTNER, tier=tier,
            status=STATUS_ACTIVE if tier == TIER_1_SIGNALS else STATUS_PENDING_SETUP,
            telegram_user_id=ev["telegram_user_id"], parent_account_id=ADMIN_TENANT_ID,
            expires_at=ev["expires_at"], payment_ref=ref,
            status_reason="portal provisioned", event="portal_provisioned",
        )
        if node.telegram_user_id is None:
            token = issue_activation_token(node.tenant_id, secret=secret, store=store, now=now)
        else:
            _sync_vault(node, tier, ev["expires_at"])
            node = tree.get(node.tenant_id) or node
        result = ProvisionResult(status="provisioned", tenant_id=node.tenant_id, tier=node.tier,
                                 event_type=ev["event_type"], activation_token=token)
    else:
        changes: dict[str, Any] = {
            "tier": tier,
            "expires_at": ev["expires_at"],
            "status": _status_after_payment(node, tier),
        }
        if ev["customer_ref"] and not node.payment_ref:
            changes["payment_ref"] = ev["customer_ref"]
        node = tree.update(node.tenant_id, event=f"portal_{ev['event_type'].split('.')[1]}",
                           **changes) or node
        _sync_vault(node, tier, ev["expires_at"])
        node = tree.get(node.tenant_id) or node
        # A tier change re-derives trading from the CURRENT wallet auth state.
        if node.wallet_auth_ok and node.status == STATUS_ACTIVE:
            node = tree.record_wallet_auth(node.tenant_id, True, detail="portal tier sync") or node
        elif not node.capabilities.can_auto_trade and node.trading_enabled:
            node = tree.update(node.tenant_id, event="tier_downgrade", trading_enabled=False) or node
        status = "upgraded" if ev["event_type"] == EVENT_UPGRADED else (
            "renewed" if ev["event_type"] == EVENT_RENEWED else "updated")
        result = ProvisionResult(status=status, tenant_id=node.tenant_id, tier=node.tier,
                                 event_type=ev["event_type"])

    result.admin_alert = (
        f"🧾 Portal {ev['event_type']} → {result.status}\n"
        f"Member: {result.tenant_id or '-'} · tier: {result.tier or '-'}\n"
        f"Payment: {_mask(ev['payment_id'])} · amount: ${ev['amount_cents'] / 100:,.2f}"
    )
    outcome = {"status": result.status, "tenant_id": result.tenant_id, "tier": result.tier,
               "activation_token": result.activation_token}
    if not store.record(ev["event_id"], ev["payment_id"], ev["event_type"], result.tenant_id,
                        outcome):
        # A concurrent retry recorded first: report its outcome, not ours.
        prior = store.seen(ev["event_id"], ev["payment_id"], ev["event_type"]) or outcome
        return ProvisionResult(status="duplicate", tenant_id=prior.get("tenant_id", ""),
                               tier=prior.get("tier", ""), event_type=ev["event_type"],
                               activation_token=prior.get("activation_token"))
    logger.info("portal event %s -> %s %s", ev["event_type"], result.status, result.tenant_id)
    return result


def activate_with_token(
    token: Any,
    telegram_user_id: int,
    username: str = "",
    *,
    secret: str | None = None,
    tree: TenantTreeStore | None = None,
    store: ProvisioningStore | None = None,
    now: float | None = None,
) -> TenantNode:
    """Bind the AUTHENTICATED ``from.id`` to a paid ``PENDING_`` node (single use)."""
    secret = webhook_secret() if secret is None else secret
    text = str(token or "").strip()
    if not secret or not _TOKEN_RE.match(text):
        raise ActivationFailed("malformed_token")
    nonce, sig = text.split(".", 1)
    if not hmac.compare_digest(_token_sig(secret, nonce).encode(), sig.encode()):
        security_log.warning("activation refused: bad token signature (caller %s)",
                             _mask(telegram_user_id))
        raise ActivationFailed("bad_signature")
    tree = tree or get_tenant_tree()
    store = store or get_provisioning_store(tree)
    now = time.time() if now is None else now
    if tree.get_by_telegram(telegram_user_id) is not None:
        raise ActivationFailed("telegram_already_bound")
    tenant_id = store.claim_token(nonce, telegram_user_id, now)
    try:
        node = tree.rekey(tenant_id, f"USER_{int(telegram_user_id)}",
                          telegram_user_id=int(telegram_user_id))
        if username:
            node = tree.update(node.tenant_id, event="handle_bound",
                               handle=str(username).lstrip("@")[:64]) or node
        _sync_vault(node, node.tier, node.expires_at)
    except Exception as exc:
        store.release_token(nonce)
        logger.error("activation bind failed for %s: %s", tenant_id, exc)
        raise ActivationFailed("bind_failed") from exc
    logger.info("activation bound %s", node.tenant_id)
    return tree.get(node.tenant_id) or node


def tree_overview_text(tree: TenantTreeStore | None = None) -> str:
    """Admin ``/tree`` card: every node, zero secrets, masked Telegram ids."""
    nodes = (tree or get_tenant_tree()).list_all()
    lines = ["🌳 <b>ACCOUNT TREE</b> (admin only)"]
    counts: dict[str, int] = {}
    for node in nodes:
        counts[node.tier] = counts.get(node.tier, 0) + 1
    lines.append(" · ".join(f"{tier}: {n}" for tier, n in sorted(counts.items())))
    for node in nodes:
        d = node.public_dict()
        expiry = (time.strftime("%Y-%m-%d", time.gmtime(node.expires_at))
                  if node.expires_at else "never")
        lines.append(
            f"{'👑' if node.role == 'admin' else '•'} <code>{d['tenant_id']}</code> "
            f"{d['tier']} · {node.effective_status()} · trading "
            f"{'ON' if d['trading_enabled'] else 'off'} · tg {d['telegram']} · exp {expiry}"
        )
    return "\n".join(lines)


__all__ = [
    "ACTIVATION_TTL_SEC", "ActivationFailed", "EVENT_PROVISIONED", "EVENT_RENEWED",
    "EVENT_REVOKED", "EVENT_TYPES", "EVENT_UPGRADED", "MAX_SKEW_SEC", "ProvisionResult",
    "ProvisioningStore", "SIGNATURE_HEADER", "TIER_PRICE_CENTS", "TIMESTAMP_HEADER",
    "WEBHOOK_SECRET_ENV", "WebhookRejected", "activate_with_token", "get_provisioning_store",
    "issue_activation_token", "looks_like_activation_token", "process_event",
    "reset_provisioning_store", "sign", "tree_overview_text", "verify_webhook",
    "webhook_secret",
]
