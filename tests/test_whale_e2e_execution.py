"""End-to-end production-path test for the whale-call execution pipeline.

This module drives the **ACTUAL ingestion handler** that production runs:

    Firefox DOM bridge  ->  POST http://127.0.0.1:4555/discord-signal
                        ->  DiscordKingsListener.handle_message(msg)
                        ->  DualKalshiExecutor.execute(signal)
                        ->  execute_whale_signal(signal)
                        ->  ADMIN  wallet: _plan_order -> _apply_wallet_sizing -> _submit_primary
                        ->  PARTNER wallet: execute_dunecalls_signal
                        ->  Telegram card to -1004487238478 (+ Admin DM on failure)

It deliberately calls ``handle_message`` — never ``compute_sizing`` or
``_submit_primary`` in isolation — so a wiring regression (a ``None`` store, a
skipped plan, a dry-run gate) fails the test the same way it fails production.

The regression this module locks down: "a whale call posts to Telegram but ZERO
orders reach either Kalshi wallet."  Every assertion below is about a REAL order
reaching a REAL ``submit_guaranteed_order`` call with a non-zero contract count.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import pytest

import btc_edge.kings_picks.wallet_store as wallet_store
from btc_edge.kings_picks.discord_listener import DiscordKingsListener
from btc_edge.kings_picks.dual_executor import (
    DualKalshiExecutor,
    KaidonnoConfig,
    PartnerConfig,
    ShipmateConfig,
)
from btc_edge.kings_picks.links import execution_failures
from btc_edge.kings_picks.partner_state import PartnerState
from btc_edge.kings_picks.signal_parser import parse_kings_signal
from btc_edge.kings_picks.state import KingsPicksConfig, set_kings_config
from btc_edge.kings_picks.wallet_store import (
    ADMIN_ACCOUNT_KEY,
    KAIDONNO_ACCOUNT_KEY,
    PARTNER_ACCOUNT_KEY,
    SHIPMATE_ACCOUNT_KEY,
    WalletConfigStore,
    WhaleScoreLedgerStore,
    ensure_wallet_configs,
)

# A real ``#knigts-calls`` rich-format message: direction header, exact contract
# ticker, whale entry cap, and the embedded Kalshi deep link.
WHALE_CALL = (
    "# ⬇️ No · $75,700\n"
    "Market `KXBTCD-26NOV0812-T75699.99`\n"
    "Entry **63.6¢**\n"
    "[↗️ Open on Kalshi](https://kalshi.com/markets/kxbtcd/kxbtcd-26nov0812-t75699)\n"
)
TICKER = "KXBTCD-26NOV0812-T75699.99"


class _SpyKalshiClient:
    """Minimal Kalshi REST double that records every real order submission."""

    def __init__(
        self,
        label: str,
        *,
        balance_cents: int,
        portfolio_cents: int = 0,
        yes_ask: float = 0.50,
        yes_bid: float = 0.48,
        fill: bool = True,
    ) -> None:
        self.label = label
        self.balance_cents = int(balance_cents)
        self.portfolio_cents = int(portfolio_cents)
        self.yes_ask = float(yes_ask)
        self.yes_bid = float(yes_bid)
        self.fill = bool(fill)
        self.orders: list[dict[str, Any]] = []
        self.market_calls: list[Any] = []

    async def get_balance(self) -> dict[str, Any]:
        return {"balance": self.balance_cents, "portfolio_value": self.portfolio_cents}

    async def get_btc_markets(self) -> list[dict[str, Any]]:
        return [
            {
                "ticker": TICKER,
                "yes_ask_dollars": f"{self.yes_ask:.2f}",
                "yes_bid_dollars": f"{self.yes_bid:.2f}",
                "close_ts": 0,
            }
        ]

    async def get_markets(self, ticker: str | None = None) -> dict[str, Any]:
        self.market_calls.append(ticker)
        return {
            "markets": [
                {
                    "ticker": ticker or TICKER,
                    "yes_ask_dollars": f"{self.yes_ask:.2f}",
                    "yes_bid_dollars": f"{self.yes_bid:.2f}",
                }
            ]
        }

    async def get_orderbook(self, ticker: str) -> dict[str, Any]:
        return {
            "orderbook_fp": {
                "yes_dollars": [[f"{self.yes_bid:.2f}", "500"]],
                "no_dollars": [[f"{1.0 - self.yes_ask:.2f}", "500"]],
            }
        }

    async def submit_guaranteed_order(self, **kwargs: Any) -> dict[str, Any]:
        self.orders.append(dict(kwargs))
        count = int(kwargs.get("count") or 0)
        return {
            "order": {
                "order_id": f"{self.label}-oid-{len(self.orders)}",
                "filled_count": count if self.fill else 0,
            }
        }

    async def get_verified_liquid_cash(self) -> float:
        return self.balance_cents / 100.0


class _AlwaysActive:
    """Stub for ``KINGS_PICKS_ACTIVE`` so the listener runs the LIVE branch."""

    active = True


class _RecordingLogger:
    """Captures ``log_signal`` calls without touching the audit SQLite DB."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def log_signal(self, signal: Any, outcome: str | None = None, **extra: Any) -> int:
        self.calls.append({"outcome": outcome, **extra})
        return len(self.calls)

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        return []

    def close(self) -> None:
        return None


