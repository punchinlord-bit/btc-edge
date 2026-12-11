"""Wave 2 regressions: P1-5 orphan claim rows + P1-6 signal/conviction hygiene.

Every test runs the REAL ``WhaleAlphaLogger`` against a temp SQLite file and the
REAL ``DiscordKingsListener._dedup_handle`` ingest path (claim -> parse -> log).
The listener runs in SHADOW mode (inactive flag, no executor) so no order path is
touched; only the audit writes are under test.
"""
from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import pytest

import btc_edge.brain.auto_tuner as auto_tuner
from btc_edge.kings_picks.audit import WhaleAlphaLogger
from btc_edge.kings_picks.conviction import parse_conviction
from btc_edge.kings_picks.discord_listener import DiscordKingsListener
from btc_edge.kings_picks.signal_parser import parse_kings_signal
from btc_edge.kings_picks.state import KingsPicksConfig, set_kings_config

# Real KingTrades Knight+ format (audit row 5960, conviction relabelled SILVER).
KNIGHT_CALL_SILVER = (
    "@Knight\n Down, 15-minute market: closes 1:15am EST, Conviction: SILVER, "
    "Open on Kalshi,+$333-428,Potential profit on $1,000 at the King's 70-75¢ "
    "entry, before feesTap  once you're in!,\nEntry: 70-75¢\nCloses: in 7 minutes\n"
    "Filled: 6:08 AM\nMarket: KXBTC15M-26DEC11"
)
# Real false-positive chat (audit row 4746) — must never become a BTC YES call.
CHAT_SOL_GOLD = "yea i already tail that guy have been for months he plays SOL/GOLD good"


class _Inactive:
    active = False


class _Grader:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def record(self, signal: Any, ticker: str, **kw: Any) -> None:
        self.rows.append({"ticker": ticker, **kw})

    def close(self) -> None:
        return None


def _listener(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[DiscordKingsListener, Path]:
    monkeypatch.chdir(tmp_path)
    cfg = KingsPicksConfig(path=tmp_path / "kings_picks_config.json")
    cfg.data["active"] = False
    cfg.data["sound_enabled"] = False
    set_kings_config(cfg)
    db = tmp_path / "kings_picks_audit.db"

    async def _send(*_a: Any, **_k: Any) -> None:
        return None

    listener = DiscordKingsListener(
        cfg,
        executor=None,
        logger=WhaleAlphaLogger(db),
        grader=_Grader(),
        send_telegram=_send,
        kalshi_client=None,
        get_spot=lambda: 95000.0,
        active_flag=_Inactive(),
        port=0,
        listener_start_epoch=0.0,
        last_seen_path=tmp_path / "last_seen.json",
    )

    async def _no_ticker(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(listener, "_resolve_ticker", _no_ticker)
    return listener, db


def _rows(db: Path) -> list[dict[str, Any]]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM kings_signals ORDER BY id")]
    finally:
        conn.close()


# --- P1-5: claim + real entry => ONE populated row, zero orphan claims --------


def test_claim_then_entry_fills_single_row_and_blocks_duplicate(tmp_path, monkeypatch):
    listener, db = _listener(tmp_path, monkeypatch)
    msg = {"id": "1448000000000000001", "content": KNIGHT_CALL_SILVER}

    asyncio.run(listener._dedup_handle(msg))
    rows = _rows(db)
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["discord_message_id"] == msg["id"]
    assert row["outcome"] == "shadow"  # filled in place — NOT left as 'claimed'
    assert row["side"] == "no" and row["asset"] == "BTC"
    assert row["conviction"] == "SILVER"
    assert not [r for r in rows if r["outcome"] == "claimed"]
    assert not [r for r in rows if r["discord_message_id"] is None]

    # Duplicate delivery (same process AND a fresh process) is still blocked.
    asyncio.run(listener._dedup_handle(dict(msg)))
    fresh, _ = _listener(tmp_path, monkeypatch)
    assert fresh._mark_seen(msg["id"]) is False
    assert len(_rows(db)) == 1


def test_unparseable_chat_updates_claim_row_without_btc_yes_default(tmp_path, monkeypatch):
    listener, db = _listener(tmp_path, monkeypatch)
    msg = {"id": "1448000000000000002", "content": CHAT_SOL_GOLD}

    asyncio.run(listener._dedup_handle(msg))
    rows = _rows(db)
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["outcome"] == "unparseable"
    assert row["error"] == "unparseable"
    assert row["side"] == "" and row["asset"] == "" and row["contract_type"] == ""
    assert row["conviction"] is None
    assert row["discord_message_id"] == msg["id"]
    # Replay of the unparseable message is still refused.
    asyncio.run(listener._dedup_handle(dict(msg)))
    assert len(_rows(db)) == 1


# --- P1-6: conviction parsing -------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "ETH/GOLD/SOL/BTC",
        "Trading gold 15m",
        CHAT_SOL_GOLD,
        "silver lining on this dip",
        "platinum card holders only",
    ],
)
def test_bare_tier_words_are_not_conviction(text):
    assert parse_conviction(text) is None


