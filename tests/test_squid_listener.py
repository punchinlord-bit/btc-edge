"""Tests for the Squid listener — bot-order filtering, tiers, VWAP, scale-in, PnL."""

from __future__ import annotations

from btc_edge.squid.squid_listener import (
    aggregate_fills,
    format_entry_card,
    format_exit_card,
    grade_exit_pnl,
    grade_settlement_pnl,
    is_bot_order,
    scale_in_vwap,
    theo_contracts_for,
    theoretical_tier,
)


def test_is_bot_order_prefixes():
    assert is_bot_order("shark_123", None) is True
    assert is_bot_order("qm_abc", None) is True
    assert is_bot_order("kp_xyz", None) is True
    assert is_bot_order("qm-sentinel:ADMIN:ticker", None) is True
    assert is_bot_order("manual-order-1", None) is False
    assert is_bot_order(None, "shark_999") is True
    assert is_bot_order(None, "phone-order") is False
    assert is_bot_order(None, None) is False


def test_theoretical_tier_mapping():
    assert theoretical_tier(50.0) == ("1U", 150.0)
    assert theoretical_tier(199.99) == ("1U", 150.0)
    assert theoretical_tier(200.0) == ("2U", 300.0)
    assert theoretical_tier(499.99) == ("2U", 300.0)
    assert theoretical_tier(500.0) == ("3U", 450.0)
    assert theoretical_tier(5000.0) == ("3U", 450.0)


def test_theo_contracts_floor():
    assert theo_contracts_for(150.0, 50) == 300  # 150 / 0.50
    assert theo_contracts_for(150.0, 40) == 375  # 150 / 0.40
    assert theo_contracts_for(300.0, 50) == 600


def test_aggregate_fills_vwap():
    fills = [
        {"qty": 5, "price_cents": 50},
        {"qty": 5, "price_cents": 60},
    ]
    qty, vwap = aggregate_fills(fills)
    assert qty == 10
    assert vwap == 55


def test_aggregate_fills_empty():
    assert aggregate_fills([]) == (0, 0)


def test_scale_in_vwap_blends():
    qty, blended = scale_in_vwap(old_qty=10, old_entry=50, new_qty=10, new_entry=60)
    assert qty == 20
    assert blended == 55


def test_grade_exit_pnl_positive():
    # 300 theo contracts, entry 50c, exit 90c -> clear profit.
    pnl = grade_exit_pnl(50, 90, 300)
    assert pnl > 0
    # gross 300*0.90 - cost 300*0.50 - fees > 0
    assert pnl > 100


def test_grade_exit_pnl_negative():
    pnl = grade_exit_pnl(50, 20, 300)
    assert pnl < 0


def test_grade_settlement_pnl():
    win = grade_settlement_pnl(50, 300, won=True)
    loss = grade_settlement_pnl(50, 300, won=False)
    assert win > 0
    assert loss < 0
    # win: 300*1.0 - 300*0.50 - fee > 0
    assert win > 130


def test_format_cards():
    entry = format_entry_card(
        ticker="KXBTC15M-26DEC040000-00", side="yes", entry_cents=50,
        tier="1U", theo_wager=150.0, theo_contracts=300,
    )
    # Kraken branding, never Whale / Black Pearl / Treasure Tally.
    assert "KRAKEN" in entry
    assert "NEW PICK" in entry
    assert "GO UP" in entry
    assert "15M" in entry
    assert "BLACK PEARL" not in entry
    assert "🐋" not in entry
    assert "Whale" not in entry
    scale = format_entry_card(
        ticker="KXBTC15M-26DEC040000-00", side="yes", entry_cents=55,
        tier="2U", theo_wager=300.0, theo_contracts=545, scale_in=True,
    )
    assert "SCALE-IN" in scale
    exit_card = format_exit_card(
        ticker="KXBTC15M-26DEC040000-00", side="no", entry_cents=50,
        exit_cents=90, theo_pnl=100.0, stake=500, contracts=545,
    )
    assert "KRAKEN" in exit_card
    assert "SETTLED" in exit_card
    assert "GO DOWN" in exit_card
    assert "$500 wager" in exit_card
    assert "+$100.00" in exit_card
    # No misleading "WIN"/"LOSS" headline — the PnL sign is the verdict.
    assert "WIN" not in exit_card
    assert "LOSS" not in exit_card
    # The 1H outside-wallet mode tag appears in the banner when armed.
    hourly = format_entry_card(
        ticker="KXBTCD-26DEC070000-00", side="no", entry_cents=60,
        tier="1U", theo_wager=150.0, theo_contracts=250, mode="OUTSIDE-WALLET",
    )
    assert "1H" in hourly
    assert "OUTSIDE-WALLET" in hourly