class _RecordingGrader:
    """Captures ``record`` calls without touching the grader SQLite DB."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def record(self, signal: Any, ticker: str, **kwargs: Any) -> None:
        self.rows.append({"ticker": ticker, **kwargs})

    def close(self) -> None:
        return None


class _StubPartnerStateStore:
    """Partner state double so the test never mutates ``data/partner_state.json``."""

    def __init__(self, state: PartnerState) -> None:
        self._state = state

    def get(self) -> PartnerState:
        return self._state


def _install_partner_state(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> PartnerState:
    """Pin the PARTNER bot state so no test mutates ``data/partner_state.json``.

    ``monkeypatch.setattr`` only accepts a dotted string when the attribute name
    is omitted, so the CLASS object itself must be passed when patching a method.
    """
    from btc_edge.kings_picks.partner_executor import PartnerExecutor

    state = PartnerState(**overrides)
    store = _StubPartnerStateStore(state)
    monkeypatch.setattr(PartnerExecutor, "_get_state_store", lambda self: store)
    return state


def _make_config(tmp_path: Path) -> KingsPicksConfig:
    """A real ``KingsPicksConfig`` armed for LIVE execution, with sound off."""
    cfg = KingsPicksConfig(path=tmp_path / "kings_picks_config.json")
    cfg.data["active"] = True
    cfg.data["sound_enabled"] = False
    cfg.data["exp_mode"] = "micro"
    cfg.data["bridge_max_age_seconds"] = 90.0
    set_kings_config(cfg)
    return cfg


def _make_listener(
    cfg: KingsPicksConfig,
    executor: Any,
    admin_client: _SpyKalshiClient,
    sent: list[dict[str, Any]],
    tmp_path: Path,
    *,
    edits: list[dict[str, Any]] | None = None,
) -> DiscordKingsListener:
    async def _send(text: str, markup: dict | None = None, **kw: Any) -> None:
        sent.append(
            {
                "text": text,
                "markup": markup,
                "channel_type": kw.get("channel_type"),
                "parse_mode": kw.get("parse_mode"),
            }
        )

    edit_telegram = None
    if edits is not None:

        async def edit_telegram(message_id: Any, text: str, **kw: Any) -> bool:  # type: ignore[misc]
            edits.append(
                {"message_id": message_id, "text": text, "parse_mode": kw.get("parse_mode")}
            )
            return True

    return DiscordKingsListener(
        cfg,
        executor=executor,
        logger=_RecordingLogger(),
        grader=_RecordingGrader(),
        send_telegram=_send,
        edit_telegram=edit_telegram,
        kalshi_client=admin_client,
        get_spot=lambda: 95000.0,
        active_flag=_AlwaysActive(),
        port=0,
        listener_start_epoch=0.0,
        last_seen_path=tmp_path / "last_seen.json",
    )


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    admin_balance_cents: int = 976,
    partner_balance_cents: int = 16988,
    partner_enabled: bool = True,
    partner_state_enabled: bool = True,
) -> tuple[DualKalshiExecutor, _SpyKalshiClient, _SpyKalshiClient, WalletConfigStore, WhaleScoreLedgerStore]:
    """Build the real dual executor over the real seeded SQLite wallet DB."""
    # Production startup path, verbatim: chdir into the sandbox so the RELATIVE
    # default ``data/wallet_configs.db`` lands inside ``tmp_path``.
    wallet_store.reset_wallet_stores()
    monkeypatch.chdir(tmp_path)
    # Also reset the tenant registry singleton so a fresh ``data/tenants.db``
    # (empty, inside ``tmp_path``) is used — a leaked global registry would carry
    # real tenants (e.g. @skubycx) into this isolated dual-wallet test.
    from btc_edge.kings_picks import tenants as _tenants

    _tenants.reset_tenant_registry()
    ensure_wallet_configs()  # creates + seeds data/wallet_configs.db
    store = wallet_store.get_wallet_config_store()
    ledger = wallet_store.get_whale_score_store()

    # 🕒 1H WHALE GATE. ``WHALE_CALL`` above is an HOURLY ``KXBTCD`` contract and
    # the 1H Whale lane is deliberately DISARMED on seed (it fails closed, so an
    # hourly order can never fire while the operator believes the lane is OFF).
    # This module exists to prove the EXECUTION pipeline transmits real orders,
    # not to re-test the 1H gate — so arm the lane explicitly for BOTH accounts.
    for _account_key in (ADMIN_ACCOUNT_KEY, PARTNER_ACCOUNT_KEY):
        store.set_whale_hourly_enabled(_account_key, True)

    _install_partner_state(
        monkeypatch,
        enabled=partner_state_enabled,
        max_bet_usd=250.0,
    )

    admin = _SpyKalshiClient("ADMIN", balance_cents=admin_balance_cents)
    partner = _SpyKalshiClient("PARTNER", balance_cents=partner_balance_cents)
    executor = DualKalshiExecutor(
        primary_client=admin,
        partner_config=PartnerConfig(enabled=partner_enabled, alloc_pct=0.10),
        partner_client=partner,
        wallet_config_store=store,
        score_store=ledger,
        # Disable the 3rd/4th lanes so a cached ``get_settings()`` (which loads
        # ``.env`` with ``KALSHI_SHIPMATE_ENABLED=true``) can never leak a REAL
        # shipmate/kaidonno client into an isolated test run.
        shipmate_config=ShipmateConfig(enabled=False),
        kaidonno_config=KaidonnoConfig(enabled=False),
    )
    return executor, admin, partner, store, ledger


def _capture_outcomes(
    monkeypatch: pytest.MonkeyPatch, executor: DualKalshiExecutor
) -> list[dict[str, Any]]:
    """Record the real dual-executor outcome the listener received.

    ``handle_message`` returns ``None`` (the localhost bridge ignores the return
    value), so the outcome is captured at the executor boundary — the very same
    dict the listener renders into the group card and the Admin DM.
    """
    outcomes: list[dict[str, Any]] = []
    real_execute = executor.execute

    async def _spy_execute(signal: Any, **kwargs: Any) -> dict[str, Any]:
        outcome = await real_execute(signal, **kwargs)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(executor, "execute", _spy_execute)
    return outcomes


# --- 1. THE production path ------------------------------------------------


def test_whale_call_places_orders_on_both_wallets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A real Discord whale call must produce a REAL order on BOTH wallets."""
    # The parser resolves the contract before anything else happens.
    signal = parse_kings_signal(WHALE_CALL)
    assert signal is not None, "the production parser failed on a real whale call"
    assert signal.ticker == TICKER, signal.ticker
    assert signal.side == "no", signal.side
    assert signal.max_entry_price is not None and 0 < signal.max_entry_price < 1

    executor, admin, partner, store, ledger = _wire(monkeypatch, tmp_path)
    cfg = _make_config(tmp_path)
    sent: list[dict[str, Any]] = []
    listener = _make_listener(cfg, executor, admin, sent, tmp_path)

    # Drive the ACTUAL ingestion handler the localhost bridge calls.
    asyncio.run(listener.handle_message({"content": WHALE_CALL, "id": "1234567890"}))

    # --- ADMIN wallet actually submitted an order -------------------------
    assert admin.orders, "ADMIN Kalshi wallet received ZERO orders"
    a = admin.orders[0]
    assert int(a["count"]) >= 1, f"ADMIN contract count rounded to zero: {a}"
    assert a["ticker"] == TICKER, a["ticker"]
    assert a["side"] == "no", a["side"]
    assert a["action"] == "buy"
    assert 0 < float(a["price"]) < 1, a["price"]

    # --- the SLIPPAGE LADDER is actually armed --------------------------------
    # ``submit_guaranteed_order`` breaks its taker retry loop the instant
    # ``target > hard_max``. Handing it the bare starting price collapsed the
    # ladder to a single attempt, so a one-cent book move produced a bogus
    # "no liquidity within 3 cents slippage cap" and a good call never filled.
    # The hard max MUST sit at the whale's accepted ceiling (cap + slippage).
    price_cents = int(round(float(a["price"]) * 100))
    hard_max = int(a["hard_max_price_cents"])
    assert hard_max > price_cents, (
        f"hard_max_price_cents ({hard_max}) must exceed the starting price "
        f"({price_cents}c) or the taker ladder can never chase the book: {a}"
    )
    signal_for_ceiling = parse_kings_signal(WHALE_CALL)
    assert signal_for_ceiling is not None
    from btc_edge.kings_picks.executor import whale_slippage_cents

    expected_ceiling = int(
        round(
            (float(signal_for_ceiling.max_entry_price)
             + (whale_slippage_cents(signal_for_ceiling, TICKER) / 100.0)) * 100
        )
    )
    assert hard_max == expected_ceiling, (hard_max, expected_ceiling)
    # The primary wallet must pass a FULL chase (ceiling - price), never the
    # 6c default that produced "no liquidity within 6 cents slippage cap" while
    # PARTNER filled the same call.
    assert int(a["max_slippage_cents"]) == hard_max - price_cents, a["max_slippage_cents"]
    assert int(a["max_slippage_cents"]) >= 1
    assert a["maker_first"] is False

    # --- PARTNER wallet actually submitted an order -----------------------
    assert partner.orders, "PARTNER Kalshi wallet received ZERO orders"
    p = partner.orders[0]
    assert int(p["count"]) >= 1, f"PARTNER contract count rounded to zero: {p}"
    assert p["ticker"] == TICKER, p["ticker"]
    assert p["side"] == "no", p["side"]
    assert p["action"] == "buy"
    assert 0 < float(p["price"]) < 1, p["price"]

    # --- the production wallet DB exists on disk and is seeded ------------
    db_path = tmp_path / "data" / "wallet_configs.db"
    assert db_path.exists(), "data/wallet_configs.db was never created"
    with sqlite3.connect(db_path) as conn:
        accounts = {
            row[0]
            for row in conn.execute("SELECT account_key FROM wallet_configs").fetchall()
        }
    # FOUR wallets are seeded: ADMIN, PARTNER, SHIPMATE and KAIDONNO.
    assert accounts == {
        ADMIN_ACCOUNT_KEY,
        PARTNER_ACCOUNT_KEY,
        SHIPMATE_ACCOUNT_KEY,
        KAIDONNO_ACCOUNT_KEY,
    }, accounts
    admin_cfg = store.get(ADMIN_ACCOUNT_KEY)
    partner_cfg = store.get(PARTNER_ACCOUNT_KEY)
    shipmate_cfg = store.get(SHIPMATE_ACCOUNT_KEY)
    assert admin_cfg is not None and partner_cfg is not None and shipmate_cfg is not None
    assert admin_cfg.bot_enabled and partner_cfg.bot_enabled and shipmate_cfg.bot_enabled
    # Seeded production defaults: ADMIN 0% lock / 100% standard; PARTNER 40% / 50%;
    # SHIPMATE mirrors the PARTNER locked-bankroll band (40% lock / 50% standard).
    assert admin_cfg.locked_reserve_pct == 0.0
    assert admin_cfg.standard_alloc_pct == 1.0
    assert partner_cfg.locked_reserve_pct == 0.40
    assert partner_cfg.standard_alloc_pct == 0.50
    assert shipmate_cfg.locked_reserve_pct == 0.40
    assert shipmate_cfg.standard_alloc_pct == 0.50

    # --- BOTH accounts recorded an OPEN row in whale_score_ledger ---------
    open_rows = ledger.open_entries()
    by_account: dict[str, list[dict[str, Any]]] = {}
    for row in open_rows:
        by_account.setdefault(str(row["account_key"]), []).append(row)
    assert ADMIN_ACCOUNT_KEY in by_account, "ADMIN missing from whale_score_ledger"
    assert PARTNER_ACCOUNT_KEY in by_account, "PARTNER missing from whale_score_ledger"
    assert by_account[ADMIN_ACCOUNT_KEY][0]["contracts"] >= 1
    assert by_account[PARTNER_ACCOUNT_KEY][0]["contracts"] >= 1

    # --- the whale card posted to -1004487238478 ----------------------------
    assert sent, "no Telegram card was posted"
    card = sent[0]["text"]
    assert TICKER in card or "DUNECALLS" in card.upper() or "No" in card

    # --- a fully successful call must NOT page the Admin DM ---------------
    assert not [s for s in sent if s.get("channel_type") == "admin_dm"], (
        "both wallets filled but an Admin failure DM was still sent"
    )

    ledger.close()
    store.close()
    wallet_store.reset_wallet_stores()


