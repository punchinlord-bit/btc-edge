"""Tests: proactive Personal Whale Control Center DM console.

Covers the proactive onboarding card, the instruction guide, the full inline
button grid (all ``callback_data`` under 64 bytes), slash-command + button
handlers writing ``wallet_configs``, the plain-English settings parser, the
deep-link member capture, and the group-safe claim card.

Every Telegram call is intercepted by :class:`FakeTelegram`, so no network is
touched and production DMs are never sent from the test suite.
"""

from __future__ import annotations

import pytest

from btc_edge.kings_picks import personal_dm_console as console
from btc_edge.kings_picks.wallet_store import (
    ADMIN_ACCOUNT_KEY,
    KAIDONNO_ACCOUNT_KEY,
    get_wallet_config_store,
    reset_wallet_stores,
)

ADMIN_ID = 8462870321
#: The static member wallet (@kaidonno): its numeric id is PRE-BOUND in rbac, so
#: it authenticates on the immutable id before any username capture.
MEMBER_ID = 8276577597
GROUP_ID = -1004487238478
MEMBER_HANDLE = "kaidonno"


class FakeTelegram:
    """Records Bot API calls and returns realistic ``ok`` envelopes."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self._next_id = 1000
        self.bot_username = "dunecalls_bot"

    def methods(self) -> list[str]:
        return [c["method"] for c in self.calls]

    def payloads(self, method: str) -> list[dict]:
        return [c["payload"] for c in self.calls if c["method"] == method]

    async def __call__(self, method, payload=None, *, token=None, timeout=12.0):
        body = dict(payload or {})
        self.calls.append({"method": method, "payload": body})
        if method == "getMe":
            return {"ok": True, "result": {"username": self.bot_username, "id": 42}}
        if method == "sendMessage":
            self._next_id += 1
            return {
                "ok": True,
                "result": {
                    "message_id": self._next_id,
                    "chat": {"id": body.get("chat_id")},
                    "text": body.get("text"),
                },
            }
        if method == "editMessageText":
            return {"ok": True, "result": {"message_id": body.get("message_id")}}
        return {"ok": True, "result": True}


async def _fake_balance(account_key: str) -> float:
    """Deterministic live equity: ADMIN $1,000.00, every member $500.00."""
    return 1000.0 if str(account_key).upper() == ADMIN_ACCOUNT_KEY else 500.0


def _row(account_key: str):
    """The live wallet row for ``account_key`` on the temp DB."""
    return get_wallet_config_store().get_or_create(account_key)


@pytest.fixture()
def db_path(tmp_path):
    """Isolated wallet DB so tests never touch ``data/wallet_configs.db``."""
    import btc_edge.kings_picks.wallet_store as ws

    path = str(tmp_path / "wallet_configs.db")
    reset_wallet_stores()
    ws._WALLET_STORE = ws.WalletConfigStore(path)
    ws._SCORE_STORE = ws.WhaleScoreLedgerStore(path)
    # ⚓ Quartermaster config lives in its OWN SQLite store — isolate it too so a
    # test toggle never leaks into ``data/quartermaster.db``.
    import btc_edge.kings_picks.quartermaster_ui as qm_ui

    qm_ui.reset_store()
    qm_ui._STORE = qm_ui.QuartermasterConfigStore(str(tmp_path / "quartermaster.db"))
    yield path
    reset_wallet_stores()
    qm_ui.reset_store()


@pytest.fixture()
def telegram(db_path, monkeypatch):
    """Patch the transport + env so every send is captured, not delivered."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_ADMIN_ID", str(ADMIN_ID))
    monkeypatch.delenv("KAIDONNO_TELEGRAM_ID", raising=False)
    monkeypatch.delenv("KAIDONNO_CHAT_ID", raising=False)
    fake = FakeTelegram()
    monkeypatch.setattr(console, "_api", fake)
    # Seeding + balance lookups must never reach production paths in tests.
    monkeypatch.setattr(console, "ensure_wallet_configs", lambda *a, **k: [])
    monkeypatch.setattr(console, "_live_balance", _fake_balance)
    console._BOT_USERNAME_CACHE.clear()
    console._LAST_CONSOLE_MESSAGE.clear()
    import btc_edge.kings_picks.wallet_store as ws

    ws.ensure_wallet_configs(path=db_path)
    yield fake
    console._BOT_USERNAME_CACHE.clear()
    console._LAST_CONSOLE_MESSAGE.clear()


# --- Section 1: the dashboard -------------------------------------------------


