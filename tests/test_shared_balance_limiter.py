"""P1 regression: shared per-API-key balance limiter, sibling cache, 401 breaker,
and no balance reads on reduce-only exits."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from btc_edge.connectors import kalshi_client as kc
from btc_edge.connectors.kalshi_client import KalshiAuthCircuitOpen, KalshiClient


class _Signer:
    def __init__(self, key_id: str) -> None:
        self.access_key_id = key_id


class _NoopBucket:
    async def acquire(self, tokens: float = 1.0) -> None:
        return None


def _client(key_id: str, handler, label: str | None = None) -> KalshiClient:
    c = KalshiClient(signer=_Signer(key_id), base_url="http://localhost/trade-api/v2",
                     account_label=label)
    c._bucket = _NoopBucket()
    c._save_balance_cache_to_disk = lambda: None
    c._request = handler
    return c


def test_spacing_is_shared_across_instances_on_one_key(monkeypatch):
    monkeypatch.setattr(kc, "BALANCE_MIN_SPACING_S", 1.2)
    lim_a = kc.shared_balance_limiter("same-key@x")
    lim_b = kc.shared_balance_limiter("same-key@x")
    other = kc.shared_balance_limiter("other-key@x")
    assert lim_a is lim_b and lim_a is not other
    t0 = 1000.0
    waits = [lim_a.reserve(t0), lim_b.reserve(t0), lim_a.reserve(t0)]
    assert waits == pytest.approx([0.0, 1.2, 2.4])
    assert other.reserve(t0) == 0.0  # a different key keeps its own budget


def test_sibling_instance_reuses_fresh_balance_instead_of_calling():
    calls = []

    async def handler(method, path, **kw):
        calls.append(path)
        return {"balance": 12345, "portfolio_value": 0}

    a = _client("K1", handler)
    b = _client("K1", handler)
    assert asyncio.run(a.get_balance())["balance"] == 12345
    assert asyncio.run(b.get_balance(force=True))["balance"] == 12345
    assert calls == ["/portfolio/balance"]  # one real call for two instances


def test_paced_calls_really_wait(monkeypatch):
    monkeypatch.setattr(kc, "BALANCE_MIN_SPACING_S", 0.3)

    async def handler(method, path, **kw):
        return {"balance": 1, "portfolio_value": 0}

    a = _client("K2", handler)
    a._balance_cache_ttl_fast = 0.0
    a._balance_cache_ttl = 0.0
    kc.shared_balance_limiter(f"K2@{a.base_url}")  # same instance a uses

    async def run():
        t = time.monotonic()
        a._shared_balance._next_slot = 0.0
        a._shared_balance.payload = None
        await a.get_balance(force=True)
        a._shared_balance.payload = None
        await a.get_balance(force=True)
        return time.monotonic() - t

    assert asyncio.run(run()) >= 0.28


def _401(method, path):
    req = httpx.Request(method, "http://localhost/trade-api/v2" + path)
    return httpx.HTTPStatusError("Client error '401 Unauthorized'", request=req,
                                 response=httpx.Response(401, request=req))


def test_401_breaker_opens_backs_off_and_flags_auth_failed():
    calls = []

    async def handler(method, path, **kw):
        calls.append(path)
        raise _401(method, path)

    c = _client("DEAD-KEY", handler, label="USER_123")
    for _ in range(kc.AUTH_FAIL_THRESHOLD):
        with pytest.raises(httpx.HTTPStatusError):
            asyncio.run(c.get_balance(strict=True))
    n = len(calls)
    for _ in range(5):  # breaker open: no more requests reach Kalshi
        with pytest.raises(KalshiAuthCircuitOpen):
            asyncio.run(c.get_balance(strict=True))
    assert len(calls) == n
    failed = kc.auth_failed_keys()
    assert len(failed) == 1 and failed[0]["label"] == "USER_123"
    assert "DEAD-KEY" not in failed[0]["key"]  # anonymized, never the raw id

    # radar surfaces it for /unsynced
    from btc_edge.kings_picks.barbossa_sync import _auth_failed_lines

    lines = _auth_failed_lines()
    assert lines and "AUTH_FAILED" in lines[0] and "USER_123" in lines[1]

    # a later success closes the breaker
    lim = c._shared_balance
    lim.auth_blocked_until = 0.0

    async def ok(method, path, **kw):
        return {"balance": 5, "portfolio_value": 0}

    c._request = ok
    assert asyncio.run(c.get_balance(strict=True))["balance"] == 5
    assert kc.auth_failed_keys() == []


def test_reduce_only_exit_does_not_read_balance():
    async def handler(method, path, **kw):
        raise AssertionError(f"exit must not call {method} {path}")

    c = _client("K3", handler)
    allowed, snap = asyncio.run(c._enforce_exposure_cap(
        ticker="KXBTC15M-X", side="yes", action="sell", count=7, price=0.4))
    assert allowed == 7 and snap["balance_skipped"] == "reduce_exposure"
