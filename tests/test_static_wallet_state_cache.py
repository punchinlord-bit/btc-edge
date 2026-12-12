"""Regression: the static-wallet state stores must serve what they just wrote.

``ShipmateStateStore`` / ``KaidonnoStateStore`` cached the PRE-write state in
``_load`` and ``_save`` never refreshed it, so in-process ``get()`` kept serving
the old values after ``update`` / ``clear_chat_id`` (a panel toggle looked
unapplied until the next restart). Every test runs on ``tmp_path`` files only.
"""

from __future__ import annotations

import json


def test_kaidonno_state_clear_chat_id_is_visible_immediately(tmp_path):
    """Regression: clear_chat_id left the cached state holding the old chat id."""
    from btc_edge.kings_picks.kaidonno_state import KaidonnoStateStore

    store = KaidonnoStateStore(tmp_path / "kaidonno.json")
    store.update(chat_id=77)
    assert store.get().chat_id == 77
    store.clear_chat_id()
    assert store.get().chat_id is None
    assert json.loads((tmp_path / "kaidonno.json").read_text(encoding="utf-8"))["chat_id"] is None


def test_static_wallet_state_update_is_visible_to_get(tmp_path):
    """Regression: update() persisted but get() kept serving the cached old state."""
    from btc_edge.kings_picks.kaidonno_state import KaidonnoStateStore
    from btc_edge.kings_picks.shipmate_state import ShipmateStateStore

    for store_cls in (ShipmateStateStore, KaidonnoStateStore):
        store = store_cls(tmp_path / f"{store_cls.__name__}.json")
        assert store.get().enabled is True
        store.update(enabled=False, normal_alloc_pct=0.30)
        assert store.get().enabled is False
        assert store.get().normal_alloc_pct == 0.30