def test_kraken_card_parse_mode_escaping():
    from btc_edge.squid.squid_listener import _esc_html, kraken_timeframe

    assert _esc_html("<A&B>") == "&lt;A&amp;B&gt;"
    assert kraken_timeframe("KXBTC15M-26DEC040000-00") == "15M"
    assert kraken_timeframe("KXBTCD-26DEC070000-00") == "1H"
    # A hostile ticker must never leak raw < > & into the card.
    card = format_entry_card(
        ticker="KXBTC15M-<script>&", side="yes", entry_cents=50,
        tier="1U", theo_wager=150.0, theo_contracts=300,
    )
    assert "<script>" not in card
    assert "&lt;script&gt;&amp;" in card


def test_kraken_stake_deterministic_and_bounded():
    from btc_edge.squid.squid_listener import kraken_stake

    tier1, stake1 = kraken_stake("KXBTC15M-26DEC040000-00", "yes", 1000, 50)
    tier2, stake2 = kraken_stake("KXBTC15M-26DEC040000-00", "yes", 1000, 50)
    assert stake1 == stake2  # deterministic
    assert 100 <= stake1 <= 1200
    assert tier1 in ("🎯 LONGSHOT", "🥶 LOW EARNING", "🔥 HIGH EARNING")


def test_sell_and_flip_detection_links_legs(tmp_path):
    import asyncio

    from btc_edge.squid.squid_db import SquidDB
    from btc_edge.squid.squid_listener import SquidListener

    async def run():
        db = SquidDB(str(tmp_path / "s.db"))
        await db.init()
        clock = [1000.0]
        lsn = SquidListener(db=db, now_fn=lambda: clock[0])

        # Step 1: open YES (manual entry).
        await lsn._emit("KXTEST", "yes", "buy", 5, 50, fill_id="f1")
        # Step 2: exit YES within the flip window.
        clock[0] += 5
        await lsn._emit("KXTEST", "yes", "sell", 5, 60, fill_id="f2")
        # Step 3: re-enter the OPPOSITE side (NO) within the window -> flip.
        clock[0] += 5
        await lsn._emit("KXTEST", "no", "buy", 5, 40, fill_id="f3")

        open_trades = await db.list_open_trades()
        await db.close()
        return open_trades

    open_trades = asyncio.run(run())
    flips = [t for t in open_trades if t["side"] == "no"]
    assert len(flips) == 1
    assert flips[0]["flip_group_id"] == "flip-f3"
    assert flips[0]["parent_trade_id"] is not None


def test_sell_and_flip_same_side_is_not_a_flip(tmp_path):
    import asyncio

    from btc_edge.squid.squid_db import SquidDB
    from btc_edge.squid.squid_listener import SquidListener

    async def run():
        db = SquidDB(str(tmp_path / "s.db"))
        await db.init()
        clock = [1000.0]
        lsn = SquidListener(db=db, now_fn=lambda: clock[0])

        await lsn._emit("KXTEST", "yes", "buy", 5, 50, fill_id="f1")
        clock[0] += 5
        await lsn._emit("KXTEST", "yes", "sell", 5, 60, fill_id="f2")
        # Re-enter the SAME side -> ordinary re-entry, not a flip.
        clock[0] += 5
        await lsn._emit("KXTEST", "yes", "buy", 5, 45, fill_id="f3")

        open_trades = await db.list_open_trades()
        await db.close()
        return open_trades

    open_trades = asyncio.run(run())
    re_entries = [t for t in open_trades if t["side"] == "yes"]
    assert len(re_entries) == 1
    assert re_entries[0]["flip_group_id"] == ""
    assert re_entries[0]["parent_trade_id"] is None


