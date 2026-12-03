"""Verification of the 15m session narrator (dedup) and BTC conviction sizing."""

from __future__ import annotations

from btc_edge.config import load_settings
from btc_edge.execution.router import Router
from btc_edge.execution.trading_loop import TradingLoop
from btc_edge.strategies.base import MarketContext, StrategyDecision
from btc_edge.web.app import EngineState
from btc_edge.web.live_feed import LiveMarketFeed


def _make_loop():
    state = EngineState()
    settings = load_settings()
    feed = LiveMarketFeed(state)
    loop = TradingLoop(state, settings, feed)

    class _FakeAlerter:
        enabled = True

        def __init__(self):
            self.sent: list[str] = []

        async def send(self, text: str):
            self.sent.append(text)
            return True

    fake = _FakeAlerter()
    loop._alerter = fake
    # Bypass the async fire-and-forget send so assertions see messages synchronously.
    loop._deduped_send = lambda text, ttl_seconds=60.0: fake.sent.append(text)
    return loop, fake


def _ctx(elapsed: float = 0.0) -> MarketContext:
    return MarketContext(
        venue="kalshi",
        timeframe_seconds=900,
        window_ts=1000,
        window_open_price=100000.0,
        current_spot=100045.20,
        time_remaining=900.0 - elapsed,
        contract_price=0.52,
        prob_estimate=0.56,
        window_delta_pct=0.045,
        option_implied_prob=0.52,
        book_imbalance=0.0,
        micro_acceleration=0.0,
        regime="CHOP_MEAN_REVERT",
        bids=[(0.51, 5.0)],
        asks=[(0.53, 5.0)],
    )


def test_1_window_start_dedup() -> None:
    loop, fake = _make_loop()
    ctx = _ctx()
    loop._maybe_narrate_window(ctx, "kalshi", 900, "KXBTC15M", 1000.0)
    loop._maybe_narrate_window(ctx, "kalshi", 900, "KXBTC15M", 1050.0)  # same window
    assert sum(1 for m in fake.sent if "WINDOW START" in m) == 1, fake.sent
    assert any("WINDOW START" in m and "KXBTC15M" in m for m in fake.sent)


def test_2_scanner_update_dedup() -> None:
    loop, fake = _make_loop()
    # Scanner fires only once per window, after warmup (~min 3-5) and before a fill.
    for elapsed in (0.0, 120.0, 200.0, 250.0):
        loop._maybe_narrate_window(_ctx(elapsed), "kalshi", 900, "KXBTC15M", 1000.0 + elapsed)
    scanner = [m for m in fake.sent if "SCANNER UPDATE" in m]
    assert len(scanner) == 1, fake.sent
    assert "+45.20" in scanner[0], scanner[0]


def test_3_engine_ledger_summary() -> None:
    loop, _ = _make_loop()
    loop._engine_ledgers["BTC"] = {"wins": 5, "losses": 3}
    summary = loop._engine_ledger_summary()
    assert summary == "BTC: 5W/3L | ETH: 0W/0L | SOL: 0W/0L", summary


def test_4_btc_conviction_sizing() -> None:
    settings = load_settings()
    router = Router(settings)

    def _size(prob: float) -> float:
        d = StrategyDecision(
            strategy="momentum", side="up", action="buy", price=0.50, size=0.0,
            order_type="taker", reason="test", prob_estimate=prob, ev_estimate=0.0,
        )
        return router.size_for(d, venue="kalshi")

    # Baseline (edge < 5¢) -> 2 contracts.
    assert _size(0.52) == 2.0, _size(0.52)
    # High conviction (edge >= 5¢) -> 3 contracts.
    assert _size(0.56) == 3.0, _size(0.56)
    # Very high conviction (edge >= 10¢) -> 4 contracts.
    assert _size(0.62) == 4.0, _size(0.62)


if __name__ == "__main__":
    import sys

    failures = 0
    tests = sorted((n, f) for n, f in globals().items() if n.startswith("test_") and callable(f))
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except AssertionError as exc:  # noqa: PERF203
            failures += 1
            print(f"FAIL {name}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"ERROR {name}: {exc!r}")
    print(f"\n{len(tests) - failures} passed, {failures} failed")
    sys.exit(1 if failures else 0)