def test_dashboard_renders_every_required_section_for_both_accounts(telegram):
    for key in (ADMIN_ACCOUNT_KEY, KAIDONNO_ACCOUNT_KEY):
        cfg = _row(key)
        text = console.render_dashboard(cfg, balance_usd=1000.0, username="operator")
        assert "THE BLACK PEARL PERSONAL WHALE CONTROL CENTER" in text
        assert "ACCOUNT PROFILE:" in text
        assert "WHALE AUTO-BOT STATUS:" in text
        assert "LOCKED BANKROLL VAULT:" in text
        assert "TRADABLE WHALE POOL:" in text
        assert "REGULAR CALLS (50-60¢ Sweet Spot):" in text
        assert "EXPERIMENTAL CALLS (Tactical Tier):" in text
        assert "LONGSHOT CALLS (≤35¢ High-Risk):" in text
        # The LONGSHOT row advertises the sub-5ms shield.
        assert "Sub-5ms Shield" in text
        # Balanced HTML so Telegram's parser never rejects the card.
        assert text.count("<b>") == text.count("</b>")
        assert text.count("<i>") == text.count("</i>")
        assert text.count("<u>") == text.count("</u>")


def test_dashboard_stakes_follow_the_locked_bankroll_math(telegram):
    """KAIDONNO: 40% lock on $1000 -> $400 locked, $600 tradable, 10% unit."""
    cfg = _row(KAIDONNO_ACCOUNT_KEY)
    text = console.render_dashboard(cfg, balance_usd=1000.0)
    assert "40% UNTOUCHABLE" in text
    assert "($400.00 Floor Protected)" in text
    assert "60% ACTIVE" in text
    assert "($600.00 Available to Bet)" in text
    # 600 * 0.10 * 0.50 = $30.00 ; * 0.25 = $15.00 ; * 0.15 = $9.00
    assert "(~$30.00 / trade)" in text
    assert "(~$15.00 / trade)" in text
    assert "(~$9.00 / trade + Sub-5ms Shield)" in text


def test_dashboard_shows_paused_state_and_unknown_balance(telegram):
    paused = get_wallet_config_store().set_bot_enabled(ADMIN_ACCOUNT_KEY, False)
    text = console.render_dashboard(paused, balance_usd=None)
    assert "PAUSED — MANUAL ONLY" in text
    assert "Live Kalshi balance unavailable" in text
    assert "Saved at" not in text


def test_dashboard_renders_the_saved_at_banner(telegram):
    cfg = _row(ADMIN_ACCOUNT_KEY)
    text = console.render_dashboard(cfg, balance_usd=1000.0, saved_at="12:34:56")
    assert "✅ <b>Saved at 12:34:56</b>" in text


# --- Section 2: the instruction guide ----------------------------------------


def test_guide_documents_every_command_and_the_ai_affordance(telegram):
    guide = console.render_guide()
    assert "HOW TO ADJUST YOUR WHALE SETTINGS ANYTIME" in guide
    for command in (
        "/wallet",
        "/lock 40",
        "/std 50",
        "/exp 25",
        "/longshot 15",
        "/bot on",
        "/bot off",
        "/showcase",
    ):
        assert command in guide, command
    assert "ONE-TAP BUTTONS BELOW" in guide
    assert "NATURAL LANGUAGE AI" in guide
    assert "plain English" in guide


# --- Section 3: the button grid ----------------------------------------------


def test_keyboard_has_organised_rows_for_one_account(telegram):
    """Twelve organised rows: master switch, 100% rebuild, lock, std, exp, lng,
    🕒 Whale 1H Calls, 🦈 Shark Bot (15m Engine), 🦈 Shark 1H Engine, the two
    Shark scale rows, and sync/grader.

    The ``🚀 100% Whale Rebuild Mode`` row sits on its OWN row by design so a full
    cash rebuild can never be armed by a mis-tap next to a partial-size button.
    The ``🕒 Whale 1H Calls`` row is also isolated: arming the hourly lane must
    always be a deliberate second tap, never adjacent to a sizing button.
    """
    kb = console.console_keyboard(KAIDONNO_ACCOUNT_KEY)
    rows = kb["inline_keyboard"]
    assert len(rows) == 19
    labels = [b["text"] for row in rows for b in row]
    for needle in (
        "Turn Whale Bot ON",
        "Pause Whale Bot (OFF)",
        "Lock 0%",
        "Lock 25%",
        "Lock 40%",
        "Lock 50%",
        "Std 25%",
        "Std 50%",
        "Std 75%",
        "Std 100%",
        "Exp 10%",
        "Exp 25%",
        "Exp 50%",
        "Exp 0% (Skip)",
        "Lng 10%",
        "Lng 15%",
        "Lng 25%",
        "Lng Manual (0%)",
        "Whale 1H Calls",
        "Sync Live Kalshi Balance",
        "View 3-Family Whale Grader",
        "Kraken 1H Outside Wallet",
    ):
        assert any(needle in label for label in labels), needle


def test_every_callback_data_is_under_telegram_64_byte_limit(telegram):
    for key in (ADMIN_ACCOUNT_KEY, KAIDONNO_ACCOUNT_KEY):
        kb = console.console_keyboard(key, switch_targets=(KAIDONNO_ACCOUNT_KEY,))
        for row in kb["inline_keyboard"]:
            for button in row:
                payload = button["callback_data"]
                # The 🦈 Shark rows ride their OWN documented namespace
                # (``s_cfg:``) so the poller can tell a Shark toggle from a
                # wallet field edit. Both are legitimate console callbacks.
                assert payload.startswith(
                    (
                        console.CONSOLE_CALLBACK_PREFIX,
                        console.SHARK_CALLBACK_PREFIX,
                        console.SHARK_CTRL_PREFIX,
                        console.KRAKEN_CALLBACK_PREFIX,
                        console.quartermaster_ui.QM_CALLBACK_PREFIX,
                    )
                ), payload
                assert len(payload.encode("utf-8")) < 64, payload


