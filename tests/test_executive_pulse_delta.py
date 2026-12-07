"""Tests for the Executive Pulse delta-gating + real Whale-Shark/QM/Squid stats."""

from __future__ import annotations

import sqlite3

import pytest

from btc_edge.monitoring.autonomous_supervisor import (
    AutonomousSupervisor,
    build_pulse,
)


class _FakeLoop:
    def __init__(self, fills=0, rejects=None, pnl=0.0):
        self._live_fills = fills
        self._reject_reasons = rejects or {}
        self._total_pnl = pnl
        self._health_demoted = set()


class _FakeAlerter:
    def __init__(self):
        self.calls: list[str] = []

    async def send_dm(self, text, **kwargs):
        self.calls.append(text)
        return True


@pytest.mark.asyncio
async def test_delta_gating_skips_no_activity(tmp_path):
    sup = AutonomousSupervisor(
        loop=_FakeLoop(0, {"negative_fee_adjusted_ev": 5}),
        alerter=_FakeAlerter(),
        qm_db=str(tmp_path / "no_qm.db"),
        whale_db=str(tmp_path / "no_ws.db"),
        brain_db=str(tmp_path / "no_brain.db"),
        squid_db=str(tmp_path / "no_squid.db"),
    )
    # First pulse: no prior hash -> always sends.
    assert await sup.send_pulse() is True
    assert len(sup.alerter.calls) == 1
    # Second pulse: no activity change -> SKIPPED (no Telegram post).
    assert await sup.send_pulse() is False
    assert len(sup.alerter.calls) == 1  # unchanged


@pytest.mark.asyncio
async def test_delta_gating_sends_on_new_activity(tmp_path):
    loop = _FakeLoop(0, {})
    sup = AutonomousSupervisor(
        loop=loop,
        alerter=_FakeAlerter(),
        qm_db=str(tmp_path / "no_qm.db"),
        whale_db=str(tmp_path / "no_ws.db"),
        brain_db=str(tmp_path / "no_brain.db"),
        squid_db=str(tmp_path / "no_squid.db"),
    )
    await sup.send_pulse()
    assert len(sup.alerter.calls) == 1
    # New Shark fill -> activity changed -> sends again.
    loop._live_fills = 3
    assert await sup.send_pulse() is True
    assert len(sup.alerter.calls) == 2


def test_build_pulse_includes_kraken_and_whale():
    text = build_pulse(
        shark={"live_fills": 2, "pnl": 3.5, "reject_reasons": {},
               "shark_core_health": "healthy"},
        whale={"fills": 3, "win_rate": "67%", "pnl": -1.0},
        squid={"open": 2, "closed": 1, "theo_pnl": 45.0},
        brain={"windows": 13725, "last_settlement": "now", "regimes": "BTC:choppy"},
    )
    assert "KRAKEN" in text
    assert "WHALE-SHARK" in text
    assert "67%" in text
    assert "$+45.00" in text


def test_whale_shark_stats_reads_real_db(tmp_path):
    db = str(tmp_path / "ws.db")
    con = sqlite3.connect(db)
    con.execute("""CREATE TABLE whale_shark_fills (
        id INTEGER PRIMARY KEY, ts REAL, ticker TEXT, asset TEXT, venue TEXT,
        side TEXT, contracts INTEGER, entry_price_cents INTEGER, fee_cents INTEGER,
        is_paper INTEGER, edge_name TEXT, order_id TEXT, pnl_cents INTEGER,
        settlement_status TEXT)""")
    con.execute("INSERT INTO whale_shark_fills (ts,ticker,asset,venue,side,contracts,entry_price_cents,fee_cents,is_paper,edge_name,order_id,pnl_cents,settlement_status) VALUES (1,'T','BTC','kalshi','yes',2,67,4,1,'e','o',-134,'LOST')")
    con.execute("INSERT INTO whale_shark_fills (ts,ticker,asset,venue,side,contracts,entry_price_cents,fee_cents,is_paper,edge_name,order_id,pnl_cents,settlement_status) VALUES (2,'T','BTC','kalshi','yes',1,99,1,1,'e','o',1,'WON')")
    con.commit()
    con.close()

    sup = AutonomousSupervisor(whale_db=db)
    stats = sup.whale_shark_stats()
    assert stats["fills"] == 2
    assert stats["win_rate"] == "50%"
    assert stats["pnl"] == -1.33


def test_squid_stats_reads_real_db(tmp_path):
    db = str(tmp_path / "squid.db")
    con = sqlite3.connect(db)
    con.execute("""CREATE TABLE squid_trades (
        id INTEGER PRIMARY KEY, ticker TEXT, side TEXT, action TEXT, real_qty INTEGER,
        entry_cents INTEGER, theo_tier TEXT, theo_wager REAL, theo_contracts INTEGER,
        status TEXT, exit_cents INTEGER, theo_pnl REAL, tg_chat_id TEXT,
        tg_thread_id TEXT, tg_message_id TEXT, opened_at REAL, closed_at REAL)""")
    con.execute("INSERT INTO squid_trades (ticker,side,action,real_qty,entry_cents,theo_tier,theo_wager,theo_contracts,status,opened_at) VALUES ('T','yes','buy',1,50,'1U',150,300,'OPEN',0)")
    con.execute("INSERT INTO squid_trades (ticker,side,action,real_qty,entry_cents,theo_tier,theo_wager,theo_contracts,status,theo_pnl,closed_at) VALUES ('T2','yes','buy',1,50,'2U',300,600,'CLOSED',25.0,0)")
    con.commit()
    con.close()

    sup = AutonomousSupervisor(squid_db=db)
    stats = sup.squid_stats()
    assert stats["open"] == 1
    assert stats["closed"] == 1
    assert stats["theo_pnl"] == 25.0
