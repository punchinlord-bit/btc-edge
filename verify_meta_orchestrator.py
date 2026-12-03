"""Verify the dynamic self-optimizing meta-orchestrator (kill -> mutate -> hot-swap).

Run:  python verify_meta_orchestrator.py
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

from btc_edge.strategies.intra_window import MomentumBreakStrategy
from btc_edge.strategies.strategy_manager import StrategyManager, StrategyState
from btc_edge.strategies.strategy_mutator import (
    FALLBACK_CONFIG,
    MIN_EDGE_FLOOR,
    StrategyMutator,
)


def _mb_params(lead: float = 5.0, edge: float = 0.05) -> dict:
    return {
        "min_time_remaining": 180.0,
        "max_time_remaining": 540.0,
        "min_lead": lead,
        "min_edge": edge,
    }


def test_1_manager_lifecycle() -> None:
    mgr = StrategyManager(kill_floor=0.45, kill_min_samples=10)
    ms = mgr.register("MOMENTUM_BREAK", MomentumBreakStrategy(), params=_mb_params())
    assert ms.state is StrategyState.ACTIVE
    assert mgr.is_disabled(ms.strategy_id) is False
    assert len(mgr.active_instances()) == 1

    # 10 straight losses -> trailing 0% trips the 45% floor -> quarantined.
    for _ in range(9):
        assert mgr.record_outcome(ms.strategy_id, False) is False
    assert ms.state is StrategyState.ACTIVE
    assert mgr.record_outcome(ms.strategy_id, False) is True
    assert ms.state is StrategyState.QUARANTINED
    assert mgr.is_disabled(ms.strategy_id) is True
    assert len(mgr.active_instances()) == 0
    print("  lifecycle: active -> quarantined after 10 straight losses")


def test_2_post_mortem_and_hot_swap(tmp_path: Path) -> None:
    mgr = StrategyManager(post_mortem_path=str(tmp_path / "pm.jsonl"))
    ms = mgr.register("MOMENTUM_BREAK", MomentumBreakStrategy(), params=_mb_params())

    rec = mgr.post_mortem(
        {"strategy_id": ms.strategy_id, "name": ms.name, "params": ms.params,
         "trailing_win_rate": 0.38, "trailing_n": 14, "wins": 5, "losses": 9},
        diagnosis="chop",
    )
    assert rec["event"] == "post_mortem"
    path = tmp_path / "pm.jsonl"
    assert path.exists()
    data = json.loads(path.read_text().strip().splitlines()[-1])
    assert data["trailing_win_rate"] == 0.38
    assert data["diagnosis"] == "chop"

    new_ms = mgr.hot_swap(
        ms.strategy_id, MomentumBreakStrategy(min_lead=3.0, min_edge=0.05),
        new_params=_mb_params(lead=3.0),
    )
    assert new_ms.state is StrategyState.ACTIVE
    assert new_ms.generation == 1
    assert mgr.active_instances()[0] is not mgr.get(ms.strategy_id)
    print("  post-mortem jsonl + hot-swap (gen0 -> gen1)")


def test_3_mutator_validation_and_build() -> None:
    m = StrategyMutator()
    ok, reason = m.validate("MOMENTUM_BREAK", _mb_params(edge=0.05))
    assert ok, reason
    ok, reason = m.validate("MOMENTUM_BREAK", _mb_params(edge=0.03))
    assert not ok and "min_edge" in reason, reason
    ok, reason = m.validate("MOMENTUM_BREAK", _mb_params(lead=99.0))
    assert not ok, reason
    inst = m.build_instance("MOMENTUM_BREAK", FALLBACK_CONFIG["MOMENTUM_BREAK"])
    assert isinstance(inst, MomentumBreakStrategy)
    assert inst.min_edge >= MIN_EDGE_FLOOR
    print("  validation sandbox (bounds + 4.5% edge floor) + instance build")


async def test_4_mutation_fallback() -> None:
    m = StrategyMutator(ollama_url="http://127.0.0.1:9", timeout=2.0)
    pm = {
        "name": "MOMENTUM_BREAK",
        "params": _mb_params(edge=0.03),
        "trailing_win_rate": 0.38,
        "diagnosis": "trend",
    }
    params, diagnosis = await m.mutate(pm, "MOMENTUM_BREAK")
    ok, reason = m.validate("MOMENTUM_BREAK", params)
    assert ok, f"{reason} params={params}"
    assert diagnosis == "conservative fallback template"
    assert params["min_edge"] >= MIN_EDGE_FLOOR
    print(f"  mutation fallback -> {diagnosis} (min_edge={params['min_edge']})")


async def _run() -> int:
    failures = 0
    tmp = Path(tempfile.mkdtemp())
    tests = [
        ("test_1_manager_lifecycle", lambda: test_1_manager_lifecycle()),
        ("test_2_post_mortem_and_hot_swap", lambda: test_2_post_mortem_and_hot_swap(tmp)),
        ("test_3_mutator_validation_and_build", lambda: test_3_mutator_validation_and_build()),
    ]
    for name, fn in tests:
        try:
            print(f"\n== {name} ==")
            fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"FAIL {name}: {exc!r}")
    try:
        print("\n== test_4_mutation_fallback ==")
        await test_4_mutation_fallback()
        print("PASS test_4_mutation_fallback")
    except Exception as exc:  # noqa: BLE001
        failures += 1
        print(f"FAIL test_4_mutation_fallback: {exc!r}")
    print(f"\n{len(tests) + 1 - failures} passed, {failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    import sys

    sys.exit(asyncio.run(_run()))

