"""Exit/close lane tests: POSITION SOLD alert + sell execution + flip/guard cases.

Covers:
  (a) "Closed" / "Partly closed" sell calls that match a prior 15-minute BTC
      position, sell it, and render a "POSITION SOLD" Telegram alert with emojis
      and directional indicators.
  (b) a position flip/switch (exit + "switching sides") that brands the alert 🔄.
  (c) no-open-position, duplicate (cooldown) and order-failure edge cases.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from btc_edge.kings_picks.dual_executor import DualKalshiExecutor
from btc_edge.kings_picks.links import format_exit_receipt
from btc_edge.kings_picks.signal_parser import (
    ACTION_EXIT,
    ACTION_OPEN,
    EXIT_FULL,
    EXIT_PARTIAL,
    is_flip_exit,
    parse_kings_signal,
)

TICKER = "KXBTC15M-26NOV251115-15"


# --- 1. signal parsing & classification ------------------------------------


def test_closed_parses_as_full_exit_with_caller():
    sig = parse_kings_signal(f"@Knight\nClosed 4:15 PM\nMarket `{TICKER}`")
    assert sig is not None
    assert sig.action == ACTION_EXIT
    assert sig.exit_mode == EXIT_FULL
    assert sig.caller == "@Knight"
    assert sig.ticker == TICKER
    assert is_flip_exit(sig) is False


def test_partly_closed_parses_as_partial_exit():
    sig = parse_kings_signal(f"@Knight\nPartly closed\nMarket `{TICKER}`")
    assert sig is not None
    assert sig.action == ACTION_EXIT
    assert sig.exit_mode == EXIT_PARTIAL
    assert is_flip_exit(sig) is False


def test_switch_parses_as_flip():
    sig = parse_kings_signal(f"# \u2b06\ufe0f Up\nClosed, switching sides\nMarket `{TICKER}`")
    assert sig is not None
    assert sig.action == ACTION_EXIT
    assert is_flip_exit(sig) is True
    assert sig.side == "yes"


# --- 2. format_exit_receipt (POSITION SOLD alert) ---------------------------


def test_receipt_full_sold_with_direction_and_emoji():
    sig = parse_kings_signal(
        f"@Knight\n# \u2b07\ufe0f Down\nClosed\nMarket `{TICKER}`\nEntry 60-65\u00a2\nExit 80-85\u00a2"
    )
    assert sig is not None
    result = {
        "exit_mode": "full",
        "ticker": TICKER,
        "side": sig.side,
        "is_flip": False,
        "admin": {"status": "filled", "contracts": 5, "side": "no", "price": 0.77},
    }
    text = format_exit_receipt(result, sig)
    assert "POSITION SOLD" in text
    assert "\u2b07\ufe0f DOWN" in text
    assert "\U0001f534" in text  # 🔴
    assert "BTC 15-Minute" in text
    assert "@Knight" in text
    assert "Entry 65\u00a2" in text
    assert "Exit 80-85\u00a2" in text
    assert "FILLED 5x NO" in text


def test_receipt_partial_sold():
    sig = parse_kings_signal(f"@Knight\nPartly closed\nMarket `{TICKER}`")
    assert sig is not None
    result = {
        "exit_mode": "partial",
        "ticker": TICKER,
        "side": "",
        "is_flip": False,
        "admin": {"status": "filled", "contracts": 3, "side": "yes", "price": 0.62},
    }
    text = format_exit_receipt(result, sig)
    assert "PARTIAL POSITION SOLD" in text


def test_receipt_flip_sold():
    sig = parse_kings_signal(f"# \u2b06\ufe0f Up\nClosed, switching sides\nMarket `{TICKER}`")
    assert sig is not None
    result = {
        "exit_mode": "full",
        "ticker": TICKER,
        "side": sig.side,
        "is_flip": True,
        "admin": {"status": "filled", "contracts": 4, "side": "yes", "price": 0.58},
    }
    text = format_exit_receipt(result, sig)
    assert "POSITION SOLD" in text
    assert "FLIP" in text
    assert "\U0001f504" in text  # 🔄
    assert "\u2b06\ufe0f UP" in text
    assert "\U0001f7e2" in text  # 🟢


# --- 3. execute_exit_signal (sell execution) --------------------------------


class _FakeClient:
    def __init__(self, positions: list[dict[str, Any]] | None = None, *, fail: bool = False):
        self.positions = positions or []
        self.fail = fail
        self.orders: list[Any] = []

    async def get_positions(self, limit: int = 200) -> dict[str, Any]:
        return {"market_positions": self.positions}

    async def get_orderbook(self, ticker: str) -> dict[str, Any]:
        return {}  # empty book -> _exit_limit_price falls back to the exit band

    async def create_order(self, ticker: str, side: str, action: str, count: int, price: float, **kwargs: Any):
        self.orders.append((ticker, side, action, count, price, kwargs))
        if self.fail:
            raise RuntimeError("sell rejected")
        return {"order": {"order_id": f"{side}-oid-1", "status": "executed", "filled_count": count}}


def _exit_executor(client: _FakeClient) -> DualKalshiExecutor:
    ex = DualKalshiExecutor.__new__(DualKalshiExecutor)
    ex._exit_clients_override = {"ADMIN": client}
    ex._exit_active_ticker_override = TICKER
    return ex


def test_exit_sells_matched_position():
    client = _FakeClient(positions=[{"ticker": TICKER, "position": 5}])
    ex = _exit_executor(client)
    sig = parse_kings_signal(f"@Knight\nClosed\nMarket `{TICKER}`\nExit 80-85\u00a2")
    assert sig is not None
    result = asyncio.run(ex.execute_exit_signal(sig))
    assert result["status"] == "ok"
    assert result["admin"]["status"] == "filled"
    assert result["admin"]["contracts"] == 5
    assert len(client.orders) == 1
    ticker, side, action, count, price, kwargs = client.orders[0]
    assert action == "sell"
    assert count == 5
    assert kwargs.get("reduce_only") is True
    assert price == 0.77  # exit band 80¢ - 3¢ offset


def test_exit_no_open_position_skips():
    client = _FakeClient(positions=[])
    ex = _exit_executor(client)
    sig = parse_kings_signal(f"@Knight\nClosed\nMarket `{TICKER}`")
    assert sig is not None
    result = asyncio.run(ex.execute_exit_signal(sig))
    assert result["admin"]["status"] == "skipped"
    assert result["admin"]["reason"] == "no_open_position"
    assert client.orders == []


def test_exit_duplicate_cooldown_blocks():
    client = _FakeClient(positions=[{"ticker": TICKER, "position": 5}])
    ex = _exit_executor(client)
    sig = parse_kings_signal(f"@Knight\nClosed\nMarket `{TICKER}`\nExit 80\u00a2")
    assert sig is not None
    first = asyncio.run(ex.execute_exit_signal(sig))
    assert first["status"] == "ok"
    second = asyncio.run(ex.execute_exit_signal(sig))
    assert second["status"] == "skipped"
    assert second["reason"] == "exit_cooldown_active"
    assert len(client.orders) == 1  # only the first sell went out


def test_exit_sell_failure_reports_error():
    client = _FakeClient(positions=[{"ticker": TICKER, "position": 5}], fail=True)
    ex = _exit_executor(client)
    sig = parse_kings_signal(f"@Knight\nClosed\nMarket `{TICKER}`\nExit 80\u00a2")
    assert sig is not None
    result = asyncio.run(ex.execute_exit_signal(sig))
    assert result["admin"]["status"] == "error"
    assert result["admin"]["reason"] == "sell_failed"


def test_partial_sell_when_configured(monkeypatch):
    monkeypatch.setenv("WHALE_EXIT_ALWAYS_FULL", "false")
    client = _FakeClient(positions=[{"ticker": TICKER, "position": 5}])
    ex = _exit_executor(client)
    sig = parse_kings_signal(f"@Knight\nPartly closed\nMarket `{TICKER}`\nExit 80\u00a2")
    assert sig is not None
    result = asyncio.run(ex.execute_exit_signal(sig))
    assert result["admin"]["status"] == "filled"
    assert result["admin"]["contracts"] == 3  # 50% of 5 = ceil(2.5) = 3


# --- 4. flip follow-up entry (guarded, opt-in) ------------------------------


def test_flip_followup_places_opposite_entry():
    from btc_edge.kings_picks.discord_listener import DiscordKingsListener

    listener = DiscordKingsListener.__new__(DiscordKingsListener)
    placed: list[Any] = []

    class _Exec:
        async def execute_whale_signal(self, sig: Any) -> dict[str, Any]:
            placed.append(sig)
            return {}

    listener.executor = _Exec()
    sig = parse_kings_signal(
        f"# \u2b06\ufe0f Up\nClosed, switching sides\nMarket `{TICKER}`\nEntry 60\u00a2"
    )
    assert sig is not None
    exit_result = {"is_flip": True, "side": "yes", "admin": {"status": "filled", "contracts": 3}}
    asyncio.run(listener._followup_flip_entry(sig, exit_result))
    assert len(placed) == 1
    assert placed[0].side == "yes"
    assert placed[0].action == ACTION_OPEN
    assert placed[0].max_entry_price == 0.60


def test_flip_followup_skips_when_no_sell():
    from btc_edge.kings_picks.discord_listener import DiscordKingsListener

    listener = DiscordKingsListener.__new__(DiscordKingsListener)
    placed: list[Any] = []

    class _Exec:
        async def execute_whale_signal(self, sig: Any) -> dict[str, Any]:
            placed.append(sig)
            return {}

    listener.executor = _Exec()
    sig = parse_kings_signal(
        f"# \u2b06\ufe0f Up\nClosed, switching sides\nMarket `{TICKER}`\nEntry 60\u00a2"
    )
    assert sig is not None
    exit_result = {
        "is_flip": True,
        "side": "yes",
        "admin": {"status": "skipped", "reason": "no_open_position"},
    }
    asyncio.run(listener._followup_flip_entry(sig, exit_result))
    assert placed == []  # the exit never sold -> no opposite-side entry


