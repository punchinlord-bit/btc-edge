"""Barbossa DM-only Kalshi wallet sync + Admin /unsynced radar (all tmp_path)."""
from __future__ import annotations

import base64
import time
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

from btc_edge.accounts import tenant_tree as tt
from btc_edge.kings_picks import barbossa_sync as bs
from btc_edge.kings_picks import tenants as tenants_mod
from btc_edge.kings_picks.tenants import TenantRegistry, TenantVault

ADMIN_ID = 8462870321
MEMBER_ID = 7000000447
SIGNALS_ID = 7000000838
REVOKED_ID = 7000000999
KAI_ID = 7000000597
KEY_ID = "a1b2c3d4-e5f6-4789-9abc-def012345678"


# ---------------------------------------------------------------- fixtures --


def _ed25519_pem() -> tuple[str, Any]:
    key = ed25519.Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    return pem, key.public_key()


def _rsa_pem() -> tuple[str, Any]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM,
                            serialization.PrivateFormat.TraditionalOpenSSL,
                            serialization.NoEncryption()).decode()
    return pem, key.public_key()


class FakeTransport:
    def __init__(self, *, unreachable: set[Any] | None = None, files: dict[str, str] | None = None):
        self.sent: list[tuple[str, str, Any]] = []
        self.deleted: list[tuple[str, Any]] = []
        self.answers: list[tuple[Any, str]] = []
        self.unreachable = {str(x) for x in (unreachable or set())}
        self.files = files or {}
        self.downloads: list[str] = []

    async def send(self, chat_id, text, reply_markup=None):
        if str(chat_id) in self.unreachable:
            return bs.SendResult(False, unreachable=True)
        self.sent.append((str(chat_id), text, reply_markup))
        return bs.SendResult(True)

    async def delete(self, chat_id, message_id):
        self.deleted.append((str(chat_id), message_id))
        return True

    async def download(self, file_id):
        self.downloads.append(file_id)
        return self.files.get(file_id)

    async def answer(self, cb_id, text):
        self.answers.append((cb_id, text))
        return True

    async def bot_username(self):
        return "cleansebtcbot"

    def transport(self) -> bs.Transport:
        return bs.Transport(send=self.send, delete=self.delete, download=self.download,
                            answer=self.answer, bot_username=self.bot_username)

    def texts(self, chat_id: Any) -> list[str]:
        return [t for c, t, _ in self.sent if c == str(chat_id)]


