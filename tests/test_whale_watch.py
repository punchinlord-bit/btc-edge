"""Validation tests for the Whale Watch intelligence engine.

Covers: SQLite WAL initialization + schema, OSINT regex link extraction,
reputation / weight scoring, synthetic comment ingestion, and the arbiter
kill-switch (3 consecutive losses / negative net edge).
"""

from __future__ import annotations

import pytest

from whale_watch.arbiter_sync import (
    CONSECUTIVE_LOSS_QUARANTINE,
    NET_EDGE_WINDOW,
    WhaleArbiter,
    shadow_pnl,
    weighted_bias,
    whale_weight,
)
from whale_watch.database import (
    CommentRecord,
    SignalRecord,
    WhaleRecord,
    WhaleWatchDatabase,
    compute_reputation_score,
)
from whale_watch.link_resolver import (
    classify_direction,
    classify_membership_seller,
    match_high_conviction,
    normalize_side,
    resolve_links,
)

REQUIRED_TABLES = {"whales", "comments", "signals_feed"}


# ---------------------------------------------------------------------------
# Database initialization (WAL mode + schema)
# ---------------------------------------------------------------------------


def test_database_initializes_wal_and_schema(tmp_path) -> None:
    db = WhaleWatchDatabase(tmp_path / "whale_watch.db")
    try:
        assert db.journal_mode.upper() == "WAL"
        tables = set(db.table_names())
        assert REQUIRED_TABLES.issubset(tables)
        assert "whale_settlements" in tables
        assert "whale_quarantine" in tables
        assert "shadow_settlements" in tables
    finally:
        db.close()


def test_database_upsert_whale_roundtrip(tmp_path) -> None:
    db = WhaleWatchDatabase(tmp_path / "whale_watch.db")
    try:
        whale = WhaleRecord(
            user_id="u_1",
            username="whale_king",
            display_name="Whale King",
            net_pnl=45_200.0,
            win_rate=0.72,
            volume=1_234_000.0,
            bio="BTC VIP signals discord.gg/abc",
            external_links={"discord": ["abc"]},
            signal_channels={"channels": ["discord:abc"]},
            is_membership_seller=True,
            reputation_score=78.5,
        )
        db.upsert_whale(whale)
        got = db.get_whale("u_1")
        assert got is not None
        assert got.username == "whale_king"
        assert got.net_pnl == pytest.approx(45_200.0)
        assert got.is_membership_seller is True
        assert got.external_links == {"discord": ["abc"]}
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Synthetic comment ingestion
# ---------------------------------------------------------------------------


def test_synthetic_comment_ingestion(tmp_path) -> None:
    db = WhaleWatchDatabase(tmp_path / "whale_watch.db")
    try:
        ticker = "KXBTC15M-26NOV051500"
        comments = [
            CommentRecord(
                market_ticker=ticker,
                user_id="whale_king",
                contract_direction="YES",
                comment_text="BTC going up this window, above 95k!",
            ),
            CommentRecord(
                market_ticker=ticker,
                user_id="bear_guy",
                contract_direction="NO",
                comment_text="short this dump below 94k",
            ),
        ]
        written = sum(1 for c in comments if db.insert_comment(c))
        assert written == 2
        assert db.insert_comment(comments[0]) is False  # idempotent
        stored = db.list_comments(ticker)
        assert len(stored) == 2
        by_id = {c.user_id: c for c in stored}
        assert by_id["whale_king"].contract_direction == "YES"
        assert by_id["bear_guy"].contract_direction == "NO"
    finally:
        db.close()


def test_comment_auto_direction_and_id(tmp_path) -> None:
    db = WhaleWatchDatabase(tmp_path / "whale_watch.db")
    try:
        c = CommentRecord(market_ticker="KXBTC15M-X", user_id="u", comment_text="no signal here")
        assert c.contract_direction == "NONE"
        assert c.comment_id
        assert db.insert_comment(c) is True
    finally:
        db.close()

# ---------------------------------------------------------------------------
# Regex link extraction
# ---------------------------------------------------------------------------


def test_regex_link_extraction_discord_telegram_twitter() -> None:
    text = (
        "Join us at https://discord.gg/knightsbets and t.me/whale_alerts "
        "follow @cryptowhale on X: https://x.com/cryptowhale"
    )
    links = resolve_links(text)
    assert "knightsbets" in links.discord_invites
    assert "whale_alerts" in links.telegram
    assert "cryptowhale" in links.twitter
    assert "knightsbets" in links.matched_groups


def test_regex_link_extraction_storefronts() -> None:
    text = (
        "whop.com/vip-signals patreon.com/whalealpha "
        "whalesignals.substack.com linktr.ee/whalehub"
    )
    links = resolve_links(text)
    assert "vip-signals" in links.whop
    assert "whalealpha" in links.patreon
    assert "whalesignals" in links.substack
    assert "whalehub" in links.linktree
    assert links.is_membership_seller is True


def test_handle_only_telegram() -> None:
    links = resolve_links("ping @whale_king for access")
    assert "whale_king" in links.telegram


def test_high_conviction_and_seller_flags() -> None:
    text = "knightsbets VIP signals — premium membership via whop.com/knights"
    assert "knightsbets" in match_high_conviction(text)
    assert classify_membership_seller(text) is True
    assert classify_membership_seller("just a casual trader") is False


# ---------------------------------------------------------------------------
# Direction / side classification
# ---------------------------------------------------------------------------


def test_classify_direction() -> None:
    assert classify_direction("BTC going UP above 95k") == "YES"
    assert classify_direction("dump it, down below 94k") == "NO"
    assert classify_direction("nice weather today") == "NONE"
    assert classify_direction("") == "NONE"


