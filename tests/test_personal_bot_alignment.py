"""Per-member personal bot alignment: sender gates + canonical settings source."""
from __future__ import annotations

import pytest

from btc_edge.accounts import tenant_tree as tt


def _agent():
    from btc_edge.ml.ollama_telegram_agent import AutonomousDeskAgent

    agent = AutonomousDeskAgent.__new__(AutonomousDeskAgent)
    agent.admin_user_id = "8462870321"
    return agent


class _KaiStub:
    """Production shape: user id pinned, private chat never pinned."""

    def __init__(self, user_id, chat_id=None):
        self.user_id, self.chat_id = user_id, chat_id

    def get(self):
        s = type("S", (), {})()
        s.user_id, s.chat_id = self.user_id, self.chat_id
        return s

    def pin_identity(self, user_id, chat_id):
        if user_id != chat_id or (self.user_id is not None and self.user_id != user_id):
            return False
        self.user_id, self.chat_id = user_id, chat_id
        return True


def _dm(uid, text="/wallet"):
    return {"from": {"id": uid}, "chat": {"id": uid, "type": "private"}, "text": text}


def test_kaidonno_dm_with_pinned_id_but_no_chat_is_admitted(monkeypatch):
    import btc_edge.kings_picks.kaidonno_state as ks

    stub = _KaiStub(user_id=8276577597)
    monkeypatch.setattr(ks, "get_kaidonno_state_store", lambda: stub)
    agent = _agent()
    assert agent._is_kaidonno_msg(_dm(8276577597)) is True
    assert stub.chat_id == 8276577597          # healed: chat now pinned
    assert agent._is_kaidonno_msg(_dm(8276577597)) is True
    assert agent._is_kaidonno_msg(_dm(111)) is False


def test_tree_member_dm_is_admitted_but_strangers_and_groups_are_not():
    tree = tt.get_tenant_tree()
    tree.insert_if_absent(tenant_id="USER_7000000123", role=tt.ROLE_PARTNER,
                          tier=tt.TIER_2_AUTOMATION, status=tt.STATUS_PENDING_SETUP,
                          telegram_user_id=7000000123)
    agent = _agent()
    assert agent._is_tree_member_msg(_dm(7000000123)) is True
    assert agent._is_tree_member_msg(_dm(7000000999)) is False
    group = {"from": {"id": 7000000123}, "chat": {"id": -100555, "type": "supergroup"}}
    assert agent._is_tree_member_msg(group) is False
    spoof = {"from": {"id": 7000000123}, "chat": {"id": 42, "type": "private"}}
    assert agent._is_tree_member_msg(spoof) is False


def test_private_key_is_never_mirrored_to_discord():
    agent = _agent()
    captured: list = []
    agent._mirror = type("M", (), {"enqueue": lambda self, *a: captured.append(a)})()
    msg = {"chat": {"id": -1004487238478}, "message_id": 9}
    agent._mirror_telegram(msg, "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----")
    assert captured == []
    agent._mirror_telegram(msg, "whale call: BTC up")
    assert len(captured) == 1


def test_barbossa_shows_the_settings_execution_reads():
    """Personality / scale / Shark toggle come from wallet_configs (shark_fanout's
    source), never from the vault's unused shark fields."""
    from btc_edge.kings_picks import barbossa_sync as bs
    from btc_edge.kings_picks.wallet_store import get_wallet_config_store

    tree = tt.get_tenant_tree()
    node, _ = tree.insert_if_absent(tenant_id="USER_7000000321", role=tt.ROLE_PARTNER,
                                    tier=tt.TIER_2_AUTOMATION, status=tt.STATUS_ACTIVE,
                                    telegram_user_id=7000000321)
    store = get_wallet_config_store()
    store.get_or_create("USER_7000000321")
    store.set_shark_personality("USER_7000000321", "hunter")
    personality, alloc, shark_on = bs._lane_settings(node)
    assert personality == "Hunter"
    assert alloc.endswith("Shark scale")
    assert shark_on == bool(store.get("USER_7000000321").shark_bot_enabled)


@pytest.mark.parametrize("key", ["PARTNER", "NOBODY"])
def test_retired_wallet_rows_can_never_open_entries(key):
    for lane in tt.ALL_LANES:
        assert tt.may_open_new_entry(key, lane)[0] is False


def test_retired_partner_client_is_never_built():
    from btc_edge.kings_picks.partner_executor import build_partner_client

    assert build_partner_client() is None
