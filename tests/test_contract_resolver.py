"""Tests: live Kalshi contract resolution + the 1-Click Strike Selector.

Covers the Part 2 deliverable that turns a free-text DUNECALLS whale call into ONE
concrete Kalshi contract (ticker + live ask) before the dual executor fires a live
order on both wallets.

The regression this module locks down: "the whale call never routed to a live
Kalshi order because the contract could not be resolved."  Every assertion is
about a REAL resolution object: an exact ticker, a real ask in cents, or an
explicit ambiguity that demands the operator pick a strike.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from btc_edge.kings_picks import contract_resolver as cr
from btc_edge.kings_picks.signal_parser import KingsSignal


# --- stub Kalshi client ------------------------------------------------------
class _StubKalshiClient:
    """Records calls and returns canned markets/orderbook payloads."""

    def __init__(
        self,
        *,
        markets: list[dict[str, Any]] | None = None,
        orderbook: dict[str, Any] | None = None,
        market: dict[str, Any] | None = None,
        raise_on: str | None = None,
    ) -> None:
        self._markets = list(markets or [])
        self._orderbook = orderbook or {}
        self._market = market
        self._raise_on = raise_on
        self.calls: list[str] = []

    async def get_btc_markets(self) -> list[dict[str, Any]]:
        self.calls.append("get_btc_markets")
        if self._raise_on == "get_btc_markets":
            raise RuntimeError("boom")
        return list(self._markets)

    async def get_market(self, ticker: str) -> dict[str, Any]:
        self.calls.append(f"get_market:{ticker}")
        if self._raise_on == "get_market":
            raise RuntimeError("boom")
        if self._market is not None:
            return dict(self._market)
        for market in self._markets:
            if str(market.get("ticker") or "").upper() == ticker.upper():
                return dict(market)
        return {}

    async def get_markets(self, ticker: str | None = None) -> dict[str, Any]:
        self.calls.append(f"get_markets:{ticker}")
        if self._raise_on == "get_markets":
            raise RuntimeError("boom")
        for market in self._markets:
            if str(market.get("ticker") or "").upper() == str(ticker or "").upper():
                return {"markets": [dict(market)]}
        return {"markets": []}

    async def get_orderbook(self, ticker: str) -> dict[str, Any]:
        self.calls.append(f"get_orderbook:{ticker}")
        if self._raise_on == "get_orderbook":
            raise RuntimeError("boom")
        return dict(self._orderbook)


def _iso(delta_seconds: float) -> str:
    """ISO-8601 UTC timestamp ``delta_seconds`` from now (negative = past)."""
    when = datetime.now(UTC) + timedelta(seconds=delta_seconds)
    return when.isoformat().replace("+00:00", "Z")


def _market(
    ticker: str,
    *,
    status: str = "open",
    strike: float | None = None,
    strike_type: str = "greater",
    yes_ask: float | None = None,
    yes_bid: float | None = None,
    no_ask: float | None = None,
    close_in: float | None = 3600.0,
) -> dict[str, Any]:
    """Build one Kalshi-style market dict."""
    market: dict[str, Any] = {"ticker": ticker, "status": status}
    if strike is not None:
        market["strike_type"] = strike_type
        market["floor_strike" if strike_type == "greater" else "cap_strike"] = strike
    if yes_ask is not None:
        market["yes_ask_dollars"] = f"{yes_ask:.2f}"
    if yes_bid is not None:
        market["yes_bid_dollars"] = f"{yes_bid:.2f}"
    if no_ask is not None:
        market["no_ask_dollars"] = f"{no_ask:.2f}"
    if close_in is not None:
        market["close_time"] = _iso(close_in)
    return market


def _window_market(ticker: str, *, open_in: float = -300.0, close_in: float = 600.0) -> dict[str, Any]:
    """A KXBTC15M up/down binary window that is currently open."""
    market = _market(ticker, yes_ask=0.55, yes_bid=0.53, close_in=close_in)
    market["open_time"] = _iso(open_in)
    return market


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


# --- 1) explicit ticker ------------------------------------------------------
def test_explicit_ticker_resolves_to_that_contract():
    ticker = "KXBTCD-26NOV0812-T75699.99"
    client = _StubKalshiClient(
        markets=[_market(ticker, strike=75699.99, yes_ask=0.63, yes_bid=0.61)]
    )
    signal = KingsSignal(
        side="yes", ticker=ticker, max_entry_price=0.636, contract_type="15m"
    )

    result = _run(cr.resolve_live_kalshi_contract(client, signal))

    assert result.resolved is True
    assert result.ticker == ticker
    assert result.side == "yes"
    assert result.price_cents == 63
    assert result.source == cr.SOURCE_EXPLICIT_TICKER
    assert "explicit whale ticker" in result.reason


def test_explicit_ticker_closed_market_is_not_resolved():
    ticker = "KXBTCD-26NOV0812-T75699.99"
    client = _StubKalshiClient(
        markets=[_market(ticker, status="closed", yes_ask=0.63, yes_bid=0.61)]
    )
    signal = KingsSignal(side="yes", ticker=ticker, max_entry_price=0.636)

    result = _run(cr.resolve_live_kalshi_contract(client, signal))

    assert result.resolved is False
    assert result.ticker == ticker
    assert "not an open market" in result.reason


def test_explicit_ticker_falls_back_to_orderbook_when_market_has_no_quote():
    ticker = "KXBTCD-26NOV0812-T75699.99"
    client = _StubKalshiClient(
        markets=[_market(ticker, strike=75699.99)],
        orderbook={
            "orderbook_fp": {
                "yes_dollars": [["0.61", "500"]],
                "no_dollars": [["0.37", "500"]],
            }
        },
    )
    signal = KingsSignal(side="yes", ticker=ticker, max_entry_price=0.636)

    result = _run(cr.resolve_live_kalshi_contract(client, signal))

    assert result.resolved is True
    assert result.price_cents == 63
    assert "orderbook" in result.reason


# --- 2) strike matching ------------------------------------------------------
def test_strike_match_picks_the_greater_market_for_yes():
    client = _StubKalshiClient(
        markets=[
            _market("KXBTCD-GREATER-75700", strike=75700.0, strike_type="greater",
                    yes_ask=0.61, yes_bid=0.59),
            _market("KXBTCD-LESS-75600", strike=75600.0, strike_type="less",
                    yes_ask=0.44, yes_bid=0.42),
        ]
    )
    signal = KingsSignal(side="yes", strike_price=75699.99, max_entry_price=0.636)

    result = _run(cr.resolve_live_kalshi_contract(client, signal))

    assert result.resolved is True
    assert result.ticker == "KXBTCD-GREATER-75700"
    assert result.source == cr.SOURCE_STRIKE_ABOVE
    assert result.price_cents == 61


def test_strike_match_picks_the_less_market_for_no():
    client = _StubKalshiClient(
        markets=[
            _market("KXBTCD-GREATER-75700", strike=75700.0, strike_type="greater",
                    yes_ask=0.61, yes_bid=0.59),
            # The "less" (below) rung nearest the 75699.99 whale strike is 75700,
            # within the tightened $25-40 ambiguity band (the old $327 band made a
            # 75600 rung match a 75699.99 call, firing the wrong contract).
            _market("KXBTCD-LESS-75700", strike=75700.0, strike_type="less",
                    yes_ask=0.44, yes_bid=0.42),
        ]
    )
    signal = KingsSignal(side="no", strike_price=75699.99, max_entry_price=0.40)

    result = _run(cr.resolve_live_kalshi_contract(client, signal))

    assert result.resolved is True
    assert result.ticker == "KXBTCD-LESS-75700"
    assert result.source == cr.SOURCE_STRIKE_BELOW


def test_strike_far_from_every_market_is_ambiguous():
    client = _StubKalshiClient(
        markets=[
            _market("KXBTCD-GREATER-75700", strike=75700.0, strike_type="greater",
                    yes_ask=0.61, yes_bid=0.59),
            _market("KXBTCD-LESS-75600", strike=75600.0, strike_type="less",
                    yes_ask=0.44, yes_bid=0.42),
        ]
    )
    signal = KingsSignal(side="yes", strike_price=10_000.0, max_entry_price=0.50)

    result = _run(cr.resolve_live_kalshi_contract(client, signal))

    assert result.resolved is False
    assert result.ambiguous is True
    assert result.source == cr.SOURCE_NONE
    assert len(result.candidates) >= 1
    assert "no market within" in result.reason


# --- 3) 15m window -----------------------------------------------------------
def test_15m_window_resolves_when_no_strike_or_ticker():
    client = _StubKalshiClient(markets=[_window_market("KXBTC15M-26NOV081215")])
    signal = KingsSignal(side="yes", max_entry_price=0.60, contract_type="15m")

    result = _run(cr.resolve_live_kalshi_contract(client, signal))

    assert result.resolved is True
    assert result.ticker == "KXBTC15M-26NOV081215"
    assert result.source == cr.SOURCE_15M_WINDOW
    assert result.price_cents == 55


def test_no_markets_returns_unresolved():
    client = _StubKalshiClient(markets=[])
    signal = KingsSignal(side="yes", max_entry_price=0.60)

    result = _run(cr.resolve_live_kalshi_contract(client, signal))

    assert result.resolved is False
    assert result.source == cr.SOURCE_NONE
    assert "no live BTC markets" in result.reason


def test_whale_cap_fallback_when_no_quote_anywhere():
    client = _StubKalshiClient(markets=[_window_market("KXBTC15M-26NOV081215")])
    # Strip every quote so only tier 4 (the whale's own cap) can price the call.
    client._markets[0].pop("yes_ask_dollars", None)
    client._markets[0].pop("yes_bid_dollars", None)
    signal = KingsSignal(side="yes", max_entry_price=0.50, contract_type="15m")

    result = _run(cr.resolve_live_kalshi_contract(client, signal))

    assert result.resolved is True
    assert result.price_cents == 50
    assert "whale_cap_fallback" in result.reason


# --- 4) the 1-Click Strike Selector ------------------------------------------
def _ambiguous_resolution() -> cr.LiveContractResolution:
    return cr.LiveContractResolution(
        side="yes",
        contract_type="60m",
        strike_label="$75,699.99",
        strike_price=75699.99,
        ambiguous=True,
        reason="no market within $378 of the $75,699.99 whale strike",
        candidates=(
            {"ticker": "KXBTCD-GREATER-75700", "strike_label": "$75,700.00", "side": "yes"},
            {"ticker": "KXBTCD-LESS-75600", "strike_label": "$75,600.00", "side": "yes"},
        ),
    )


def test_selector_builds_one_button_per_candidate():
    buttons = cr.build_strike_selector_buttons(_ambiguous_resolution(), "CALL-123")

    assert len(buttons) == 2
    assert buttons[0]["text"] == "$75,700.00 YES"
    assert buttons[0]["callback_data"] == "strike_sel:CALL-123:KXBTCD-GREATER-75700"


def test_selector_callback_data_never_exceeds_telegram_limit():
    long_call = "C" * 90
    buttons = cr.build_strike_selector_buttons(_ambiguous_resolution(), long_call)

    for button in buttons:
        assert len(button["callback_data"].encode("utf-8")) <= 64


def test_selector_payload_parses_a_tap_and_rejects_other_callbacks():
    assert cr.selector_payload("strike_sel:CALL-1:KXBTCD-GREATER-75700") == (
        "KXBTCD-GREATER-75700"
    )
    assert cr.selector_payload("strike_sel:KXBTC15M-26NOV081215") == "KXBTC15M-26NOV081215"
    # Anything that is not a selector tap falls through to the other handlers.
    for other in ("w_cfg:ADMIN:lock", "wl_force:ADMIN:CALL-1", "", "strike_sel:"):
        assert cr.selector_payload(other) is None


def test_selector_message_states_that_no_order_was_fired():
    text = cr.format_strike_selector_message(_ambiguous_resolution(), call_id="CALL-123")

    assert "AMBIGUOUS STRIKE" in text
    assert "ONE-TAP PICK REQUIRED" in text
    assert "$75,699.99" in text
    assert "KXBTCD-GREATER-75700" in text
    assert "KXBTCD-LESS-75600" in text
    assert "No order was fired" in text
    assert "NOT guessed" in text


def test_selector_message_handles_an_empty_candidate_list():
    resolution = cr.LiveContractResolution(side="no", ambiguous=True, reason="no markets")

    text = cr.format_strike_selector_message(resolution)

    assert "HOLD the call" in text
    assert "No order was fired" in text


# --- 5) resolution object semantics ------------------------------------------
def test_resolved_requires_ticker_price_and_no_ambiguity():
    assert cr.LiveContractResolution().resolved is False
    # Ticker + price but flagged ambiguous -> still not resolvable.
    assert (
        cr.LiveContractResolution(ticker="T", price_cents=50, ambiguous=True).resolved
        is False
    )
    # Ticker but no live price -> not resolvable.
    assert cr.LiveContractResolution(ticker="T").resolved is False
    assert cr.LiveContractResolution(ticker="T", price_cents=50).resolved is True


def test_summary_never_leaks_the_raw_call_text():
    resolution = _ambiguous_resolution()
    summary = resolution.summary()

    assert summary["ticker"] is None
    assert summary["ambiguous"] is True
    assert summary["candidates"] == 2
    # No field carries the raw Discord payload.
    for value in summary.values():
        assert "discord" not in str(value).lower()


# --- 6) the selector tap: payload safety + the live listener handler ----------
def test_selector_callback_keeps_the_ticker_when_the_call_id_is_too_long():
    """A long call id must never truncate the TICKER -- the tap needs it intact."""
    buttons = cr.build_strike_selector_buttons(_ambiguous_resolution(), "C" * 90)
    first = buttons[0]["callback_data"]

    assert len(first.encode("utf-8")) <= 64
    assert first == "strike_sel:KXBTCD-GREATER-75700"
    assert cr.selector_payload(first) == "KXBTCD-GREATER-75700"
    # The call id was dropped, so the listener must fall back to the ticker key.
    assert cr.selector_call_id(first) is None


def test_selector_call_id_parses_the_call_id_and_rejects_other_callbacks():
    assert cr.selector_call_id("strike_sel:CALL-1:KXBTCD-GREATER-75700") == "CALL-1"
    assert cr.selector_call_id("strike_sel:KXBTCD-GREATER-75700") is None
    for other in ("w_cfg:ADMIN:lock", "wl_force:ADMIN:CALL-1", "", "strike_sel:"):
        assert cr.selector_call_id(other) is None


class _StubExecutor:
    """Records every ``execute`` call so a selector tap can be asserted."""

    def __init__(self) -> None:
        self.executed: list[Any] = []

    async def execute(self, signal: Any, **_kwargs: Any) -> dict[str, Any]:
        self.executed.append(signal)
        return {"status": "executed", "ticker": getattr(signal, "ticker", "")}


class _NoopLogger:
    def log_signal(self, *_a: Any, **_k: Any) -> int:
        return 0

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        return []

    def close(self) -> None:
        return None


class _NoopGrader:
    def record(self, *_a: Any, **_k: Any) -> None:
        return None

    def close(self) -> None:
        return None


async def _noop_send(_text: str, _markup: dict | None = None, **_kw: Any) -> None:
    return None


class _AlwaysActive:
    """Stub for ``KINGS_PICKS_ACTIVE`` so the listener runs the LIVE branch."""

    active = True


def _make_listener(
    executor: Any,
    tmp_path: Any,
    *,
    send_telegram: Any = None,
    active_flag: Any = None,
) -> Any:
    """A real ``DiscordKingsListener`` wired to a stub executor (no network)."""
    from btc_edge.kings_picks.discord_listener import DiscordKingsListener
    from btc_edge.kings_picks.state import KingsPicksConfig, set_kings_config

    cfg = KingsPicksConfig(path=tmp_path / "kings_picks_config.json")
    cfg.data["active"] = True
    cfg.data["sound_enabled"] = False
    cfg.data["exp_mode"] = "micro"
    set_kings_config(cfg)
    return DiscordKingsListener(
        cfg,
        executor=executor,
        logger=_NoopLogger(),
        grader=_NoopGrader(),
        send_telegram=send_telegram or _noop_send,
        active_flag=active_flag or _AlwaysActive(),
        port=0,
        last_seen_path=tmp_path / "last_seen.json",
    )


def test_listener_selector_tap_fires_the_chosen_ticker(tmp_path: Any):
    """A 1-Click tap must execute the EXACT contract the operator picked."""
    executor = _StubExecutor()
    listener = _make_listener(executor, tmp_path)
    signal = KingsSignal(side="yes", contract_type="15m", strike_price=75700.0)
    listener._held_signals["KXBTC15M|yes"] = signal
    listener._held_selectors["KXBTCD-GREATER-75700"] = signal

    outcome = _run(
        listener.handle_strike_selector_callback(
            "strike_sel:KXBTC15M|yes:KXBTCD-GREATER-75700"
        )
    )

    assert outcome["status"] == "executed"
    assert len(executor.executed) == 1
    assert executor.executed[0].ticker == "KXBTCD-GREATER-75700"
    # The hold is consumed so a second tap can never double-fire.
    assert listener._held_signals == {}
    assert listener._held_selectors == {}


def test_listener_selector_tap_falls_back_to_the_ticker_key(tmp_path: Any):
    """When the payload dropped the call id, the ticker key still resolves it."""
    executor = _StubExecutor()
    listener = _make_listener(executor, tmp_path)
    signal = KingsSignal(side="yes", contract_type="15m", strike_price=75700.0)
    listener._held_selectors["KXBTCD-GREATER-75700"] = signal

    outcome = _run(
        listener.handle_strike_selector_callback("strike_sel:KXBTCD-GREATER-75700")
    )

    assert outcome["status"] == "executed"
    assert executor.executed[0].ticker == "KXBTCD-GREATER-75700"


def test_listener_selector_tap_for_an_unknown_strike_is_refused(tmp_path: Any):
    """An expired/unknown tap fires NOTHING -- real money is never guessed."""
    executor = _StubExecutor()
    listener = _make_listener(executor, tmp_path)

    outcome = _run(listener.handle_strike_selector_callback("strike_sel:GHOST-TICKER"))

    assert outcome["status"] == "error"
    assert "expired" in outcome["error"]
    assert executor.executed == []


def test_listener_selector_tap_ignores_non_selector_callbacks(tmp_path: Any):
    """Wallet/force callbacks must fall through, not be treated as a strike pick."""
    executor = _StubExecutor()
    listener = _make_listener(executor, tmp_path)

    outcome = _run(listener.handle_strike_selector_callback("w_cfg:ADMIN:lock"))

    assert outcome["status"] == "error"
    assert "not a strike selector" in outcome["error"]
    assert executor.executed == []


class _AmbiguousStubClient:
    """BTC markets that straddle the whale strike -> genuine ambiguity."""

    async def get_btc_markets(self) -> list[dict[str, Any]]:
        return [
            {
                "ticker": "KXBTCD-GREATER-76000",
                "strike_type": "greater",
                "floor_strike": 76000.0,
                "status": "open",
                "yes_ask_dollars": "0.50",
                "yes_bid_dollars": "0.48",
            },
            {
                "ticker": "KXBTCD-LESS-75000",
                "strike_type": "less",
                "cap_strike": 75000.0,
                "status": "open",
                "yes_ask_dollars": "0.51",
                "yes_bid_dollars": "0.49",
            },
        ]

    async def get_markets(self, ticker: str | None = None) -> dict[str, Any]:
        return {"markets": []}

    async def get_market(self, ticker: str) -> dict[str, Any]:
        return {}

    async def get_orderbook(self, ticker: str) -> dict[str, Any]:
        return {}


def test_handle_message_holds_an_ambiguous_strike_and_never_fires(
    tmp_path: Any, monkeypatch: Any
):
    """THE Part 2 safety contract: an unresolvable strike fires NO order.

    The whale call is HELD, the group gets the hold notice, and the Admin DM gets
    the 1-Click Strike Selector with live buttons. Guessing a strike with real
    money is worse than a missed call.
    """
    from btc_edge.kings_picks import discord_listener as dl

    executor = _StubExecutor()
    sent: list[dict[str, Any]] = []

    async def _send(text: str, markup: dict | None = None, **kw: Any) -> None:
        sent.append(
            {"text": text, "markup": markup, "channel_type": kw.get("channel_type")}
        )

    listener = _make_listener(executor, tmp_path, send_telegram=_send)
    listener.kalshi_client = _AmbiguousStubClient()

    # The whale strike ($60k) is far from every live market -> ambiguous.
    signal = KingsSignal(
        side="yes", contract_type="15m", strike_price=60000.0, max_entry_price=0.55
    )
    monkeypatch.setattr(dl, "parse_kings_signal", lambda _text: signal)

    _run(listener.handle_message({"content": "whale call", "id": "1234567890"}))

    # 1) NO order was fired on either wallet.
    assert executor.executed == []
    # 2) The GROUP saw the hold notice (text only, no live buttons).
    group = [s for s in sent if s["channel_type"] == "knights_group"]
    assert group, "the group never saw the hold notice"
    assert "AMBIGUOUS STRIKE" in group[0]["text"]
    assert "No order was fired" in group[0]["text"]
    assert group[0]["markup"] is None
    # 3) The ADMIN DM got the selector WITH buttons.
    admin = [s for s in sent if s["channel_type"] == "admin_dm"]
    assert admin, "the Admin DM never got the strike selector"
    assert admin[0]["markup"] is not None
    buttons = admin[0]["markup"]["inline_keyboard"]
    assert buttons and buttons[0][0]["callback_data"].startswith("strike_sel:")
    # 4) The hold is remembered so a tap can fire it.
    assert listener._held_selectors
    assert listener._held_signals