class FakeKalshi:
    """Stands in for KalshiClient; proves the signer really signs."""

    def __init__(self, signer, *, status: int | None = None, body: str = "", public_key=None,
                 balance_cents: int = 12_345):
        self.signer = signer
        self.status = status
        self.body = body
        self.public_key = public_key
        self.balance_cents = balance_cents
        self.closed = False

    async def get_balance(self, force: bool = False):
        signed = self.signer.sign("GET", "/trade-api/v2/portfolio/balance")
        if self.public_key is not None:
            msg = (signed.headers["KALSHI-ACCESS-TIMESTAMP"] + "GET"
                   + "/trade-api/v2/portfolio/balance").encode()
            sig = base64.b64decode(signed.headers["KALSHI-ACCESS-SIGNATURE"])
            if isinstance(self.public_key, ed25519.Ed25519PublicKey):
                self.public_key.verify(sig, msg)
            else:
                self.public_key.verify(sig, msg, padding.PSS(
                    mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                    hashes.SHA256())
        if self.status is not None:
            req = httpx.Request("GET", "https://kalshi.test/trade-api/v2/portfolio/balance")
            resp = httpx.Response(self.status, text=self.body, request=req)
            raise httpx.HTTPStatusError("kalshi error", request=req, response=resp)
        return {"balance": self.balance_cents}

    async def aclose(self):
        self.closed = True


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("SHIPMATE_MASTER_KEY", "unit-test-master-key-0123456789")
    monkeypatch.setattr(tenants_mod, "TENANT_DB_PATH", str(tmp_path / "tenants.db"))
    reg = TenantRegistry(TenantVault(tmp_path / "tenants.db"))
    monkeypatch.setattr(tenants_mod, "get_tenant_registry", lambda: reg)
    monkeypatch.delenv("KALSHI_KAIDONNO_API_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_KAIDONNO_PRIVATE_KEY", raising=False)
    yield reg
    reg.close()


@pytest.fixture
def tree(registry):
    store = tt.get_tenant_tree()
    store.insert_if_absent(tenant_id=f"USER_{MEMBER_ID}", role=tt.ROLE_PARTNER,
                           tier=tt.TIER_2_AUTOMATION, status=tt.STATUS_PENDING_SETUP,
                           telegram_user_id=MEMBER_ID, handle="Calledtoclose",
                           expires_at=time.time() + 20 * 86400)
    store.insert_if_absent(tenant_id=f"USER_{SIGNALS_ID}", role=tt.ROLE_PARTNER,
                           tier=tt.TIER_1_SIGNALS, status=tt.STATUS_ACTIVE,
                           telegram_user_id=SIGNALS_ID, handle="signals")
    store.insert_if_absent(tenant_id=f"USER_{REVOKED_ID}", role=tt.ROLE_PARTNER,
                           tier=tt.TIER_3_LIFETIME, status=tt.STATUS_REVOKED,
                           telegram_user_id=REVOKED_ID, handle="gone")
    # Production shape for KAIDONNO: static lane, no .env key, pending setup.
    store.record_wallet_auth("KAIDONNO", False, detail="test reset")
    store.update("KAIDONNO", event="test", status=tt.STATUS_PENDING_SETUP,
                 telegram_user_id=KAI_ID, handle="kaidonno", credential_source=tt.CRED_NONE)
    with store._connect() as conn:  # never checked yet: a clean "no_key" blocker
        conn.execute("UPDATE tenant_nodes SET wallet_auth_checked_at = NULL "
                     "WHERE tenant_id = 'KAIDONNO'")
    return store


def _dm(uid: int, text: str = "", **extra: Any) -> dict[str, Any]:
    msg = {"message_id": int(time.time() * 1000) % 100000, "from": {"id": uid},
           "chat": {"id": uid, "type": "private"}, "text": text}
    msg.update(extra)
    return msg


async def _run_flow(ft: FakeTransport, uid: int, pem: str, factory) -> None:
    t = ft.transport()
    assert await bs.handle_message(_dm(uid, "/start sync"), transport=t)
    assert await bs.handle_message(_dm(uid, KEY_ID), transport=t)
    assert await bs.handle_message(_dm(uid, pem), transport=t, client_factory=factory)


# ------------------------------------------------------------ signing ------


@pytest.mark.parametrize("maker", [_ed25519_pem, _rsa_pem], ids=["ed25519", "rsa_pss"])
async def test_verify_signs_with_both_key_types(maker):
    pem, pub = maker()
    seen = {}

    def factory(signer):
        seen["type"] = signer.key_type
        seen["client"] = FakeKalshi(signer, public_key=pub)
        return seen["client"]

    res = await bs.verify_credentials(KEY_ID, pem, client_factory=factory)
    assert res.ok and res.balance_cents == 12_345
    assert seen["type"] == ("ed25519" if maker is _ed25519_pem else "rsa")
    assert seen["client"].closed is True


async def test_malformed_pem_is_classified():
    res = await bs.verify_credentials(KEY_ID, "-----BEGIN PRIVATE KEY-----\nnope\n-----END PRIVATE KEY-----")
    assert res.code == bs.RESULT_MALFORMED_PEM


@pytest.mark.parametrize("status,body,code", [
    (401, '{"error":{"code":"NOT_FOUND"}}', bs.RESULT_AUTH_NOT_FOUND),
    (403, '{"error":{"code":"insufficient_scope"}}', bs.RESULT_INSUFFICIENT_SCOPE),
    (500, "boom", bs.RESULT_UNREACHABLE),
])
async def test_kalshi_failures_map_to_guidance(status, body, code):
    pem, _ = _ed25519_pem()
    res = await bs.verify_credentials(
        KEY_ID, pem, client_factory=lambda s: FakeKalshi(s, status=status, body=body))
    assert res.code == code


# ----------------------------------------------------- happy path + store --


async def test_member_sync_flips_trading_without_restart(tree, registry):
    pem, pub = _ed25519_pem()
    ft = FakeTransport()
    before = tree.get(f"USER_{MEMBER_ID}")
    assert not tt.may_open_new_entry(f"USER_{MEMBER_ID}", tt.LANE_SHARK)[0]
    await _run_flow(ft, MEMBER_ID, pem, lambda s: FakeKalshi(s, public_key=pub))
    node = tree.get(f"USER_{MEMBER_ID}")
    assert node.wallet_auth_ok and node.trading_enabled and node.status == tt.STATUS_ACTIVE
    assert node.tier == tt.TIER_2_AUTOMATION            # tier never chosen by member
    assert node.expires_at == pytest.approx(before.expires_at)  # paid expiry kept
    assert tt.may_open_new_entry(f"USER_{MEMBER_ID}", tt.LANE_SHARK) == (True, "")
    assert tenants_mod.resolve_kalshi_credentials(MEMBER_ID) is not None
    assert registry.get(MEMBER_ID).wager.armed is True
    texts = ft.texts(MEMBER_ID)
    assert "Wallet synced" in texts[-1] and "$123.45" in texts[-1]
    assert any("Barbossa sync" in t for t in ft.texts(ADMIN_ID))
    # The private key never appears in ANY outbound message.
    assert all("PRIVATE KEY-----\n" not in t and pem not in t for _, t, _ in ft.sent)


async def test_private_key_message_is_deleted(tree):
    pem, pub = _rsa_pem()
    ft = FakeTransport()
    t = ft.transport()
    await bs.handle_message(_dm(MEMBER_ID, "/setup"), transport=t)
    await bs.handle_message(_dm(MEMBER_ID, KEY_ID), transport=t)
    key_msg = _dm(MEMBER_ID, pem)
    await bs.handle_message(key_msg, transport=t, client_factory=lambda s: FakeKalshi(s, public_key=pub))
    assert (str(MEMBER_ID), key_msg["message_id"]) in ft.deleted


async def test_pem_file_upload_is_read_then_deleted(tree):
    pem, pub = _ed25519_pem()
    ft = FakeTransport(files={"FILE1": pem})
    t = ft.transport()
    await bs.handle_message(_dm(MEMBER_ID, "/setup"), transport=t)
    await bs.handle_message(_dm(MEMBER_ID, KEY_ID), transport=t)
    doc = _dm(MEMBER_ID, "", document={"file_id": "FILE1", "file_name": "kalshi.pem",
                                       "file_size": len(pem)})
    await bs.handle_message(doc, transport=t, client_factory=lambda s: FakeKalshi(s, public_key=pub))
    assert ft.downloads == ["FILE1"]
    assert (str(MEMBER_ID), doc["message_id"]) in ft.deleted
    assert tree.get(f"USER_{MEMBER_ID}").trading_enabled


async def test_401_resets_to_key_id_and_saves_nothing(tree):
    pem, _ = _ed25519_pem()
    ft = FakeTransport()
    await _run_flow(ft, MEMBER_ID, pem,
                    lambda s: FakeKalshi(s, status=401, body='{"code":"NOT_FOUND"}'))
    assert "Production" in ft.texts(MEMBER_ID)[-1]
    node = tree.get(f"USER_{MEMBER_ID}")
    assert not node.wallet_auth_ok and not node.trading_enabled
    assert tenants_mod.resolve_kalshi_credentials(MEMBER_ID) is None
    assert bs.get_state_store().get(node.tenant_id).last_auth_error == bs.RESULT_AUTH_NOT_FOUND
    radar = {m.tenant_id: m.blocker for m in bs.unsynced_members()}
    assert radar[node.tenant_id] == bs.BLOCKER_AUTH_FAILED
    assert radar["KAIDONNO"] == bs.BLOCKER_NO_KEY


async def test_403_scope_message(tree):
    pem, _ = _ed25519_pem()
    ft = FakeTransport()
    await _run_flow(ft, MEMBER_ID, pem,
                    lambda s: FakeKalshi(s, status=403, body='{"code":"insufficient_scope"}'))
    assert "Read + Write" in ft.texts(MEMBER_ID)[-1]
    assert not tree.get(f"USER_{MEMBER_ID}").trading_enabled


async def test_kaidonno_static_lane_syncs_into_encrypted_slot(tree):
    from btc_edge.accounts import static_wallet_credentials as swc
    from btc_edge.kings_picks.kaidonno_wallet import _kaidonno_credentials

    pem, pub = _ed25519_pem()
    ft = FakeTransport()
    await _run_flow(ft, KAI_ID, pem, lambda s: FakeKalshi(s, public_key=pub))
    node = tree.get("KAIDONNO")
    assert node.wallet_auth_ok and node.trading_enabled and node.status == tt.STATUS_ACTIVE
    assert swc.resolve("KAIDONNO") == (KEY_ID, pem.strip()) or swc.resolve("KAIDONNO")[0] == KEY_ID
    assert _kaidonno_credentials()[0] == KEY_ID      # lane picks it up, no restart
    # Never creates a duplicate USER_<id> tenant for the static lane.
    assert tree.get(f"USER_{KAI_ID}") is None


# ------------------------------------------------------------- refusals ----


async def test_group_chat_key_is_deleted_and_dm_button_offered(tree):
    pem, _ = _ed25519_pem()
    ft = FakeTransport()
    msg = {"message_id": 55, "from": {"id": MEMBER_ID},
           "chat": {"id": -1004487238478, "type": "supergroup"}, "text": pem}
    assert await bs.handle_message(msg, transport=ft.transport())
    assert ("-1004487238478", 55) in ft.deleted
    _, text, markup = ft.sent[-1]
    assert "Never share" in text
    assert markup["inline_keyboard"][0][0]["url"] == "https://t.me/cleansebtcbot?start=sync"
    assert not bs.in_flow(MEMBER_ID)


async def test_group_sync_command_never_starts_a_flow(tree):
    ft = FakeTransport()
    msg = {"message_id": 56, "from": {"id": MEMBER_ID},
           "chat": {"id": -100123, "type": "group"}, "text": "/setup"}
    assert await bs.handle_message(msg, transport=ft.transport())
    assert not bs.in_flow(MEMBER_ID) and ft.deleted == []


async def test_revoked_member_cannot_bypass_by_resubmitting_key(tree, registry):
    pem, pub = _ed25519_pem()
    ft = FakeTransport()
    t = ft.transport()
    await bs.handle_message(_dm(REVOKED_ID, "/register"), transport=t)
    assert not bs.in_flow(REVOKED_ID)
    stray = _dm(REVOKED_ID, pem)
    assert await bs.handle_message(stray, transport=t,
                                   client_factory=lambda s: FakeKalshi(s, public_key=pub))
    assert (str(REVOKED_ID), stray["message_id"]) in ft.deleted
    node = tree.get(f"USER_{REVOKED_ID}")
    assert node.status == tt.STATUS_REVOKED and not node.trading_enabled
    assert registry.get(REVOKED_ID) is None


async def test_revoke_mid_flow_stops_the_flow(tree):
    pem, pub = _ed25519_pem()
    ft = FakeTransport()
    t = ft.transport()
    await bs.handle_message(_dm(MEMBER_ID, "/setup"), transport=t)
    await bs.handle_message(_dm(MEMBER_ID, KEY_ID), transport=t)
    tree.update(f"USER_{MEMBER_ID}", event="admin_revoked", status=tt.STATUS_REVOKED)
    await bs.handle_message(_dm(MEMBER_ID, pem), transport=t,
                            client_factory=lambda s: FakeKalshi(s, public_key=pub))
    node = tree.get(f"USER_{MEMBER_ID}")
    assert node.status == tt.STATUS_REVOKED and not node.wallet_auth_ok


async def test_signals_only_and_strangers_are_refused(tree):
    ft = FakeTransport()
    t = ft.transport()
    await bs.handle_message(_dm(SIGNALS_ID, "/setup"), transport=t)
    await bs.handle_message(_dm(123456, "/setup"), transport=t)
    assert not bs.in_flow(SIGNALS_ID) and not bs.in_flow(123456)
    assert "Full Automation" in ft.texts(SIGNALS_ID)[-1]
    assert "/join" in ft.texts(123456)[-1]


def test_record_wallet_auth_never_enables_a_revoked_node(tree):
    node = tree.record_wallet_auth(f"USER_{REVOKED_ID}", True, detail="t")
    assert node.wallet_auth_ok and not node.trading_enabled
    assert node.status == tt.STATUS_REVOKED


# ----------------------------------------------------- nudges + radar ------


async def test_nudge_cooldown_and_snooze(tree):
    ft = FakeTransport()
    t = ft.transport()
    now = time.time()
    first = await bs.run_nudge_cycle(transport=t, now=now)
    assert first[f"USER_{MEMBER_ID}"] == "sent" and first["KAIDONNO"] == "sent"
    assert f"USER_{SIGNALS_ID}" not in first and f"USER_{REVOKED_ID}" not in first
    again = await bs.run_nudge_cycle(transport=t, now=now + 3600)
    assert again[f"USER_{MEMBER_ID}"] == "cooldown"
    cb = {"id": "cb1", "data": "bsync:later", "from": {"id": MEMBER_ID},
          "message": {"chat": {"id": MEMBER_ID}}}
    await bs.handle_callback(cb, transport=t, now=now)
    later = await bs.run_nudge_cycle(transport=t, now=now + bs.NUDGE_COOLDOWN_SEC + 60)
    assert later[f"USER_{MEMBER_ID}"] == "snoozed"
    assert ft.answers[-1][0] == "cb1"


async def test_unreachable_dm_is_recorded_not_raised(tree):
    ft = FakeTransport(unreachable={MEMBER_ID})
    out = await bs.run_nudge_cycle(transport=ft.transport())
    assert out[f"USER_{MEMBER_ID}"] == "dm_not_started"
    st = bs.get_state_store().get(f"USER_{MEMBER_ID}")
    assert st.dm_reachable is False
    radar = {m.tenant_id: m.blocker for m in bs.unsynced_members()}
    assert radar[f"USER_{MEMBER_ID}"] == bs.BLOCKER_DM_NOT_STARTED


async def test_synced_member_is_never_nudged(tree):
    pem, pub = _ed25519_pem()
    ft = FakeTransport()
    await _run_flow(ft, MEMBER_ID, pem, lambda s: FakeKalshi(s, public_key=pub))
    out = await bs.run_nudge_cycle(transport=ft.transport())
    assert f"USER_{MEMBER_ID}" not in out


async def test_unsynced_radar_is_admin_only_and_automation_only(tree):
    ft = FakeTransport()
    t = ft.transport()
    assert await bs.handle_message(_dm(MEMBER_ID, "/unsynced"), transport=t)
    assert ft.texts(MEMBER_ID)[-1] == "⛔ Access denied."
    await bs.handle_message(_dm(ADMIN_ID, "/unsynced"), transport=t)
    text, markup = ft.sent[-1][1], ft.sent[-1][2]
    assert "KAIDONNO" in text and f"USER_{MEMBER_ID}" in text
    assert f"USER_{SIGNALS_ID}" not in text and f"USER_{REVOKED_ID}" not in text
    assert "SHIPMATE" not in text  # verified static wallet: synced
    datas = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
    assert "bsync:nudge:KAIDONNO" in datas and "bsync:link:KAIDONNO" in datas
    assert all(len(d.encode()) <= 64 for d in datas)


async def test_admin_buttons_deny_members_and_always_answer(tree):
    ft = FakeTransport()
    t = ft.transport()
    cb = {"id": "x1", "data": "bsync:nudge:KAIDONNO", "from": {"id": MEMBER_ID},
          "message": {"chat": {"id": MEMBER_ID}}}
    assert await bs.handle_callback(cb, transport=t)
    assert ft.answers == [("x1", "⛔ Access denied.")]
    assert ft.texts(KAI_ID) == []
    admin_cb = {"id": "x2", "data": "bsync:link:KAIDONNO", "from": {"id": ADMIN_ID},
                "message": {"chat": {"id": ADMIN_ID}}}
    await bs.handle_callback(admin_cb, transport=t)
    assert ft.answers[-1][0] == "x2"
    assert "https://t.me/cleansebtcbot?start=sync" in ft.texts(ADMIN_ID)[-1]
    nudge_cb = dict(admin_cb, id="x3", data="bsync:nudge:KAIDONNO")
    await bs.handle_callback(nudge_cb, transport=t)
    assert ft.answers[-1] == ("x3", "📨 Greeting sent")
    assert "Captain Barbossa" in ft.texts(KAI_ID)[-1]


async def test_tree_footer_lists_unsynced(tree):
    footer = bs.tree_sync_footer()
    assert "KAIDONNO" in footer and "/unsynced" in footer


# ------------------------------------------------ vault expiry regression --


def test_vault_row_without_plan_never_erases_tree_expiry(tree, registry):
    exp = tree.get(f"USER_{MEMBER_ID}").expires_at
    registry.register_shipmate_full(MEMBER_ID, "Calledtoclose")  # vault: no plan data
    assert tree.get(f"USER_{MEMBER_ID}").expires_at == pytest.approx(exp)