def test_admin_gets_the_switch_view_row_and_member_does_not(telegram):
    admin_kb = console.console_keyboard(ADMIN_ACCOUNT_KEY, switch_targets=("KAIDONNO",))
    # 15 settings rows + 1 ⚓ Quartermaster row (defaults OFF → master toggle only)
    # + the 🚀 Switch View row. The admin is the Kraken SOURCE, so the three 🐙
    # Kraken COPY rows (copy bot / alloc % / 1H outside wallet) are NOT rendered.
    assert len(admin_kb["inline_keyboard"]) == 17
    admin_labels = [b["text"] for row in admin_kb["inline_keyboard"] for b in row]
    # The switch button shows a SHORT name, not the long
    # "🔀 Switch View: KAIDONNO" text.
    assert any(label.startswith("🔀 ") and "Switch View" not in label for label in admin_labels)
    # No member Kraken copy controls leak onto the admin's own row.
    assert not any("Kraken Copy Bot" in label for label in admin_labels)
    assert not any("Kraken 1H Outside Wallet" in label for label in admin_labels)

    member_kb = console.console_keyboard(KAIDONNO_ACCOUNT_KEY, switch_targets=("KAIDONNO",))
    assert len(member_kb["inline_keyboard"]) == 19
    member_labels = [b["text"] for row in member_kb["inline_keyboard"] for b in row]
    # Member accounts KEEP their Kraken copy controls.
    assert any("Kraken Copy Bot" in label for label in member_labels)
    assert any("Kraken 1H Outside Wallet" in label for label in member_labels)


def test_full_console_message_contains_dashboard_and_guide(telegram):
    cfg = _row(KAIDONNO_ACCOUNT_KEY)
    text, markup = console.build_console_message(cfg, balance_usd=1000.0)
    assert "WHALE CONTROL CENTER" in text
    assert "HOW TO ADJUST" in text
    assert "inline_keyboard" in markup


def test_console_message_can_omit_the_guide_for_refreshes(telegram):
    cfg = _row(KAIDONNO_ACCOUNT_KEY)
    text, _markup = console.build_console_message(
        cfg, balance_usd=1000.0, include_guide=False
    )
    assert "WHALE CONTROL CENTER" in text
    assert "HOW TO ADJUST" not in text


# --- slash commands -----------------------------------------------------------


def test_command_parser_strips_bot_suffix_and_splits_args(telegram):
    assert console._parse_command("/lock 40") == ("lock", ["40"])
    assert console._parse_command("/bot@dunecalls_bot off") == ("bot", ["off"])
    assert console._parse_command("/start whale_setup") == ("start", ["whale_setup"])
    assert console._parse_command("hello") == ("", [])


def test_lock_command_writes_the_db_and_returns_the_dashboard(telegram):
    """``/lock 40`` from the Admin DM updates ADMIN.locked_reserve_pct to 0.40."""
    async def run():
        handled = await console.handle_command("/lock 40", ADMIN_ID, "admin", ADMIN_ID)
        return handled

    import asyncio

    assert asyncio.run(run()) is True
    cfg = _row(ADMIN_ACCOUNT_KEY)
    assert cfg.locked_reserve_pct == pytest.approx(0.40)
    sends = telegram.payloads("sendMessage")
    assert sends, "dashboard must be sent to the Admin DM"
    assert str(sends[-1]["chat_id"]) == str(ADMIN_ID)
    assert "LOCKED BANKROLL VAULT" in sends[-1]["text"]
    assert "40% UNTOUCHABLE" in sends[-1]["text"]
    assert sends[-1]["parse_mode"] == "HTML"


def test_std_exp_and_longshot_commands_write_the_db(telegram):
    import asyncio

    async def run():
        for command in ("/std 50", "/exp 25", "/longshot 15"):
            assert await console.handle_command(command, ADMIN_ID, "admin", ADMIN_ID) is True

    asyncio.run(run())
    cfg = _row(ADMIN_ACCOUNT_KEY)
    assert cfg.standard_alloc_pct == pytest.approx(0.50)
    assert cfg.experimental_alloc_pct == pytest.approx(0.25)
    assert cfg.longshot_alloc_pct == pytest.approx(0.15)


def test_bot_off_and_on_commands_toggle_the_master_switch(telegram):
    import asyncio

    async def run():
        assert await console.handle_command("/bot off", ADMIN_ID, "admin", ADMIN_ID) is True
        assert _row(ADMIN_ACCOUNT_KEY).bot_enabled is False
        assert await console.handle_command("/bot on", ADMIN_ID, "admin", ADMIN_ID) is True
        return _row(ADMIN_ACCOUNT_KEY).bot_enabled

    assert asyncio.run(run()) is True