@pytest.mark.parametrize(
    "text, expected",
    [
        ("@Knight\n Down, 15-minute market: closes 1:15am EST, Conviction: SILVER", "SILVER"),
        (KNIGHT_CALL_SILVER, "SILVER"),
        ("**Gold** conviction", "GOLD"),
        ("Conviction = platinum", "PLATINUM"),
        ("🥇 Gold", "GOLD"),
        ("💎 Platinum", "PLATINUM"),
        ("🥉Bronze", "BRONZE"),
        ("GOLD", "GOLD"),  # structured column / embed field value
        (" silver ", "SILVER"),
        ("⚔️ Silver Cutlass", "SILVER"),
        ("💰 Captain's Gold — Strong Edge", "GOLD"),
    ],
)
def test_explicit_conviction_framings_still_match(text, expected):
    assert parse_conviction(text) == expected


def test_real_audit_formats_parse():
    """Rows 5956/5958/5960 (verified read-only in the live audit DB)."""
    def _knight(head: str, tier: str, band: str, market: str) -> str:
        return (
            f"@Knight\n {head}, Conviction: {tier}, Open on Kalshi,+$250-333,"
            f"Potential profit on $1,000 at the King's {band}¢ entry, before fees"
            f"Tap  once you're in!,\nEntry: {band}¢\nCloses: in 12 minutes\n"
            f"Filled: 4:48 AM\nMarket: {market}"
        )

    rows = {
        5956: (_knight("No · $46,800, Hourly market: closes 12am EST", "SILVER",
                       "80-85", "KXBTCD-26DEC"), "SILVER"),
        5958: (_knight("Up, 15-minute market: closes 12:15am EST", "SILVER",
                       "75-80", "KXBTC15M-26DEC11"), "SILVER"),
        5960: (_knight("Down, 15-minute market: closes 1:15am EST", "BRONZE",
                       "70-75", "KXBTC15M-26DEC11"), "BRONZE"),
    }
    for _rid, (text, tier) in rows.items():
        assert parse_conviction(text) == tier
        sig = parse_kings_signal(text)
        assert sig is not None and sig.conviction == tier


def test_unparseable_chat_never_parses_as_signal():
    assert parse_kings_signal(CHAT_SOL_GOLD) is None


# --- P1-6: auto_tuner only consumes directional entry rows --------------------


def test_auto_tuner_sql_excludes_non_entry_rows(tmp_path):
    db = tmp_path / "kings_picks_audit.db"
    WhaleAlphaLogger(db).close()  # real schema
    conn = sqlite3.connect(db)
    rows = [
        # (side, outcome, error)
        ("yes", "executed", None),        # kept
        ("no", "unfilled", None),         # kept
        ("UP", "held", None),             # kept (UP/DOWN accepted)
        ("yes", None, None),              # kept (legacy NULL outcome)
        ("", "claimed", None),
        ("", "unparseable", "unparseable"),
        ("yes", "skipped", "unparseable"),  # legacy defaulted BTC/15m/YES row
        ("yes", "exit", None),
        ("no", "shadow", "watch_only"),
        ("", "skipped", None),            # no side
    ]
    for i, (side, outcome, error) in enumerate(rows):
        conn.execute(
            "INSERT INTO kings_signals (ts, source, asset, contract_type, side, raw_text,"
            " outcome, error) VALUES (?, 'discord', 'BTC', '15m', ?, 'x', ?, ?)",
            (1_700_000_000 + i, side, outcome, error),
        )
    conn.commit()
    got = conn.execute(auto_tuner.KINGS_ENTRY_SIGNALS_SQL).fetchall()
    conn.close()
    assert len(got) == 4
    assert sorted(str(r[3]).lower() for r in got) == ["no", "up", "yes", "yes"]
