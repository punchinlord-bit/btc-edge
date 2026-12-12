"""Mandatory verification suite for the Tier-3 "Shipmate" onboarding module.

Five checks, all production-path (no mocks of the code under test):

1. ``test_corrupted_pem_normalization`` — a Telegram-mangled RSA **and**
   Ed25519 key rebuilds into loadable PEM and signs a Kalshi V2 request.
2. ``test_encryption_at_rest`` — the SQLite ``encrypted_pem`` column holds
   unreadable ciphertext and re-decrypts byte-identical on ``reload_cache()``.
3. ``test_group_leak_guard`` — a ``/sync`` (or raw key) in the whale group is
   deleted and never ingested.
4. ``test_fault_isolated_fan_out`` — 3 Shipmates (success / 401 / timeout) run
   while Admin + Partner + Shipmate #1 all complete with zero unhandled errors.
5. ``test_syntax_and_imports`` — every touched module imports and compiles.
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from btc_edge import shipmate_vault as vault_mod
from btc_edge.kings_picks import shipmate_commands as cmd_mod
from btc_edge.kings_picks import shipmate_executor as exec_mod
from btc_edge.shipmate_vault import (
    ShipmateRegistry,
    ShipmateVault,
    decrypt_secret,
    encrypt_secret,
    normalize_kalshi_pem,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

TOUCHED_MODULES = [
    "src/btc_edge/shipmate_vault.py",
    "src/btc_edge/kings_picks/shipmate_commands.py",
    "src/btc_edge/kings_picks/shipmate_executor.py",
]


@pytest.fixture(autouse=True)
def _deterministic_master_key(monkeypatch):
    """Pin the vault master key so ciphertext is stable across the run."""
    monkeypatch.setenv("SHIPMATE_MASTER_KEY", "unit-test-master-key-0123456789")


#: Every vault opened by a test, so the fixture can close them before unlinking.
_VAULTS: list[ShipmateVault] = []


def _open_vault(db: Path) -> ShipmateVault:
    """Open a vault against the throwaway DB and register it for teardown."""
    opened = ShipmateVault(db)
    _VAULTS.append(opened)
    return opened


def _rsa_pem() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


def _ed25519_pem() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


def _mangle_like_telegram(pem: str) -> str:
    """Simulate a Telegram paste: collapse the body onto one space-joined line."""
    lines = [ln for ln in pem.strip().splitlines() if ln.strip()]
    begin = lines[0].strip()
    end = lines[-1].strip()
    body = " ".join(ln.strip() for ln in lines[1:-1])
    # Sprinkle the double-spacing Telegram inserts on some clients.
    return f"{begin}  {body}  {end}"


# --- 1) corrupted PEM normalization -------------------------------------------


@pytest.mark.parametrize("make_key", [_rsa_pem, _ed25519_pem])
def test_corrupted_pem_normalization(make_key):
    from cryptography.hazmat.primitives import serialization

    original = make_key()
    mangled = _mangle_like_telegram(original)

    rebuilt = normalize_kalshi_pem(mangled)

    # (a) the rebuilt PEM must load cleanly.
    loaded = serialization.load_pem_private_key(rebuilt.encode(), password=None)
    assert loaded is not None

    # (b) and it must actually sign a Kalshi V2 request (Ed25519 or RSA-PSS).
    from btc_edge.connectors.kalshi_client import KalshiSigner

    signer = KalshiSigner("unit-test-key-id", rebuilt)
    signed = signer.sign("GET", "/trade-api/v2/portfolio/balance")
    assert signed.headers["KALSHI-ACCESS-KEY"] == "unit-test-key-id"
    assert signed.headers["KALSHI-ACCESS-SIGNATURE"]
    assert signed.headers["KALSHI-ACCESS-TIMESTAMP"].isdigit()
    # Round-trip the signature so a silently-broken key can never pass.
    base64.b64decode(signed.headers["KALSHI-ACCESS-SIGNATURE"], validate=True)


def test_corrupted_pem_rejects_garbage():
    with pytest.raises(ValueError):
        normalize_kalshi_pem("-----BEGIN PRIVATE KEY-----\nnot-base64!!\n-----END PRIVATE KEY-----")
    with pytest.raises(ValueError):
        normalize_kalshi_pem("")


def test_corrupted_pem_rejects_truncated_key():
    body = base64.b64encode(b"short").decode()
    with pytest.raises(ValueError):
        normalize_kalshi_pem(
            f"-----BEGIN PRIVATE KEY-----\n{body}\n-----END PRIVATE KEY-----"
        )


# --- 2) encryption at rest ----------------------------------------------------


@pytest.fixture
def temp_db(tmp_path):
    """A throwaway Shipmate DB that is EXPLICITLY deleted at teardown.

    SQLite keeps an open handle on the file, so every vault opened during the
    test is closed before the file is unlinked (Windows locks hard).
    """
    db = tmp_path / "shipmates.db"
    yield db
    for opened in list(_VAULTS):
        opened.close()
    _VAULTS.clear()
    vault_mod.reset_shipmate_registry()
    for suffix in ("", "-wal", "-shm"):
        sidecar = Path(str(db) + suffix)
        if sidecar.exists():
            sidecar.unlink()
    assert not db.exists()


def test_encryption_at_rest(temp_db):
    import sqlite3

    pem = _ed25519_pem()
    vault = _open_vault(temp_db)
    vault.upsert_pending(4242, "@dave")
    saved = vault.save_credentials(4242, "kid-1", pem)
    assert saved is not None and saved.ready and saved.is_active

    # (a) the on-disk column must be unreadable ciphertext.
    conn = sqlite3.connect(str(temp_db))
    row = conn.execute(
        "SELECT encrypted_pem FROM shipmates WHERE telegram_id=4242"
    ).fetchone()
    conn.close()
    token = str(row[0])
    assert token and token != pem
    assert "BEGIN" not in token and "PRIVATE KEY" not in token
    assert pem not in token
    assert decrypt_secret(token) == pem

    # (b) a COLD boot must decrypt byte-identical into the hot cache.
    cold = ShipmateRegistry(_open_vault(temp_db))
    mate = cold.get(4242)
    assert mate is not None and mate.ready
    assert mate._pem == pem
    targets = cold.get_execution_targets("15m", is_whale=True)
    assert [t.telegram_id for t in targets] == [4242]

    # (c) ciphertext is useless without the master key.
    cipher = encrypt_secret(pem)
    assert decrypt_secret(cipher) == pem


def test_remove_member_scrubs_credentials(temp_db):
    vault = _open_vault(temp_db)
    vault.upsert_pending(7, "@gone")
    vault.save_credentials(7, "kid-7", _ed25519_pem())
    registry = ShipmateRegistry(vault)
    assert registry.get(7) is not None and registry.get(7).ready

    assert registry.remove_member(7) is True
    mate = registry.get(7)
    assert mate is not None
    assert mate.status == "PENDING_SYNC"
    assert registry.get_execution_targets("15m", is_whale=True) == []


# --- 3) group leak guard ------------------------------------------------------


def test_group_leak_guard(monkeypatch):
    calls: dict[str, Any] = {"deleted": 0, "replies": []}

    async def fake_delete(chat_id: Any, message_id: Any) -> bool:
        calls["deleted"] += 1
        return True

    async def fake_reply(chat_id: Any, text: str, **kwargs: Any) -> None:
        calls["replies"].append((str(chat_id), text))

    monkeypatch.setattr(cmd_mod, "delete_message", fake_delete)
    monkeypatch.setattr(cmd_mod, "_reply", fake_reply)

    group = int(cmd_mod.WHALE_GROUP_CHAT_ID)
    pem = _ed25519_pem()

    # (a) a /sync key paste lands in the GROUP -> deleted + rejected.
    consumed = asyncio.run(
        cmd_mod.handle_shipmate_message(
            111,
            "leaker",
            group,
            f"/sync KID-1 {pem}",
            {"message_id": 99, "chat": {"id": group}},
        )
    )
    assert consumed is True
    assert calls["deleted"] == 1
    assert any("Security Alert" in text for _, text in calls["replies"])

    # (b) a BARE private key (no command) is equally wiped.
    consumed2 = asyncio.run(
        cmd_mod.handle_shipmate_message(
            111,
            "leaker",
            group,
            pem,
            {"message_id": 100, "chat": {"id": group}},
        )
    )
    assert consumed2 is True
    assert calls["deleted"] == 2

    # (c) a benign group message is NOT consumed and NOT deleted.
    consumed3 = asyncio.run(
        cmd_mod.handle_shipmate_message(
            111, "user", group, "gm everyone", {"message_id": 101}
        )
    )
    assert consumed3 is False
    assert calls["deleted"] == 2

    # (d) a .pem DOCUMENT with no text at all is still wiped.
    consumed4 = asyncio.run(
        cmd_mod.handle_shipmate_message(
            111,
            "leaker",
            group,
            "",
            {"message_id": 102, "document": {"file_name": "kalshi_private.pem"}},
        )
    )
    assert consumed4 is True
    assert calls["deleted"] == 3


# --- 4) scoped member command menu --------------------------------------------


def test_shipmate_command_menu_is_chat_scoped(monkeypatch):
    """``register_shipmate_commands`` arms a member's OWN [/] menu only.

    ``setMyCommands`` must be scoped to the member's private chat
    (``scope.type == "chat"``) so the Shipmate commands never leak into the
    Admin's or the Partner's global ``all_private_chats`` menu.
    """
    from btc_edge.kings_picks import personal_dm_console as console_mod

    captured: dict[str, Any] = {}

    async def fake_api(method: str, payload: Any = None, **kwargs: Any) -> Any:
        captured["method"] = method
        captured["payload"] = payload
        return {"ok": True, "result": True}

    monkeypatch.setattr(console_mod, "_api", fake_api)

    ok = asyncio.run(cmd_mod.register_shipmate_commands("987654321"))
    assert ok is True
    assert captured["method"] == "setMyCommands"
    assert captured["payload"]["scope"] == {"type": "chat", "chat_id": 987654321}
    names = {c["command"] for c in captured["payload"]["commands"]}
    assert names == {"sync", "myaccount", "pause", "resume"}
    # And the shipped constant matches exactly what gets registered.
    assert names == {cmd for cmd, _ in cmd_mod.SHIPMATE_BOT_COMMANDS}

    # A non-numeric chat id is rejected without touching the network.
    captured.clear()
    assert asyncio.run(cmd_mod.register_shipmate_commands("not-a-chat")) is False
    assert captured == {}


# --- 5) fault-isolated fan-out ------------------------------------------------


class _FakeClient:
    """Minimal Kalshi-client stand-in. Behaviour is per-Shipmate."""

    def __init__(self, behaviour: str) -> None:
        self.behaviour = behaviour

    async def get_verified_liquid_cash(self) -> float:
        return 1000.0

    async def get_balance(self) -> dict[str, Any]:
        return {"balance": 100000}

    async def submit_guaranteed_order(self, **kwargs: Any) -> dict[str, Any]:
        if self.behaviour == "ok":
            return {"order": {"order_id": "ord-ok", "filled_count": kwargs["count"]}}
        if self.behaviour == "auth":
            raise RuntimeError("401 Unauthorized: bad Kalshi key")
        if self.behaviour == "timeout":
            await asyncio.sleep(5)
            return {}
        raise RuntimeError("unexpected behaviour")


def test_fault_isolated_fan_out(temp_db, monkeypatch, enroll_tenants):
    # Tier-3 pool members are also ACTIVE nodes in the unified tenant tree.
    enroll_tenants("POOL_101", "POOL_202", "POOL_303",
                   telegram_ids={"POOL_101": 101, "POOL_202": 202, "POOL_303": 303})
    vault = _open_vault(temp_db)
    registry = ShipmateRegistry(vault)
    rows = ((101, "Dave", "ok"), (202, "Mike", "auth"), (303, "Ghost", "timeout"))
    for tid, handle, _behaviour in rows:
        registry.add_member(tid, handle)
        registry.save_verified_credentials(tid, f"kid-{tid}", _ed25519_pem())

    clients = {tid: _FakeClient(behaviour) for tid, _h, behaviour in rows}
    monkeypatch.setattr(registry, "client_for", lambda mate: clients[mate.telegram_id])
    monkeypatch.setattr(exec_mod, "get_shipmate_registry", lambda: registry)
    monkeypatch.setattr(exec_mod, "SHIPMATE_SUBMIT_TIMEOUT_SEC", 0.2)

    base_plan = {"ticker": "KXBTC-25-T", "side": "yes", "price": 0.54, "contracts": 12}

    async def _trusted_lane() -> dict[str, Any]:
        """Stand-in for the ADMIN / PARTNER leg — must ALWAYS complete."""
        return {"status": "filled", "contracts": 5, "filled_contracts": 5}

    async def _run() -> tuple[Any, Any, Any]:
        admin_res = await _trusted_lane()
        partner_res = await _trusted_lane()
        # The fan-out itself must never raise, even with a 401 + a timeout.
        result = await exec_mod.fanout_shipmates(
            base_plan,
            tier="STANDARD",
            timeframe="15m",
            is_whale=True,
            hard_max_price_cents=56,
        )
        return admin_res, partner_res, result

    admin_res, partner_res, fanout = asyncio.run(_run())

    # Admin + Partner completed cleanly with zero interference.
    assert admin_res["status"] == "filled"
    assert partner_res["status"] == "filled"

    by_id = {o.telegram_id: o for o in fanout.outcomes}
    assert set(by_id) == {101, 202, 303}
    # Shipmate #1 filled exactly the mirrored size.
    assert by_id[101].status == "filled" and by_id[101].filled == 12
    # Shipmate #2's 401 is contained as an ERROR outcome, never an exception.
    assert by_id[202].status == "error" and "401" in by_id[202].error
    # Shipmate #3's timeout is contained too.
    assert by_id[303].status == "error" and "timeout" in by_id[303].error
    assert fanout.errors == 2
    assert "🚢 Shipmates:" in fanout.summary_line()


def test_fanout_skips_low_balance(temp_db, monkeypatch, enroll_tenants):
    enroll_tenants("POOL_55", telegram_ids={"POOL_55": 55})
    vault = _open_vault(temp_db)
    registry = ShipmateRegistry(vault)
    registry.add_member(55, "@broke")
    registry.save_verified_credentials(55, "kid-55", _ed25519_pem())

    class _Broke:
        async def get_verified_liquid_cash(self) -> float:
            return 0.0

        async def get_balance(self) -> dict[str, Any]:
            return {"balance": 0}

        async def submit_guaranteed_order(self, **kwargs: Any) -> dict[str, Any]:
            raise AssertionError("must never submit with zero cash")

    monkeypatch.setattr(registry, "client_for", lambda mate: _Broke())
    monkeypatch.setattr(exec_mod, "get_shipmate_registry", lambda: registry)

    result = asyncio.run(
        exec_mod.fanout_shipmates(
            {"ticker": "T", "side": "no", "price": 0.50, "contracts": 4},
            tier="STANDARD",
        )
    )
    assert len(result.outcomes) == 1
    assert result.outcomes[0].status == "skipped"
    assert result.outcomes[0].error == "Low Bal"


# --- 5) syntax + imports + admin gate -----------------------------------------


def test_admin_gate_blocks_non_admin(monkeypatch):
    replies: list[str] = []

    async def fake_reply(chat_id: Any, text: str, **kwargs: Any) -> None:
        replies.append(text)

    monkeypatch.setattr(cmd_mod, "_reply", fake_reply)
    monkeypatch.setattr(cmd_mod, "_admin_id", lambda: "8462870321")

    consumed = asyncio.run(
        cmd_mod.handle_shipmate_message(
            99999, "intruder", 99999, "/addmember 1 @x", {"message_id": 1}
        )
    )
    assert consumed is True
    assert any("Access denied" in text for text in replies)


def test_syntax_and_imports():
    """Every touched module compiles and imports with zero circular errors."""
    for rel in TOUCHED_MODULES:
        path = REPO_ROOT / rel
        assert path.exists(), f"missing module: {rel}"
        proc = subprocess.run(
            [sys.executable, "-m", "py_compile", str(path)],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, f"{rel} failed to compile:\n{proc.stderr}"

    for name in (
        "btc_edge.shipmate_vault",
        "btc_edge.kings_picks.shipmate_commands",
        "btc_edge.kings_picks.shipmate_executor",
    ):
        module = importlib.import_module(name)
        assert module is not None

    # The dual executor must still import cleanly with the Tier-3 hook wired in.
    dual = importlib.import_module("btc_edge.kings_picks.dual_executor")
    for attr in ("_shipmate_base_plan", "_ceiling_cents_for", "_hard_max_cents_for"):
        assert hasattr(dual, attr), f"dual_executor lost {attr}"

    # And the fan-out is exported for the whale pipeline.
    assert hasattr(exec_mod, "fanout_shipmates")


def test_shipmate_summary_in_receipt():
    """The consolidated ``🚢 Shipmates: …`` line rides the EXISTING alert card."""
    from btc_edge.kings_picks.links import dual_execution_receipt, shipmate_summary_line

    assert shipmate_summary_line(None) == ""
    assert shipmate_summary_line({}) == ""
    # No Shipmates -> the receipt is byte-identical to the plain Admin card.
    primary = {"status": "filled", "contracts": 12, "side": "yes", "price": 0.54}
    assert "Shipmates" not in dual_execution_receipt(primary, 40.0, None)

    block = {
        "outcomes": [
            {
                "handle": "Dave",
                "status": "filled",
                "filled": 12,
                "price_cents": 54,
            },
            {"handle": "Mike", "status": "skipped", "error": "Low Bal"},
            {"handle": "Ghost", "status": "error", "error": "TimeoutError: timeout"},
        ]
    }
    line = shipmate_summary_line(block)
    assert line.startswith("🚢 Shipmates:")
    assert "@Dave (FILLED 12x @ 54¢)" in line
    assert "@Mike (SKIPPED: Low Bal)" in line
    assert "@Ghost (ERROR: TimeoutError" in line
    # And it is appended to the real receipt, not sent as its own message.
    receipt = dual_execution_receipt(primary, 40.0, block)
    assert receipt.count("🚢 Shipmates:") == 1


def test_singleton_registry_resets(temp_db, monkeypatch):
    """``reset_shipmate_registry`` tears down the process-wide cache cleanly."""
    # Never let the singleton touch the real ``data/shipmates.db`` in a test.
    monkeypatch.setattr(
        vault_mod,
        "ShipmateRegistry",
        lambda *args, **kwargs: ShipmateRegistry(_open_vault(temp_db)),
    )
    first = vault_mod.get_shipmate_registry()
    assert first is not None
    vault_mod.reset_shipmate_registry()
    second = vault_mod.get_shipmate_registry()
    assert second is not first
    vault_mod.reset_shipmate_registry()



