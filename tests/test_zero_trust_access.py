"""Zero-trust tenant isolation: admin global view vs. member sandbox (IDOR tests).

Identity is ONLY the authenticated Telegram ``from.id``; every client-supplied
account id in a payload is untrusted. Refusals are generic and leave a
``btc_edge.security`` log line. Everything runs on ``tmp_path`` SQLite only.
"""

from __future__ import annotations

import asyncio
import logging
import time

import pytest

from btc_edge.accounts import access_control as ac
from btc_edge.accounts import tenant_tree as tt

ADMIN = tt.ADMIN_TELEGRAM_ID
ALICE, BOB, CAROL = 7100000001, 7100000002, 7100000003
PEM = "-----BEGIN PRIVATE KEY-----\nTESTONLY\n-----END PRIVATE KEY-----\n"


@pytest.fixture()
def members(monkeypatch, tmp_path):
    """Three real vault members (tree-synced): Alice + Bob full, Carol signals-only."""
    from btc_edge.kings_picks import tenants

    monkeypatch.chdir(tmp_path)
    tenants.reset_tenant_registry()
    registry = tenants.get_tenant_registry()
    for uid, name in ((ALICE, "alice"), (BOB, "bob"), (CAROL, "carol")):
        registry.register_shipmate_full(uid, name)
    for uid in (ALICE, BOB):
        registry.save_verified_credentials(uid, f"kid-{uid}", PEM, "prod")
    registry.set_plan(CAROL, "picks", 5000, int(time.time()) + 86400)
    yield registry
    tenants.reset_tenant_registry()


def _caller(uid: int) -> ac.Caller:
    return ac.Caller(telegram_user_id=uid)


# --- identity comes from from.id only -------------------------------------------


def test_caller_trusts_only_the_authenticated_from_id():
    update = {
        "from": {"id": ALICE, "username": "admin"},
        "chat": {"id": ADMIN},
        "data": f"w_cfg:on:USER_{BOB}",
        "user_id": ADMIN,
    }
    assert ac.Caller.from_telegram_update(update).telegram_user_id == ALICE
    assert ac.Caller.from_telegram_update({"from": {"id": "junk"}}).telegram_user_id is None
    assert ac.Caller.from_telegram_update(None).telegram_user_id is None


# --- scope resolution -------------------------------------------------------------


def test_admin_gets_global_scope(members):
    admin = _caller(ADMIN)
    assert ac.is_admin(admin)
    assert ac.resolve_tenant_scope(admin) == "ADMIN"
    assert ac.resolve_tenant_scope(admin, f"USER_{BOB}") == f"USER_{BOB}"
    overview = {row["tenant_id"] for row in ac.admin_overview(admin)}
    assert {f"USER_{ALICE}", f"USER_{BOB}", f"USER_{CAROL}"} <= overview
    # The overview never carries secrets.
    assert not any("pem" in str(row).lower() or "key_id" in str(row).lower()
                   for row in ac.admin_overview(admin))


def test_member_is_sandboxed_to_their_own_tenant(members, caplog):
    alice = _caller(ALICE)
    assert ac.resolve_tenant_scope(alice) == f"USER_{ALICE}"
    assert ac.resolve_tenant_scope(alice, f"user_{ALICE}") == f"USER_{ALICE}"
    with caplog.at_level(logging.WARNING, logger="btc_edge.security"):
        with pytest.raises(ac.AccessDenied) as err:
            ac.resolve_tenant_scope(alice, f"USER_{BOB}")
    assert err.value.user_message == ac.GENERIC_DENIAL
    assert "cross_tenant_request" in caplog.text
    # The security log masks the caller id.
    assert str(ALICE) not in caplog.text


def test_member_cannot_use_admin_only_controls(members, caplog):
    with caplog.at_level(logging.WARNING, logger="btc_edge.security"):
        with pytest.raises(ac.AccessDenied):
            ac.require_admin(_caller(ALICE))
        with pytest.raises(ac.AccessDenied):
            ac.admin_overview(_caller(ALICE))
        with pytest.raises(ac.AccessDenied):
            ac.set_tenant_status(_caller(ALICE), f"USER_{BOB}", tt.STATUS_PAUSED)
    assert caplog.text.count("admin_only") == 3


def test_unknown_and_revoked_callers_fail_closed(members):
    with pytest.raises(ac.AccessDenied):
        ac.resolve_tenant_scope(_caller(4242))
    with pytest.raises(ac.AccessDenied):
        ac.resolve_tenant_scope(ac.Caller(telegram_user_id=None))
    members.remove(BOB)
    with pytest.raises(ac.AccessDenied) as err:
        ac.resolve_tenant_scope(_caller(BOB))
    assert err.value.reason == "revoked_caller"


# --- tier + lifecycle -------------------------------------------------------------