def test_format_flip_warning_contains_legs_and_notice():
    from btc_edge.squid.squid_listener import format_flip_warning

    w = format_flip_warning(
        ticker="KXBTCD-26DEC070000-00", timeframe="1H",
        closed_side="yes", exit_cents=80, locked_pnl=25.0,
        new_side="no", entry_cents=40, contracts=120,
    )
    assert "AUTONOMOUS FLIP-BUY — PROFIT LOCKED" in w
    assert "PROFIT-LOCK FLIP" in w
    assert "1H" in w
    assert "GO UP @ 80¢" in w
    assert "+$25.00" in w
    assert "GO DOWN @ 40¢" in w
    assert "120 cts" in w
    assert "Executed automatically by Kraken" in w


def test_flip_warning_broadcasts_once(tmp_path):
    import asyncio

    from btc_edge.squid.squid_db import SquidDB
    from btc_edge.squid.squid_listener import SquidListener

    async def run():
        db = SquidDB(str(tmp_path / "s.db"))
        await db.init()
        posts: list = []

        async def fake_post(text, reply_to=None):
            posts.append(text)

        lsn = SquidListener(db=db, now_fn=lambda: 1000.0)
        lsn._post = fake_post

        async def fake_premium(text):
            return None

        lsn._post_premium = fake_premium

        for _ in range(2):
            await lsn._broadcast_flip_warning(
                flip_group_id="flip-f1", ticker="T", timeframe="15M",
                closed_side="yes", exit_cents=80, locked_pnl=10.0,
                new_side="no", entry_cents=40, contracts=5,
            )
        await db.close()
        return posts

    posts = asyncio.run(run())
    assert len(posts) == 1  # deduplicated on flip_group_id
    assert "PROFIT LOCKED" in posts[0]


def test_classify_kraken_origin():
    from btc_edge.squid.squid_listener import (
        ORIGIN_BOT,
        ORIGIN_MANUAL_KRAKEN,
        ORIGIN_UNKNOWN,
        classify_kraken_origin,
    )

    # Automated King whale pick -> AI_v3_ bot prefix -> bot (blocked).
    assert classify_kraken_origin("AI_v3_deadbeef", "ord-1") == ORIGIN_BOT
    # Bot-order table hit (King pick recorded in a bot table) -> bot (blocked).
    assert (
        classify_kraken_origin(
            "phone-order-9", "ord-1", bot_order_lookup=lambda oid, cid: "kingspicks"
        )
        == ORIGIN_BOT
    )
    # Genuine manual Kraken pick (no bot marker) -> manual (allowed).
    assert classify_kraken_origin("phone-order-9", "ord-1") == ORIGIN_MANUAL_KRAKEN
    # Missing identifiers -> unknown (filtered, fail closed).
    assert classify_kraken_origin(None, None) == ORIGIN_UNKNOWN


def test_handle_fill_blocks_automated_king_pick(tmp_path):
    import asyncio

    from btc_edge.squid.squid_db import SquidDB
    from btc_edge.squid.squid_listener import SquidListener

    async def run():
        db = SquidDB(str(tmp_path / "s.db"))
        await db.init()
        lsn = SquidListener(db=db)

        # An automated King whale pick (KXBTC15M, AI_v3_ prefix) must be filtered
        # and never file as a manual Kraken pick in the lobby.
        await lsn.handle_fill({
            "ticker": "KXBTC15M-26DEC050730-30", "side": "no", "action": "buy",
            "price": 0.50, "count": 5,
            "client_order_id": "AI_v3_deadbeef", "order_id": "ord-king",
            "trade_id": "fill-king",
        })
        # A genuine manual pick (phone/laptop) must pass through.
        await lsn.handle_fill({
            "ticker": "KXBTC15M-26DEC050730-30", "side": "yes", "action": "buy",
            "price": 0.60, "count": 3,
            "client_order_id": "phone-order-9", "order_id": "ord-manual",
            "trade_id": "fill-manual",
        })
        await lsn.flush_buffer()
        trades = await db.list_open_trades()
        await db.close()
        return trades

    trades = asyncio.run(run())
    assert len(trades) == 1
    assert trades[0]["side"] == "yes"  # only the genuine manual pick was filed

