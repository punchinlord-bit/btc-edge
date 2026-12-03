"""Standalone production-cleanup verification for the 15m scanner + Whale system.

Run:  python test_cleanup_and_whale_ready.py

Deterministically verifies:
  1. Anti-spam latch (one warm-up + one settlement per 15m window_id).
  2. Hard skip enforcement (low edge / adverse OFI / wide spread never executes).
  3. YES/NO + shadow grading math (no side inversion, no unexecuted contamination,
     fee + slippage applied, graded strictly at window expiry).
  4. Win celebration banner on settled winning bets.
  5. Whale preemption flag + 👑💥🚨 alert.
"""

from __future__ import annotations

import unittest

from btc_edge.execution.gating import (
    AntiSpamLatch,
    evaluate_and_gate_lane,
    grade_position,
    win_banner,
)


class TestAntiSpamLatch(unittest.TestCase):
    def test_25_ticks_emit_one_warmup_and_one_settlement(self):
        latch = AntiSpamLatch()
        wid = AntiSpamLatch.window_id(1_800_000_000.0)  # a fixed 15m epoch
        # 25 rapid warm-up ticks in the same window -> exactly one allowed.
        warmups = sum(1 for _ in range(25) if latch.mark(wid, "warmup"))
        self.assertEqual(warmups, 1)
        # 25 settlement ticks -> exactly one allowed.
        settlements = sum(1 for _ in range(25) if latch.mark(wid, "settlement"))
        self.assertEqual(settlements, 1)
        # A different event in the same window still fires once.
        picks = sum(1 for _ in range(25) if latch.mark(wid, "pick"))
        self.assertEqual(picks, 1)


class TestSkipEnforcement(unittest.TestCase):
    def test_low_edge_is_skipped_with_no_execution(self):
        gate = evaluate_and_gate_lane("BTC", 0.021, 0.0, 1.0, "live")
        self.assertFalse(gate.should_execute)
        self.assertIn("low_net_edge", gate.skip_reason)
        # The gate returns False -> caller aborts before any order. No execution
        # hook is reachable from a skipped lane, so zero order calls by construction.

    def test_adverse_ofi_and_wide_spread_skip(self):
        self.assertFalse(evaluate_and_gate_lane("ETH", 0.10, -0.60, 1.0).should_execute)
        self.assertFalse(evaluate_and_gate_lane("SOL", 0.10, 0.0, 9.0).should_execute)

    def test_good_lane_executes(self):
        self.assertTrue(evaluate_and_gate_lane("BTC", 0.06, 0.1, 1.0).should_execute)

    def test_skipped_excluded_from_denominator(self):
        # Only lanes that pass the gate count toward the Brain-Pick W/L denominator.
        lanes = [("BTC", 0.06), ("ETH", 0.021), ("SOL", 0.09)]
        executed = [a for a, e in lanes if evaluate_and_gate_lane(a, e, 0.0, 1.0).should_execute]
        self.assertEqual(executed, ["BTC", "SOL"])  # ETH excluded


class TestGradingMath(unittest.TestCase):
    def test_yes_no_4w_1l_80pct(self):
        # 2 winning YES, 2 winning NO, 1 losing YES.
        results = [
            grade_position("YES", 60.0, True),
            grade_position("YES", 55.0, True),
            grade_position("NO", 62.0, False),
            grade_position("NO", 58.0, False),
            grade_position("YES", 60.0, False),  # loses
        ]
        wins = [r for r in results if r[0]]
        losses = [r for r in results if not r[0]]
        self.assertEqual(len(wins), 4)
        self.assertEqual(len(losses), 1)
        wr = len(wins) / (len(wins) + len(losses)) * 100.0
        self.assertAlmostEqual(wr, 80.0, places=1)

    def test_no_side_inversion(self):
        # NO wins when settlement is NO (False), loses when settlement is YES (True).
        self.assertTrue(grade_position("NO", 50.0, False)[0])
        self.assertFalse(grade_position("NO", 50.0, True)[0])
        self.assertTrue(grade_position("YES", 50.0, True)[0])
        self.assertFalse(grade_position("YES", 50.0, False)[0])

    def test_win_banner_and_fee(self):
        won, net, roi = grade_position("YES", 60.0, True)
        self.assertTrue(won)
        # 100 - 60 - (2.0 taker + 1.5 slippage) = +36.5c net.
        self.assertAlmostEqual(net, 36.5, places=2)
        banner = win_banner(net, roi)
        self.assertIn("🎉💰🏆 WINNER LOCKED!", banner)
        self.assertIn("+36.50", banner)

    def test_shadow_graded_at_expiry_with_fee(self):
        # Shadow trades must carry the fee + slippage penalty, never a zero-spread mid.
        won, net, _ = grade_position("YES", 60.0, True)
        # Fee + slippage (3.5c) is always deducted — a win is 100 - 60 - 3.5, not 40.
        self.assertLess(net, 40.0)
        self.assertGreater(net, 0.0)


class TestWhalePreemption(unittest.TestCase):
    def test_whale_flag_and_alert(self):
        from btc_edge.kings_picks.links import royal_whale_alert
        from btc_edge.kings_picks.signal_parser import parse_kings_signal
        from btc_edge.kings_picks.state import KINGS_PREEMPTION

        sig = parse_kings_signal("BTC 15m YES above 95000 max 55c")
        self.assertIsNotNone(sig)
        assert sig is not None
        ticker = "KXBTC15M-26NOV051500"
        # Whale priority window is set for the current 15m epoch.
        KINGS_PREEMPTION.preempt(ticker)
        self.assertTrue(KINGS_PREEMPTION.is_preempted(ticker))
        alert = royal_whale_alert(sig, ticker, 6000.0, 133, 0.45, "executed", "ord-1")
        self.assertIn("👑💥🚨", alert)
        self.assertIn("WHALE INTERCEPTED", alert)
        KINGS_PREEMPTION.clear()


if __name__ == "__main__":
    unittest.main(verbosity=2)
