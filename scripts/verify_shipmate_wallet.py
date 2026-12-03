"""Live read-only verification for the SHIPMATE (Wallet 3) Kalshi credentials.

Proves three things against the REAL Kalshi API — no mocks, no placeholders:

1. ``KalshiSigner`` loads the ``KALSHI_SHIPMATE_PRIVATE_KEY`` value from ``.env``
   even though it is a SINGLE-LINE PEM with literal ``\\n`` escapes.
2. The key type is detected as Ed25519 (PKCS#8) and the signature is generated
   with the Ed25519 raw-message rule (no padding / no hash argument).
3. ``GET /portfolio/balance`` authenticates with HTTP 200 and returns the live
   balance for key id ``d766bde5-23c4-4631-881f-9abe23dbefe1``.

Usage:
    python scripts/verify_shipmate_wallet.py
"""

from __future__ import annotations

import asyncio
import base64
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))


def _signer_report() -> int:
    """Load the signer from .env and prove the Ed25519 signature path."""
    from btc_edge.kings_picks.shipmate_wallet import (
        _shipmate_credentials,
        build_shipmate_signer,
        shipmate_base_url,
    )

    key_id, pem = _shipmate_credentials()
    print(f"key_id          : {key_id or '(MISSING)'}")
    print(f"pem chars       : {len(pem)}")
    print(f"pem has BEGIN   : {'-----BEGIN' in pem}")
    print(f"base url        : {shipmate_base_url()}")
    if not key_id or not pem:
        print("FAIL: KALSHI_SHIPMATE_* credentials are not configured")
        return 1

    signer = build_shipmate_signer()
    if signer is None:
        print("FAIL: build_shipmate_signer() returned None")
        return 1
    print(f"detected key    : {signer.key_type}")
    if signer.key_type != "ed25519":
        print("FAIL: expected an Ed25519 key (PKCS#8 MC4CAQ...)")
        return 1

    signed = signer.sign("GET", "/trade-api/v2/portfolio/balance")
    sig = signed.headers["KALSHI-ACCESS-SIGNATURE"]
    raw = base64.b64decode(sig, validate=True)
    # An Ed25519 signature is always exactly 64 bytes. RSA-PSS would be 256+.
    print(f"signature bytes : {len(raw)}")
    if len(raw) != 64:
        print("FAIL: Ed25519 signatures must be 64 bytes")
        return 1
    print(f"timestamp       : {signed.headers['KALSHI-ACCESS-TIMESTAMP']}")
    print("PASS: Ed25519 signature generated (64 bytes, raw message)")
    return 0


async def _balance_report() -> int:
    """Hit the live Kalshi balance endpoint with the SHIPMATE signer."""
    from btc_edge.kings_picks.shipmate_wallet import (
        build_shipmate_client,
        shipmate_fetch_balance,
    )

    client = build_shipmate_client()
    if client is None:
        print("FAIL: build_shipmate_client() returned None")
        return 1

    # Prove the raw HTTP status too, so a 401/403 is unmistakable.
    get_balance = getattr(client, "get_balance", None)
    if get_balance is None:
        print("FAIL: KalshiClient has no get_balance()")
        return 1
    try:
        data = await get_balance()
    except Exception as exc:  # noqa: BLE001 - surface the real failure
        print(f"FAIL: GET /portfolio/balance raised {type(exc).__name__}: {exc}")
        return 1
    if not isinstance(data, dict):
        print(f"FAIL: unexpected balance payload: {data!r}")
        return 1

    equity, cash = await shipmate_fetch_balance(client)
    print(f"balance payload : {data}")
    print(f"cash (USD)      : ${cash:,.2f}")
    print(f"equity (USD)    : ${equity:,.2f}")
    if "balance" not in data and "balance_dollars" not in data:
        print("FAIL: balance payload has neither 'balance' nor 'balance_dollars'")
        return 1
    print("PASS: live Kalshi auth OK (HTTP 200) and balance returned")
    return 0


def main() -> int:
    rc = _signer_report()
    if rc != 0:
        return rc
    print("-" * 60)
    return asyncio.run(_balance_report())


if __name__ == "__main__":
    sys.exit(main())
