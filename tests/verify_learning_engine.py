"""Verification suite for the Counterfactual Replay / Forecaster / Advisor engine.

Imports the production classes directly and asserts the four required invariants.
Runnable standalone (``python tests/verify_learning_engine.py``) or via pytest.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from btc_edge.learning_engine import (
    BriefGenerator,
    CounterfactualMatrix,
    ForecastGrader,
    HorizonScanner,
    WindowRecord,
    WindowVault,
    kalshi_fee_usd,
    kalshi_taker_fee_usd,
)


def _window(
    wid: str,
    *,
    entry: float = 0.5,
    side: str = "up",
    outcome: str = "up",
    lo: float = 0.1,
    hi: float = 0.9,
) -> WindowRecord:
    return WindowRecord(
        window_id=wid, start_ts=0.0, end_ts=900.0, venue="kalshi",
        strike_price=0.0, open_btc=0.0, high_btc=0.0, low_btc=0.0, close_btc=0.0,
        realized_vol_15m=0.2, outcome=outcome, avg_kalshi_spread=0.02,
        min_bid_seen=lo, max_bid_seen=hi, maker_fill_rate=1.0,
        poly_book_stale_pct=0.0, pnl=0.0,
        decisions=[{"type": "signal", "side": side, "price": entry,
                    "strategy": "MOMENTUM_BREAK", "prob": 0.55}],
        signals={}, source="test",
    )


def test_1_vault_fifo_and_ingestion() -> None:
    with tempfile.TemporaryDirectory() as td:
        path = str(Path(td) / "vault.jsonl")
        vault = WindowVault(jsonl_path=path, max_windows=10)
        for i in range(50):
            vault.add(_window(f"kalshi-900-{i}", entry=0.4 + (i % 10) * 0.02))
        assert len(vault) == 10
        vault2 = WindowVault(jsonl_path=path, max_windows=10)
        assert len(vault2) == 10
        assert vault2.get("kalshi-900-49") is not None
        assert vault2.get("kalshi-900-0") is None  # evicted by FIFO
        real = Path("data/trades.jsonl")
        if real.exists():
            before = len(vault2)
            vault2.ingest_trades_jsonl(str(real))
            assert len(vault2) >= before


def test_2_fees_and_anti_overfit_gate() -> None:
    assert kalshi_taker_fee_usd(2.0, 0.5) == 0.04  # 0.035 -> ceil to $0.04
    assert kalshi_taker_fee_usd(1.0, 0.5) == 0.02  # 0.0175 -> ceil to $0.02
    assert kalshi_fee_usd(2.0, 0.5, is_maker=True) == 0.0
    assert kalshi_fee_usd(2.0, 0.5, is_maker=False) == 0.04

    with tempfile.TemporaryDirectory() as td:
        vault = WindowVault(jsonl_path=str(Path(td) / "vault.jsonl"))
        # Train: price spikes to entry+0.26 then REVERSES to a loss => tp=0.26 wins.
        for i in range(8):
            vault.add(_window(f"kalshi-900-{i}", entry=0.5, side="up",
                              outcome="down", lo=0.1, hi=0.76))
        # OOS: price spikes to entry+0.26 and WINS => tp=0.26 caps the win (worse than hold).
        for i in range(8, 16):
            vault.add(_window(f"kalshi-900-{i}", entry=0.5, side="up",
                              outcome="up", lo=0.1, hi=0.76))
        matrix = CounterfactualMatrix(vault)
        matrix.MIN_SAMPLES = 2

        grid = matrix.walk_forward_grid()
        assert grid, "grid should produce candidates with the lowered sample floor"
        overfit = next(
            g for g in grid
            if g["execution_mode"] == "maker_only" and g["tp_target"] == 0.26
            and g["hard_stop_floor"] is None and g["max_loss_cap"] is None
        )
        assert overfit["train"]["expectancy"] > 0  # tp saves the train reversal
        assert overfit["promote_ready"] is False, "overfit param must be rejected"


def test_3_horizon_scanner_and_grader() -> None:
    with tempfile.TemporaryDirectory() as td:
        vault = WindowVault(jsonl_path=str(Path(td) / "vault.jsonl"))
        for i in range(20):
            vault.add(_window(f"kalshi-900-{i}", outcome="up" if i % 2 == 0 else "down"))
        scanner = HorizonScanner(vault, forecast_path=str(Path(td) / "forecast.json"))
        forecast = scanner.forecast_next_5()
        assert forecast["regime"] in ("HIGH_VOL_TREND", "CHOP_MEAN_REVERT",
                                      "LIQUIDITY_VACUUM", "GAMMA_PIN")
        assert len(forecast["windows"]) == 5
        assert [w["index"] for w in forecast["windows"]] == [1, 2, 3, 4, 5]

        grader = ForecastGrader(scanner)
        resolved = {w["window_ts"]: "up" for w in forecast["windows"]}
        grade = grader.grade(forecast, resolved)
        assert grade["pending"] == 0
        assert grade["accuracy"] == 1.0
        assert all(w["status"] == "resolved" for w in forecast["windows"])


def test_4_brief_generator_offline_and_online() -> None:
    with tempfile.TemporaryDirectory() as td:
        vault = WindowVault(jsonl_path=str(Path(td) / "vault.jsonl"))
        for i in range(40):
            vault.add(_window(f"kalshi-900-{i}", outcome="up" if i % 2 == 0 else "down"))
        matrix = CounterfactualMatrix(vault)
        scanner = HorizonScanner(vault, forecast_path=str(Path(td) / "forecast.json"))
        scanner.forecast_next_5()
        reports_dir = str(Path(td) / "reports")

        # Offline: unreachable Ollama -> deterministic fallback still writes a report.
        offline = BriefGenerator(
            vault, matrix, scanner, reports_dir=reports_dir,
            ollama_url="http://127.0.0.1:1/api/generate",
        )
        out = asyncio.run(offline.generate())
        prompt_path = Path(out["prompt"])
        assert prompt_path.exists()
        text = prompt_path.read_text(encoding="utf-8")
        assert "Self-Healing Prompt for Gemini / Cline" in text
        assert "Counterfactual matrix winners" in text
        assert "Recommended action" in text

        # Online: a reachable Ollama returns a synthesis; the prompt still populates.
        async def _fake_ollama(prompt: str) -> str:
            return "1. widen maker offset; 2. adopt tp 0.26; 3. fade retail."

        async def _online() -> dict[str, str]:
            online = BriefGenerator(
                vault, matrix, scanner, reports_dir=reports_dir,
                ollama_url="http://127.0.0.1:11434/api/generate",
            )
            online._ollama_generate = _fake_ollama  # type: ignore[method-assign]
            return await online.generate()

        out2 = asyncio.run(_online())
        text2 = Path(out2["prompt"]).read_text(encoding="utf-8")
        assert "widen maker offset" in text2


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

