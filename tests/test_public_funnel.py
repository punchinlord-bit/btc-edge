"""Tests for the public acquisition + @piratebtcbot onboarding funnel."""

from __future__ import annotations

import asyncio
import sqlite3

from btc_edge.kings_picks import public_funnel as pf


def _seed_squid_db(path: str) -> None:
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE squid_trades ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT, side TEXT, "
        "action TEXT DEFAULT 'buy', real_qty INTEGER DEFAULT 0, entry_cents INTEGER, "
        "theo_tier TEXT DEFAULT '1U', theo_wager REAL DEFAULT 0, "
        "theo_contracts INTEGER DEFAULT 0, status TEXT DEFAULT 'OPEN', "
        "exit_cents INTEGER, theo_pnl REAL, tg_chat_id TEXT DEFAULT '', "
        "tg_thread_id TEXT DEFAULT '', tg_message_id TEXT DEFAULT '', "
        "opened_at REAL, closed_at REAL)"
    )
    # Kraken stores theo_pnl in DECIMAL DOLLARS (not cents).
    rows = [
        ("KXBTC15M-26DEC050730-30", "no", "SETTLED", 12.50, 1000.0),
        ("KXBTC15M-26DEC050715-15", "no", "SETTLED", 8.40, 1100.0),
        ("KXBTC15M-26DEC050700-00", "yes", "SETTLED", -8.40, 1200.0),
    ]
    for ticker, side, status, pnl, closed in rows:
        con.execute(
            "INSERT INTO squid_trades (ticker, side, status, theo_pnl, closed_at) "
            "VALUES (?,?,?,?,?)", (ticker, side, status, pnl, closed),
        )
    con.commit()
    con.close()


def _snap() -> dict:
    return {
        "wins": 2, "losses": 1, "total_settled": 3, "win_rate": "66.7%",
        "net_pnl": 12.50, "formatted_net_pnl": "+$12.50", "last_synced_utc": "2026-12-05 12:00:00Z",
    }


# --- 1. PnL scaling ---------------------------------------------------------

def test_public_performance_snapshot_pnl_scaling(tmp_path):
    db = str(tmp_path / "squid_trades.db")
    _seed_squid_db(db)
    snap = pf.get_public_performance_snapshot(db_path=db)

    assert snap["wins"] == 2
    assert snap["losses"] == 1
    assert snap["total_settled"] == 3
    assert snap["win_rate"] == "66.7%"
    assert snap["net_pnl"] == 12.50
    # CRITICAL: dollars stay dollars (no 100x mismatch).
    assert snap["formatted_net_pnl"] == "+$12.50"


def test_public_performance_snapshot_empty_db_returns_zeroed(tmp_path):
    snap = pf.get_public_performance_snapshot(db_path=str(tmp_path / "nope.db"))
    assert snap["wins"] == 0
    assert snap["losses"] == 0
    assert snap["win_rate"] == "0.0%"
    assert snap["formatted_net_pnl"] == "$0.00"


# --- 2. Formatters ----------------------------------------------------------

def test_format_public_promo_and_piratebtcbot_onboarding():
    snap = _snap()
    promo = pf.format_public_promo(snap)
    onboard = pf.format_piratebtcbot_onboarding(snap)

    # Common to both: live record + scaled PnL + deep link + handle.
    for text in (promo, onboard):
        assert "2W - 1L" in text
        assert "+$12.50" in text
        assert "piratebtcbot" in text
        assert "Kalshi" in text

    # Promo lists the full suite abilities + copy-bot percentages.
    assert "Shark" in promo
    assert "Kraken" in promo
    assert "Quartermaster" in promo
    assert "5% / 10% / 25% / 50%" in promo

    # Onboarding lists the tier pricing (from tenants: $50 / $100 / $250).
    assert "$50" in onboard
    assert "$100" in onboard
    assert "$250" in onboard

    # Deep link present in both.
    assert pf.PIRATEBTCBOT_START_LINK in promo
    assert pf.PIRATEBTCBOT_START_LINK in onboard


def test_format_new_member_welcome_escapes_html():
    text = pf.format_new_member_welcome(_snap(), "<b>Bob</b> & Co")
    # The raw angle brackets must be escaped, not parsed as tags.
    assert "&lt;b&gt;Bob&lt;/b&gt;" in text
    assert "&amp; Co" in text
    assert "2W - 1L" in text


# --- 3. Join welcome handler ------------------------------------------------

class _User:
    def __init__(self, is_bot=False, status="", first_name="", username="", id=12345):
        self.is_bot = is_bot
        self.status = status
        self.first_name = first_name
        self.username = username
        self.id = id


