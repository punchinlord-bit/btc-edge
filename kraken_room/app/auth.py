"""Telegram Mini App ``initData`` HMAC-SHA256 verification.

Implements the official Telegram WebApp validation flow (constant-time):

1. Parse the query string and split out the ``hash`` field.
2. Sort the remaining ``key=value`` pairs alphabetically and join with ``\\n``
   into the ``data_check_string``.
3. ``secret_key = HMAC-SHA256(key=b"WebAppData", msg=bot_token)``.
4. ``expected = HMAC-SHA256(key=secret_key, msg=data_check_string).hexdigest()``.
5. Compare with ``hmac.compare_digest`` (timing-attack safe).
6. Reject if ``auth_date`` is older than ``MAX_AUTH_AGE_SECONDS`` (24h).

Returns a normalized ``AuthUser`` dataclass on success, or ``None`` on any
validation failure (bad signature, missing user, or expired ``auth_date``).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.parse
from dataclasses import dataclass

MAX_AUTH_AGE_SECONDS = 86400  # 24h


@dataclass(frozen=True, slots=True)
class AuthUser:
    id: str
    username: str
    first_name: str
    is_admin: bool


def _extract_user(payload: dict[str, str]) -> AuthUser | None:
    raw = payload.get("user")
    if not raw:
        return None
    try:
        user = json.loads(raw)
    except Exception:  # noqa: BLE001 - malformed user JSON must never raise
        return None
    if not isinstance(user, dict):
        return None
    uid = user.get("id")
    if uid is None:
        return None
    return AuthUser(
        id=str(uid),
        username=str(user.get("username") or ""),
        first_name=str(user.get("first_name") or ""),
        is_admin=False,
    )


def verify_init_data(init_data: str, bot_token: str, admin_ids: set[str] | None = None) -> AuthUser | None:
    """Validate Telegram WebApp ``initData`` and return the authenticated user.

    Returns ``None`` when the signature is invalid, the ``auth_date`` is stale, or
    the payload carries no ``user``. ``is_admin`` is set from ``admin_ids``.
    """
    if not init_data or not bot_token:
        return None

    try:
        parsed = urllib.parse.parse_qs(init_data, keep_blank_values=True)
    except Exception:  # noqa: BLE001
        return None
    payload = {k: (v[0] if v else "") for k, v in parsed.items()}

    received_hash = payload.get("hash")
    if not received_hash:
        return None

    # Build the data-check string from every field EXCEPT ``hash``.
    pairs = sorted((k, v) for k, v in payload.items() if k != "hash")
    data_check_string = "\n".join(f"{k}={v}" for k, v in pairs)

    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(received_hash, expected_hash):
        return None

    # Expiry check (auth_date is a Unix timestamp in seconds).
    auth_date = payload.get("auth_date")
    if not auth_date:
        return None
    try:
        age = time.time() - int(auth_date)
    except (TypeError, ValueError):
        return None
    if age < 0 or age > MAX_AUTH_AGE_SECONDS:
        return None

    user = _extract_user(payload)
    if user is None:
        return None
    if admin_ids is None:
        admin_ids = set()
    return AuthUser(
        id=user.id,
        username=user.username,
        first_name=user.first_name,
        is_admin=str(user.id) in admin_ids,
    )


def build_mock_user(user_id: str = "dev-user", is_admin: bool = False) -> AuthUser:
    """Build a mock user for ``DEV_BYPASS_AUTH`` local/testing flows only."""
    return AuthUser(id=str(user_id), username="dev", first_name="Dev", is_admin=is_admin)


__all__ = ["AuthUser", "verify_init_data", "build_mock_user", "MAX_AUTH_AGE_SECONDS"]