# --- 2. PARTNER Bot OFF must never block the ADMIN wallet -------------------


def test_partner_bot_off_still_fills_admin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A paused PARTNER wallet must not stop the ADMIN wallet from trading.

    This is the fault-isolation half of the production bug: the PARTNER bot is a
    separate wallet with its own pause switch (the ``/wallet PARTNER`` panel), so
    turning it OFF may only skip the PARTNER lane. The ADMIN order must still be
    transmitted, and the skip reason must be rendered — never silent.
    """
    executor, admin, partner, store, ledger = _wire(monkeypatch, tmp_path)
    # The operator's own PARTNER pause switch, exactly as the Telegram panel sets it.
    store.set_bot_enabled(PARTNER_ACCOUNT_KEY, False)
    cfg = _make_config(tmp_path)
    sent: list[dict[str, Any]] = []
    listener = _make_listener(cfg, executor, admin, sent, tmp_path)
    outcomes = _capture_outcomes(monkeypatch, executor)

    asyncio.run(listener.handle_message({"content": WHALE_CALL, "id": "1234567890"}))

    # --- ADMIN still transmitted a real order ------------------------------
    assert admin.orders, "ADMIN wallet received ZERO orders while the PARTNER bot was OFF"
    a = admin.orders[0]
    assert int(a["count"]) >= 1, f"ADMIN contract count rounded to zero: {a}"
    assert a["ticker"] == TICKER, a["ticker"]

    # --- PARTNER transmitted NOTHING ---------------------------------------
    assert not partner.orders, "PARTNER bot was OFF but its wallet still received an order"

    assert outcomes, "the listener never reached the dual executor"
    outcome = outcomes[0]
    partner_outcome = outcome.get("partner") or {}
    assert isinstance(partner_outcome, dict), partner_outcome
    assert partner_outcome.get("status") == "disabled", partner_outcome
    assert partner_outcome.get("reason") == "wallet_paused", partner_outcome

    # --- the card renders the PARTNER skip instead of dropping it ----------
    assert sent, "no Telegram card was posted"
    card = sent[0]["text"]
    assert "PARTNER" in card, card
    assert "Bot OFF" in card, f"the paused PARTNER lane was not rendered: {card}"

    # --- the failure is surfaced for the Admin DM --------------------------
    failures = execution_failures(outcome, outcome.get("partner"))
    assert any("PARTNER" in line and "Bot OFF" in line for line in failures), failures
    # A successful ADMIN fill must never be reported as a failure.
    assert not any(line.startswith("ADMIN") for line in failures), failures

    # --- and the listener really did DM the Admin --------------------------
    dm = [s for s in sent if s.get("channel_type") == "admin_dm"]
    assert dm, "the paused PARTNER lane never reached the Admin DM"
    dm_text = dm[0]["text"]
    # ADMIN filled, so the call is NOT an execution failure — the header reports a
    # lane skip ("the call DID fire"), never "no lane traded".
    assert "LANE SKIPPED" in dm_text and "the call DID fire" in dm_text, dm_text
    assert "Bot OFF" in dm_text, dm_text
    # The old card dumped ``Raw ADMIN outcome: {"status": ...}`` as one giant
    # JSON blob — unreadable in Telegram and the exact complaint the operator
    # filed. It is now a per-lane, human-readable summary line.
    assert "Lane outcomes" in dm_text, dm_text
    assert "status=executed" in dm_text, dm_text
    assert "reason=wallet_paused" in dm_text, dm_text
    # The order id must SURVIVE sanitization. ``sanitize_outbound_text`` used to
    # eat ``#ADMIN-oid-1`` via the Discord ``#channel`` scrubber, leaving a bare
    # ``(Order )`` on the receipt.
    assert "ADMIN-oid-1" in dm_text, dm_text
    # No raw JSON braces may leak into the Admin DM.
    assert '{"status"' not in dm_text, dm_text

    # --- only the ADMIN lane wrote a ledger row ----------------------------
    accounts = {str(row["account_key"]) for row in ledger.open_entries()}
    assert accounts == {ADMIN_ACCOUNT_KEY}, accounts

    ledger.close()
    store.close()
    wallet_store.reset_wallet_stores()


# --- 3. A dead ADMIN plan must not starve the PARTNER wallet ---------------


def test_primary_plan_failure_still_fires_partner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When the shared plan fails, the PARTNER lane fires off the whale's own cap.

    ``execute_whale_signal`` resolves the contract once for both wallets. If that
    single resolve aborts (dead ADMIN equity, thin book, REST error) the PARTNER
    wallet must still be planned from ``_fallback_contract_reference`` — the
    whale's own stated ticker + entry cap — instead of the whole call dying with
    ``contract_unresolved``.
    """
    # ADMIN equity is zero, so ``_plan_order`` aborts with "no live equity".
    executor, admin, partner, store, ledger = _wire(
        monkeypatch, tmp_path, admin_balance_cents=0
    )
    cfg = _make_config(tmp_path)
    sent: list[dict[str, Any]] = []
    listener = _make_listener(cfg, executor, admin, sent, tmp_path)
    outcomes = _capture_outcomes(monkeypatch, executor)

    asyncio.run(listener.handle_message({"content": WHALE_CALL, "id": "1234567890"}))

    assert outcomes, "the listener never reached the dual executor"
    outcome = outcomes[0]

    # --- the shared plan really did fail -----------------------------------
    primary_outcome = outcome.get("primary") or {}
    assert isinstance(primary_outcome, dict), primary_outcome
    assert primary_outcome.get("status") != "planned", primary_outcome
    assert not admin.orders, "ADMIN has zero equity but an order was still transmitted"

    # --- PARTNER still fired off the fallback reference ---------------------
    assert partner.orders, "PARTNER never fired even though the fallback reference was available"
    p = partner.orders[0]
    assert p["ticker"] == TICKER, p["ticker"]
    assert p["side"] == "no", p["side"]
    assert p["action"] == "buy"
    assert int(p["count"]) >= 1, f"PARTNER contract count rounded to zero: {p}"
    # The partner fires at the LIVE resolved ask (carried through the dead ADMIN
    # plan) rather than the whale's stale entry cap. The whale's cap is preserved
    # as the hard ceiling (``hard_max_price_cents``), so the order can never exceed
    # ``cap + slippage``. A non-invented, real market price — never a guess.
    signal = parse_kings_signal(WHALE_CALL)
    assert signal is not None
    # "no"-side ask = 1 - yes_bid(0.48) = 0.52, under the 0.636 + 6c ceiling.
    assert abs(float(p["price"]) - 0.52) < 0.011, p["price"]
    assert float(p["price"]) <= signal.max_entry_price + 0.07, p["price"]
    # The shared contract reference is carried on the outcome for the card.
    assert outcome.get("ticker") == TICKER, outcome.get("ticker")

    # --- the ADMIN failure is reported (and the PARTNER fill is not) -------
    failures = execution_failures(outcome, outcome.get("partner"))
    assert any(line.startswith("ADMIN") for line in failures), failures
    assert not any(line.startswith("PARTNER") for line in failures), failures

    # --- and the listener really did DM the Admin --------------------------
    dm = [s for s in sent if s.get("channel_type") == "admin_dm"]
    assert dm, "the dead ADMIN plan never reached the Admin DM"
    dm_text = dm[0]["text"]
    # The PARTNER filled, so the call is NOT branded an execution failure — the
    # header reports a lane skip ("the call DID fire"), never "no lane traded".
    assert "LANE SKIPPED" in dm_text and "the call DID fire" in dm_text, dm_text
    # Human-readable per-lane summary replaces the old raw JSON dump.
    assert "Lane outcomes" in dm_text, dm_text
    assert "reason=no live equity" in dm_text, dm_text
    # The dead ADMIN plan's REAL reason must survive — never relabelled as
    # "insufficient unlocked cash" (the bug that sent the operator chasing an
    # empty wallet that actually held $40.03).
    assert "insufficient unlocked cash" not in dm_text.lower(), dm_text
    assert '{"status"' not in dm_text, dm_text

    accounts = {str(row["account_key"]) for row in ledger.open_entries()}
    assert accounts == {PARTNER_ACCOUNT_KEY}, accounts

    ledger.close()
    store.close()
    wallet_store.reset_wallet_stores()


