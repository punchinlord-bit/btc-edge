"""Cashout / exit execution pipeline tests.

Covers: (1) signature path normalization (``?limit=200`` stripped); (2) closing an
open YES position on a cashout signal never places a BUY; (3) fallback to the local
ledger when ``GET /portfolio/positions`` times out / 401s; (4) clean
``no_open_position`` skip at zero contracts; plus the credential healthcheck.
"""

from __future__ import annotations

import asyncio
import base64
import tempfile
from pathlib import Path

import pytest

from btc_edge.connectors.kalshi_client import KalshiSigner, _strip_query
from btc_edge.execution.cashout_healthcheck import check_wallet_auth
from btc_edge.execution.position_ledger import (
    PositionLedger,
    position_side_and_qty,
    resolve_held_positions,
    sell_instruction,
)

TICKER = "KXBTC15M-26DEC091330-45"


class _HttpError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


class _FakeClient:
    def __init__(self, positions=None, raise_on_positions=None, balance=None):
        self.positions = positions
        self.raise_on_positions = raise_on_positions
        self.balance = balance
        self.order_calls: list[dict] = []

    async def get_positions(self, limit=200):
        if self.raise_on_positions is not None:
            raise self.raise_on_positions
        if self.positions is None:
            return {"market_positions": []}
        return self.positions

    async def get_balance(self, force=False):
        if self.balance == "__raise__":
            raise _HttpError(401)
        return self.balance or {"balance": 100000}

    async def create_order(self, ticker, side, action, count, price, **kw):
        self.order_calls.append(
            {"ticker": ticker, "side": side, "action": action, "count": count,
             "price": price, **kw}
        )
        return {
            "order": {
                "order_id": "o1", "status": "executed",
                "filled_count": count, "remaining_count": 0, "ticker": ticker,
            }
        }


# --- 1. Signature path normalization ---------------------------------------

def test_strip_query_removes_query_string():
    assert _strip_query("/portfolio/positions?limit=200") == "/portfolio/positions"
    assert _strip_query("/portfolio/positions") == "/portfolio/positions"
    assert _strip_query("/markets?series_ticker=KXBTC15M&status=open&limit=20") == "/markets"


def test_signer_signs_query_stripped_path():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    signer = KalshiSigner("test-access-key", pem)
    signed = signer.sign("GET", "/portfolio/positions?limit=200")

    assert signed.headers["KALSHI-ACCESS-KEY"] == "test-access-key"
    assert signed.headers["KALSHI-ACCESS-TIMESTAMP"] == str(signed.timestamp_ms)
    signature = base64.b64decode(signed.headers["KALSHI-ACCESS-SIGNATURE"])
    message = f"{signed.timestamp_ms}GET/portfolio/positions".encode()
    key.public_key().verify(signature, message)  # raises if the path was mis-signed


# --- 2. Exit side/action semantics -----------------------------------------

def test_sell_instruction_never_buys():
    assert sell_instruction("yes", 10) == ("yes", "sell", 10)
    assert sell_instruction("no", 7) == ("no", "sell", 7)
    with pytest.raises(ValueError):
        sell_instruction("up", 5)
    with pytest.raises(ValueError):
        sell_instruction("yes", -1)


def test_position_side_and_qty_signed_fp():
    assert position_side_and_qty({"ticker": TICKER, "position_fp": "9.01"}) == ("yes", 9)
    assert position_side_and_qty({"ticker": TICKER, "position_fp": "-7.00"}) == ("no", 7)
    assert position_side_and_qty({"ticker": TICKER, "position_fp": "0"}) == (None, 0)
    assert position_side_and_qty({"ticker": TICKER, "yes": 3, "no": 0}) == ("yes", 3)
    assert position_side_and_qty({"ticker": TICKER, "position": -4}) == ("no", 4)


def test_exit_sells_held_side_not_buy():
    ledger = PositionLedger(Path(tempfile.mkdtemp()) / "l.db")
    ledger.record_entry("ADMIN", TICKER, "yes", 10)
    client = _FakeClient(raise_on_positions=_HttpError(401))  # live read fails -> ledger

    held = asyncio.run(resolve_held_positions(client, "ADMIN", TICKER, ledger=ledger))
    assert held == [("yes", 10)]
    side, action, qty = sell_instruction(held[0][0], held[0][1])
    assert (side, action, qty) == ("yes", "sell", 10)
    assert action != "buy"
    ledger.close()


# --- 3. Ledger fallback -----------------------------------------------------

