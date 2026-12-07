"""Trial Kraken zero-admin onboarding + encrypted key sync + Kalshi V2 client.

Registration is self-serve; wallet linking validates the PEM, auto-detects
Ed25519 vs RSA-PSS, runs a live authenticated ``GET /portfolio/balance`` test,
then encrypts the key with AES-256-GCM. A background syncer refreshes balance +
positions. The live Kalshi transport is injectable for tests.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
from collections.abc import Callable
from typing import Any

from btc_edge.trial_kraken.crypto import (
    EncryptedKey,
    decrypt_private_key,
    detect_key_algorithm,
    encrypt_private_key,
)
from btc_edge.trial_kraken.db import TrialKrakenStore, verify_password

PROD_BASE_URL = "https://external-api.kalshi.com/trade-api/v2"
DEMO_BASE_URL = "https://external-api.demo.kalshi.co/trade-api/v2"


def base_url_for(environment: str) -> str:
    return PROD_BASE_URL if str(environment).strip().upper() == "PROD" else DEMO_BASE_URL


class KalshiTrialClient:
    """Minimal signed Kalshi V2 client for the trial lane (balance + positions)."""

    def __init__(self, key_id: str, private_key_pem: str, environment: str = "DEMO",
                 transport: Callable[..., Any] | None = None) -> None:
        from btc_edge.connectors.kalshi_client import KalshiSigner

        self.signer = KalshiSigner(key_id, private_key_pem)
        self.base_url = base_url_for(environment)
        self.transport = transport or _default_transport

    async def test_balance(self) -> dict[str, Any]:
        """Live authenticated test call -> ``GET /portfolio/balance``."""
        return await self._get("/portfolio/balance")

    async def get_balance(self) -> dict[str, Any]:
        return await self._get("/portfolio/balance")

    async def get_positions(self) -> dict[str, Any]:
        return await self._get("/portfolio/positions")

    async def _get(self, path: str) -> dict[str, Any]:
        # Sign the FULL canonical path (including the /trade-api/v2 prefix) so the
        # signature matches Kalshi's pre-sign string. The actual HTTP URL carries
        # the same prefix via ``self.base_url``; any query string is stripped from
        # the SIGNED path by KalshiSigner (``_strip_query``) but retained on the URL.
        signed = self.signer.sign("GET", "/trade-api/v2" + path)
        url = f"{self.base_url}{path}"
        status, text = await self.transport(url, signed.headers)
        if status != 200:
            raise RuntimeError(f"Kalshi HTTP {status}: {text[:200]}")
        return json.loads(text)


async def _default_transport(url: str, headers: dict[str, str]) -> tuple[int, str]:
    import httpx

    async with httpx.AsyncClient(timeout=15) as cli:
        resp = await cli.get(url, headers=headers)
        return resp.status_code, resp.text


def _run(coro: Any) -> Any:
    """Await a coroutine even when already inside an event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(1) as ex:
        return ex.submit(asyncio.run, coro).result()


def register_user(store: TrialKrakenStore, *, email: str, username: str, password: str,
                  trial_days: int | None = None) -> dict[str, Any]:
    """Self-serve registration (returns the new user id)."""
    days = trial_days if trial_days is not None else int(os.getenv("TRIAL_KRAKEN_DEFAULT_DAYS", "7"))
    if not email or "@" not in email:
        raise ValueError("a valid email is required")
    if len(password or "") < 8:
        raise ValueError("password must be at least 8 characters")
    return {"user_id": _run(store.create_user(email, username, password, days))}


def connect_wallet(store: TrialKrakenStore, *, user_id: str, key_id: str, private_key_pem: str,
                   environment: str, client_factory: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Validate PEM + run a live balance test + encrypt + persist the key.

    Returns human-readable errors: ``"Invalid PEM format"``, ``"Timestamp skew
    > 30s"``, ``"Key ID does not match Private Key"``, etc.
    """
    key_id = str(key_id or "").strip()
    if not key_id:
        raise ValueError("a Kalshi Key ID is required")
    try:
        algorithm = detect_key_algorithm(private_key_pem)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc

    factory = client_factory or KalshiTrialClient
    client = factory(key_id, private_key_pem, environment)
    try:
        balance = _run(client.test_balance())
    except Exception as exc:  # noqa: BLE001 - surface a human-readable Kalshi error
        raise ValueError(_human_kalshi_error(str(exc))) from exc

    balance_cents = int(round(float(balance.get("balance", 0) or 0)))
    bundle = encrypt_private_key(private_key_pem)
    wallet_id = _run(store.connect_wallet(
        user_id, key_id, bundle.to_b64(), algorithm, environment.upper(),
        is_verified=True, balance_cents=balance_cents,
    ))
    return {"wallet_id": wallet_id, "algorithm": algorithm, "balance_cents": balance_cents}


def sync_wallet(store: TrialKrakenStore, *, user_id: str,
                client_factory: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Refresh balance + positions for a user's verified wallet (no admin)."""
    wallet = _run(store.get_verified_wallet(user_id))
    if wallet is None:
        return {"synced": False, "error": "no verified wallet"}
    bundle = EncryptedKey.from_b64(
        wallet["encrypted_private_key"], wallet["encryption_iv"], wallet["encryption_tag"],
    )
    pem = decrypt_private_key(bundle)
    factory = client_factory or KalshiTrialClient
    client = factory(wallet["kalshi_key_id"], pem, wallet["environment"])
    try:
        balance = _run(client.get_balance())
        positions = _run(client.get_positions())
    except Exception as exc:  # noqa: BLE001
        return {"synced": False, "error": str(exc)[:160]}
    balance_cents = int(round(float(balance.get("balance", 0) or 0)))
    return {
        "synced": True,
        "balance_cents": balance_cents,
        "positions": positions.get("market_positions", []),
    }


def authenticate(store: TrialKrakenStore, *, email: str, password: str) -> dict[str, Any] | None:
    user = _run(store.get_user_by_email(email))
    if user is None or not verify_password(password, user["password_hash"]):
        return None
    return user


def _human_kalshi_error(detail: str) -> str:
    d = detail.lower()
    if "timestamp" in d or "skew" in d:
        return "Timestamp skew > 30s — check your system clock"
    if "signature" in d or "unauthorized" in d or "401" in d or "403" in d:
        return "Key ID does not match Private Key (signature rejected)"
    if "invalid" in d and "pem" in d:
        return "Invalid PEM format"
    return f"Kalshi rejected the key: {detail[:120]}"


__all__ = [
    "KalshiTrialClient",
    "PROD_BASE_URL",
    "DEMO_BASE_URL",
    "authenticate",
    "base_url_for",
    "connect_wallet",
    "register_user",
    "sync_wallet",
]

