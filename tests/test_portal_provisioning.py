"""HMAC-verified paid-member provisioning + tier lifecycle (tmp_path only)."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from btc_edge.accounts import provisioning as pv
from btc_edge.accounts import tenant_tree as tt

SECRET = "test-only-portal-secret"  # never a real secret
BUYER = 7200000001


@pytest.fixture()
def env(monkeypatch, tmp_path):
    from btc_edge.kings_picks import tenants

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(pv.WEBHOOK_SECRET_ENV, SECRET)
    tenants.reset_tenant_registry()
    pv.reset_provisioning_store()
    tree = tt.get_tenant_tree()
    yield tree, pv.get_provisioning_store(tree)
    pv.reset_provisioning_store()
    tenants.reset_tenant_registry()


def _event(**over):
    body = {
        "event_id": "evt_1", "payment_id": "pay_1", "event_type": pv.EVENT_PROVISIONED,
        "tier": tt.TIER_2_AUTOMATION, "amount_cents": 15000, "customer_ref": "cus_1",
    }
    body.update(over)
    return body


def _process(env, **over):
    tree, store = env
    return pv.process_event(_event(**over), secret=SECRET, tree=tree, store=store)


# --- signature ---------------------------------------------------------------------


def test_signature_round_trip_and_tamper():
    now = 1_800_000_000
    raw = json.dumps(_event()).encode()
    sig = pv.sign(SECRET, str(now), raw)
    pv.verify_webhook(raw, str(now), sig, secret=SECRET, now=now)
    for body, ts, bad in (
        (raw + b" ", str(now), sig),                  # body tampered
        (raw, str(now + 1), sig),                     # timestamp not the signed one
        (raw, str(now), sig.replace("v1=", "v0=")),   # wrong scheme
        (raw, str(now), ""),                          # missing
    ):
        with pytest.raises(pv.WebhookRejected) as err:
            pv.verify_webhook(body, ts, bad, secret=SECRET, now=now)
        assert err.value.status_code == 401
    with pytest.raises(pv.WebhookRejected, match="bad_signature"):
        pv.verify_webhook(raw, str(now), pv.sign("other", str(now), raw), secret=SECRET, now=now)


def test_skew_window_and_missing_secret_fail_closed():
    raw = b"{}"
    now = 1_800_000_000
    ok_ts = str(now - pv.MAX_SKEW_SEC)
    pv.verify_webhook(raw, ok_ts, pv.sign(SECRET, ok_ts, raw), secret=SECRET, now=now)
    old = str(now - pv.MAX_SKEW_SEC - 1)
    with pytest.raises(pv.WebhookRejected, match="stale_timestamp"):
        pv.verify_webhook(raw, old, pv.sign(SECRET, old, raw), secret=SECRET, now=now)
    with pytest.raises(pv.WebhookRejected) as err:
        pv.verify_webhook(raw, ok_ts, pv.sign("", ok_ts, raw), secret="", now=now)
    assert err.value.status_code == 503


# --- lifecycle ---------------------------------------------------------------------


def test_unknown_buyer_gets_pending_node_and_single_use_token(env):
    tree, store = env
    res = _process(env)
    assert res.status == "provisioned" and res.tenant_id.startswith("PENDING_")
    node = tree.get(res.tenant_id)
    assert node.tier == tt.TIER_2_AUTOMATION and node.status == tt.STATUS_PENDING_SETUP
    assert node.trading_enabled is False
    assert pv.looks_like_activation_token(res.activation_token)
    assert len(f"/start {res.activation_token}") <= 64 + 7

    bound = pv.activate_with_token(res.activation_token, BUYER, "buyer",
                                   secret=SECRET, tree=tree, store=store)
    assert bound.tenant_id == f"USER_{BUYER}" and bound.telegram_user_id == BUYER
    assert tree.get(res.tenant_id) is None
    # Paid + bound, but no auto-trading until the member's own wallet verifies.
    assert tt.may_open_new_entry(bound.tenant_id, tt.LANE_KINGS)[0] is False
    with pytest.raises(pv.ActivationFailed):
        pv.activate_with_token(res.activation_token, BUYER + 1, secret=SECRET,
                               tree=tree, store=store)


def test_forged_or_expired_tokens_are_refused(env):
    tree, store = env
    res = _process(env)
    nonce, _sig = res.activation_token.split(".")
    for forged in (f"{nonce}.{'A' * 22}", "not-a-token", ""):
        with pytest.raises(pv.ActivationFailed):
            pv.activate_with_token(forged, BUYER, secret=SECRET, tree=tree, store=store)
    with pytest.raises(pv.ActivationFailed, match="token_expired"):
        pv.activate_with_token(res.activation_token, BUYER, secret=SECRET, tree=tree,
                               store=store, now=time.time() + pv.ACTIVATION_TTL_SEC + 1)
    # A refused attempt never consumes the token.
    assert pv.activate_with_token(res.activation_token, BUYER, secret=SECRET,
                                  tree=tree, store=store).telegram_user_id == BUYER


def test_wallet_auth_pass_turns_trading_on(env):
    tree, _store = env
    res = _process(env, telegram_user_id=BUYER)
    assert res.tenant_id == f"USER_{BUYER}" and res.activation_token is None
    assert tree.get(res.tenant_id).trading_enabled is False
    node = tree.record_wallet_auth(res.tenant_id, True, detail="healthcheck")
    assert node.status == tt.STATUS_ACTIVE and node.trading_enabled is True
    assert tt.may_open_new_entry(res.tenant_id, tt.LANE_KINGS) == (True, "")
    assert tt.may_open_new_entry(res.tenant_id, tt.LANE_WHALE_SHARK)[0] is False


def test_replays_are_idempotent(env):
    tree, _store = env
    first = _process(env)
    again = _process(env)
    assert again.status == "duplicate" and again.tenant_id == first.tenant_id
    assert again.activation_token == first.activation_token
    # Same payment, new event id: still the same payment, still one node.
    other = _process(env, event_id="evt_retry")
    assert other.status == "duplicate"
    assert sum(1 for n in tree.list_all() if n.tenant_id.startswith("PENDING_")) == 1


def _verify_wallet(uid: int) -> None:
    """The member's own Kalshi key passes the healthcheck (vault = source of truth)."""
    from btc_edge.kings_picks.tenants import get_tenant_registry

    get_tenant_registry().save_verified_credentials(
        uid, f"kid-{uid}", "-----BEGIN PRIVATE KEY-----\nTESTONLY\n-----END PRIVATE KEY-----\n",
        "prod",
    )