def test_signals_only_tier_gets_the_upgrade_prompt(members):
    carol = _caller(CAROL)
    assert ac.authorize_wallet_action(carol, ac.ACTION_VIEW) == f"USER_{CAROL}"
    with pytest.raises(ac.UpgradeRequired) as err:
        ac.authorize_wallet_action(carol, ac.ACTION_RESUME)
    assert err.value.user_message == ac.UPGRADE_PROMPT
    with pytest.raises(ac.UpgradeRequired):
        ac.authorize_account_action(f"USER_{CAROL}", ac.CLASS_CONFIGURE)


def test_expired_member_keeps_protective_controls_only(members):
    members.set_membership_expiry(ALICE, int(time.time()) - 5)
    alice = _caller(ALICE)
    for action in (ac.ACTION_VIEW, ac.ACTION_PAUSE, ac.ACTION_CASHOUT, ac.ACTION_EXIT):
        assert ac.authorize_wallet_action(alice, action) == f"USER_{ALICE}"
    with pytest.raises(ac.AccessDenied) as err:
        ac.authorize_wallet_action(alice, ac.ACTION_RESUME)
    assert err.value.reason == "tenant_expired"
    assert tt.may_open_new_entry(f"USER_{ALICE}", tt.LANE_KINGS)[0] is False
    assert tt.may_exit(f"USER_{ALICE}") is True


def test_admin_pause_blocks_entries_and_resume_restores(members):
    admin = _caller(ADMIN)
    node = ac.set_tenant_status(admin, f"USER_{BOB}", tt.STATUS_PAUSED, reason="test")
    assert node.status == tt.STATUS_PAUSED and node.trading_enabled is False
    assert tt.may_open_new_entry(f"USER_{BOB}", tt.LANE_KINGS) == (False, "tenant_paused")
    node = ac.set_tenant_status(admin, f"USER_{BOB}", tt.STATUS_ACTIVE)
    assert node.trading_enabled is True
    assert tt.may_open_new_entry(f"USER_{BOB}", tt.LANE_KINGS) == (True, "")
    with pytest.raises(ac.AccessDenied):
        ac.set_tenant_status(admin, "ADMIN", tt.STATUS_PAUSED)


def test_allocation_is_clamped_to_the_tier_cap(members):
    caps = tt.capabilities_for(tt.TIER_2_AUTOMATION)
    assert ac.clamp_allocation(_caller(ALICE), f"USER_{ALICE}", 0.99) == caps.max_allocation_pct
    assert ac.clamp_allocation(_caller(CAROL), f"USER_{CAROL}", 0.5) == 0.0


# --- the real Telegram wallet panel (IDOR through callback payloads) --------------


def test_wallet_callback_naming_another_tenant_is_denied(members, caplog):
    from btc_edge.kings_picks import wallet_panel
    from btc_edge.kings_picks.wallet_store import get_wallet_config_store

    store = get_wallet_config_store()
    store.get_or_create(f"USER_{BOB}")
    store.set_bot_enabled(f"USER_{BOB}", False)
    with caplog.at_level(logging.WARNING, logger="btc_edge.security"):
        out = asyncio.run(wallet_panel.handle_wallet_callback(
            f"w_cfg:on:USER_{BOB}", ALICE, "alice", ALICE,
        ))
    assert "✅" not in out
    assert store.get(f"USER_{BOB}").bot_enabled is False, "Alice mutated Bob's wallet"
    assert "cross-tenant" in caplog.text


def test_signals_only_member_gets_upgrade_prompt_from_the_panel(members):
    from btc_edge.kings_picks import wallet_panel

    out = asyncio.run(wallet_panel.handle_wallet_callback(
        f"w_cfg:on:USER_{CAROL}", CAROL, "carol", CAROL,
    ))
    assert out == ac.UPGRADE_PROMPT


def test_expired_member_can_pause_but_not_resume_from_the_panel(members):
    from btc_edge.kings_picks import wallet_panel
    from btc_edge.kings_picks.wallet_store import get_wallet_config_store

    members.set_membership_expiry(ALICE, int(time.time()) - 5)
    get_wallet_config_store().get_or_create(f"USER_{ALICE}")
    off = asyncio.run(wallet_panel.handle_wallet_callback(
        f"w_cfg:off:USER_{ALICE}", ALICE, "alice", ALICE,
    ))
    assert "✅" in off
    on = asyncio.run(wallet_panel.handle_wallet_callback(
        f"w_cfg:on:USER_{ALICE}", ALICE, "alice", ALICE,
    ))
    assert "expired" in on and "✅" not in on
    assert get_wallet_config_store().get(f"USER_{ALICE}").bot_enabled is False


