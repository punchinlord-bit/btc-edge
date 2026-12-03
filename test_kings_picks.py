"""Standalone verification for the KingsPicks module (run: `python test_kings_picks.py`).

Mocks a sample Discord whale call, verifies the Telegram toggle flag state change,
validates the parser output, simulates the Kalshi V2 signed request payload, and
round-trips a signal through the SQLite audit logger.
"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from datetime import UTC, datetime
from typing import Any

from btc_edge.kings_picks.audit import WhaleAlphaLogger
from btc_edge.kings_picks.executor import (
    _orderbook_top_of_book,
    _quote,
    baseline_allocation,
    contracts_from_usd,
    kings_wager,
)
from btc_edge.kings_picks.grader import KingsPicksGrader
from btc_edge.kings_picks.links import (
    kalshi_buttons,
    kalshi_market_link,
    kalshi_terminal_link,
    royal_buttons,
    royal_whale_alert,
)
from btc_edge.kings_picks.signal_parser import parse_kings_signal
from btc_edge.kings_picks.state import (
    KINGS_PICKS_ACTIVE,
    KingsPicksConfig,
    KingsPicksController,
    KingsPreemption,
    kings_picks_active,
)


class TestSignalParser(unittest.TestCase):
    def test_parse_yes_above(self):
        sig = parse_kings_signal("BTC 15m YES above 90500 max 0.45")
        self.assertIsNotNone(sig)
        assert sig is not None
        self.assertEqual(sig.asset, "BTC")
        self.assertEqual(sig.side, "yes")
        self.assertEqual(sig.strike_price, 90500.0)
        self.assertEqual(sig.max_entry_price, 0.45)

    def test_parse_no_below_with_cents(self):
        sig = parse_kings_signal("bitcoin 15min NO below 90,000 max 35c")
        self.assertIsNotNone(sig)
        assert sig is not None
        self.assertEqual(sig.side, "no")
        self.assertEqual(sig.strike_price, 90000.0)
        self.assertEqual(sig.max_entry_price, 0.35)  # 35c -> 0.35

    def test_parse_no_direction_returns_none(self):
        self.assertIsNone(parse_kings_signal("hello world"))
        self.assertIsNone(parse_kings_signal(""))

    def test_parse_rich_whale_no_hourly(self):
        sample = (
            "<@&1561735203934969937>\n"
            "# ⬇️ No · $75,700\n"
            "## 🕚 Hourly market · closes 11pm EST\n"
            "### [↗️ Open on Kalshi](<https://kalshi.com/markets/kxbtcd/bitcoin-price-abovebelow/kxbtcd-26nov0523>)\n"
            "# +$573\n"
            "Entry **63.6¢**\n"
            "Market `KXBTCD-26NOV0523-T75699.99`"
        )
        sig = parse_kings_signal(sample)
        self.assertIsNotNone(sig)
        assert sig is not None
        self.assertEqual(sig.side, "no")
        self.assertEqual(sig.ticker, "KXBTCD-26NOV0523-T75699.99")
        self.assertAlmostEqual(sig.max_entry_price, 0.636, places=4)
        self.assertEqual(sig.strike_price, 75700.0)
        self.assertEqual(sig.contract_type, "60m")
        self.assertEqual(
            sig.url, "https://kalshi.com/markets/kxbtcd/bitcoin-price-abovebelow/kxbtcd-26nov0523"
        )

    def test_parse_rich_whale_up_15m(self):
        sample = (
            "<@&1561735203934969937>\n"
            "# ⬆️ Up\n"
            "## ⏱️ 15-minute market · closes 9:15pm EST\n"
            "### [↗️ Open on Kalshi](<https://kalshi.com/markets/kxbtc15m/bitcoin-price-up-down/kxbtc15m-26nov052115>)\n"
            "Entry **78¢**\n"
            "Market `KXBTC15M-26NOV052115-15`"
        )
        sig = parse_kings_signal(sample)
        self.assertIsNotNone(sig)
        assert sig is not None
        self.assertEqual(sig.side, "yes")
        self.assertEqual(sig.ticker, "KXBTC15M-26NOV052115-15")
        self.assertAlmostEqual(sig.max_entry_price, 0.78, places=4)
        self.assertEqual(sig.contract_type, "15m")


class TestToggleFlag(unittest.TestCase):
    def test_toggle_state_change(self):
        KINGS_PICKS_ACTIVE.set_active(True)
        self.assertTrue(kings_picks_active())
        KINGS_PICKS_ACTIVE.set_active(False)
        self.assertFalse(kings_picks_active())
        # toggle() flips it.
        self.assertTrue(KINGS_PICKS_ACTIVE.toggle())
        self.assertTrue(kings_picks_active())
        self.assertFalse(KINGS_PICKS_ACTIVE.toggle())
        self.assertFalse(kings_picks_active())


class TestSignedRequestPayload(unittest.TestCase):
    def test_kalshi_v2_headers_and_body(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        from btc_edge.connectors.kalshi_client import KalshiSigner, build_kalshi_order_body

        key = Ed25519PrivateKey.generate()
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()

        signer = KalshiSigner("test-access-key", pem)
        signed = signer.sign("POST", "/portfolio/events/orders")
        self.assertIn("KALSHI-ACCESS-KEY", signed.headers)
        self.assertIn("KALSHI-ACCESS-SIGNATURE", signed.headers)
        self.assertIn("KALSHI-ACCESS-TIMESTAMP", signed.headers)
        self.assertEqual(signed.headers["KALSHI-ACCESS-KEY"], "test-access-key")
        self.assertGreater(int(signed.headers["KALSHI-ACCESS-TIMESTAMP"]), 0)

        body = build_kalshi_order_body("KXBTC15M-XX", "yes", "buy", 2, 0.45, "limit", False)
        self.assertEqual(body["side"], "bid")  # yes + buy -> bid
        self.assertEqual(body["price"], "0.4500")
        self.assertEqual(body["count"], "2.00")
        self.assertEqual(body["ticker"], "KXBTC15M-XX")


class TestAuditLogger(unittest.TestCase):
    def test_log_and_read_back(self):
        tmp = tempfile.mktemp(suffix=".db")
        try:
            logger = WhaleAlphaLogger(tmp)
            sig = parse_kings_signal("BTC 15m YES above 90500 max 0.45")
            assert sig is not None
            rid = logger.log_signal(sig, "executed", order_id="test-123", filled=1)
            self.assertGreater(rid, 0)
            rows = logger.recent()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["side"], "yes")
            self.assertEqual(rows[0]["outcome"], "executed")
            self.assertEqual(rows[0]["order_id"], "test-123")
            logger.close()
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)


class TestKalshiLinks(unittest.TestCase):
    def test_terminal_link(self):
        self.assertEqual(kalshi_terminal_link(), "https://kalshi.com/combos/15-min/15-min")

    def test_market_link_lowercases_ticker(self):
        self.assertEqual(
            kalshi_market_link("KXBTC15M-26NOV051500"),
            "https://kalshi.com/markets/kxbtc15m/kxbtc15m-26nov051500",
        )

    def test_buttons_include_url_and_callback(self):
        sig = parse_kings_signal("BTC 15m YES above 90500 max 0.45")
        assert sig is not None
        kb = kalshi_buttons("KXBTC15M-26NOV051500", sig)
        self.assertIn("inline_keyboard", kb)
        rows = kb["inline_keyboard"]
        self.assertGreaterEqual(len(rows), 2)
        # First row = URL button, second = callback button.
        self.assertEqual(rows[0][0]["text"], "⚡ Open Kalshi 15m Contract Now")
        self.assertEqual(rows[0][0]["url"], "https://kalshi.com/markets/kxbtc15m/kxbtc15m-26nov051500")
        self.assertEqual(rows[1][0]["text"], "🎯 Place $2.00 Bet Now")
        self.assertIn("callback_data", rows[1][0])


class TestConfigHotReload(unittest.TestCase):
    def test_persist_and_reload(self):
        tmp = tempfile.mktemp(suffix=".json")
        try:
            cfg = KingsPicksConfig(tmp)
            cfg.set("discord_token", "user-token-abc")
            cfg.set("channel_id", 123456789)
            cfg.set("per_trade_usd", 3.50)
            # Re-instantiate from the same file -> values persisted.
            cfg2 = KingsPicksConfig(tmp)
            self.assertEqual(cfg2.discord_token, "user-token-abc")
            self.assertEqual(cfg2.channel_id, 123456789)
            self.assertEqual(cfg2.per_trade_usd, 3.50)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)


class _FakeKalshi:
    async def get_btc_markets(self):
        now = time.time()
        return [{
            "ticker": "KXBTC15M-26NOV051500",
            "open_time": datetime.fromtimestamp(now - 100, tz=UTC).isoformat(),
            "close_time": datetime.fromtimestamp(now + 500, tz=UTC).isoformat(),
        }]

    async def get_settled_btc_markets(self, limit=50):
        return [{"ticker": "KXBTC15M-26NOV051500", "result": "yes"}]


class _FakeExecutor:
    def __init__(self) -> None:
        self.calls = []

    async def execute(self, signal, *, alloc_pct=None):
        self.calls.append(signal)
        return {
            "status": "executed", "order_id": "test-1", "filled": 1, "error": None,
            "wager_usd": 60.0, "contracts": 133, "price": 0.45,
        }

    async def simulate(self, signal, *, alloc_pct=None):
        self.calls.append(signal)
        return {
            "status": "dry_run", "order_id": None, "filled": 0, "error": None,
            "wager_usd": 60.0, "contracts": 133, "price": 0.45, "equity_usd": 100.0,
        }


class TestPingerRouting(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _rm(path) -> None:
        if os.path.exists(str(path)):
            os.remove(str(path))

    async def _make_listener(self, active: bool):
        from btc_edge.kings_picks.discord_listener import DiscordKingsListener
        from btc_edge.kings_picks.grader import KingsPicksGrader

        cfg = KingsPicksConfig(tempfile.mktemp(suffix=".json"))
        cfg.set("sound_enabled", False)  # don't actually play audio during tests
        logger = WhaleAlphaLogger(tempfile.mktemp(suffix=".db"))
        grader = KingsPicksGrader(tempfile.mktemp(suffix=".db"))
        sent: list[tuple] = []

        async def send(text, buttons):
            sent.append((text, buttons))

        executor = _FakeExecutor()
        flag = KingsPicksController()
        flag.set_active(active)
        listener = DiscordKingsListener(
            cfg,
            executor=executor,
            logger=logger,
            grader=grader,
            send_telegram=send,
            kalshi_client=_FakeKalshi(),
            get_spot=lambda: 90_000.0,
            active_flag=flag,
        )
        return listener, executor, sent, cfg, logger, grader

    async def test_standby_logs_alert_links_no_trade(self):
        listener, executor, sent, cfg, logger, grader = await self._make_listener(active=False)
        try:
            await listener.handle_message({"content": "BTC 15m YES above 90500 max 0.45", "embeds": []})
            self.assertEqual(len(executor.calls), 0)  # no live trade
            self.assertEqual(len(sent), 1)
            text, buttons = sent[0]
            self.assertIn("SHADOW / WATCH ONLY", text)
            self.assertIn("kalshi.com", text)
            self.assertIsNotNone(buttons)
            self.assertIn("inline_keyboard", buttons)
        finally:
            logger.close()
            grader.close()
            self._rm(cfg.path)
            self._rm(logger.path)
            self._rm(grader.path)

    async def test_active_executes_and_alerts(self):
        listener, executor, sent, cfg, logger, grader = await self._make_listener(active=True)
        try:
            await listener.handle_message({"content": "BTC 15m YES above 90500 max 0.45", "embeds": []})
            self.assertEqual(len(executor.calls), 1)  # live trade fired
            self.assertEqual(len(sent), 1)
            text, buttons = sent[0]
            self.assertIn("WHALE INTERCEPTED", text)
            self.assertIn("60% ROYAL WAGER", text)
            self.assertIn("PREEMPTED", text)
            self.assertIn("Kalshi Contract", text)
            self.assertIsNotNone(buttons)
            self.assertIn("inline_keyboard", buttons)
            # The executed call is recorded in the independent grader.
            self.assertEqual(grader.stats()["total_calls"], 1)
        finally:
            logger.close()
            grader.close()
            self._rm(cfg.path)
            self._rm(logger.path)
            self._rm(grader.path)

    async def test_simulate_call_dry_run(self):
        listener, executor, sent, cfg, logger, grader = await self._make_listener(active=True)
        try:
            result = await listener.simulate_call("BTC 15m YES above $95,000 max 55c")
            self.assertEqual(result["status"], "dry_run")
            self.assertAlmostEqual(result["wager_usd"], 60.0)
            self.assertEqual(result["contracts"], 133)
            self.assertTrue(result["preempted_now"])
            self.assertTrue(result["auto_bounced"])
            self.assertEqual(len(executor.calls), 1)  # simulate path invoked
            self.assertEqual(len(sent), 1)
            self.assertIn("WHALE INTERCEPTED", sent[0][0])
        finally:
            logger.close()
            grader.close()
            self._rm(cfg.path)
            self._rm(logger.path)
            self._rm(grader.path)

    async def test_dedup_skips_repeated_message(self):
        # The same message id processed twice (gateway + REST fallback) must only
        # alert ONCE — this is the fix for the old-call spam.
        listener, executor, sent, cfg, logger, grader = await self._make_listener(active=True)
        try:
            msg = {"id": "1234567890", "content": "BTC 15m YES above 90500 max 0.45", "embeds": []}
            await listener._dedup_handle(msg)
            await listener._dedup_handle(msg)  # duplicate -> skipped
            self.assertEqual(len(executor.calls), 1)
            self.assertEqual(len(sent), 1)
        finally:
            logger.close()
            grader.close()
            self._rm(cfg.path)
            self._rm(logger.path)
            self._rm(grader.path)

    async def test_watermark_skips_old_messages(self):
        # After priming the watermark, any pre-existing (older) message must be
        # suppressed so a restart never replays the last N calls.
        listener, executor, sent, cfg, logger, grader = await self._make_listener(active=True)
        try:
            listener._last_message_id = "999999999999999999"
            old = {"id": "888888888888888888", "content": "BTC 15m YES above 90500 max 0.45", "embeds": []}
            await listener._dedup_handle(old)  # behind watermark -> skipped
            self.assertEqual(len(executor.calls), 0)
            self.assertEqual(len(sent), 0)
            newer = {"id": "1000000000000000000", "content": "BTC 15m YES above 90500 max 0.45", "embeds": []}
            await listener._dedup_handle(newer)  # genuinely newer -> processed
            self.assertEqual(len(executor.calls), 1)
            self.assertEqual(len(sent), 1)
        finally:
            logger.close()
            grader.close()
            self._rm(cfg.path)
            self._rm(logger.path)
            self._rm(grader.path)

    async def test_sound_plays_on_whale_trigger(self):
        from unittest import mock

        listener, executor, sent, cfg, logger, grader = await self._make_listener(active=True)
        try:
            cfg.set("sound_enabled", True)
            with mock.patch("btc_edge.kings_picks.discord_listener.play_sound") as ps:
                ps.return_value = True
                await listener.handle_message(
                    {"content": "BTC 15m YES above 90500 max 0.45", "embeds": []}
                )
                ps.assert_called_once()
        finally:
            logger.close()
            grader.close()
            self._rm(cfg.path)
            self._rm(logger.path)
            self._rm(grader.path)


class TestDynamicSizing(unittest.TestCase):
    def test_baseline_never_breaches_20pct(self):
        equity = 10_000.0
        for conf in (0.0, 0.25, 0.5, 0.75, 1.0):
            alloc = baseline_allocation(equity, conf)
            self.assertGreaterEqual(alloc, equity * 0.10 - 1e-9)
            self.assertLessEqual(alloc, equity * 0.20 + 1e-9)
        # Coin-flip -> 10%, max edge -> 20%, midpoint -> 15%.
        self.assertAlmostEqual(baseline_allocation(equity, 0.0), equity * 0.10, places=6)
        self.assertAlmostEqual(baseline_allocation(equity, 0.5), equity * 0.15, places=6)
        self.assertAlmostEqual(baseline_allocation(equity, 1.0), equity * 0.20, places=6)

    def test_kings_wager_60pct_with_fee_buffer(self):
        wager = kings_wager(10_000.0, 9_000.0, 0.60)
        self.assertAlmostEqual(wager, 6_000.0, places=6)
        # Fee buffer caps at 98% of available cash when cash is the binding constraint.
        wager2 = kings_wager(10_000.0, 5_000.0, 0.60)
        self.assertAlmostEqual(wager2, 5_000.0 * 0.98, places=6)

    def test_contracts_floor_and_min_one(self):
        self.assertEqual(contracts_from_usd(6_000.0, 0.45), 13_333)
        self.assertEqual(contracts_from_usd(1.0, 5.0), 1)  # min 1 contract
        self.assertEqual(contracts_from_usd(0.0, 0.45), 1)


class TestPreemption(unittest.TestCase):
    def test_preemption_bounce(self):
        p = KingsPreemption()
        p.clear()
        self.assertFalse(p.is_preempted("KXBTC15M-AAA"))
        p.preempt("KXBTC15M-AAA")
        self.assertTrue(p.is_preempted("KXBTC15M-AAA"))  # PREEMPTED same ticker
        # Next 15m ticker rolls over -> auto-bounce back to NORMAL.
        self.assertFalse(p.is_preempted("KXBTC15M-BBB"))
        self.assertFalse(p.is_preempted("KXBTC15M-AAA"))  # lock fully cleared

    def test_preemption_expiry(self):
        p = KingsPreemption()
        p.preempt("TICK", duration_seconds=-1.0)  # already expired
        self.assertFalse(p.is_preempted("TICK"))


class TestRoyalAlert(unittest.TestCase):
    def test_royal_alert_formatting(self):
        sig = parse_kings_signal("BTC 15m YES above $95,000 max 55c")
        assert sig is not None
        text = royal_whale_alert(
            sig, "KXBTC15M-26NOV051500", 6000.0, 13333, 0.45, "executed", "ord-abc123"
        )
        self.assertIn("WHALE INTERCEPTED", text)
        self.assertIn("60% ROYAL WAGER", text)
        self.assertIn("#knigts-calls", text)
        self.assertIn("$6000.00", text)
        self.assertIn("13333 contracts", text)
        self.assertIn("PREEMPTED", text)
        self.assertIn("ord-abc123", text)

    def test_royal_buttons(self):
        kb = royal_buttons("KXBTC15M-26NOV051500")
        self.assertIn("inline_keyboard", kb)
        rows = kb["inline_keyboard"]
        self.assertEqual(rows[0][0]["text"], "⚡ Open Kalshi 15m Contract Now")
        self.assertEqual(rows[1][0]["text"], "🔄 Force Resume Baseline Early")
        self.assertIn("url", rows[0][0])
        self.assertIn("callback_data", rows[1][0])


class TestGrader(unittest.TestCase):
    def _sig(self, side: str) -> Any:
        direction = "above" if side == "yes" else "below"
        s = parse_kings_signal(f"BTC 15m {side.upper()} {direction} 90500 max 0.45")
        assert s is not None
        return s

    def test_record_settle_and_stats(self):
        tmp = tempfile.mktemp(suffix=".db")
        g = KingsPicksGrader(tmp)
        try:
            # YES call that wins -> +0.55 * 10 contracts.
            g.record(self._sig("yes"), "TICK-A", outcome="executed",
                     entry_price=0.45, contracts=10, notional=4.5, order_id="o1")
            # NO call on another ticker that loses -> -0.40 * 5.
            g.record(self._sig("no"), "TICK-B", outcome="executed",
                     entry_price=0.40, contracts=5, notional=2.0, order_id="o2")
            # A shadow call (no money) that wins on prediction.
            g.record(self._sig("yes"), "TICK-C", outcome="shadow")

            g.settle("TICK-A", market_won_yes=True)   # yes -> win
            g.settle("TICK-B", market_won_yes=True)   # no -> loss (market settled yes)
            g.settle("TICK-C", market_won_yes=True)   # yes -> win (shadow, 0 pnl)

            s = g.stats()
            self.assertEqual(s["total_calls"], 3)
            self.assertEqual(s["graded"], 3)
            self.assertEqual(s["wins"], 2)
            self.assertEqual(s["losses"], 1)
            self.assertAlmostEqual(s["win_rate"], 2 / 3, places=4)
            self.assertEqual(s["executed_trades"], 2)
            # PnL = (0.55*10) + (-0.40*5) + (0 for shadow) = 5.5 - 2.0 = 3.5
            self.assertAlmostEqual(s["realized_pnl_usd"], 3.5, places=6)
        finally:
            g.close()
            if os.path.exists(tmp):
                os.remove(tmp)

    def test_grade_from_settled_markets(self):
        tmp = tempfile.mktemp(suffix=".db")
        g = KingsPicksGrader(tmp)
        try:
            g.record(self._sig("yes"), "KXBTC15M-AAA", outcome="executed",
                     entry_price=0.45, contracts=10, notional=4.5)
            g.record(self._sig("no"), "KXBTC15M-AAA", outcome="executed",
                     entry_price=0.40, contracts=5, notional=2.0)
            graded = g.grade_from_settled_markets([
                {"ticker": "KXBTC15M-AAA", "result": "yes"},
            ])
            self.assertEqual(graded, 2)
            s = g.stats()
            self.assertEqual(s["wins"], 1)   # the YES call won
            self.assertEqual(s["losses"], 1)  # the NO call lost
        finally:
            g.close()
            if os.path.exists(tmp):
                os.remove(tmp)


class TestSound(unittest.TestCase):
    def test_config_defaults(self):
        tmp = tempfile.mktemp(suffix=".json")
        try:
            cfg = KingsPicksConfig(tmp)
            self.assertTrue(cfg.sound_enabled)
            self.assertEqual(cfg.sound_path, "data/im_rich_biatch00.mp3")
            # Toggle off persists.
            cfg.set("sound_enabled", False)
            cfg2 = KingsPicksConfig(tmp)
            self.assertFalse(cfg2.sound_enabled)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    def test_play_sound_no_path_returns_false(self):
        from btc_edge.kings_picks.sound import play_sound

        self.assertFalse(play_sound(None))
        self.assertFalse(play_sound(""))


class TestOrderbookParsing(unittest.TestCase):
    """Locks in the Kalshi top-of-book field rename (cents -> ``*_dollars``)."""

    def test_quote_new_dollars_fields(self):
        # Current Kalshi market object: dollar fractions under ``*_dollars``.
        market = {"yes_ask_dollars": 0.9410, "yes_bid_dollars": 0.9400}
        self.assertAlmostEqual(_quote(market, "yes_ask"), 0.9410, places=4)
        self.assertAlmostEqual(_quote(market, "yes_bid"), 0.9400, places=4)

    def test_quote_legacy_cent_fields(self):
        # Legacy integer-cent fields still parse (v > 1.0 -> /100).
        market = {"yes_ask": 94, "yes_bid": 93}
        self.assertAlmostEqual(_quote(market, "yes_ask"), 0.94, places=4)
        self.assertAlmostEqual(_quote(market, "yes_bid"), 0.93, places=4)

    def test_quote_wrapped_market(self):
        market = {"market": {"yes_ask_dollars": 0.50}}
        self.assertAlmostEqual(_quote(market, "yes_ask"), 0.50, places=4)

    def test_quote_missing_returns_none(self):
        self.assertIsNone(_quote({}, "yes_ask"))
        self.assertIsNone(_quote({"orderbook_fp": {"yes_dollars": []}}, "yes_ask"))

    def test_orderbook_top_of_book_fp(self):
        book = {
            "orderbook_fp": {
                "yes_dollars": [["0.0010", "100"], ["0.9400", "50"]],
                "no_dollars": [["0.0010", "80"], ["0.0600", "30"]],
            }
        }
        yes_ask, yes_bid = _orderbook_top_of_book(book)
        # yes_bid = max YES price (0.94); yes_ask = 1 - max NO price (1 - 0.06 = 0.94).
        self.assertAlmostEqual(yes_bid, 0.94, places=4)
        self.assertAlmostEqual(yes_ask, 0.94, places=4)

    def test_orderbook_top_of_book_empty_side_returns_none(self):
        book = {"orderbook_fp": {"yes_dollars": [["0.94", "50"]], "no_dollars": []}}
        yes_ask, yes_bid = _orderbook_top_of_book(book)
        self.assertIsNone(yes_ask)
        self.assertIsNone(yes_bid)


if __name__ == "__main__":
    import sys

    if "--simulate-dry-run" in sys.argv:
        # End-to-end dry-run (no exchange transmission): inject a realistic whale
        # call through the exact listener pipeline and print the royal blast.
        import asyncio
        import contextlib

        from btc_edge.kings_picks.discord_listener import DiscordKingsListener

        with contextlib.suppress(Exception):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows console

        sample = "BTC 15m YES above $95,000 max 55c"
        cfg = KingsPicksConfig(tempfile.mktemp(suffix=".json"))
        logger = WhaleAlphaLogger(tempfile.mktemp(suffix=".db"))

        async def send(text: str, buttons: object) -> None:
            print(text)
            print(f"buttons={buttons}")

        async def main() -> None:
            listener = DiscordKingsListener(
                cfg,
                executor=_FakeExecutor(),
                logger=logger,
                send_telegram=send,
                kalshi_client=_FakeKalshi(),
                get_spot=lambda: 95_000.0,
            )
            result = await listener.simulate_call(sample)
            print(f"\n[dry-run result] {result}")

        asyncio.run(main())
        logger.close()
        sys.exit(0)

    unittest.main(verbosity=2)