def test_upgrade_renew_revoke_cycle(env):
    tree, _store = env
    key = _process(env, telegram_user_id=BUYER).tenant_id
    _verify_wallet(BUYER)
    assert tree.get(key).trading_enabled is True

    up = _process(env, event_id="evt_up", payment_id="pay_up", event_type=pv.EVENT_UPGRADED,
                  telegram_user_id=BUYER, tier=tt.TIER_3_LIFETIME, amount_cents=49800,
                  expires_at=time.time() + 10)
    node = tree.get(key)
    assert up.status == "upgraded" and node.tier == tt.TIER_3_LIFETIME
    assert node.expires_at is None, "lifetime never expires"
    assert tt.may_open_new_entry(key, tt.LANE_WHALE_SHARK) == (True, "")

    rev = _process(env, event_id="evt_rev", payment_id="pay_up", event_type=pv.EVENT_REVOKED,
                   telegram_user_id=BUYER, tier="")
    node = tree.get(key)
    assert rev.status == "revoked" and node.status == tt.STATUS_REVOKED
    assert node.trading_enabled is False
    assert tt.may_open_new_entry(key, tt.LANE_KINGS)[0] is False
    assert tt.may_exit(key) is True

    ren = _process(env, event_id="evt_ren", payment_id="pay_ren", event_type=pv.EVENT_RENEWED,
                   telegram_user_id=BUYER, tier=tt.TIER_2_AUTOMATION, amount_cents=15000,
                   expires_at=time.time() + 30 * 86400)
    node = tree.get(key)
    assert ren.status == "renewed" and node.status == tt.STATUS_ACTIVE
    assert node.tier == tt.TIER_2_AUTOMATION and node.trading_enabled is True
    assert tt.may_open_new_entry(key, tt.LANE_WHALE_SHARK)[0] is False


