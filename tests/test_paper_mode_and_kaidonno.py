"""Tests for Shark paper mode (papermode) + Kaidonno BOM-safe state decode."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def test_shark_paper_ledger_defaults_off_and_records_win_loss(tmp_path):
    from btc_edge.kings_picks.shark_paper_mode import PaperSignal, SharkPaperLedger

    ledger = SharkPaperLedger(db_path=tmp_path / "paper.sqlite", initial_bankroll=1000.0)
    # papermode defaults OFF (independent of shark_bot_enabled).
    assert ledger.is_paper_mode() is False
    assert ledger.toggle_paper_mode() is True
    assert ledger.toggle_paper_mode() is False

    # 70-90c trap band is blocked, exactly like live.
    assert ledger.record_signal_read(PaperSignal("t1", "KXBTC15M-X", "YES", 78, 0.1, 5)) is None

    # Valid open -> WIN settlement.
    assert ledger.record_signal_read(PaperSignal("t2", "KXBTC15M-X", "YES", 45, 0.1, 10)) is not None
    assert ledger.settle_trade("t2", True) is not None
    st = ledger.summary()
    assert st["wins"] == 1 and st["losses"] == 0
    assert st["net_pnl_usd"] == 5.5  # 10*$1 - 10*$0.45

    # Low-spam digest: one flush returns it, a second flush is empty.
    d = ledger.pop_digest()
    assert d is not None and "1W-0L" in d
    assert ledger.pop_digest() is None

    # LOSS settlement.
    assert ledger.record_signal_read(PaperSignal("t3", "KXETH15M-X", "NO", 50, 0.05, 2)) is not None
    assert ledger.settle_trade("t3", False) is not None
    assert ledger.summary()["losses"] == 1


def test_papermode_toggle_via_shark_controls(tmp_path, monkeypatch):
    from btc_edge.kings_picks import shark_controls as sc
    from btc_edge.kings_picks import shark_paper_mode as spm
    from btc_edge.kings_picks.wallet_store import WalletConfigStore

    store = WalletConfigStore(str(tmp_path / "wc.db"))
    store.get_or_create("ACCOUNT_A", defaults={"shark_bot_enabled": 1})

    ledger = spm.SharkPaperLedger(db_path=tmp_path / "paper.sqlite")
    monkeypatch.setattr(spm, "get_shark_paper_ledger", lambda *a, **k: ledger)

    assert ledger.is_paper_mode() is False
    sc.handle_shark_action(store, "ACCOUNT_A", "papermode")
    assert ledger.is_paper_mode() is True
    sc.handle_shark_action(store, "ACCOUNT_A", "papermode")
    assert ledger.is_paper_mode() is False

    # The main keyboard exposes the paper-mode toggle + stats buttons.
    kb = sc.build_main_keyboard(store.get("ACCOUNT_A"))
    labels = [b["text"] for row in kb["inline_keyboard"] for b in row]
    assert any("Paper Mode" in t for t in labels)
    assert any("Paper Stats" in t for t in labels)
    # callback_data stays under Telegram's 64-byte limit.
    for row in kb["inline_keyboard"]:
        for b in row:
            assert len(b["callback_data"].encode("utf-8")) < 64

    # paper_summary_text renders the WIN/LOSS panel.
    assert "Record:" in sc.paper_summary_text()

    store.close()


def test_kaidonno_state_decodes_utf8_bom(tmp_path):
    from btc_edge.kings_picks.kaidonno_state import KaidonnoStateStore

    p = tmp_path / "kaidonno_state.json"
    payload = {
        "enabled": True,
        "normal_alloc_pct": 0.5,
        "experimental_alloc_pct": 0.25,
        "brain_lane_enabled": False,
        "max_bet_usd": 250.0,
        "chat_id": None,
        "user_id": 8276577597,
    }
    p.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8"))

    store = KaidonnoStateStore(p)
    state = store.get()
    assert state.user_id == 8276577597
    assert state.chat_id is None


def test_papermode_is_independent_of_shark_bot_enabled(tmp_path):
    """papermode must not force Shark into paper when shark_bot_enabled is ON."""
    from btc_edge.kings_picks.shark_paper_mode import SharkPaperLedger
    from btc_edge.kings_picks.wallet_store import WalletConfigStore

    ledger = SharkPaperLedger(db_path=tmp_path / "paper.sqlite")
    store = WalletConfigStore(str(tmp_path / "wc.db"))
    cfg = store.get_or_create("ACCOUNT_A", defaults={"shark_bot_enabled": 1})

    # Shark bot ON + papermode OFF -> independent flags.
    assert cfg.shark_bot_enabled is True
    assert ledger.is_paper_mode() is False
    store.close()


def test_paper_fee_models_and_roi(tmp_path):
    """$0 maker, parabolic taker, and linear maker fee simulation all land correctly."""
    from btc_edge.kings_picks.shark_paper_mode import PaperSignal, SharkPaperLedger

    # $0 post-only maker fee (default).
    l0 = SharkPaperLedger(db_path=tmp_path / "maker.sqlite", initial_bankroll=1000.0)
    assert l0.record_signal_read(PaperSignal("a", "M", "YES", 40, 0.1, 10)) is not None
    with l0._connect() as c:
        fee = float(c.execute("SELECT fee_sim_usd FROM paper_trades WHERE trade_id='a'").fetchone()[0])
    assert fee == 0.0
    l0.settle_trade("a", True)
    # payout $10 - cost $4 - fee $0 = +$6.00
    assert l0.summary()["net_pnl_usd"] == 6.0
    assert l0.summary()["roi_pct"] == 0.6  # 6 / 1000 * 100

    # Parabolic taker fee: 0.07 * C * P * (1-P) = 0.07 * 10 * 0.4 * 0.6 = 0.168.
    lp = SharkPaperLedger(db_path=tmp_path / "taker.sqlite", initial_bankroll=1000.0)
    lp.record_signal_read(PaperSignal("b", "M", "YES", 40, 0.1, 10), taker_fee_rate=0.07)
    with lp._connect() as c:
        fee = float(c.execute("SELECT fee_sim_usd FROM paper_trades WHERE trade_id='b'").fetchone()[0])
    assert abs(fee - 0.168) < 1e-6
    lp.settle_trade("b", True)
    # payout $10 - cost $4 - fee $0.168 = +$5.832 (summary rounds to $5.83).
    assert abs(lp.summary()["net_pnl_usd"] - 5.83) < 1e-6

    # Linear maker fee: cost * rate = 4 * 0.05 = 0.20.
    lm = SharkPaperLedger(db_path=tmp_path / "linear.sqlite", initial_bankroll=1000.0)
    lm.record_signal_read(PaperSignal("c", "M", "YES", 40, 0.1, 10), maker_fee_rate=0.05)
    with lm._connect() as c:
        fee = float(c.execute("SELECT fee_sim_usd FROM paper_trades WHERE trade_id='c'").fetchone()[0])
    assert abs(fee - 0.20) < 1e-6


def test_paper_locked_reserve_floor(tmp_path):
    """A configurable locked_reserve_pct enforces the cash-reserve floor."""
    from btc_edge.kings_picks.shark_paper_mode import PaperSignal, SharkPaperLedger

    ledger = SharkPaperLedger(
        db_path=tmp_path / "reserve.sqlite", initial_bankroll=100.0, locked_reserve_pct=0.90
    )
    assert ledger.locked_reserve_pct == 0.90
    # $50 debit would leave $50 < $90 floor -> blocked.
    assert ledger.record_signal_read(PaperSignal("r1", "M", "YES", 50, 0.1, 100)) is None
    # $1 debit leaves $99 >= $90 floor -> allowed.
    assert ledger.record_signal_read(PaperSignal("r2", "M", "YES", 5, 0.1, 20)) is not None

    st = ledger.summary()
    assert "roi_pct" in st and "locked_reserve_pct" in st and "deployed_usd" in st
    assert st["locked_reserve_pct"] == 0.90
    assert st["reserve_floor_usd"] == 90.0
    assert st["deployed_usd"] == 1.0  # 5c x 20 contracts


def test_paper_win_loss_cash_and_fee_math(tmp_path):
    """Exact WIN and LOSS payout/fee/pnl/cash accounting."""
    from btc_edge.kings_picks.shark_paper_mode import PaperSignal, SharkPaperLedger

    ledger = SharkPaperLedger(db_path=tmp_path / "math.sqlite", initial_bankroll=1000.0)

    # WIN: 45c x 10 = $4.50 cost, $0 maker fee. payout $10, pnl +$5.50.
    ledger.record_signal_read(PaperSignal("w", "M", "YES", 45, 0.1, 10))
    with ledger._connect() as c:
        row = c.execute("SELECT cost_usd, fee_sim_usd FROM paper_trades WHERE trade_id='w'").fetchone()
    assert abs(float(row["cost_usd"]) - 4.5) < 1e-9
    assert abs(float(row["fee_sim_usd"]) - 0.0) < 1e-9
    ledger.settle_trade("w", True)
    with ledger._connect() as c:
        row = c.execute("SELECT payout_usd, pnl_usd FROM paper_trades WHERE trade_id='w'").fetchone()
    assert abs(float(row["payout_usd"]) - 10.0) < 1e-9  # $1.00 * 10 contracts
    assert abs(float(row["pnl_usd"]) - 5.5) < 1e-9  # payout - cost - fee

    # LOSS: 50c x 2 = $1.00 cost, $0 fee. payout $0, pnl -$1.00.
    ledger.record_signal_read(PaperSignal("l", "M", "NO", 50, 0.05, 2))
    with ledger._connect() as c:
        row = c.execute("SELECT cost_usd, fee_sim_usd FROM paper_trades WHERE trade_id='l'").fetchone()
    assert abs(float(row["cost_usd"]) - 1.0) < 1e-9
    ledger.settle_trade("l", False)
    with ledger._connect() as c:
        row = c.execute("SELECT payout_usd, pnl_usd FROM paper_trades WHERE trade_id='l'").fetchone()
    assert abs(float(row["payout_usd"]) - 0.0) < 1e-9  # $0.00 payout on LOSS
    assert abs(float(row["pnl_usd"]) - (-1.0)) < 1e-9  # -cost - fee

    # Cash: 1000 - 4.5 (win debit) + 10 (win payout) - 1.0 (loss debit) = 1004.5.
    assert abs(ledger.get_cash_usd() - 1004.5) < 1e-9
    # Net PnL: +5.5 (win) - 1.0 (loss) = +4.5.
    assert abs(ledger.summary()["net_pnl_usd"] - 4.5) < 1e-9


def test_paper_flush_and_stats_actions_are_safe(tmp_path, monkeypatch):
    """paper_stats renders, paper_flush is a no-op on the ledger (flush = pop_digest)."""
    from btc_edge.kings_picks import shark_controls as sc
    from btc_edge.kings_picks import shark_paper_mode as spm
    from btc_edge.kings_picks.wallet_store import WalletConfigStore

    store = WalletConfigStore(str(tmp_path / "wc.db"))
    store.get_or_create("ACCOUNT_A")

    ledger = spm.SharkPaperLedger(db_path=tmp_path / "paper.sqlite")
    monkeypatch.setattr(spm, "get_shark_paper_ledger", lambda *a, **k: ledger)

    # Record a WIN so there is a digest line to flush.
    ledger.record_signal_read(spm.PaperSignal("t", "M", "YES", 45, 0.1, 10))
    ledger.settle_trade("t", True)

    # paper_stats + paper_flush mutate nothing and return the wallet config.
    cfg = sc.handle_shark_action(store, "ACCOUNT_A", "paper_stats")
    assert cfg is not None
    cfg = sc.handle_shark_action(store, "ACCOUNT_A", "paper_flush")
    assert cfg is not None

    # paper_flush must NOT flush the ledger (the callback pops the digest itself).
    assert ledger.pop_digest() is not None  # still present until pop_digest()
    assert ledger.pop_digest() is None  # now drained

    # paper_summary_text renders the stats panel with the WIN record.
    text = sc.paper_summary_text()
    assert "Record:" in text and "1W-0L" in text

    store.close()


def test_edit_message_not_modified_is_safe(monkeypatch):
    """edit_message_text tolerates 'message is not modified' + empty text."""
    import asyncio

    import httpx

    from btc_edge.kings_picks import personal_dm_console as console

    # Empty text -> None before any API call.
    assert asyncio.run(console.edit_message_text(1, 2, "")) is None

    class _FakeResponse:
        status_code = 400

        def json(self):
            return {"ok": False, "description": "Bad Request: message is not modified"}

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None):
            return _FakeResponse()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    # "message is not modified" -> returns None (not an exception), token present.
    result = asyncio.run(console.edit_message_text(1, 2, "same text", token="test:token"))
    assert result is None


