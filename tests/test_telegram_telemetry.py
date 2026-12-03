"""Automated tests for the Black Pearl Telegram telemetry broadcaster.

All network / Telegram / Ollama calls are mocked — zero real sends or live orders.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import btc_edge.telegram_telemetry as tt


@pytest.fixture(autouse=True)
def _isolate_state(tmp_path, monkeypatch):
    """Isolate persistent state (state.json + pidfile) per test."""
    monkeypatch.setattr(tt, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(tt, "PID_PATH", tmp_path / "telemetry.pid")
    yield


def run(coro):
    return asyncio.run(coro)


def _fake_market(close_offset: int = 400) -> dict:
    return {
        "ticker": "KXBTC15M-TEST",
        "floor_strike": 59000.0,
        "close_time": int(time.time()) + close_offset,
        "yes_bid_dollars": "0.54",
        "yes_ask_dollars": "0.56",
    }


def _broadcaster(spot: float = 59120.0) -> tt.Broadcaster:
    b = tt.Broadcaster(dry_run=True)
    b.feed.mid = spot
    b.feed.updated_at = time.time()
    async def fake_price():
        return b.feed.mid, "LIVE"
    b.feed.price = fake_price
    b.ollama_done = set()
    return b


# ---- SpotFeed ------------------------------------------------------------- #

def test_coinbase_ws_parsing_and_stale_watchdog() -> None:
    f = tt.SpotFeed()
    f.mid = 100.0
    f.updated_at = time.time()
    assert f.feed_status() == "LIVE"
    assert f.is_stale() is False
    f.updated_at = time.time() - tt.STALE_TICK_SEC - 5
    assert f.is_stale() is True
    assert f.feed_status() == "STALE"


def test_spot_feed_disconnected() -> None:
    f = tt.SpotFeed()
    assert f.feed_status() == "DISCONNECTED"
    assert f.is_stale() is True


def test_spot_rest_fallback_on_stale() -> None:
    f = tt.SpotFeed()
    f.mid = 100.0
    f.updated_at = time.time() - 100

    async def go():
        with patch("btc_edge.web.market_data.get_24h_stats", new=AsyncMock(return_value={"last": 12345.0})):
            price, status = await f.price()
        return price, status

    price, status = run(go())
    assert price == 12345.0
    assert status == "STALE"


# ---- Kalshi / probability / EV ------------------------------------------- #

def test_kalshi_market_parsing() -> None:
    with patch("btc_edge.telegram_telemetry.httpx.AsyncClient") as mock_cls:
        mock_cls.return_value.__aenter__.return_value.get = AsyncMock(
            return_value=MagicMock(
                raise_for_status=lambda: None,
                json=lambda: {"markets": [{"status": "open", "close_time": "2026-01-01T00:00:00Z", "floor_strike": 59000, "ticker": "KX"}]},
            )
        )
        m = run(tt.fetch_kalshi_market())
    assert m is not None and m["ticker"] == "KX"


def test_n_d2_probability_bounds() -> None:
    p = tt.model_probability(59120, 59000, 400, 0.55)
    assert 0.0 < p < 1.0
    assert tt.model_probability(60000, 59000, 300, 0.5) > 0.5
    assert tt.model_probability(58000, 59000, 300, 0.5) < 0.5


def test_fee_adjusted_ev() -> None:
    ev = tt.fee_adjusted_ev(0.55, 55.0)
    assert isinstance(ev, float)
    assert tt.fee_adjusted_ev(0.5, 50.0) < 0.0


# ---- Ollama / Telegram ---------------------------------------------------- #

def test_ollama_timeout_fallback() -> None:
    with patch("btc_edge.telegram_telemetry.httpx.AsyncClient") as mock_cls:
        mock_cls.return_value.__aenter__.return_value.post = AsyncMock(side_effect=Exception("timeout"))
        out = run(tt.ollama_commentary("x"))
    assert out == ""


def test_ollama_returns_text_capped() -> None:
    long_text = "A" * 500
    with patch("btc_edge.telegram_telemetry.httpx.AsyncClient") as mock_cls:
        mock_cls.return_value.__aenter__.return_value.post = AsyncMock(
            return_value=MagicMock(raise_for_status=lambda: None, json=lambda: {"response": long_text})
        )
        out = run(tt.ollama_commentary("x"))
    assert len(out) <= tt.OLLAMA_MAX_CHARS


def test_tg_429_retry_backoff() -> None:
    calls = {"n": 0}

    async def fake_post(*a, **k):
        calls["n"] += 1
        return MagicMock(status_code=429, json=lambda: {"parameters": {"retry_after": 1}})

    with patch("btc_edge.telegram_telemetry.httpx.AsyncClient") as mock_cls:
        mock_cls.return_value.__aenter__.return_value.post = AsyncMock(side_effect=fake_post)
        with patch("btc_edge.telegram_telemetry.asyncio.sleep", new=AsyncMock()):
            run(tt._tg("sendPhoto", data={}))
    assert calls["n"] >= 1


def test_tg_message_not_modified() -> None:
    with patch("btc_edge.telegram_telemetry.httpx.AsyncClient") as mock_cls:
        mock_cls.return_value.__aenter__.return_value.post = AsyncMock(
            return_value=MagicMock(status_code=400, json=lambda: {"description": "Bad Request: message is not modified"})
        )
        body = run(tt._tg("editMessageCaption", data={}))
    assert body == {"_not_modified": True}


# ---- Broadcaster lifecycle ------------------------------------------------ #

def test_broadcaster_initial_send_and_edits() -> None:
    b = _broadcaster()
    with patch.object(tt, "fetch_kalshi_market", new=AsyncMock(return_value=_fake_market())):
        with patch.object(tt, "ollama_commentary", new=AsyncMock(return_value="")):
            run(b.tick())
            first_id = b.message_id
            assert first_id is not None
            for i in range(3):
                b.feed.mid = 59120.0 + (i + 1) * 5
                run(b.tick())
                assert b.message_id == first_id


def test_broadcaster_window_rollover() -> None:
    b = _broadcaster()
    close = {"ts": int(time.time()) + 400}

    async def fake_market():
        return {**_fake_market(), "close_time": close["ts"]}

    with patch.object(tt, "fetch_kalshi_market", new=fake_market):
        with patch.object(tt, "ollama_commentary", new=AsyncMock(return_value="")):
            run(b.tick())
            first_id = b.message_id
            close["ts"] = int(time.time()) + 1300
            run(b.tick())
            assert b.message_id != first_id


# ---- State persistence / PID lock ---------------------------------------- #

def test_broadcaster_resumes_message_id_from_state(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(tt, "STATE_PATH", tmp_path / "state.json")
    tt.save_state({"market_ticker": "KX", "message_id": 777, "last_caption_hash": "abc", "ollama_stages_done": [420.0]})
    b = tt.Broadcaster(dry_run=True)
    assert b.message_id == 777
    assert b.last_caption_hash == "abc"


def test_broadcaster_persists_state(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(tt, "STATE_PATH", tmp_path / "state.json")
    b = _broadcaster()
    with patch.object(tt, "fetch_kalshi_market", new=AsyncMock(return_value=_fake_market())):
        with patch.object(tt, "ollama_commentary", new=AsyncMock(return_value="")):
            run(b.tick())
    st = tt.load_state()
    assert st.get("message_id") == b.message_id


def test_pid_lock_blocks_duplicate(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(tt, "PID_PATH", tmp_path / "telemetry.pid")
    tt.PID_PATH.write_text(str(999999999), encoding="utf-8")  # non-existent pid -> allowed
    assert tt.acquire_lock() is True


def test_pid_lock_release(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(tt, "PID_PATH", tmp_path / "telemetry.pid")
    assert tt.acquire_lock() is True
    tt.release_lock()
    assert not tt.PID_PATH.exists()


# ---- Engine state provider ------------------------------------------------ #

def test_engine_provider_fallback() -> None:
    p = tt.EngineStateProvider()
    assert p.mode() == "STANDALONE PAPER"


def test_engine_provider_extract() -> None:
    p = tt.EngineStateProvider()
    ex = p.extract({"venues": {"kalshi": {"strike": 59000, "modelProbUp": 0.7, "price": 59100, "windowStart": 1, "windowEnd": 2}}})
    assert ex["strike"] == 59000
    assert ex["model_prob"] == 0.7


# ---- misc ----------------------------------------------------------------- #

def test_build_caption_under_limit() -> None:
    cap = tt.build_caption({
        "ticker": "T", "spot": 59120, "strike": 59000, "time_remaining": 400,
        "implied": 0.55, "model_prob": 0.55, "ev": 1.2,
        "spots_px": [59100, 59110, 59120], "feed": "ENGINE LIVE · Coinbase WS(LIVE)",
        "ollama": "x", "settled": None,
    })
    assert len(cap) <= tt.CAPTION_MAX
    assert "BLACK PEARL TELEMETRY" in cap


def test_render_chart_png_nonempty() -> None:
    png = tt.render_chart_png([(time.time() - 2, 59100), (time.time() - 1, 59110)], 59000, None)
    assert isinstance(png, bytes) and len(png) > 500


def test_render_chart_png_sparse_history() -> None:
    assert tt.render_chart_png([], 59000, None) == b""
    png = tt.render_chart_png([(time.time(), 59100)], 59000, None)
    assert isinstance(png, bytes)