def test_disarming_a_lane_is_always_allowed_arming_needs_active(members):
    from btc_edge.kings_picks import wallet_panel
    from btc_edge.kings_picks.wallet_store import get_wallet_config_store

    key = f"USER_{ALICE}"
    store = get_wallet_config_store()
    store.get_or_create(key)
    store.set_shark_bot_enabled(key, True)
    members.set_membership_expiry(ALICE, int(time.time()) - 5)
    off = asyncio.run(wallet_panel.handle_shark_callback(f"s_cfg:main:{key}:off", ALICE))
    assert "DISARMED" in off and store.get(key).shark_bot_enabled is False
    on = asyncio.run(wallet_panel.handle_shark_callback(f"s_cfg:main:{key}:on", ALICE))
    assert "expired" in on and store.get(key).shark_bot_enabled is False


# --- console: answered refusals, admin-only global controls ------------------------


@pytest.fixture()
def fake_api(monkeypatch):
    from btc_edge.kings_picks import personal_dm_console as console

    calls: list[tuple[str, dict]] = []

    async def _api(method, payload=None, *, token=None, timeout=12.0):
        calls.append((method, dict(payload or {})))
        return {"ok": True, "result": {"message_id": 1}}

    monkeypatch.setattr(console, "_api", _api)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    return calls


def test_member_cannot_flip_global_shark_paper_mode(members, fake_api, caplog):
    from btc_edge.kings_picks import personal_dm_console as console
    from btc_edge.kings_picks.shark_paper_mode import get_shark_paper_ledger

    before = get_shark_paper_ledger().is_paper_mode()
    with caplog.at_level(logging.WARNING, logger="btc_edge.security"):
        handled = asyncio.run(console.handle_callback(
            "cb-1", f"shark_ctrl:papermode:USER_{ALICE}", ALICE, "alice", ALICE, 5,
        ))
    assert handled is True
    assert get_shark_paper_ledger().is_paper_mode() == before
    answers = [p for m, p in fake_api if m == "answerCallbackQuery"]
    assert answers and answers[-1]["text"] == ac.GENERIC_DENIAL
    assert "admin-only" in caplog.text


def test_console_answers_tier1_taps_with_the_upgrade_prompt(members, fake_api):
    from btc_edge.kings_picks import personal_dm_console as console

    handled = asyncio.run(console.handle_callback(
        "cb-2", f"w_cfg:on:USER_{CAROL}", CAROL, "carol", CAROL, 6,
    ))
    assert handled is True
    answers = [p for m, p in fake_api if m == "answerCallbackQuery"]
    assert answers[-1]["text"] == ac.UPGRADE_PROMPT[:190]
    assert not any(m == "editMessageText" for m, _ in fake_api)


def test_console_cross_tenant_shark_ctrl_is_refused(members, fake_api):
    from btc_edge.kings_picks import personal_dm_console as console
    from btc_edge.kings_picks.wallet_store import get_wallet_config_store

    store = get_wallet_config_store()
    store.get_or_create(f"USER_{BOB}")
    before = store.get(f"USER_{BOB}").shark_bot_enabled
    asyncio.run(console.handle_callback(
        "cb-3", f"shark_ctrl:master:USER_{BOB}", ALICE, "alice", ALICE, 7,
    ))
    assert store.get(f"USER_{BOB}").shark_bot_enabled == before
    answers = [p for m, p in fake_api if m == "answerCallbackQuery"]
    assert answers[-1]["text"] == ac.GENERIC_DENIAL


def test_quartermaster_guard_stays_reachable_when_expired(members, fake_api):
    from btc_edge.kings_picks import personal_dm_console as console

    members.set_membership_expiry(ALICE, int(time.time()) - 5)
    identity = console.resolve_identity(ALICE, "alice", ALICE)
    assert console._console_callback_refusal(identity, f"qm_cfg:toggle:USER_{ALICE}") is None


# --- agent: admin-only pool buttons are always answered ----------------------------


def test_non_admin_pool_button_is_answered_with_a_denial(caplog, monkeypatch):
    from btc_edge.ml.ollama_telegram_agent import AutonomousDeskAgent

    monkeypatch.setattr(AutonomousDeskAgent, "_telegram_enabled", property(lambda self: True))
    agent = AutonomousDeskAgent.__new__(AutonomousDeskAgent)
    agent.admin_user_id = str(ADMIN)
    answered: list[tuple] = []

    async def _answer(cb_id, text=None, show_alert=False):
        answered.append((cb_id, text, show_alert))

    agent._answer_callback = _answer
    agent._authorized_identity = lambda *a: None
    cbq = {"id": "cb-9", "data": "ship:remove:101", "from": {"id": ALICE},
           "message": {"chat": {"id": ALICE}}}
    with caplog.at_level(logging.WARNING, logger="btc_edge.security"):
        asyncio.run(agent._handle_callback_query(cbq))
    assert answered == [("cb-9", ac.GENERIC_DENIAL, True)]
    assert "admin-only callback denied" in caplog.text