# --- 4. The whale card goes out BEFORE the order ladder, then is edited ---------


def test_whale_card_is_published_before_execution_and_edited_in_place(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The card must NOT wait for the order ladder.

    The operator measured ~30s between the Discord message and the Telegram card.
    The cause was pure ordering: the card was posted only AFTER
    ``executor.execute`` returned — and that call runs a 25s resting-maker TTL
    plus up to four taker retries. The card is now published the instant the
    contract resolves and the SAME message is edited in place with the receipt,
    so the group still sees exactly ONE card but it lands in ~1s.
    """
    executor, admin, partner, store, ledger = _wire(monkeypatch, tmp_path)
    cfg = _make_config(tmp_path)
    sent: list[dict[str, Any]] = []
    edits: list[dict[str, Any]] = []
    events: list[str] = []

    real_execute = executor.execute

    async def _spy_execute(signal: Any, **kw: Any) -> dict[str, Any]:
        events.append("execute")
        return await real_execute(signal, **kw)

    monkeypatch.setattr(executor, "execute", _spy_execute)

    listener = _make_listener(cfg, executor, admin, sent, tmp_path, edits=edits)

    real_send = listener.send_telegram

    async def _send_tracked(text: str, markup: Any = None, **kw: Any) -> dict[str, Any]:
        events.append("send")
        await real_send(text, markup, **kw)
        # A real Telegram sendMessage returns the created message id; the listener
        # needs it to edit the very same card afterwards.
        return {"ok": True, "message_id": 9001}

    listener.send_telegram = _send_tracked  # type: ignore[method-assign]

    asyncio.run(listener.handle_message({"content": WHALE_CALL, "id": "1234567890"}))

    # The pre-alert was published BEFORE the order ladder ran.
    assert "send" in events and "execute" in events, events
    assert events.index("send") < events.index("execute"), (
        "the whale card was posted AFTER the order ladder — the ~30s delay is back: "
        f"{events}"
    )

    # Exactly ONE group card, and it was EDITED with the real receipt.
    group_sends = [s for s in sent if s.get("channel_type") == "knights_group"]
    assert len(group_sends) == 1, f"expected exactly one group card, got {len(group_sends)}"
    assert edits, "the pre-alert was never edited with the real receipt"
    edited = edits[0]
    assert edited["message_id"] == 9001, edited
    assert "Live Execution Receipt" in edited["text"], edited["text"]
    # The final card rides parse_mode="HTML" so the <b>/<u> banners render.
    assert edited["parse_mode"] == "HTML", edited["parse_mode"]

    ledger.close()
    store.close()
    wallet_store.reset_wallet_stores()
