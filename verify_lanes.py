"""Verify the isolated multi-asset lane architecture (BTC core + SOL/XRP learning lanes).

Run:  python verify_lanes.py

Proves a $0.10-$0.40 test order routes through the Phantom/SOL/XRP learning lane
with the correct lane tag + slippage gate + RPC-timeout sandbox, WITHOUT touching
any BTC allocation parameter.
"""

from __future__ import annotations

import asyncio

from btc_edge.lanes import (
    LEARNING_MAX_STAKE,
    LEARNING_MIN_STAKE,
    AlertKind,
    DexLane,
    DexLaneConfig,
    Lane,
    LaneBrain,
    LaneNotifier,
    LaneSizing,
    LaneTag,
    format_fill,
    format_win_loss,
)

# The protected BTC core (standard sizing, NOT the learning band).
BTC_LANE = Lane(
    lane_id="btc-15m", tag=LaneTag.BTC_15M, asset="BTC",
    sizing=LaneSizing(1.0, 3.0),
    brain=LaneBrain("btc-15m", {"window_delta": 6.0, "book_imbalance": 1.0}),
)

SOL_CFG = DexLaneConfig(asset="SOL", tag=LaneTag.SOL_DEX, rpc_url="https://api.mainnet-beta.solana.com")
XRP_CFG = DexLaneConfig(asset="XRP", tag=LaneTag.XRP_DEX, rpc_url="https://s1.ripple.com:51234")


def test_1_sizing_isolation() -> None:
    sol = DexLane(cfg=SOL_CFG, brain=LaneBrain("sol-dex", {"orderflow": 1.0, "momentum": 1.0}))
    # SOL learning lane clamps to the $0.10-$0.40 band.
    assert sol.size(5.00) == LEARNING_MAX_STAKE  # oversized -> clamped to $0.40
    assert sol.size(0.001) == LEARNING_MIN_STAKE  # undersized -> clamped to $0.10
    assert sol.size(0.25) == 0.25
    # BTC core sizing is independent (NOT the learning band).
    assert BTC_LANE.size(0.25) == 1.0  # BTC min is $1.00, not $0.10
    assert BTC_LANE.sizing.max_stake == 3.0
    print("  sizing isolated: SOL=[0.10,0.40], BTC=[1.0,3.0]")


def test_2_brain_isolation() -> None:
    sol = DexLane(cfg=SOL_CFG, brain=LaneBrain("sol-dex", {"orderflow": 1.0}))
    xrp = DexLane(cfg=XRP_CFG, brain=LaneBrain("xrp-dex", {"momentum": 1.0}))
    # SOL brain reads orderflow, ignores momentum; XRP brain is the reverse.
    assert sol.brain.score({"orderflow": 1.0, "momentum": 0.0}) == 1.0
    assert xrp.brain.score({"orderflow": 0.0, "momentum": 1.0}) == 1.0
    assert sol.brain.lane_id != xrp.brain.lane_id
    assert sol.brain.weights != xrp.brain.weights
    print("  brains decoupled (separate feature-fusion per lane)")


async def test_3_dry_run_route_and_slippage_gate() -> None:
    sol = DexLane(cfg=SOL_CFG, brain=LaneBrain("sol-dex", {"orderflow": 1.0}))
    # A normal $0.25 order with low slippage -> DRY_RUN, tagged [SOL-DEX].
    res = await sol.execute(
        "buy", 0.25,
        quote={"bid": 200.0, "depth": 1000.0, "orderflow": 0.7, "momentum": 0.2},
    )
    assert res.status == "DRY_RUN", res
    assert res.tag == "[SOL-DEX]", res
    assert res.amount == 0.25
    assert LEARNING_MIN_STAKE <= res.amount <= LEARNING_MAX_STAKE

    # A $0.50 order (out of band) -> REJECTED (can't exceed the learning cap).
    out = await sol.execute("buy", 0.50, quote={"bid": 200.0, "depth": 1000.0})
    assert out.status == "REJECTED", out

    # A high-slippage quote -> REJECTED by the max-slippage gate.
    thin = DexLane(cfg=DexLaneConfig(
        asset="XRP", tag=LaneTag.XRP_DEX, rpc_url="https://s1.ripple.com:51234",
        max_slippage_bps=10,
    ))
    slip = await thin.execute("sell", 0.30, quote={"bid": 2.0, "depth": 0.5})  # huge impact
    assert slip.status == "REJECTED", slip
    assert "slippage" in slip.detail, slip
    print("  dry-run route + $0.10-$0.40 band + slippage gate all enforced")


