"""Wave 2 (P1-6 part B): the Whale-Shark whale provider ignores non-entry rows.

Real SQLite files are built with the production schema (and two legacy schemas)
and read through the REAL read-only ``live_whale_provider``.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from btc_edge.lanes.whale_shark.window_source import (
    is_whale_entry_row,
    live_whale_provider,
    read_kings_signals,
    window_open_ts,
)

_NOW = 1_765_000_800.0 + 600.0  # 10 min into a 15m window: every row below is inside it
_WID = window_open_ts(_NOW)

_FULL_DDL = """CREATE TABLE kings_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, source TEXT NOT NULL,
    asset TEXT NOT NULL, contract_type TEXT NOT NULL, side TEXT NOT NULL,
    strike_price REAL, max_entry_price REAL, raw_text TEXT NOT NULL, outcome TEXT,
    order_id TEXT, filled INTEGER DEFAULT 0, error TEXT,
    call_tier TEXT NOT NULL DEFAULT 'STANDARD', discord_message_id TEXT,
    conviction TEXT
)"""
# Oldest schema: no outcome/error/conviction columns at all.
_BARE_DDL = """CREATE TABLE kings_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, source TEXT NOT NULL,
    asset TEXT NOT NULL, contract_type TEXT NOT NULL, side TEXT NOT NULL,
    raw_text TEXT NOT NULL
)"""

# (offset_s, source, asset, ctype, side, raw_text, outcome, error, conviction)
_ROWS = [
    (100, "discord", "BTC", "15m", "no", "@Knight Down Conviction: SILVER Entry: 70-75¢",
     "unfilled", None, None),  # REAL entry, NULL conviction -> raw_text SILVER
    (90, "bridge", "BTC", "15m", "", "", "claimed", None, None),
    (80, "discord", "", "", "", "he plays SOL/GOLD good", "unparseable", "unparseable", None),
    # Legacy unparseable row written with the BTC/15m/YES defaults.
    (70, "discord", "BTC", "15m", "yes", "he plays SOL/GOLD good", "skipped", "unparseable", None),
    (60, "discord", "BTC", "15m", "yes", "Closed, cash out", "exit", None, None),
    (50, "discord", "BTC", "15m", "yes", "Up Entry 60¢", "shadow", "watch_only", "GOLD"),
    (40, "discord", "BTC", "15m", "yes", "Up Entry 60¢ Conviction: GOLD", "executed", None, "GOLD"),
]


def _make_db(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.execute(_FULL_DDL)
    for off, src, asset, ctype, side, raw, outcome, error, conv in _ROWS:
        conn.execute(
            "INSERT INTO kings_signals (ts, source, asset, contract_type, side, raw_text,"
            " outcome, error, conviction) VALUES (?,?,?,?,?,?,?,?,?)",
            (_NOW - off, src, asset, ctype, side, raw, outcome, error, conv),
        )
    conn.commit()
    conn.close()
    return path


def _schema(path: Path) -> list[str]:
    conn = sqlite3.connect(path)
    try:
        return [r[1] for r in conn.execute("PRAGMA table_info(kings_signals)")]
    finally:
        conn.close()


def test_provider_keeps_only_entry_rows(tmp_path):
    db = _make_db(tmp_path / "audit.db")
    before = _schema(db)
    sigs = live_whale_provider("BTC", db_path=db)(_WID)
    got = sorted((s["ts"], s["side"], s["conviction"]) for s in sigs)
    assert got == [(_NOW - 100, "no", "SILVER"), (_NOW - 40, "yes", "GOLD")]
    assert _schema(db) == before  # strictly read-only


def test_sol_gold_chat_never_becomes_a_gold_yes_whale(tmp_path):
    db = _make_db(tmp_path / "audit.db")
    sigs = live_whale_provider("BTC", db_path=db)(_WID)
    assert not any(s["ts"] in (_NOW - 70, _NOW - 80) for s in sigs)


def test_bare_legacy_schema_reads_cleanly(tmp_path):
    db = tmp_path / "bare.db"
    conn = sqlite3.connect(db)
    conn.execute(_BARE_DDL)
    conn.execute(
        "INSERT INTO kings_signals (ts, source, asset, contract_type, side, raw_text)"
        " VALUES (?, 'discord', 'BTC', '15m', 'UP', 'BTC 15m UP Conviction: **Platinum**')",
        (_NOW - 10,),
    )
    conn.execute(
        "INSERT INTO kings_signals (ts, source, asset, contract_type, side, raw_text)"
        " VALUES (?, 'discord', 'BTC', '15m', 'UP', 'ETH/GOLD/SOL/BTC')",
        (_NOW - 20,),
    )
    conn.commit()
    conn.close()
    before = _schema(db)
    rows = read_kings_signals(db)
    assert rows is not None and "outcome" not in rows[0] and "error" not in rows[0]
    sigs = sorted(live_whale_provider("BTC", db_path=db)(_WID), key=lambda s: s["ts"])
    assert [s["conviction"] for s in sigs] == [None, "PLATINUM"]  # asset list != GOLD
    assert _schema(db) == before


@pytest.mark.parametrize(
    "row, expected",
    [
        ({"side": "yes", "outcome": "executed"}, True),
        ({"side": "DOWN", "outcome": None}, True),
        ({"side": "yes"}, True),  # legacy row without outcome/error keys
        ({"side": "", "outcome": "claimed"}, False),
        ({"side": "yes", "outcome": "CLAIMED"}, False),
        ({"side": "yes", "outcome": "unparseable"}, False),
        ({"side": "yes", "outcome": "skipped", "error": "unparseable"}, False),
        ({"side": "yes", "outcome": "exit"}, False),
        ({"side": "no", "outcome": "shadow"}, False),
        ({"side": None, "outcome": "executed"}, False),
    ],
)
def test_is_whale_entry_row(row, expected):
    assert is_whale_entry_row(row) is expected