def test_resolve_falls_back_to_ledger_on_401(tmp_path):
    ledger = PositionLedger(tmp_path / "ledger.db")
    ledger.record_entry("ADMIN", TICKER, "no", 6)
    client = _FakeClient(raise_on_positions=_HttpError(401))
    held = asyncio.run(resolve_held_positions(client, "ADMIN", TICKER, ledger=ledger))
    assert held == [("no", 6)]
    ledger.close()


def test_resolve_falls_back_to_ledger_on_timeout(tmp_path):
    ledger = PositionLedger(tmp_path / "ledger.db")
    ledger.record_entry("ADMIN", TICKER, "yes", 4)

    class _SlowClient:
        async def get_positions(self, limit=200):
            await asyncio.sleep(10)
            return {"market_positions": []}

    held = asyncio.run(
        resolve_held_positions(_SlowClient(), "ADMIN", TICKER, ledger=ledger, timeout_s=0.01)
    )
    assert held == [("yes", 4)]
    ledger.close()


def test_resolve_prefers_live_and_syncs_ledger(tmp_path):
    ledger = PositionLedger(tmp_path / "ledger.db")
    ledger.record_entry("ADMIN", TICKER, "yes", 2)  # stale
    client = _FakeClient(
        positions={"market_positions": [{"ticker": TICKER, "position_fp": "5.00"}]}
    )
    held = asyncio.run(resolve_held_positions(client, "ADMIN", TICKER, ledger=ledger))
    assert held == [("yes", 5)]
    assert ledger.open_for_ticker("ADMIN", TICKER) == [("yes", 5)]
    ledger.close()


# --- 4. no_open_position skip -----------------------------------------------

def test_resolve_empty_when_no_open_position(tmp_path):
    ledger = PositionLedger(tmp_path / "ledger.db")
    client = _FakeClient(positions={"market_positions": []})
    held = asyncio.run(resolve_held_positions(client, "ADMIN", TICKER, ledger=ledger))
    assert held == []
    ledger.close()


def test_ledger_entry_exit_roundtrip(tmp_path):
    ledger = PositionLedger(tmp_path / "ledger.db")
    ledger.record_entry("ADMIN", TICKER, "yes", 10)
    ledger.record_exit("ADMIN", TICKER, "yes", 10)
    assert ledger.open_for_ticker("ADMIN", TICKER) == []
    ledger.close()


# --- Healthcheck ------------------------------------------------------------

def test_healthcheck_ok_and_auth_failure():
    ok = asyncio.run(check_wallet_auth(_FakeClient(balance={"balance": 12345}), "ADMIN"))
    assert ok.ok and ok.balance_cents == 12345 and ok.http_status == 200

    bad = asyncio.run(check_wallet_auth(_FakeClient(balance="__raise__"), "ADMIN"))
    assert not bad.ok and bad.reason == "auth_failed" and bad.http_status == 401


# --- 5. Exact-ticker matching (no cross-window relabel) ----------------------

OTHER_WINDOW = "KXBTC15M-26DEC091315-45"


def test_explicit_ticker_never_matches_other_window(tmp_path):
    ledger = PositionLedger(tmp_path / "ledger.db")
    client = _FakeClient(
        positions={"market_positions": [{"ticker": OTHER_WINDOW, "position_fp": "8.00"}]}
    )
    held = asyncio.run(resolve_held_positions(client, "ADMIN", TICKER, ledger=ledger))
    assert held == []
    # ...and the other window's contract is never written under TICKER.
    assert ledger.open_for_ticker("ADMIN", TICKER) == []
    ledger.close()


def test_series_fallback_keeps_each_rows_own_ticker(tmp_path):
    from btc_edge.execution.position_ledger import resolve_held_rows

    ledger = PositionLedger(tmp_path / "ledger.db")
    client = _FakeClient(
        positions={"market_positions": [
            {"ticker": OTHER_WINDOW, "position_fp": "8.00"},
            {"ticker": "KXETH15M-26DEC091330-45", "position_fp": "3.00"},
        ]}
    )
    rows = asyncio.run(
        resolve_held_rows(client, "ADMIN", TICKER, ledger=ledger, exact_ticker=False)
    )
    assert rows == [("yes", 8, OTHER_WINDOW)]
    assert ledger.open_for_ticker("ADMIN", OTHER_WINDOW) == [("yes", 8)]
    assert ledger.open_for_ticker("ADMIN", TICKER) == []
    ledger.close()


def test_exit_fill_reported_distinguishes_zero_from_missing():
    from btc_edge.kings_picks.dual_executor import _exit_fill_reported

    assert _exit_fill_reported({"order": {"order_id": "x", "fill_count_fp": "0.00"}})
    assert _exit_fill_reported({"order": {"order_id": "x", "filled_count": 0}})
    assert not _exit_fill_reported({"order": {"order_id": "x", "status": "executed"}})
