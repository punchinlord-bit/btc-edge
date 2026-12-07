"""Trial Kraken cryptography — AES-256-GCM key-at-rest + Kalshi V2 signing.

The private key is NEVER logged or returned: it is encrypted with AES-256-GCM
using ``TRIAL_KRAKEN_MASTER_ENCRYPTION_KEY`` before storage. Request signing
reuses the proven :class:`~btc_edge.connectors.kalshi_client.KalshiSigner`
(Ed25519 + RSA-PSS, auto-detected), so the trial lane signs exactly like the
paid lane but with its own key material.
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

#: AES-GCM nonce length (bytes) — 12 is the standard, safe nonce size.
AESGCM_NONCE_LEN = 12

#: Key algorithm labels.
ALGO_ED25519 = "ED25519"
ALGO_RSA_PSS = "RSA_PSS"


def _master_key() -> bytes:
    """Derive a 32-byte AES-256 key from ``TRIAL_KRAKEN_MASTER_ENCRYPTION_KEY``.

    Accepts a raw 32-byte hex/base64 key or an arbitrary passphrase (hashed with
    SHA-256 to a stable 32-byte key). Raises ``RuntimeError`` when the env var is
    unset so a misconfigured deploy fails fast instead of silently writing keys
    under a predictable default.
    """
    raw = os.getenv("TRIAL_KRAKEN_MASTER_ENCRYPTION_KEY", "").strip()
    if not raw:
        raise RuntimeError(
            "TRIAL_KRAKEN_MASTER_ENCRYPTION_KEY is not set — refusing to store keys insecurely"
        )
    # A 64-char hex string is a raw 32-byte key; otherwise hash the passphrase.
    if len(raw) == 64:
        try:
            return bytes.fromhex(raw)
        except ValueError:
            pass
    return hashlib.sha256(raw.encode("utf-8")).digest()


@dataclass(slots=True)
class EncryptedKey:
    """AES-256-GCM ciphertext bundle (ciphertext, nonce, tag)."""

    ciphertext: bytes
    nonce: bytes
    tag: bytes

    def to_b64(self) -> tuple[str, str, str]:
        return (
            base64.b64encode(self.ciphertext).decode(),
            base64.b64encode(self.nonce).decode(),
            base64.b64encode(self.tag).decode(),
        )

    @classmethod
    def from_b64(cls, ciphertext: str, nonce: str, tag: str) -> EncryptedKey:
        return cls(
            ciphertext=base64.b64decode(ciphertext),
            nonce=base64.b64decode(nonce),
            tag=base64.b64decode(tag),
        )


def encrypt_private_key(pem: str) -> EncryptedKey:
    """AES-256-GCM encrypt a private key PEM string.

    ``AESGCM.encrypt`` returns ``ciphertext || 16-byte tag``; we split them so the
    DB can store ``encrypted_private_key`` / ``encryption_iv`` / ``encryption_tag``
    as separate columns (never the raw key).
    """
    key = _master_key()
    nonce = secrets.token_bytes(AESGCM_NONCE_LEN)
    aes = AESGCM(key)
    sealed = aes.encrypt(nonce, pem.encode("utf-8"), None)
    return EncryptedKey(ciphertext=sealed[:-16], nonce=nonce, tag=sealed[-16:])


def decrypt_private_key(bundle: EncryptedKey) -> str:
    """Decrypt an AES-256-GCM bundle back to the PEM string."""
    key = _master_key()
    aes = AESGCM(key)
    return aes.decrypt(bundle.nonce, bundle.ciphertext + bundle.tag, None).decode("utf-8")


def detect_key_algorithm(pem: str) -> str:
    """Return ``ED25519`` or ``RSA_PSS`` by inspecting the loaded PEM key type.

    Raises ``ValueError`` on invalid PEM so onboarding can report
    ``"Invalid PEM format"``.
    """
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    material = str(pem or "").strip()
    if not material:
        raise ValueError("empty private key")
    if "-----BEGIN" not in material and "-----BEGIN" not in material.replace("\\n", "\n"):
        # Raw base64 seed path is also supported by the signer.
        try:
            raw = base64.b64decode(material, validate=True)
        except Exception as exc:  # noqa: BLE001
            raise ValueError("Invalid PEM format") from exc
        if len(raw) == 32:
            return ALGO_ED25519
        raise ValueError("Invalid PEM format")
    try:
        key = serialization.load_pem_private_key(material.encode(), password=None)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("Invalid PEM format") from exc
    if isinstance(key, Ed25519PrivateKey):
        return ALGO_ED25519
    return ALGO_RSA_PSS


def verify_signature_headers(
    access_key: str, signature_b64: str, timestamp_ms: int, method: str, path: str,
    public_key: Any,
) -> bool:
    """Verify a ``KALSHI-ACCESS-SIGNATURE`` against a public key.

    Used by tests to prove generated signatures verify cleanly for BOTH Ed25519
    and RSA-PSS keys.
    """
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    message = f"{timestamp_ms}{method.upper()}{path}".encode()
    signature = base64.b64decode(signature_b64)
    if isinstance(public_key, Ed25519PublicKey):
        public_key.verify(signature, message)
        return True
    public_key.verify(
        signature, message,
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )
    return True


__all__ = [
    "ALGO_ED25519",
    "ALGO_RSA_PSS",
    "AESGCM_NONCE_LEN",
    "EncryptedKey",
    "decrypt_private_key",
    "detect_key_algorithm",
    "encrypt_private_key",
    "verify_signature_headers",
]