def test_bot_command_without_an_argument_returns_usage(telegram):
    import asyncio

    async def run():
        return await console.handle_command("/bot", ADMIN_ID, "admin", ADMIN_ID)

    assert asyncio.run(run()) is True
    sends = telegram.payloads("sendMessage")
    assert any("usage: /bot on" in s["text"] for s in sends)


def test_wallet_command_renders_the_full_dashboard_with_guide(telegram):
    import asyncio

    async def run():
        return await console.handle_command("/wallet", ADMIN_ID, "admin", ADMIN_ID)

    assert asyncio.run(run()) is True
    sends = telegram.payloads("sendMessage")
    assert sends
    text = sends[-1]["text"]
    assert "WHALE CONTROL CENTER" in text
    assert "HOW TO ADJUST" in text
    assert "inline_keyboard" in sends[-1]["reply_markup"]


def test_stranger_command_is_refused_without_any_send(telegram):
    import asyncio

    async def run():
        return await console.handle_command("/wallet", 999, "stranger", 999)

    assert asyncio.run(run()) is False
    assert telegram.methods() == []


def test_member_cannot_target_the_admin_wallet(telegram):
    """A member's ``/wallet ADMIN`` opens the member's OWN wallet — never ADMIN."""
    import asyncio

    from btc_edge.kings_picks.wallet_store import get_wallet_config_store

    get_wallet_config_store().bind_telegram(KAIDONNO_ACCOUNT_KEY, MEMBER_ID, MEMBER_HANDLE)

    async def run():
        return await console.handle_command("/wallet ADMIN", MEMBER_ID, MEMBER_HANDLE, MEMBER_ID)

    assert asyncio.run(run()) is True
    sends = telegram.payloads("sendMessage")
    assert sends
    # KAIDONNO defaults: 40% lock / 50% std / 25% exp / 15% longshot.
    text = sends[-1]["text"]
    assert "40% UNTOUCHABLE" in text
    assert "KAIDONNO" in text


# --- inline buttons -----------------------------------------------------------


def test_button_press_acknowledges_mutates_and_edits_in_place(telegram):
    """A ``w_cfg:lock:ADMIN:40`` tap must ack, write the row, and edit the card."""
    import asyncio

    async def run():
        return await console.handle_callback(
            "cb-1", "w_cfg:lock:ADMIN:40", ADMIN_ID, "admin", ADMIN_ID, 4242
        )

    assert asyncio.run(run()) is True
    methods = telegram.methods()
    # answerCallbackQuery must come BEFORE the edit so the spinner stops at once.
    assert "answerCallbackQuery" in methods
    assert "editMessageText" in methods
    assert methods.index("answerCallbackQuery") < methods.index("editMessageText")

    ack = telegram.payloads("answerCallbackQuery")[0]
    assert ack["callback_query_id"] == "cb-1"
    assert ack["text"] == "✅ Updated!"

    edit = telegram.payloads("editMessageText")[0]
    assert str(edit["chat_id"]) == str(ADMIN_ID)
    assert edit["message_id"] == 4242
    assert "40% UNTOUCHABLE" in edit["text"]
    assert "Saved at" in edit["text"]
    assert "inline_keyboard" in edit["reply_markup"]
    assert _row(ADMIN_ACCOUNT_KEY).locked_reserve_pct == pytest.approx(0.40)


def test_button_press_for_the_bot_switch_pauses_and_resumes(telegram):
    import asyncio

    async def run():
        assert await console.handle_callback(
            "cb-2", "w_cfg:off:ADMIN", ADMIN_ID, "admin", ADMIN_ID, 1
        )
        paused = _row(ADMIN_ACCOUNT_KEY).bot_enabled
        assert await console.handle_callback(
            "cb-3", "w_cfg:on:ADMIN", ADMIN_ID, "admin", ADMIN_ID, 1
        )
        return paused, _row(ADMIN_ACCOUNT_KEY).bot_enabled

    paused, resumed = asyncio.run(run())
    assert paused is False
    assert resumed is True


def test_button_press_refreshes_the_dashboard_with_live_dollars(telegram):
    """``sync`` must pull the live balance and re-render the dollar stakes."""
    import asyncio

    async def run():
        return await console.handle_callback(
            "cb-4", "w_cfg:sync:KAIDONNO", MEMBER_ID, MEMBER_HANDLE, MEMBER_ID, 9
        )

    assert asyncio.run(run()) is True
    edits = telegram.payloads("editMessageText")
    assert edits
    text = edits[-1]["text"]
    # Member live equity is stubbed at $500 -> 40% lock = $200 floor.
    assert "($200.00 Floor Protected)" in text
    assert "($300.00 Available to Bet)" in text


def test_grader_button_posts_the_showcase_card(telegram):
    import asyncio

    async def run():
        return await console.handle_callback(
            "cb-5", "w_cfg:grader:ADMIN", ADMIN_ID, "admin", ADMIN_ID, 77
        )

    assert asyncio.run(run()) is True
    sends = telegram.payloads("sendMessage")
    assert sends
    assert "Whale Grader" in sends[-1]["text"] or "MULTI-ACCOUNT" in sends[-1]["text"]


