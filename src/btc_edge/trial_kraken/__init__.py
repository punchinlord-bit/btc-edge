"""Public Trial Kraken — isolated self-serve copy-trading lane.

Strictly decoupled from the paid Control Channel and paid wallets: separate
``trial_kraken_*`` tables, separate Kalshi clients/key material, separate
Discord webhook target, and a dedicated fan-out executor.
"""

from btc_edge.trial_kraken.crypto import (
    ALGO_ED25519,
    ALGO_RSA_PSS,
    decrypt_private_key,
    detect_key_algorithm,
    encrypt_private_key,
)
from btc_edge.trial_kraken.db import TrialKrakenStore, hash_password, verify_password

__all__ = [
    "ALGO_ED25519",
    "ALGO_RSA_PSS",
    "TrialKrakenStore",
    "decrypt_private_key",
    "detect_key_algorithm",
    "encrypt_private_key",
    "hash_password",
    "verify_password",
]
