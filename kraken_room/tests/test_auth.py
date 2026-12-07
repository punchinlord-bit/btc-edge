"""Tests for Telegram Mini App ``initData`` HMAC-SHA256 verification."""

from __future__ import annotations

import time

from app.auth import MAX_AUTH_AGE_SECONDS, build_mock_user, verify_init_data

from conftest import TEST_BOT_TOKEN, sign_init_data


def test_valid_init_data_returns_user():
    data = sign_init_data(TEST_BOT_TOKEN, user_id=42, username="bob", first_name="Bob")
    user = verify_init_data(data, TEST_BOT_TOKEN, {"8462870321"})
    assert user is not None
    assert user.id == "42"
    assert user.username == "bob"
    assert user.first_name == "Bob"
    assert user.is_admin is False


def test_admin_flag_is_set():
    data = sign_init_data(TEST_BOT_TOKEN, user_id=8462870321, username="admin", first_name="Admin")
    user = verify_init_data(data, TEST_BOT_TOKEN, {"8462870321"})
    assert user is not None
    assert user.is_admin is True


def test_invalid_hash_rejected():
    data = sign_init_data(TEST_BOT_TOKEN, user_id=42)
    # Tamper with the hash.
    tampered = data[:-8] + "deadbeef"
    assert verify_init_data(tampered, TEST_BOT_TOKEN) is None


def test_wrong_bot_token_rejected():
    data = sign_init_data(TEST_BOT_TOKEN, user_id=42)
    assert verify_init_data(data, "999:OTHERTOKEN") is None


def test_expired_auth_date_rejected():
    old = int(time.time()) - MAX_AUTH_AGE_SECONDS - 100
    data = sign_init_data(TEST_BOT_TOKEN, user_id=42, auth_date=old)
    assert verify_init_data(data, TEST_BOT_TOKEN) is None


def test_missing_user_rejected():
    # initData with no user field.
    import hashlib
    import hmac
    import urllib.parse

    fields = {"auth_date": str(int(time.time()))}
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", TEST_BOT_TOKEN.encode(), hashlib.sha256).digest()
    h = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    fields["hash"] = h
    data = urllib.parse.urlencode(fields)
    assert verify_init_data(data, TEST_BOT_TOKEN) is None


def test_empty_or_missing_inputs_rejected():
    assert verify_init_data("", TEST_BOT_TOKEN) is None
    assert verify_init_data("hash=abc", TEST_BOT_TOKEN) is None
    assert verify_init_data("user=x", "") is None


def test_build_mock_user():
    u = build_mock_user("dev-1", is_admin=True)
    assert u.id == "dev-1"
    assert u.is_admin is True