def test_new_member_welcome_handler():
    sends: list = []

    async def send(chat_id, text, parse_mode=None, reply_markup=None):
        sends.append((chat_id, text, reply_markup))

    handler = pf.build_new_member_welcome_handler(send, snapshot_fn=_snap)

    # Genuine human join -> welcome + button, delivered to the member's DM id
    # (NOT the group chat_id).
    ok = asyncio.run(handler([_User(first_name="Alice", id=555)], "-1001"))
    assert ok is True
    assert len(sends) == 1
    assert sends[0][0] == "555"  # personal DM, not the group
    assert sends[0][1] and "Alice" in sends[0][1]
    assert sends[0][2]["inline_keyboard"][0][0]["url"] == pf.PIRATEBTCBOT_START_LINK

    sends.clear()
    # Bot join -> ignored.
    ok = asyncio.run(handler([_User(is_bot=True, first_name="Bot")], "-1001"))
    assert ok is False
    assert sends == []

    # Admin promotion -> ignored.
    ok = asyncio.run(handler([_User(status="administrator", first_name="Mod")], "-1001"))
    assert ok is False
    assert sends == []


# --- 4. @piratebtcbot commands ----------------------------------------------

def test_piratebtcbot_commands():
    async def send(chat_id, text, parse_mode=None):
        assert text  # never empty

    async def run():
        await pf.handle_start_command("111", send=send, snapshot_fn=_snap)
        await pf.handle_plans_command("111", send=send)
        await pf.handle_stats_command("111", send=send, snapshot_fn=_snap)
        await pf.handle_support_command("111", send=send)

    asyncio.run(run())


def test_piratebtcbot_commands_empty_db(tmp_path):
    # Empty/locked DB must not crash the handlers (zeroed snapshot).
    def empty_snapshot():
        return pf.get_public_performance_snapshot(db_path=str(tmp_path / "missing.db"))

    captured: list[str] = []

    async def send(chat_id, text, parse_mode=None):
        captured.append(text)

    async def run():
        await pf.handle_start_command("111", send=send, snapshot_fn=empty_snapshot)
        await pf.handle_stats_command("111", send=send, snapshot_fn=empty_snapshot)

    asyncio.run(run())
    assert len(captured) == 2
    assert "0W - 0L" in captured[0]
    assert "$0.00" in captured[1]


# --- run_piratebtcbot.py poller routing + single-instance lock ----------------

import importlib.util  # noqa: E402


def _load_pirate():
    spec = importlib.util.spec_from_file_location(
        "run_piratebtcbot", "scripts/run_piratebtcbot.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _empty_snap():
    return {
        "wins": 0, "losses": 0, "win_rate": "0.0%",
        "formatted_net_pnl": "$0.00", "last_synced_utc": "",
    }


def test_piratebtcbot_route_commands():
    mod = _load_pirate()
    sent: list = []

    async def send(chat_id, text, parse_mode=None, reply_markup=None):
        sent.append(text)

    async def run():
        await mod.route_command("/start", "111", send=send, snapshot_fn=_empty_snap)
        await mod.route_command("/plans", "111", send=send)
        await mod.route_command("/stats", "111", send=send, snapshot_fn=_empty_snap)
        await mod.route_command("/support", "111", send=send)

    asyncio.run(run())
    assert len(sent) == 4


def test_dispatch_update_message_command():
    mod = _load_pirate()
    sent: list = []

    async def send(chat_id, text, parse_mode=None, reply_markup=None):
        sent.append(text)

    upd = {"message": {"chat": {"id": 111}, "text": "/plans"}}
    asyncio.run(mod.dispatch_update(upd, send=send, snapshot_fn=_empty_snap))
    assert len(sent) == 1
    # /plans now renders the clickable membership tier card (so a prospect can tap
    # "lifetime" / "30-day"), not the old text-only plans card.
    assert "MEMBERSHIP" in sent[0]


def test_dispatch_update_chat_member_join():
    mod = _load_pirate()
    sent: list = []

    async def send(chat_id, text, parse_mode=None, reply_markup=None):
        sent.append(text)

    async def run():
        # Genuine join: left -> member (human).
        await mod.dispatch_update(
            {"chat_member": {
                "chat": {"id": -1001},
                "new_chat_member": {"status": "member", "user": {"id": 9, "first_name": "Bob", "is_bot": False}},
                "old_chat_member": {"status": "left", "user": {"id": 9, "first_name": "Bob", "is_bot": False}},
            }},
            send=send, snapshot_fn=_empty_snap,
        )
        # Admin promotion: member -> administrator (ignored).
        await mod.dispatch_update(
            {"chat_member": {
                "chat": {"id": -1001},
                "new_chat_member": {"status": "administrator", "user": {"id": 10, "first_name": "Mod", "is_bot": False}},
                "old_chat_member": {"status": "member", "user": {"id": 10, "first_name": "Mod", "is_bot": False}},
            }},
            send=send, snapshot_fn=_empty_snap,
        )

    asyncio.run(run())
    assert len(sent) == 1
    assert "Bob" in sent[0]


def test_acquire_pid_lock(tmp_path):
    import os

    mod = _load_pirate()
    pid_file = str(tmp_path / "pirate.pid")
    my_pid = os.getpid()  # a live PID

    assert mod.acquire_pid_lock(pid_file, pid=my_pid) is True
    assert mod.acquire_pid_lock(pid_file, pid=my_pid) is False  # already locked
    mod.release_pid_lock(pid_file)
    assert mod.acquire_pid_lock(pid_file, pid=my_pid) is True
    mod.release_pid_lock(pid_file)