def test_normalize_side() -> None:
    assert normalize_side("yes") == "YES"
    assert normalize_side("DOWN") == "NO"
    assert normalize_side("long") == "YES"
    assert normalize_side("bearish") == "NO"
    assert normalize_side("") == "NONE"


# ---------------------------------------------------------------------------
# Reputation + weight scoring
# ---------------------------------------------------------------------------


def test_reputation_score_scaling() -> None:
    high = compute_reputation_score(50_000.0, 0.75, 2_000_000.0, False)
    low = compute_reputation_score(500.0, 0.30, 1_000.0, False)
    assert high > low
    plain = compute_reputation_score(50_000.0, 0.75, 2_000_000.0, False)
    seller = compute_reputation_score(50_000.0, 0.75, 2_000_000.0, True)
    assert seller < plain
    assert 0.0 <= high <= 100.0


def test_whale_weight_sign_and_quarantine() -> None:
    pos = whale_weight(10_000.0, 80.0, False)
    neg = whale_weight(-5_000.0, 80.0, False)
    assert pos > 0.0
    assert neg < 0.0  # contrarian (negative) weight
    assert whale_weight(10_000.0, 80.0, True) == 0.0  # quarantined -> 0
    assert whale_weight(0.0, 80.0, False) == 0.0


def test_weighted_bias_aggregation() -> None:
    whales = [
        WhaleRecord(user_id="w1", net_pnl=50_000.0, reputation_score=90.0),
        WhaleRecord(user_id="w2", net_pnl=20_000.0, reputation_score=70.0),
    ]
    signals = [
        SignalRecord(user_id="w1", market_ticker="T", side="YES", confidence=0.9),
        SignalRecord(user_id="w2", market_ticker="T", side="NO", confidence=0.8),
    ]
    result = weighted_bias(whales, signals)
    assert result.yes_weight > 0.0
    assert result.no_weight > 0.0
    assert result.net_score > 0.0  # w1 is larger -> net leans YES
    assert result.yes_whales == ["w1"]
    assert result.no_whales == ["w2"]

# ---------------------------------------------------------------------------
# Arbiter kill-switch + shadow PnL
# ---------------------------------------------------------------------------


def _seed_whale_and_signal(db: WhaleWatchDatabase, user_id: str, ticker: str) -> None:
    db.upsert_whale(
        WhaleRecord(
            user_id=user_id,
            username=user_id,
            net_pnl=30_000.0,
            win_rate=0.6,
            reputation_score=75.0,
        )
    )
    db.insert_signal(
        SignalRecord(user_id=user_id, market_ticker=ticker, side="YES", confidence=0.8)
    )


def test_killswitch_three_consecutive_losses(tmp_path) -> None:
    db = WhaleWatchDatabase(tmp_path / "whale_watch.db")
    try:
        ticker = "KXBTC15M-A"
        _seed_whale_and_signal(db, "w1", ticker)
        arbiter = WhaleArbiter(db, mode="ACTIVE")

        bias = arbiter.get_active_whale_bias(ticker)
        assert bias.yes_weight > 0.0

        for _ in range(CONSECUTIVE_LOSS_QUARANTINE):
            status = arbiter.record_settlement("w1", ticker, won=False, pnl=-1.0)
        assert status["quarantined"] is True
        assert "consecutive" in status["reason"]

        bias = arbiter.get_active_whale_bias(ticker)
        assert bias.yes_weight == 0.0
        assert "w1" in db.quarantined_user_ids()
    finally:
        db.close()


def test_killswitch_negative_net_edge(tmp_path) -> None:
    db = WhaleWatchDatabase(tmp_path / "whale_watch.db")
    try:
        ticker = "KXBTC15M-B"
        _seed_whale_and_signal(db, "w2", ticker)
        arbiter = WhaleArbiter(db, mode="ACTIVE")

        for i in range(NET_EDGE_WINDOW):
            won = i % 2 == 0
            arbiter.record_settlement("w2", ticker, won=won, pnl=2.0 if won else -5.0)

        q = db.get_quarantine("w2")
        assert q is not None
        assert q["quarantined"] is True
        assert "negative net edge" in q["reason"]
    finally:
        db.close()


def test_arbiter_off_mode_is_neutral(tmp_path) -> None:
    db = WhaleWatchDatabase(tmp_path / "whale_watch.db")
    try:
        ticker = "KXBTC15M-C"
        _seed_whale_and_signal(db, "w3", ticker)
        arbiter = WhaleArbiter(db, mode="OFF")
        bias = arbiter.get_active_whale_bias(ticker)
        assert bias.mode == "OFF"
        assert bias.net_score == 0.0
        assert bias.yes_weight == 0.0
        assert bias.signal_count == 0
    finally:
        db.close()


def test_shadow_pnl_and_logging(tmp_path) -> None:
    db = WhaleWatchDatabase(tmp_path / "whale_watch.db")
    try:
        arbiter = WhaleArbiter(db, mode="SHADOW")
        assert shadow_pnl(0.40, "YES", 10.0, "YES") == pytest.approx(6.0)
        assert shadow_pnl(0.40, "YES", 10.0, "NO") == pytest.approx(-4.0)
        pnl = arbiter.record_shadow_trade("KXBTC15M-D", "YES", 0.40, 10.0, "YES")
        assert pnl == pytest.approx(6.0)
        assert db.total_shadow_pnl("KXBTC15M-D") == pytest.approx(6.0)
        assert len(db.list_shadow_settlements("KXBTC15M-D")) == 1
    finally:
        db.close()


