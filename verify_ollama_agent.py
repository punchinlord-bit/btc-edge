"""Standalone verification for the Ollama autonomous desk narrator + Telegram agent.

Run with:  python verify_ollama_agent.py

Exercises the non-blocking event ingestion, strict dedup, deterministic-header +
fallback-commentary combination, bidirectional user-query path, and the >6s
timeout -> deterministic-fallback guardrail. It does NOT require a live Ollama
server (it reports Ollama status gracefully and asserts the fallback path works).

Exits non-zero on any assertion failure.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
import time

from btc_edge.ml.ollama_telegram_agent import AutonomousDeskAgent

# The fallback tests intentionally point at an invalid endpoint, which logs a
# warning on every connection error; silence those so the verify output is clean.
logging.getLogger("btc_edge.ml.ollama_telegram_agent").setLevel(logging.ERROR)

# Windows console defaults to cp1252; force UTF-8 so emoji in messages can print.
for _stream in (sys.stdout, sys.stderr):
    with contextlib.suppress(Exception):
        _stream.reconfigure(encoding="utf-8")


def _agent(ollama_url: str | None = None) -> AutonomousDeskAgent:
    # No Telegram creds -> _dispatch_telegram is a no-op (pure offline unit test).
    return AutonomousDeskAgent(
        ollama_url=ollama_url or "http://127.0.0.1:9",  # invalid -> fast conn error
        ollama_model="qwen2.5-coder:7b",
        telegram_bot_token="",
        telegram_chat_id="",
    )


def _pass_event(window_id: str = "BTC-1730000000") -> dict:
    return {
        "event_type": "ROUND_PASS",
        "asset": "BTC",
        "window_id": window_id,
        "reason": "spread > threshold",
        "edge_pct": 1.2,
        "required_edge_pct": 4.5,
        "regime": "DAMPENING",
    }


async def test_1_ping() -> None:
    agent = _agent(ollama_url="http://localhost:11434")
    res = await agent.ping()
    # Reachability is informational; the test must not hard-fail when Ollama is off.
    print(f"  Ollama /api/tags: {res}")
    assert isinstance(res, dict) and ("ok" in res)


async def test_2_dedup_and_nonblocking_latency() -> None:
    agent = _agent()
    # Duplicate ROUND_PASS for the same (window_id, asset, event_type) -> blocked.
    first = agent.emit_decision_event(_pass_event())
    second = agent.emit_decision_event(_pass_event())
    assert first is True, "first ROUND_PASS should be queued"
    assert second is False, "duplicate ROUND_PASS must be dedup'd"
    assert agent.stats["events_deduped"] == 1

    # TRADE_ENTRY emit must be sub-millisecond on the caller thread.
    entry = {
        "event_type": "TRADE_ENTRY",
        "asset": "ETH",
        "window_id": "ETH-1730000000",
        "direction": "YES",
        "stake_usd": 2.04,
        "contract_price": 0.51,
        "prob_pct": 66.2,
        "implied_pct": 51.0,
        "edge_pct": 15.2,
        "sizing_rationale": "Tier-3 conviction (2.25x) on trending-up regime",
        "regime": "AMPLIFYING",
    }
    t0 = time.perf_counter()
    emitted = agent.emit_decision_event(entry)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert emitted is True
    assert elapsed_ms < 1.0, f"emit_decision_event took {elapsed_ms:.3f}ms (must be <1ms)"
    print(f"  TRADE_ENTRY emit latency: {elapsed_ms:.4f} ms")
    assert agent._queue.qsize() == 2  # ROUND_PASS + TRADE_ENTRY


async def test_3_worker_fallback_and_header() -> None:
    agent = _agent()
    # Process a ROUND_OUTCOME win through the worker path (no Telegram -> no network).
    await agent._process_event({
        "event_type": "ROUND_OUTCOME",
        "asset": "BTC",
        "window_id": "BTC-1730000000",
        "result": "WIN",
        "net_pnl_usd": 0.42,
        "session_win_rate_pct": 55.0,
        "session_pnl_usd": 3.10,
        "regime": "AMPLIFYING",
    })
    assert agent.stats["commentary_fallback"] >= 1, "offline Ollama must trigger fallback"
    msg = agent._history[-1]["message"]
    assert "[BTC] WIN | net $+0.42" in msg, f"deterministic header missing: {msg}"
    print("  Combined header + fallback:\n   ", msg.replace("\n", "\n    "))


async def test_4_user_query() -> None:
    agent = _agent()
    captured: list[str] = []

    async def _fake_dispatch(text: str) -> None:
        captured.append(text)

    agent._dispatch_telegram = _fake_dispatch  # type: ignore[method-assign]
    t0 = time.perf_counter()
    await agent._handle_user_message("Why did we size up on BTC and skip ETH?")
    elapsed = time.perf_counter() - t0
    assert captured, "user query should produce a reply"
    assert agent.stats["user_queries"] == 1
    assert "deterministic snapshot" in captured[0], "offline Ollama should answer with a snapshot"
    print(f"  user query answered in {elapsed:.3f}s (offline snapshot fallback)")


async def test_5_timeout_fallback() -> None:
    # Invalid port -> connection error fast; the fallback must be returned cleanly.
    agent = _agent(ollama_url="http://127.0.0.1:9")
    commentary = await agent._generate_commentary(_pass_event())
    assert commentary == agent._fallback_commentary(_pass_event()), "fallback string mismatch"
    assert agent.stats["commentary_fallback"] >= 1
    print(f"  timeout/conn-error fallback OK: {commentary!r}")


async def _run() -> int:
    tests = sorted(
        (n, f) for n, f in globals().items() if n.startswith("test_") and callable(f)
    )
    failures = 0
    for name, fn in tests:
        try:
            print(f"\n== {name} ==")
            await fn()
            print(f"PASS {name}")
        except AssertionError as exc:
            failures += 1
            print(f"FAIL {name}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"ERROR {name}: {exc!r}")
    print(f"\n{len(tests) - failures} passed, {failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_run()))