async def test_4_rpc_timeout_sandbox() -> None:
    # An unreachable RPC -> the lane disables itself; BTC core stays untouched.
    bad = DexLane(cfg=DexLaneConfig(
        asset="SOL", tag=LaneTag.SOL_DEX, rpc_url="http://127.0.0.1:9", rpc_timeout=2.0,
    ))
    ok = await bad.check_rpc()
    assert ok is False
    assert bad.enabled is False
    # The sandboxed lane returns REJECTED (never an exception, never touches BTC).
    res = await bad.execute("buy", 0.25)
    assert res.status == "REJECTED", res
    assert BTC_LANE.enabled is True  # BTC core unaffected
    print("  RPC timeout -> lane self-disables; BTC core unaffected")


def test_5_lane_tagged_feed() -> None:
    # Formatting tags win/loss and micro-fills per lane.
    assert (
        format_fill(LaneTag.SOL_DEX, "SOL", "buy", 0.25, 200.0)
        == "[SOL-DEX] FILL: SOL buy 0.25 @ 200.00"
    )
    assert (
        format_win_loss(LaneTag.XRP_DEX, "XRP", "up", 0.12)
        == "[XRP-DEX] WIN: XRP up +0.12"
    )
    assert (
        format_win_loss(LaneTag.BTC_15M, "BTC", "down", -0.05)
        == "[BTC-15M] LOSS: BTC down -0.05"
    )
    print("  win/loss/fill formatting tagged [BTC-15M] / [SOL-DEX] / [XRP-DEX]")


async def test_6_notifier_dedupe() -> None:
    sent: list[str] = []
    n = LaneNotifier(send=lambda text: sent.append(text), dedupe_seconds=5.0)
    n.start()
    # First emit queues; a repeat within the window is deduped (no log spam).
    assert n.emit(LaneTag.SOL_DEX, AlertKind.FILL, "SOL buy 0.25") is True
    assert n.emit(LaneTag.SOL_DEX, AlertKind.FILL, "SOL buy 0.25") is False
    assert n.emit(LaneTag.XRP_DEX, AlertKind.ERROR, "rpc timeout") is True
    # Drain the queue so the worker delivers exactly the non-deduped messages.
    while not n.queue.empty():
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    await n.stop()
    assert sent == ["[SOL-DEX] FILL: SOL buy 0.25", "[XRP-DEX] ERROR: rpc timeout"], sent
    print("  async queue lane-tagged + deduped (no micro-fill/error spam)")


async def _run() -> int:
    failures = 0
    sync = [
        ("test_1_sizing_isolation", test_1_sizing_isolation),
        ("test_2_brain_isolation", test_2_brain_isolation),
        ("test_5_lane_tagged_feed", test_5_lane_tagged_feed),
    ]
    async_tests = [
        ("test_3_dry_run_route_and_slippage_gate", test_3_dry_run_route_and_slippage_gate),
        ("test_4_rpc_timeout_sandbox", test_4_rpc_timeout_sandbox),
        ("test_6_notifier_dedupe", test_6_notifier_dedupe),
    ]
    for name, fn in sync:
        try:
            print(f"\n== {name} ==")
            fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"FAIL {name}: {exc!r}")
    for name, fn in async_tests:
        try:
            print(f"\n== {name} ==")
            await fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"FAIL {name}: {exc!r}")
    print(f"\n{len(sync) + len(async_tests) - failures} passed, {failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    import sys

    sys.exit(asyncio.run(_run()))
