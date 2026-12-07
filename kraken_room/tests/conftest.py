"""Shared fixtures for Kraken tests.

Adds the ``kraken_room/`` directory to ``sys.path`` so ``import app`` resolves,
and provides a ``sign_init_data`` helper that builds a VALID Telegram WebApp
``initData`` string for a given bot token + user (mirrors the official flow).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sys
import time
import urllib.parse
from pathlib import Path

import pytest

# Ensure ``app`` (kraken_room/app) is importable from the test tree.
KRAKEN_ROOT = Path(__file__).resolve().parent.parent
if str(KRAKEN_ROOT) not in sys.path:
    sys.path.insert(0, str(KRAKEN_ROOT))

TEST_BOT_TOKEN = "123456789:TESTBOTTOKEN_FOR_UNIT_TESTS"


def sign_init_data(
    bot_token: str,
    user_id: int | str = 12345,
    username: str = "alice",
    first_name: str = "Alice",
    auth_date: int | None = None,
    extra: dict[str, str] | None = None,
) -> str:
    """Build a valid Telegram initData string (data + correct HMAC hash)."""
    if auth_date is None:
        auth_date = int(time.time())
    user_json = json.dumps(
        {"id": int(user_id), "first_name": first_name, "username": username},
        separators=(",", ":"),
    )
    data: dict[str, str] = {"auth_date": str(auth_date), "user": user_json}
    if extra:
        data.update(extra)

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    h = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()

    data["hash"] = h
    return urllib.parse.urlencode(data)


@pytest.fixture
def bot_token() -> str:
    return TEST_BOT_TOKEN