def test_stranger_button_press_is_not_acknowledged(telegram):
    import asyncio

    async def run():
        return await console.handle_callback(
            "cb-6", "w_cfg:off:ADMIN", 999, "stranger", 999, 1
        )

    assert asyncio.run(run()) is False
    assert "answerCallbackQuery" not in telegram.methods()
    # The master switch must be untouched.
    assert _row(ADMIN_ACCOUNT_KEY).bot_enabled is True


def test_non_console_callback_is_declined(telegram):
    import asyncio

    async def run():
        return await console.handle_callback(
            "cb-7", "order:buy:BTC", ADMIN_ID, "admin", ADMIN_ID, 1
        )

    assert asyncio.run(run()) is False
    assert telegram.methods() == []


def test_shark_ctrl_callback_is_routed_to_console(monkeypatch):
    """Regression: the poller must route ``shark_ctrl:`` (not only ``s_cfg:``).

    The "⚙️ Shark Controls" button sends ``shark_ctrl:menu:main``; before this
    guard the poller had no ``shark_ctrl:`` branch and the tap hit the admin
    firewall, doing nothing. This pins the routing to ``handle_callback``.
    """
    import asyncio

    from btc_edge.ml.ollama_telegram_agent import AutonomousDeskAgent

    agent = AutonomousDeskAgent.__new__(AutonomousDeskAgent)
    agent.bot_token = "test"
    agent.chat_id = "-100"
    agent.admin_user_id = "8462870321"

    handled: list[str] = []

    async def _fake_handle(cb_id, data, user_id, username, chat_id, message_id, *, identity=None):
        handled.append(data)
        return True

    monkeypatch.setattr(console, "handle_callback", _fake_handle)

    def _fake_identity(user_id=None, username=None, chat_id=None):
        from btc_edge.kings_picks import rbac

        return rbac.Identity(
            role=rbac.ROLE_ADMIN,
            user_id=user_id,
            username=username,
            chat_id=chat_id,
            account_key=rbac.ADMIN_ACCOUNT,
        )

    monkeypatch.setattr(agent, "_authorized_identity", _fake_identity)

    cbq = {
        "id": "cb-1",
        "data": "shark_ctrl:menu:main",
        "from": {"id": ADMIN_ID, "username": "jlrobinhood"},
        "message": {"message_id": 100, "chat": {"id": ADMIN_ID}},
    }

    asyncio.run(agent._handle_callback_query(cbq))
    assert handled == ["shark_ctrl:menu:main"]


def test_quartermaster_defaults_off_and_toggles_via_callback(telegram):
    """The ⚓ Quartermaster guard must default OFF and flip via a ``qm_cfg:`` tap."""
    import asyncio

    from btc_edge.kings_picks import quartermaster_ui

    assert quartermaster_ui.get_config(ADMIN_ACCOUNT_KEY).enabled is False
    assert quartermaster_ui.get_config(ADMIN_ACCOUNT_KEY).dip_stalking_enabled is False

    async def run():
        return await console.handle_callback(
            "cb-qm", "qm_cfg:enabled:ADMIN", ADMIN_ID, "admin", ADMIN_ID, 5555
        )

    assert asyncio.run(run()) is True
    cfg = quartermaster_ui.get_config(ADMIN_ACCOUNT_KEY)
    assert cfg.enabled is True

    # Sub-toggles now render once the master is ON.
    rows = quartermaster_ui.quartermaster_button_rows(ADMIN_ACCOUNT_KEY)
    labels = [b["text"] for row in rows for b in row]
    assert any("Dip-stalk" in label for label in labels)
    assert any("AI validation" in label for label in labels)
    assert any("bailout" in label for label in labels)
    assert any("profit" in label for label in labels)


def test_quartermaster_callback_is_routed_to_console(monkeypatch):
    """Regression: the poller must route ``qm_cfg:`` (like ``shark_ctrl:``)."""
    import asyncio

    from btc_edge.ml.ollama_telegram_agent import AutonomousDeskAgent

    agent = AutonomousDeskAgent.__new__(AutonomousDeskAgent)
    agent.bot_token = "test"
    agent.chat_id = "-100"
    agent.admin_user_id = "8462870321"

    handled: list[str] = []

    async def _fake_handle(cb_id, data, user_id, username, chat_id, message_id, *, identity=None):
        handled.append(data)
        return True

    monkeypatch.setattr(console, "handle_callback", _fake_handle)

    def _fake_identity(user_id=None, username=None, chat_id=None):
        from btc_edge.kings_picks import rbac

        return rbac.Identity(
            role=rbac.ROLE_ADMIN,
            user_id=user_id,
            username=username,
            chat_id=chat_id,
            account_key=rbac.ADMIN_ACCOUNT,
        )

    monkeypatch.setattr(agent, "_authorized_identity", _fake_identity)

    cbq = {
        "id": "cb-qm",
        "data": "qm_cfg:enabled:ADMIN",
        "from": {"id": ADMIN_ID, "username": "jlrobinhood"},
        "message": {"message_id": 100, "chat": {"id": ADMIN_ID}},
    }

    asyncio.run(agent._handle_callback_query(cbq))
    assert handled == ["qm_cfg:enabled:ADMIN"]