def test_downgrade_to_signals_turns_trading_off(env):
    tree, _store = env
    key = _process(env, telegram_user_id=BUYER).tenant_id
    _verify_wallet(BUYER)
    _process(env, event_id="evt_dn", payment_id="pay_dn", event_type=pv.EVENT_RENEWED,
             telegram_user_id=BUYER, tier=tt.TIER_1_SIGNALS, amount_cents=5000)
    node = tree.get(key)
    assert node.tier == tt.TIER_1_SIGNALS and node.trading_enabled is False


@pytest.mark.parametrize(("over", "reason"), [
    ({"tier": "tier_9"}, "bad_tier"),
    ({"amount_cents": 100}, "amount_below_tier_price"),
    ({"event_type": "member.hacked"}, "bad_event_type"),
    ({"event_id": "x' OR 1=1 --"}, "bad_ids"),
    ({"customer_ref": "", "telegram_user_id": None}, "missing_member_reference"),
    ({"telegram_user_id": -5}, "bad_telegram_user_id"),
    ({"event_type": pv.EVENT_UPGRADED, "customer_ref": "nobody"}, "member_not_provisioned"),
])
def test_bad_events_are_rejected_without_side_effects(env, over, reason):
    tree, _store = env
    before = len(tree.list_all())
    with pytest.raises(pv.WebhookRejected, match=reason):
        _process(env, **over)
    assert len(tree.list_all()) == before


def test_webhook_can_never_create_or_touch_admin(env):
    tree, _store = env
    for over in ({"event_type": pv.EVENT_REVOKED, "tier": ""}, {}):
        with pytest.raises(pv.WebhookRejected) as err:
            _process(env, telegram_user_id=tt.ADMIN_TELEGRAM_ID, **over)
        assert err.value.status_code == 403
    admin = tree.get("ADMIN")
    assert admin.role == tt.ROLE_ADMIN and admin.status == tt.STATUS_ACTIVE


def test_admin_alert_is_masked(env):
    res = _process(env, payment_id="pay_SECRETVALUE1234")
    assert "SECRETVALUE" not in res.admin_alert and "1234" in res.admin_alert


# --- HTTP endpoint -----------------------------------------------------------------


def _post(client, body: bytes, ts: str | None = None, sig: str | None = None):
    ts = ts or str(int(time.time()))
    headers = {pv.TIMESTAMP_HEADER: ts,
               pv.SIGNATURE_HEADER: sig if sig is not None else pv.sign(SECRET, ts, body),
               "content-type": "application/json"}
    return client.post("/api/portal/webhook", content=body, headers=headers)


@pytest.fixture()
def client(env, monkeypatch):
    from btc_edge.kings_picks import personal_dm_console as console
    from btc_edge.web.app import app

    sent: list[str] = []

    async def _send(chat_id, text, **_kw):
        sent.append(f"{chat_id}|{text}")
        return {"ok": True}

    monkeypatch.setattr(console, "send_message", _send)
    c = TestClient(app)
    c.sent = sent
    return c


def test_endpoint_provisions_and_alerts_admin_once(client):
    body = json.dumps(_event()).encode()
    r = _post(client, body)
    assert r.status_code == 200 and r.json()["status"] == "provisioned"
    assert pv.looks_like_activation_token(r.json()["activation_token"])
    r2 = _post(client, body)
    assert r2.status_code == 200 and r2.json()["status"] == "duplicate"
    assert len(client.sent) == 1 and client.sent[0].startswith(str(tt.ADMIN_TELEGRAM_ID))


def test_endpoint_rejects_bad_signature_generically(client):
    body = json.dumps(_event()).encode()
    r = _post(client, body, sig="v1=" + "0" * 64)
    assert r.status_code == 401 and r.json() == {"error": "unauthorized"}
    assert client.sent == []


def test_endpoint_fails_closed_without_secret(client, monkeypatch):
    monkeypatch.delenv(pv.WEBHOOK_SECRET_ENV, raising=False)
    body = json.dumps(_event()).encode()
    r = _post(client, body)
    assert r.status_code == 503 and r.json() == {"error": "unavailable"}


def test_endpoint_rejects_non_json_after_auth(client):
    r = _post(client, b"not json")
    assert r.status_code == 400 and r.json() == {"error": "rejected"}


# --- Telegram /start <token> + admin /tree ------------------------------------------


