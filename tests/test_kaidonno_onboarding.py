"""Tests for @kaidonno (Kai) pre-bound registration + safe DM delivery."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from btc_edge.kings_picks import personal_dm_console as console
from btc_edge.kings_picks import rbac


def test_kaidonno_int_and_str_id_match():
    # int and str forms both normalize to the same immutable numeric id.
    assert rbac.is_kaidonno_user(8276577597, "kaidonno") is True
    assert rbac.is_kaidonno_user("8276577597", "kaidonno") is True
    # The pre-bound numeric id alone (no username) matches, in BOTH forms.
    assert rbac.is_kaidonno_user(8276577597, None) is True
    assert rbac.is_kaidonno_user("8276577597", None) is True
    # A wrong numeric id with no matching username does NOT match.
    assert rbac.is_kaidonno_user(999999999, None) is False
    # classify_identity resolves 8276577597 to the KAIDONNO role.
    identity = rbac.classify_identity(8276577597, "kaidonno", 8276577597)
    assert identity.role == rbac.ROLE_KAIDONNO
    assert identity.account_key == rbac.KAIDONNO_ACCOUNT


def test_kaidonno_capture_binds_prebound_id(tmp_path):
    from btc_edge.kings_picks import wallet_store as ws

    path = str(tmp_path / "wallet_configs.db")
    ws.reset_wallet_stores()
    ws._WALLET_STORE = ws.WalletConfigStore(path)

    # Pre-bound id captures immediately (no dynamic username needed).
    assert console.capture_kaidonno_user_id(8276577597, "kaidonno") is True
    row = ws._WALLET_STORE.by_telegram_user(8276577597)
    assert row is not None
    assert row.account_key == ws.KAIDONNO_ACCOUNT_KEY
    assert row.telegram_user_id == 8276577597  # stored as int

    ws.reset_wallet_stores()


def test_known_kaidonno_ids_prebound():
    # The pre-bound numeric id is present even before any dynamic capture.
    ids = console._known_kaidonno_ids()
    assert "8276577597" in ids
    assert ids[0] == "8276577597"  # DM routing resolves to the pre-bound id first


def test_forbidden_dm_is_handled_gracefully():
    console.set_dm_reachable(8276577597, True)
    assert console._note_dm_failure(
        8276577597, {"description": "Forbidden: bot can't initiate conversation with a user"}
    ) is True
    assert console.dm_reachable(8276577597) is False

    # BadRequest "chat not found" is also handled.
    assert console._note_dm_failure(8276577597, {"description": "Bad Request: chat not found"}) is True

    # A non-DM error is NOT misclassified as unreachable.
    console.set_dm_reachable(8276577597, True)
    assert console._note_dm_failure(
        8276577597, {"description": "Bad Request: message is too long"}
    ) is False
    assert console.dm_reachable(8276577597) is True


def test_activation_link_is_well_formed():
    assert console.ACTIVATION_LINK == "https://t.me/cleansebtcbot?start=whale_setup"


def test_agent_kaidonno_dm_accepted_and_pinned(tmp_path, monkeypatch):
    """The poller's message gate must NOT drop a Kaidonno DM (regression)."""
    import btc_edge.kings_picks.kaidonno_state as ks
    from btc_edge.ml.ollama_telegram_agent import AutonomousDeskAgent

    class _Stub:
        def __init__(self):
            self.user_id = None
            self.chat_id = None

        def get(self):
            s = type("S", (), {})()
            s.user_id = self.user_id
            s.chat_id = self.chat_id
            return s

        def pin_identity(self, user_id, chat_id):
            if self.user_id is not None and self.user_id != user_id:
                return False
            if self.chat_id is not None and self.chat_id != chat_id:
                return False
            self.user_id, self.chat_id = user_id, chat_id
            return True

    stub = _Stub()
    monkeypatch.setattr(ks, "get_kaidonno_state_store", lambda: stub)

    agent = AutonomousDeskAgent.__new__(AutonomousDeskAgent)
    agent.admin_user_id = "8462870321"

    # Pre-bound numeric id (8276577597) private DM is accepted AND pinned.
    msg = {
        "from": {"id": 8276577597, "username": "kaidonno"},
        "chat": {"id": 8276577597, "type": "private"},
        "text": "/wallet",
    }
    assert agent._is_kaidonno_msg(msg) is True
    assert stub.user_id == 8276577597
    assert stub.chat_id == 8276577597

    # A stranger is rejected.
    stranger = {
        "from": {"id": 999, "username": "rando"},
        "chat": {"id": 999, "type": "private"},
        "text": "/wallet",
    }
    assert agent._is_kaidonno_msg(stranger) is False

    # A group chat is rejected even for the right id.
    group = {
        "from": {"id": 8276577597, "username": "kaidonno"},
        "chat": {"id": -1004487238478, "type": "supergroup"},
        "text": "/wallet",
    }
    assert agent._is_kaidonno_msg(group) is False


def test_agent_skubycx_dm_accepted():
    """The poller's message gate must NOT drop a @skubycx full-tenant DM."""
    from btc_edge.ml.ollama_telegram_agent import AutonomousDeskAgent

    agent = AutonomousDeskAgent.__new__(AutonomousDeskAgent)
    agent.admin_user_id = "8462870321"

    msg = {
        "from": {"id": 6141174343, "username": "skubycx"},
        "chat": {"id": 6141174343, "type": "private"},
        "text": "/wallet",
    }
    assert agent._is_shipmate_full_msg(msg) is True

    stranger = {
        "from": {"id": 12345, "username": "rando"},
        "chat": {"id": 12345, "type": "private"},
        "text": "/wallet",
    }
    assert agent._is_shipmate_full_msg(stranger) is False