def test_shipmate_chat_id_does_not_fall_back_to_admin(monkeypatch):
    """Regression: ``chat_id_for("SHIPMATE")`` must target the Shipmate DM, never
    the Admin DM (the third wallet's identity lives in ``shipmate_state.json``)."""
    import btc_edge.kings_picks.personal_dm_console as pc

    monkeypatch.setattr(pc, "get_wallet_config_store", lambda: None)
    monkeypatch.setenv("TELEGRAM_ADMIN_ID", "8462870321")
    monkeypatch.setattr(
        "btc_edge.kings_picks.personal_dm_console.shipmate_chat_id",
        lambda: "6277884935",
    )
    assert pc.chat_id_for("SHIPMATE") == "6277884935"
    assert pc.chat_id_for("SHIPMATE") != "8462870321"


def test_paybot_callback_orders_methods_before_sent_button(telegram):
    """Regression: ``pay:tier`` shows the "ways to pay" card, and only ``pay:sent``
    (tapped after the methods are visible) alerts the operator to verify + grant."""
    import asyncio

    async def run():
        await console.handle_paybot_callback(
            "cb-pay-tier", "pay:tier:full", 999, "prospect", 999, 100
        )
        return await console.handle_paybot_callback(
            "cb-pay-sent", "pay:sent:full", 999, "prospect", 999, 100
        )

    assert asyncio.run(run()) is True
    edits = telegram.payloads("editMessageText")
    assert len(edits) == 2
    # First edit = the "ways to pay" card (methods listed).
    assert "Send yer payment one of these ways" in edits[0]["text"]
    # Second edit = the prospect's receipt.
    assert "Payment note received" in edits[1]["text"]

    sends = telegram.payloads("sendMessage")
    assert sends
    assert any("PAYMENT CLAIMED" in s["text"] for s in sends)
    notice = next(s for s in sends if "PAYMENT CLAIMED" in s["text"])
    assert "prospect" in notice["text"]
    assert "Full Access" in notice["text"]
    assert "$100" in notice["text"]



# --- plain-English settings ----------------------------------------------------


def test_natural_language_parser_extracts_every_percentage(telegram):
    updates = console.parse_natural_language(
        "Lock 40% of my bankroll, set standard to 50%, experimental to 25%, "
        "and longshots to 15%"
    )
    assert updates["locked_reserve_pct"] == pytest.approx(0.40)
    assert updates["standard_alloc_pct"] == pytest.approx(0.50)
    assert updates["experimental_alloc_pct"] == pytest.approx(0.25)
    assert updates["longshot_alloc_pct"] == pytest.approx(0.15)


def test_natural_language_parser_returns_nothing_for_chatter(telegram):
    assert console.parse_natural_language("what is the spread right now") == {}
    assert console.parse_natural_language("") == {}


def test_natural_language_bot_state_detection(telegram):
    assert console.parse_natural_language_bot_state("turn my bot on") is True
    assert console.parse_natural_language_bot_state("switch the auto-trader off") is False
    assert console.parse_natural_language_bot_state("pause my bot") is False
    assert console.parse_natural_language_bot_state("enable trading") is True
    assert console.parse_natural_language_bot_state("what is the spread") is None


def test_apply_natural_language_writes_the_db_and_returns_a_receipt(telegram):
    applied, receipt = console.apply_natural_language(
        "Lock 40% of my bankroll, set standard to 50%, experimental to 25%, "
        "and longshots to 15%",
        ADMIN_ACCOUNT_KEY,
    )
    assert set(applied) == {
        "locked_reserve_pct",
        "standard_alloc_pct",
        "experimental_alloc_pct",
        "longshot_alloc_pct",
    }
    cfg = _row(ADMIN_ACCOUNT_KEY)
    assert cfg.locked_reserve_pct == pytest.approx(0.40)
    assert cfg.standard_alloc_pct == pytest.approx(0.50)
    assert cfg.experimental_alloc_pct == pytest.approx(0.25)
    assert cfg.longshot_alloc_pct == pytest.approx(0.15)
    assert receipt and "Saved from plain English" in receipt


def test_apply_natural_language_returns_none_for_chatter(telegram):
    applied, receipt = console.apply_natural_language("how is the market", ADMIN_ACCOUNT_KEY)
    assert applied == {}
    assert receipt is None


# --- Member deep-link capture --------------------------------------------------


def test_capture_kaidonno_user_id_binds_the_numeric_id(telegram):
    assert console.capture_kaidonno_user_id(MEMBER_ID, MEMBER_HANDLE) is True
    cfg = _row(KAIDONNO_ACCOUNT_KEY)
    assert cfg.telegram_user_id == MEMBER_ID
    assert cfg.telegram_username == MEMBER_HANDLE
    # A repeat capture is idempotent.
    assert console.capture_kaidonno_user_id(MEMBER_ID, MEMBER_HANDLE) is True
    assert _row(KAIDONNO_ACCOUNT_KEY).telegram_user_id == MEMBER_ID


