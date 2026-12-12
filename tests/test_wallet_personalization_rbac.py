"""Regression tests: per-account wallet personalization, locked bankroll math,
RBAC/whale-channel firewall, and dual-account live scoring.

Covers the SQLite WAL schema (``wallet_configs`` + ``whale_score_ledger``), the
locked-reserve sizing math (high-water floor), the ADMIN/member role firewall,
the whale-group scope lock, and the dual-executor integration.
"""

from __future__ import annotations

import pytest

from btc_edge.kings_picks import rbac, wallet_panel
from btc_edge.kings_picks.wallet_store import (
    ADMIN_ACCOUNT_KEY,
    KAIDONNO_ACCOUNT_KEY,
    SHIPMATE_ACCOUNT_KEY,
    WalletConfigStore,
    WhaleScoreLedgerStore,
    call_id_side,
    call_id_ticker,
    dual_scorecard_text,
    ensure_wallet_configs,
    make_call_id,
    normalize_tier,
)
from btc_edge.telegram_routing import guard_outbound_chat, whale_scope_allowed

#: The pre-bound static member wallet (@kaidonno), authenticated on its numeric id.
MEMBER_ID = rbac.KAIDONNO_USER_ID


@pytest.fixture()
def db_path(tmp_path):
    """Isolated wallet DB + singleton swap so tests never touch production."""
    import btc_edge.kings_picks.wallet_store as ws

    path = str(tmp_path / "wallet_configs.db")
    ws.reset_wallet_stores()
    # The module singletons drive ``wallet_panel``/``wallet_ui``; swap them onto
    # the temp DB so the wallet menus never read/write ``data/wallet_configs.db``.
    ws._WALLET_STORE = ws.WalletConfigStore(path)
    ws._SCORE_STORE = ws.WhaleScoreLedgerStore(path)
    yield path
    ws.reset_wallet_stores()


# --- schema + WAL -----------------------------------------------------------


def test_wallet_schema_and_wal(db_path):
    store = WalletConfigStore(db_path)
    cfg = store.get_or_create(ADMIN_ACCOUNT_KEY)
    assert cfg.account_key == ADMIN_ACCOUNT_KEY
    assert cfg.base_unit_pct == pytest.approx(0.10)
    assert cfg.standard_alloc_pct == pytest.approx(0.50)
    assert cfg.experimental_alloc_pct == pytest.approx(0.25)
    assert cfg.locked_reserve_pct == 0.0
    assert cfg.bot_enabled is True
    journal = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(journal).lower() == "wal"
    # THREE static wallets are seeded: ADMIN, SHIPMATE and KAIDONNO. The retired
    # singular PARTNER slot is never seeded again.
    seeded = ensure_wallet_configs(path=db_path)
    assert len(seeded) == 3
    assert {cfg.account_key for cfg in seeded} == {
        ADMIN_ACCOUNT_KEY,
        SHIPMATE_ACCOUNT_KEY,
        KAIDONNO_ACCOUNT_KEY,
    }
    shipmate_cfg = store.get(SHIPMATE_ACCOUNT_KEY)
    assert shipmate_cfg is not None and shipmate_cfg.bot_enabled
    assert shipmate_cfg.locked_reserve_pct == pytest.approx(0.40)
    assert shipmate_cfg.standard_alloc_pct == pytest.approx(0.50)
    store.close()