@pytest.fixture()
def sent(monkeypatch):
    from btc_edge.kings_picks import personal_dm_console as console

    out: list[tuple[str, str]] = []

    async def _send(chat_id, text, **_kw):
        out.append((str(chat_id), text))
        return {"ok": True}

    monkeypatch.setattr(console, "send_message", _send)
    return out


def test_start_token_binds_the_authenticated_sender(env, sent):
    from btc_edge.kings_picks import personal_dm_console as console

    tree, _store = env
    token = _process(env).activation_token
    assert asyncio.run(console.handle_portal_activation(BUYER, "buyer", BUYER, token))
    assert tree.get(f"USER_{BUYER}") is not None
    assert any("Welcome aboard" in t for _c, t in sent)
    sent.clear()
    asyncio.run(console.handle_portal_activation(BUYER + 9, "x", BUYER + 9, token))
    assert sent and sent[0][1] == console.ACTIVATION_FAILED_TEXT


def test_admin_cannot_be_rebound_by_a_token(env, sent):
    from btc_edge.kings_picks import personal_dm_console as console

    tree, _store = env
    token = _process(env).activation_token
    asyncio.run(console.handle_portal_activation(tt.ADMIN_TELEGRAM_ID, "a", 1, token))
    assert sent[0][1] == console.ACTIVATION_FAILED_TEXT
    assert any(n.tenant_id.startswith("PENDING_") for n in tree.list_all())


def test_tree_command_is_admin_only(env, sent, caplog):
    import logging

    from btc_edge.kings_picks import personal_dm_console as console

    _process(env, telegram_user_id=BUYER)
    asyncio.run(console.handle_message(tt.ADMIN_TELEGRAM_ID, "admin", tt.ADMIN_TELEGRAM_ID, "/tree"))
    assert "ACCOUNT TREE" in sent[-1][1] and f"USER_{BUYER}" in sent[-1][1]
    assert str(BUYER) not in sent[-1][1].replace(f"USER_{BUYER}", "")
    with caplog.at_level(logging.WARNING, logger="btc_edge.security"):
        asyncio.run(console.handle_message(BUYER, "buyer", BUYER, "/tree"))
    assert "ACCOUNT TREE" not in sent[-1][1]
    assert "admin-only /tree denied" in caplog.text


def test_agent_routes_start_token_before_the_sender_filter(env, monkeypatch):
    from btc_edge.kings_picks import personal_dm_console as console
    from btc_edge.ml.ollama_telegram_agent import AutonomousDeskAgent

    seen: list[tuple] = []

    async def _activate(uid, username, chat_id, token):
        seen.append((uid, token))
        return True

    monkeypatch.setattr(console, "handle_portal_activation", _activate)
    agent = AutonomousDeskAgent.__new__(AutonomousDeskAgent)
    token = _process(env).activation_token
    msg = {"text": f"/start {token}", "from": {"id": BUYER}, "chat": {"id": BUYER, "type": "private"}}
    assert asyncio.run(agent._maybe_portal_activation(msg)) is True
    assert seen == [(BUYER, token)]
    group = dict(msg, chat={"id": -100, "type": "supergroup"})
    assert asyncio.run(agent._maybe_portal_activation(group)) is False
    plain = dict(msg, text="/start whale")
    assert asyncio.run(agent._maybe_portal_activation(plain)) is False


def test_revocation_is_sticky_against_vault_edits(env):
    """A revoked member re-registering / re-sending keys must NOT revive trading."""
    from btc_edge.kings_picks.tenants import get_tenant_registry

    tree, _store = env
    key = _process(env, telegram_user_id=BUYER).tenant_id
    _verify_wallet(BUYER)
    _process(env, event_id="evt_rev2", payment_id="pay_1", event_type=pv.EVENT_REVOKED,
             telegram_user_id=BUYER, tier="")
    registry = get_tenant_registry()
    registry.register_shipmate_full(BUYER, "buyer")
    _verify_wallet(BUYER)
    registry.set_membership_expiry(BUYER, int(time.time()) + 86400)
    node = tree.get(key)
    assert node.status == tt.STATUS_REVOKED and node.trading_enabled is False
    assert tt.may_open_new_entry(key, tt.LANE_KINGS)[0] is False
    # A real payment (paybot set_plan with a live expiry) is what reactivates.
    registry.set_plan(BUYER, "full", 15000, int(time.time()) + 86400)
    assert tree.get(key).status == tt.STATUS_ACTIVE