def test_capture_refuses_the_admin_and_unknown_handles(telegram):
    assert console.capture_kaidonno_user_id(ADMIN_ID, "admin") is False
    assert console.capture_kaidonno_user_id(999, "not_the_member") is False
    # The retired partner handle is a plain stranger now: it can bind nothing.
    assert console.capture_kaidonno_user_id(555000111, "knowthyself777") is False
    assert _row(KAIDONNO_ACCOUNT_KEY).telegram_user_id is None


def test_resolve_identity_honours_the_bound_member_id(telegram):
    console.capture_kaidonno_user_id(MEMBER_ID, MEMBER_HANDLE)
    # Even after a handle rename, the captured numeric id still authenticates.
    identity = console.resolve_identity(MEMBER_ID, "renamed_handle", MEMBER_ID)
    assert identity.account_key == KAIDONNO_ACCOUNT_KEY
    assert not identity.is_admin

    admin_identity = console.resolve_identity(ADMIN_ID, "admin", ADMIN_ID)
    assert admin_identity.is_admin

    stranger = console.resolve_identity(424242, "nobody", 424242)
    assert stranger.is_stranger
    retired = console.resolve_identity(555000111, "knowthyself777", 555000111)
    assert retired.is_stranger, "the retired partner handle must not resolve to any wallet"


def test_member_chat_id_resolves_from_the_prebound_id(telegram):
    assert console.kaidonno_chat_id() == str(MEMBER_ID)
    assert console.chat_id_for(KAIDONNO_ACCOUNT_KEY) == str(MEMBER_ID)
    assert console.chat_id_for(ADMIN_ACCOUNT_KEY) == str(ADMIN_ID)
    assert not hasattr(console, "partner_chat_id")


# --- the group claim card ------------------------------------------------------


def test_setup_card_is_whale_scope_and_carries_the_deep_link(telegram):
    from btc_edge.telegram_routing import guard_outbound_chat

    link = "https://t.me/dunecalls_bot?start=whale_setup"
    card = console.setup_card_text(link)
    assert "THE BLACK PEARL WHALE CONTROL PANEL" in card
    assert "Wallet settings" in card
    # The outbound guard must keep it in the group, not reroute to the Admin DM.
    assert guard_outbound_chat(GROUP_ID, card) == str(GROUP_ID)

    keyboard = console.setup_card_keyboard(link)
    assert keyboard is not None
    button = keyboard["inline_keyboard"][0][0]
    assert button["url"] == link
    assert "Open My Private Whale Control Panel" in button["text"]


def test_setup_card_degrades_without_a_link(telegram):
    card = console.setup_card_text(None)
    assert "THE BLACK PEARL WHALE CONTROL PANEL" in card
    assert "Deep link unavailable" in card
    assert console.setup_card_keyboard(None) is None


# --- transport + onboarding -----------------------------------------------------


def test_set_my_commands_registers_the_private_chat_menu(telegram):
    import asyncio

    assert asyncio.run(console.set_my_commands()) is True
    calls = telegram.payloads("setMyCommands")
    assert len(calls) == 1
    assert calls[0]["scope"] == {"type": "all_private_chats"}
    registered = [c["command"] for c in calls[0]["commands"]]
    for command in ("wallet", "lock", "std", "exp", "longshot", "bot", "showcase", "help"):
        assert command in registered, command
    # Every registered command must be one the console actually owns.
    assert set(registered) <= set(console.CONSOLE_COMMANDS)


def test_deep_link_uses_the_bot_username(telegram):
    import asyncio

    link = asyncio.run(console.deep_link())
    assert link == "https://t.me/dunecalls_bot?start=whale_setup"


def test_send_and_edit_capture_message_ids_for_in_place_refresh(telegram):
    import asyncio

    sent = asyncio.run(console.send_message(ADMIN_ID, "<b>hello</b>"))
    assert sent and sent.get("message_id")
    tracked = console._LAST_CONSOLE_MESSAGE.get(str(ADMIN_ID))
    assert tracked and tracked["message_id"] == sent["message_id"]


def test_push_console_edits_in_place_when_asked(telegram):
    import asyncio

    async def run():
        first = await console.push_console(ADMIN_ACCOUNT_KEY, chat_id=ADMIN_ID)
        assert first is not None
        # A second call with edit=True must EDIT, not send a new card.
        second = await console.push_console(
            ADMIN_ACCOUNT_KEY, chat_id=ADMIN_ID, edit=True, include_guide=False
        )
        return first, second

    first, second = asyncio.run(run())
    assert first is not None and second is not None
    assert "sendMessage" in telegram.methods()
    assert "editMessageText" in telegram.methods()
    edit = telegram.payloads("editMessageText")[-1]
    assert edit["message_id"] == first["message_id"]