def test_wallet_tables_exist(db_path):
    store = WalletConfigStore(db_path)
    names = {
        row[0]
        for row in store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert "wallet_configs" in names
    assert "whale_score_ledger" in names
    store.close()


# --- locked bankroll math ---------------------------------------------------


def test_locked_bankroll_math(db_path):
    store = WalletConfigStore(db_path)
    store.update(ADMIN_ACCOUNT_KEY, locked_reserve_pct=0.40)
    sizing = store.compute_sizing(ADMIN_ACCOUNT_KEY, 100_000, tier="STANDARD", scale=1.0)
    # 40% reserve -> $600 tradable; 10% unit * 50% std = $30 wager.
    assert sizing.locked_reserve_cents == 40_000
    assert sizing.tradable_cents == 60_000
    assert sizing.wager_cents == 3_000
    assert sizing.blocked is False
    # Whale confidence halves the wager.
    half = store.compute_sizing(ADMIN_ACCOUNT_KEY, 100_000, tier="STANDARD", scale=0.5)
    assert half.wager_cents == 1_500
    # BOMB shares the standard band; EXPERIMENTAL uses the smaller band.
    assert store.compute_sizing(ADMIN_ACCOUNT_KEY, 100_000, tier="BOMB").wager_cents == 3_000
    assert store.compute_sizing(ADMIN_ACCOUNT_KEY, 100_000, tier="EXPERIMENTAL").wager_cents == 1_500
    store.close()


def test_high_water_floor_holds_when_balance_decays(db_path):
    store = WalletConfigStore(db_path)
    store.update(ADMIN_ACCOUNT_KEY, locked_reserve_pct=0.40)
    # Seed the peak explicitly (admin reset) — a single record_high_water no
    # longer promotes immediately (it needs HWM_CONFIRM_READS confirmed reads).
    store.admin_reset_high_water(ADMIN_ACCOUNT_KEY, 100_000, "test seed")
    sizing = store.compute_sizing(ADMIN_ACCOUNT_KEY, 70_000)
    # Reserve is 40% of the $1000 peak, not the $700 current balance.
    assert sizing.locked_reserve_cents == 40_000
    assert sizing.tradable_cents == 30_000
    store.close()


def test_stranded_wallet_reanchors_floor(db_path):
    """A balance that decays BELOW the peak floor must not lock everything.

    A member wallet drew down from a $44.49 peak to $11.10 cash; the 25% peak floor
    ($11.12) would have locked the entire balance and stranded the wallet at $0
    tradable, so an ON wallet holding real cash could never trade again. The
    guard re-anchors the floor to the CURRENT balance so it always keeps
    (1 - pct) tradable.
    """
    store = WalletConfigStore(db_path)
    store.update(ADMIN_ACCOUNT_KEY, locked_reserve_pct=0.25)
    store.admin_reset_high_water(ADMIN_ACCOUNT_KEY, 4_449, "test seed")  # $44.49 peak
    sizing = store.compute_sizing(ADMIN_ACCOUNT_KEY, 1_110)  # current $11.10
    assert sizing.tradable_cents > 0, sizing
    # Floor re-anchored to 25% of the CURRENT balance, not the stale peak.
    assert sizing.locked_reserve_cents == round(1_110 * 0.25), sizing
    store.close()


def test_paused_wallet_blocks_sizing(db_path):
    store = WalletConfigStore(db_path)
    store.set_bot_enabled(ADMIN_ACCOUNT_KEY, False)
    assert store.compute_sizing(ADMIN_ACCOUNT_KEY, 100_000).blocked is True
    store.close()


# --- live score ledger ------------------------------------------------------


def test_ledger_open_and_settle_dual_accounts(db_path):
    ledger = WhaleScoreLedgerStore(db_path)
    yes_cid = make_call_id("KXBTCD-26NOV0723-T75500", "yes")
    no_cid = make_call_id("KXBTCD-26NOV0723-T75500", "no")
    assert yes_cid.endswith("|yes") and no_cid.endswith("|no")
    assert call_id_ticker(yes_cid) == "KXBTCD-26NOV0723-T75500"
    assert call_id_side(no_cid) == "no"
    ledger.record_open(call_id=yes_cid, account_key=ADMIN_ACCOUNT_KEY,
                       ticker="KXBTCD-26NOV0723-T75500", tier="STANDARD",
                       contracts=10, entry_price_cents=55)
    ledger.record_open(call_id=no_cid, account_key=KAIDONNO_ACCOUNT_KEY,
                       ticker="KXBTCD-26NOV0723-T75500", tier="BOMB",
                       contracts=4, entry_price_cents=45)
    assert len(ledger.open_entries(ADMIN_ACCOUNT_KEY)) == 1
    settled = ledger.settle_ticker("KXBTCD-26NOV0723-T75500", won_yes=True)
    assert len(settled) == 2
    by_acct = {row["account_key"]: row for row in settled}
    # YES buyer won: 1000c payout - 550c stake = +450c.
    assert by_acct[ADMIN_ACCOUNT_KEY]["won"] is True
    assert by_acct[ADMIN_ACCOUNT_KEY]["pnl_cents"] == 450
    # NO buyer lost: -180c stake.
    assert by_acct[KAIDONNO_ACCOUNT_KEY]["won"] is False
    assert by_acct[KAIDONNO_ACCOUNT_KEY]["pnl_cents"] == -180
    sc = ledger.scorecard(ADMIN_ACCOUNT_KEY)
    assert sc.won_calls == 1 and sc.lost_calls == 0
    assert "WHALE SCORECARD" in dual_scorecard_text(db_path)
    ledger.close()


def test_tier_normalization_aliases():
    assert normalize_tier("normal") == "STANDARD"
    assert normalize_tier("drop") == "BOMB"
    assert normalize_tier("exp") == "EXPERIMENTAL"
    assert normalize_tier("standard") == "STANDARD"


# --- RBAC + channel firewall -------------------------------------------------


def test_rbac_identity_roles():
    admin_id = rbac.ADMIN_USER_ID
    admin = rbac.classify_identity(admin_id, "admin", admin_id)
    member = rbac.classify_identity(MEMBER_ID, "kaidonno", MEMBER_ID)
    stranger = rbac.classify_identity(999, "rando", 999)
    retired = rbac.classify_identity(111, "knowthyself777", 111)
    assert admin.is_admin and not admin.is_kaidonno
    assert member.is_kaidonno and member.account_key == KAIDONNO_ACCOUNT_KEY
    assert stranger.is_stranger
    # The retired singular partner handle no longer maps to any role.
    assert retired.is_stranger and retired.account_key is None
    assert not hasattr(rbac, "is_partner_user")


def test_rbac_standard_system_is_admin_only():
    admin = rbac.classify_identity(rbac.ADMIN_USER_ID, "admin", rbac.ADMIN_USER_ID)
    member = rbac.classify_identity(MEMBER_ID, "kaidonno", MEMBER_ID)
    assert rbac.can_manage_standard_system(admin) is True
    assert rbac.can_manage_standard_system(member) is False
    # Standard commands denied to a member, whale commands allowed.
    assert rbac.allows_command(member, "/kings_off") is False
    assert rbac.allows_command(member, "/wallet") is True
    assert rbac.allows_command(admin, "/kings_off") is True


def test_rbac_wallet_personalization_scope():
    admin = rbac.classify_identity(rbac.ADMIN_USER_ID, "admin", rbac.ADMIN_USER_ID)
    member = rbac.classify_identity(MEMBER_ID, "kaidonno", MEMBER_ID)
    assert rbac.can_personalize_wallet(admin, ADMIN_ACCOUNT_KEY) is True
    assert rbac.can_personalize_wallet(admin, KAIDONNO_ACCOUNT_KEY) is True
    assert rbac.can_personalize_wallet(member, KAIDONNO_ACCOUNT_KEY) is True
    assert rbac.can_personalize_wallet(member, ADMIN_ACCOUNT_KEY) is False
    assert rbac.can_personalize_wallet(member, SHIPMATE_ACCOUNT_KEY) is False


def test_rbac_command_scope():
    assert rbac.command_scope("/kings_off") == "standard"
    assert rbac.command_scope("/wallet") == "whale"
    assert rbac.command_scope("/wallet_help") == "whale"
    assert rbac.command_scope("/scorecard") == "whale"
    assert rbac.command_scope("/wallet_lock@mybot") == "whale"
    assert rbac.is_whale_group(rbac.WHALE_GROUP_CHAT_ID) is True
    assert rbac.is_whale_group(rbac.ADMIN_USER_ID) is False


def test_guard_outbound_chat_whale_scope():
    group = rbac.WHALE_GROUP_CHAT_ID
    admin = str(rbac.ADMIN_USER_ID)
    # Whale-scope text stays in the group.
    assert guard_outbound_chat(group, "🐋 Whale personalization — ADMIN") == str(group)
    assert guard_outbound_chat(
        group, "WHALE SCORECARD [ADMIN]\n• Net P&L: $+4.50"
    ) == str(group)
    assert guard_outbound_chat(
        group, "THE BLACK PEARL https://kalshi.com/markets/kxbtc15m/abc"
    ) == str(group)
    # Standard-System diagnostics are rerouted to the admin DM.
    assert guard_outbound_chat(group, "15m sniper net_edge 4.2% regime UP") == admin
    assert guard_outbound_chat(group, "engine diagnostic kill switch") == admin
    assert whale_scope_allowed("🐋 Whale personalization — ADMIN") is True
    assert whale_scope_allowed("sniper engine diagnostic") is False


# --- wallet panel ------------------------------------------------------------


def test_wallet_panel_scope_and_callbacks(db_path):
    admin = rbac.classify_identity(rbac.ADMIN_USER_ID, "admin", rbac.ADMIN_USER_ID)
    text, keyboard = wallet_panel.build_wallet_panel(ADMIN_ACCOUNT_KEY, identity=admin)
    assert whale_scope_allowed(text) is True
    assert "inline_keyboard" in keyboard
    assert wallet_panel.callback_account("w_cfg:on:ADMIN") == "ADMIN"
    assert wallet_panel.callback_account("w_cfg:lock:KAIDONNO:40") == "KAIDONNO"
    assert wallet_panel.callback_account("junk") == ""
    assert wallet_panel.wallet_scope_text("✅ ADMIN: x").startswith("🐋 Whale personalization")


def test_wallet_panel_member_cannot_edit_admin(db_path):
    member = rbac.classify_identity(MEMBER_ID, "kaidonno", MEMBER_ID)
    denial = wallet_panel.set_wallet_field(
        member, ADMIN_ACCOUNT_KEY, "locked_reserve_pct", "40"
    )
    assert "✅" not in denial
    allowed = wallet_panel.set_wallet_field(
        member, KAIDONNO_ACCOUNT_KEY, "base_unit_pct", "15"
    )
    assert "✅" in allowed and "Whale personalization" in allowed
    # Target resolution: a member may never reach ADMIN, admin may reach the member.
    assert wallet_panel.wallet_command_target(member, "ADMIN") == KAIDONNO_ACCOUNT_KEY
    assert wallet_panel.wallet_command_target(
        rbac.classify_identity(rbac.ADMIN_USER_ID, "admin", rbac.ADMIN_USER_ID), "KAIDONNO"
    ) == KAIDONNO_ACCOUNT_KEY


# --- dual executor locked sizing + ledger write -----------------------------


def test_dual_executor_locked_sizing(db_path):
    from btc_edge.kings_picks.dual_executor import DualKalshiExecutor

    store = WalletConfigStore(db_path)
    ledger = WhaleScoreLedgerStore(db_path)
    store.update(
        ADMIN_ACCOUNT_KEY,
        locked_reserve_pct=0.40,
        base_unit_pct=0.10,
        standard_alloc_pct=0.50,
    )
    executor = DualKalshiExecutor(
        wallet_config_store=store, score_store=ledger, primary_client=None
    )
    plan = {
        "status": "planned",
        "ticker": "KXBTC15M-26NOV0723-T76000",
        "side": "yes",
        "price": 0.55,
        "equity_usd": 1000.0,
        "tier": "STANDARD",
    }
    sized = executor._apply_wallet_sizing(dict(plan), ADMIN_ACCOUNT_KEY, None)
    # $30 wager / 55c = 54 contracts.
    assert sized["contracts"] == 54
    assert sized["status"] == "planned"
    assert sized["wallet_summary"]
    executor._record_open(sized, {"filled": 54}, ADMIN_ACCOUNT_KEY)
    open_rows = [
        r for r in ledger.open_entries(ADMIN_ACCOUNT_KEY)
        if r["ticker"] == "KXBTC15M-26NOV0723-T76000"
    ]
    assert len(open_rows) == 1
    # Paused wallet -> skipped.
    store.set_bot_enabled(ADMIN_ACCOUNT_KEY, False)
    paused = executor._apply_wallet_sizing(dict(plan), ADMIN_ACCOUNT_KEY, None)
    assert paused["status"] == "skipped"
    assert paused["reason"] == "wallet_paused"
    store.close()
    ledger.close()


def test_dual_executor_passthrough_without_store():
    from btc_edge.kings_picks.dual_executor import DualKalshiExecutor

    executor = DualKalshiExecutor(
        wallet_config_store=None, score_store=None, primary_client=None
    )
    plan = {"status": "planned", "ticker": "T", "side": "yes", "price": 0.5,
            "equity_usd": 1000.0, "tier": "STANDARD"}
    out = executor._apply_wallet_sizing(dict(plan), ADMIN_ACCOUNT_KEY, None)
    assert out.get("contracts") is None
    assert out["status"] == "planned"


# --- agent: Admin Firewall + wallet dispatch + group assistant ---------------


async def _no_balance(account_key):
    return None


def _build_agent(db_path, monkeypatch):
    monkeypatch.setattr(
        "btc_edge.kings_picks.wallet_panel.account_balance",
        _no_balance,
    )
    # Hermetic member pinning: point the KAIDONNO state singleton at a temp file
    # so the test never reads (or writes) the live ``data/kaidonno_state.json``.
    from pathlib import Path

    import btc_edge.kings_picks.kaidonno_state as _kaidonno_state

    monkeypatch.setattr(
        _kaidonno_state,
        "_state_store",
        _kaidonno_state.KaidonnoStateStore(Path(db_path).parent / "kaidonno_state.json"),
    )
    from btc_edge.ml.ollama_telegram_agent import AutonomousDeskAgent

    agent = AutonomousDeskAgent(
        telegram_bot_token="test-token",
        telegram_chat_id=str(rbac.WHALE_GROUP_CHAT_ID),
        ollama_url="http://127.0.0.1:1",
    )
    sent: list[tuple[str, str]] = []

    async def _record(text, reply_markup=None, event=None, recipient_chat_id=None):
        sent.append((str(text), str(recipient_chat_id)))

    agent._dispatch_telegram = _record  # type: ignore[assignment]
    return agent, sent


def _run(coro):
    import asyncio

    return asyncio.run(coro)


def test_agent_wallet_command_routes_for_admin(db_path, monkeypatch):
    agent, sent = _build_agent(db_path, monkeypatch)
    msg = {
        "from": {"id": rbac.ADMIN_USER_ID, "username": "admin"},
        "chat": {"id": rbac.ADMIN_USER_ID, "type": "private"},
    }
    _run(agent._handle_command("/wallet", msg))
    assert any("Whale personalization" in text for text, _ in sent)


def test_agent_member_standard_command_blocked_in_group(db_path, monkeypatch):
    agent, sent = _build_agent(db_path, monkeypatch)
    msg = {
        "from": {"id": MEMBER_ID, "username": "kaidonno"},
        "chat": {"id": rbac.WHALE_GROUP_CHAT_ID, "type": "supergroup"},
    }
    _run(agent._handle_command("/kings_off", msg))
    # Standard-System command from a member is silently ignored in the group.
    assert sent == []


def test_agent_standard_command_ignored_in_group_even_for_admin(db_path, monkeypatch):
    agent, sent = _build_agent(db_path, monkeypatch)
    msg = {
        "from": {"id": rbac.ADMIN_USER_ID, "username": "admin"},
        "chat": {"id": rbac.WHALE_GROUP_CHAT_ID, "type": "supergroup"},
    }
    _run(agent._handle_command("/kings_status", msg))
    # Standard diagnostics never leak into the whale group, even from the admin.
    assert sent == []


def test_agent_member_wallet_command_allowed_in_group(db_path, monkeypatch):
    agent, sent = _build_agent(db_path, monkeypatch)
    msg = {
        "from": {"id": MEMBER_ID, "username": "kaidonno"},
        "chat": {"id": rbac.WHALE_GROUP_CHAT_ID, "type": "supergroup"},
    }
    _run(agent._handle_command("/wallet", msg))
    assert any("Whale personalization" in text for text, _ in sent)


def test_agent_whale_group_assistant_refuses_offtopic(db_path, monkeypatch):
    agent, sent = _build_agent(db_path, monkeypatch)
    msg = {
        "from": {"id": MEMBER_ID, "username": "kaidonno"},
        "chat": {"id": rbac.WHALE_GROUP_CHAT_ID, "type": "supergroup"},
    }
    _run(agent._handle_user_message("what's the weather like today?", msg))
    # Off-topic text is refused with a whale-scope message.
    assert any("THE BLACK PEARL" in text for text, _ in sent)


def test_agent_whale_group_assistant_answers_whale_question(db_path, monkeypatch):
    agent, sent = _build_agent(db_path, monkeypatch)
    msg = {
        "from": {"id": rbac.ADMIN_USER_ID, "username": "admin"},
        "chat": {"id": rbac.WHALE_GROUP_CHAT_ID, "type": "supergroup"},
    }
    _run(agent._handle_user_message("how is the whale scorecard doing?", msg))
    # Whale-scope question -> a whale-scope reply (fallback when Ollama offline).
    assert sent, "expected a whale-group reply"
    text, _ = sent[-1]
    assert "whale" in text.lower()