def test_push_console_falls_back_to_send_when_the_edit_fails(telegram, monkeypatch):
    """An un-editable message (deleted / too old) must not swallow the refresh."""
    import asyncio

    async def _failing_edit(*args, **kwargs):
        return None

    monkeypatch.setattr(console, "edit_message_text", _failing_edit)
    result = asyncio.run(
        console.push_console(ADMIN_ACCOUNT_KEY, chat_id=ADMIN_ID, edit=True)
    )
    assert result is not None
    assert "sendMessage" in telegram.methods()


def test_startup_onboard_delivers_the_admin_dm_and_posts_the_card(telegram):
    """The full boot sequence: commands, Admin DM, claim card, deep link."""
    import asyncio

    report = asyncio.run(console.startup_onboard())
    assert report["commands"] is True
    assert report["admin"] is True
    # The retired partner slot is gone from the boot report entirely.
    assert "partner" not in report and "partner_id" not in report
    # The pre-bound member wallet receives its console on boot.
    assert report["kaidonno_id"] == str(MEMBER_ID)
    assert report["card"] is True
    assert report["deep_link"] == "https://t.me/dunecalls_bot?start=whale_setup"

    sends = telegram.payloads("sendMessage")
    admin_sends = [s for s in sends if str(s["chat_id"]) == str(ADMIN_ID)]
    assert admin_sends, "the Admin DM must receive the console"
    assert "WHALE CONTROL CENTER" in admin_sends[0]["text"]
    assert "HOW TO ADJUST" in admin_sends[0]["text"]

    group_sends = [s for s in sends if str(s["chat_id"]) == str(GROUP_ID)]
    assert group_sends, "the claim card must reach the whale group"
    assert "THE BLACK PEARL WHALE CONTROL PANEL" in group_sends[0]["text"]
    assert "start=whale_setup" in str(group_sends[0]["reply_markup"])


def test_startup_onboard_delivers_the_member_dm(telegram):
    import asyncio

    report = asyncio.run(console.startup_onboard(post_card=False))
    assert report["admin"] is True
    assert report["kaidonno"] is True
    assert report["kaidonno_id"] == str(MEMBER_ID)
    assert report["card"] is False

    sends = telegram.payloads("sendMessage")
    member_sends = [s for s in sends if str(s["chat_id"]) == str(MEMBER_ID)]
    assert member_sends, "the member DM must receive the console"
    assert "KAIDONNO" in member_sends[0]["text"]


# --- message dispatch -----------------------------------------------------------


def test_start_deep_link_captures_and_delivers_the_console(telegram):
    import asyncio

    consumed = asyncio.run(
        console.handle_message(MEMBER_ID, MEMBER_HANDLE, MEMBER_ID, "/start whale_setup")
    )
    assert consumed is True
    assert _row(KAIDONNO_ACCOUNT_KEY).telegram_user_id == MEMBER_ID
    sends = telegram.payloads("sendMessage")
    assert sends
    assert "KAIDONNO" in sends[-1]["text"]


def test_message_router_handles_commands_and_declines_strangers(telegram):
    import asyncio

    async def run():
        consumed = await console.handle_message(ADMIN_ID, "admin", ADMIN_ID, "/showcase")
        stranger = await console.handle_message(999, "stranger", 999, "/wallet")
        chatter = await console.handle_message(ADMIN_ID, "admin", ADMIN_ID, "nice call")
        return consumed, stranger, chatter

    consumed, stranger, chatter = asyncio.run(run())
    assert consumed is True
    assert stranger is False
    assert chatter is False


def test_message_router_applies_plain_english_in_a_dm(telegram):
    import asyncio

    consumed = asyncio.run(
        console.handle_message(ADMIN_ID, "admin", ADMIN_ID, "turn my bot off")
    )
    assert consumed is True
    assert _row(ADMIN_ACCOUNT_KEY).bot_enabled is False
    sends = telegram.payloads("sendMessage")
    assert any("bot OFF" in s["text"] for s in sends)


def test_kraken_hourly_outside_wallet_toggle_persists_and_renders_once(telegram):
    store = get_wallet_config_store()
    cfg = store.get_or_create(KAIDONNO_ACCOUNT_KEY)
    assert cfg.kraken_hourly_outside_wallet is False

    toggled = store.toggle_kraken_hourly_outside_wallet(KAIDONNO_ACCOUNT_KEY)
    assert toggled.kraken_hourly_outside_wallet is True

    # Re-read from a fresh store bound to the same DB to prove persistence.
    assert _row(KAIDONNO_ACCOUNT_KEY).kraken_hourly_outside_wallet is True

    # Label updates in place + exactly ONE Kraken 1H-outside-wallet toggle renders
    # on the member console (the admin is the SOURCE, so it renders none).
    kb = console.console_keyboard(KAIDONNO_ACCOUNT_KEY)
    cb = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
    toggles = [d for d in cb if d.startswith(console.KRAKEN_CALLBACK_PREFIX)]
    assert len(toggles) == 1
    assert toggles[0] == "kraken:toggle_hourly_outside_wallet:KAIDONNO"
    labels = [b["text"] for row in kb["inline_keyboard"] for b in row]
    assert any("Kraken 1H Outside Wallet: 🟢 ON" in label for label in labels)
