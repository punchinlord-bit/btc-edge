"""End-to-end production-path test for the whale-call execution pipeline.

This module drives the **ACTUAL ingestion handler** that production runs:

    Firefox DOM bridge  ->  POST http://127.0.0.1:4555/discord-signal
                        ->  DiscordKingsListener.handle_message(msg)
                        ->  DualKalshiExecutor.execute(signal)
                        ->  execute_whale_signal(signal)
                        ->  ADMIN  wallet: _plan_order -> _apply_wallet_sizing -> _submit_primary
                        ->  every eligible MEMBER wallet (unified tenant tree):
                            execute_dunecalls_signal
                        ->  Telegram card to -1004487238478 (+ Admin DM on failure)

It deliberately calls ``handle_message`` — never ``compute_sizing`` or
``_submit_primary`` in isolation — so a wiring regression (a ``None`` store, a
skipped plan, a dry-run gate) fails the test the same way it fails production.

The regression this module locks down: "a whale call posts to Telegram but ZERO
orders reach any Kalshi wallet."  Every assertion below is about a REAL order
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
    ShipmateConfig,
)
from btc_edge.kings_picks.links import execution_failures
from btc_edge.kings_picks.signal_parser import parse_kings_signal
from btc_edge.kings_picks.state import KingsPicksConfig, set_kings_config
from btc_edge.kings_picks.wallet_store import (
    ADMIN_ACCOUNT_KEY,
    KAIDONNO_ACCOUNT_KEY,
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


#: A real Partner-status member: a tenant-vault wallet routed through the
#: unified tenant tree (register -> verified Kalshi credentials -> eligible).
MEMBER_ID = 7000000001
MEMBER_KEY = f"USER_{MEMBER_ID}"
_TEST_PEM = "-----BEGIN PRIVATE KEY-----\nTESTONLY\n-----END PRIVATE KEY-----\n"


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    admin_balance_cents: int = 976,
    member_balance_cents: int = 16988,
) -> tuple[DualKalshiExecutor, _SpyKalshiClient, _SpyKalshiClient, WalletConfigStore, WhaleScoreLedgerStore]:
    """Build the real executor over the real seeded SQLite wallet DB + tenant tree."""
    # Production startup path, verbatim: chdir into the sandbox so the RELATIVE
    # default ``data/wallet_configs.db`` / ``data/tenants.db`` land in ``tmp_path``.
    wallet_store.reset_wallet_stores()
    monkeypatch.chdir(tmp_path)
    from btc_edge.kings_picks import skubycx_wallet as _skubycx_wallet
    from btc_edge.kings_picks import tenants as _tenants

    _tenants.reset_tenant_registry()
    ensure_wallet_configs()  # creates + seeds data/wallet_configs.db
    store = wallet_store.get_wallet_config_store()
    ledger = wallet_store.get_whale_score_store()

    # Onboard ONE paying member through the REAL registry: the vault sync puts the
    # node in the unified tenant tree (pending), verified credentials flip wallet
    # auth -> ``trading_enabled`` so ``get_eligible_tenants("kings")`` routes it.
    registry = _tenants.get_tenant_registry()
    registry.register_shipmate_full(MEMBER_ID, "member_a")
    registry.set_flags(MEMBER_ID, armed=True)
    registry.save_verified_credentials(MEMBER_ID, "test-key-id", _TEST_PEM, "prod")

    admin = _SpyKalshiClient("ADMIN", balance_cents=admin_balance_cents)
    member = _SpyKalshiClient(MEMBER_KEY, balance_cents=member_balance_cents)
    monkeypatch.setattr(
        _skubycx_wallet,
        "build_tenant_client",
        lambda uid: member if int(uid) == MEMBER_ID else None,
    )

    # 🕒 1H WHALE GATE. ``WHALE_CALL`` above is an HOURLY ``KXBTCD`` contract and
    # the 1H Whale lane is deliberately DISARMED on seed (it fails closed, so an
    # hourly order can never fire while the operator believes the lane is OFF).
    # This module proves the EXECUTION pipeline transmits real orders, not the
    # 1H gate — so arm the lane explicitly for BOTH wallets.
    store.get_or_create(MEMBER_KEY)
    for _account_key in (ADMIN_ACCOUNT_KEY, MEMBER_KEY):
        store.set_whale_hourly_enabled(_account_key, True)

    executor = DualKalshiExecutor(
        primary_client=admin,
        wallet_config_store=store,
        score_store=ledger,
        # Disable the static .env lanes so a cached ``get_settings()`` (which
        # loads ``.env`` with ``KALSHI_SHIPMATE_ENABLED=true``) can never leak a
        # REAL shipmate/kaidonno client into an isolated test run.
        shipmate_config=ShipmateConfig(enabled=False),
        kaidonno_config=KaidonnoConfig(enabled=False),
    )
    return executor, admin, member, store, ledger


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


def test_whale_call_places_orders_on_admin_and_member_wallets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A real Discord whale call produces a REAL order on ADMIN and every eligible member."""
    # The parser resolves the contract before anything else happens.
    signal = parse_kings_signal(WHALE_CALL)
    assert signal is not None, "the production parser failed on a real whale call"
    assert signal.ticker == TICKER, signal.ticker
    assert signal.side == "no", signal.side
    assert signal.max_entry_price is not None and 0 < signal.max_entry_price < 1

    executor, admin, member, store, ledger = _wire(monkeypatch, tmp_path)
    cfg = _make_config(tmp_path)
    sent: list[dict[str, Any]] = []
    listener = _make_listener(cfg, executor, admin, sent, tmp_path)
    outcomes = _capture_outcomes(monkeypatch, executor)

    # Drive the ACTUAL ingestion handler the localhost bridge calls.
    asyncio.run(listener.handle_message({"content": WHALE_CALL, "id": "1234567890"}))

    # --- the member is routed by the unified tenant tree ------------------------
    from btc_edge.accounts.tenant_tree import get_eligible_tenants

    eligible = [n.tenant_id for n in get_eligible_tenants("kings")]
    assert MEMBER_KEY in eligible, eligible
    assert "PARTNER" not in eligible, eligible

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
    # ``target > hard_max``. The hard max MUST sit at the whale's accepted
    # ceiling (cap + tiered slippage), or a one-cent book move never fills.
    price_cents = int(round(float(a["price"]) * 100))
    hard_max = int(a["hard_max_price_cents"])
    assert hard_max > price_cents, (
        f"hard_max_price_cents ({hard_max}) must exceed the starting price "
        f"({price_cents}c) or the taker ladder can never chase the book: {a}"
    )
    from btc_edge.kings_picks.executor import whale_slippage_cents

    expected_ceiling = int(
        round((float(signal.max_entry_price) + (whale_slippage_cents(signal, TICKER) / 100.0)) * 100)
    )
    assert hard_max == expected_ceiling, (hard_max, expected_ceiling)
    assert int(a["max_slippage_cents"]) == hard_max - price_cents, a["max_slippage_cents"]
    assert int(a["max_slippage_cents"]) >= 1
    assert a["maker_first"] is False

    # --- the MEMBER wallet actually submitted an order on its OWN client --------
    assert member.orders, "member Kalshi wallet received ZERO orders"
    m = member.orders[0]
    assert int(m["count"]) >= 1, f"member contract count rounded to zero: {m}"
    assert m["ticker"] == TICKER, m["ticker"]
    assert m["side"] == "no", m["side"]
    assert m["action"] == "buy"
    assert 0 < float(m["price"]) < 1, m["price"]

    assert outcomes, "the listener never reached the dual executor"
    outcome = outcomes[0]
    assert "partner" not in outcome, "the retired singular partner slot resurfaced"
    assert outcome["tenants"][MEMBER_KEY]["status"] in ("filled", "executed"), outcome["tenants"]

    # --- the production wallet DB is seeded WITHOUT the retired partner slot ------
    db_path = tmp_path / "data" / "wallet_configs.db"
    assert db_path.exists(), "data/wallet_configs.db was never created"
    with sqlite3.connect(db_path) as conn:
        accounts = {
            row[0]
            for row in conn.execute("SELECT account_key FROM wallet_configs").fetchall()
        }
    assert accounts == {
        ADMIN_ACCOUNT_KEY,
        SHIPMATE_ACCOUNT_KEY,
        KAIDONNO_ACCOUNT_KEY,
        MEMBER_KEY,
    }, accounts
    admin_cfg = store.get(ADMIN_ACCOUNT_KEY)
    assert admin_cfg is not None and admin_cfg.bot_enabled
    assert admin_cfg.locked_reserve_pct == 0.0
    assert admin_cfg.standard_alloc_pct == 1.0

    # --- BOTH wallets recorded an OPEN row in whale_score_ledger ---------
    by_account: dict[str, list[dict[str, Any]]] = {}
    for row in ledger.open_entries():
        by_account.setdefault(str(row["account_key"]), []).append(row)
    assert ADMIN_ACCOUNT_KEY in by_account, "ADMIN missing from whale_score_ledger"
    assert MEMBER_KEY in by_account, "member missing from whale_score_ledger"
    assert by_account[ADMIN_ACCOUNT_KEY][0]["contracts"] >= 1
    assert by_account[MEMBER_KEY][0]["contracts"] >= 1

    # --- the whale card posted to -1004487238478 ----------------------------
    assert sent, "no Telegram card was posted"
    card = sent[0]["text"]
    assert TICKER in card or "DUNECALLS" in card.upper() or "No" in card

    # --- a fully successful call must NOT page the Admin DM ---------------
    assert not [s for s in sent if s.get("channel_type") == "admin_dm"], (
        "every wallet filled but an Admin failure DM was still sent"
    )

    ledger.close()
    store.close()
    wallet_store.reset_wallet_stores()


# --- 2. A member's Bot OFF must never block the ADMIN wallet -------------------


def test_member_bot_off_still_fills_admin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A paused member wallet must not stop the ADMIN wallet from trading.

    Each member wallet has its own pause switch (the ``/wallet`` panel), so turning
    it OFF may only skip that lane. The ADMIN order must still be transmitted and
    the skip reason must be rendered — never silent.
    """
    executor, admin, member, store, ledger = _wire(monkeypatch, tmp_path)
    store.set_bot_enabled(MEMBER_KEY, False)
    cfg = _make_config(tmp_path)
    sent: list[dict[str, Any]] = []
    listener = _make_listener(cfg, executor, admin, sent, tmp_path)
    outcomes = _capture_outcomes(monkeypatch, executor)

    asyncio.run(listener.handle_message({"content": WHALE_CALL, "id": "1234567890"}))

    assert admin.orders, "ADMIN wallet received ZERO orders while the member bot was OFF"
    a = admin.orders[0]
    assert int(a["count"]) >= 1, f"ADMIN contract count rounded to zero: {a}"
    assert a["ticker"] == TICKER, a["ticker"]

    assert not member.orders, "member bot was OFF but its wallet still received an order"

    assert outcomes, "the listener never reached the dual executor"
    outcome = outcomes[0]
    member_outcome = (outcome.get("tenants") or {}).get(MEMBER_KEY) or {}
    assert member_outcome.get("status") == "disabled", member_outcome
    assert member_outcome.get("reason") == "wallet_paused", member_outcome

    failures = execution_failures(outcome, tenants=outcome.get("tenants"))
    assert any("Bot OFF" in line for line in failures), failures
    assert not any(line.startswith("ADMIN") for line in failures), failures

    dm = [s for s in sent if s.get("channel_type") == "admin_dm"]
    assert dm, "the paused member lane never reached the Admin DM"
    dm_text = dm[0]["text"]
    assert "LANE SKIPPED" in dm_text and "the call DID fire" in dm_text, dm_text
    assert "Bot OFF" in dm_text, dm_text
    assert "Lane outcomes" in dm_text, dm_text
    assert "status=executed" in dm_text, dm_text
    assert "ADMIN-oid-1" in dm_text, dm_text
    assert '{"status"' not in dm_text, dm_text

    accounts = {str(row["account_key"]) for row in ledger.open_entries()}
    assert accounts == {ADMIN_ACCOUNT_KEY}, accounts

    ledger.close()
    store.close()
    wallet_store.reset_wallet_stores()


# --- 3. A dead ADMIN plan must not starve the member wallets ------------------


def test_primary_plan_failure_still_fires_member(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When the shared plan fails, every member lane fires off the whale's own cap."""
    executor, admin, member, store, ledger = _wire(
        monkeypatch, tmp_path, admin_balance_cents=0
    )
    cfg = _make_config(tmp_path)
    sent: list[dict[str, Any]] = []
    listener = _make_listener(cfg, executor, admin, sent, tmp_path)
    outcomes = _capture_outcomes(monkeypatch, executor)

    asyncio.run(listener.handle_message({"content": WHALE_CALL, "id": "1234567890"}))

    assert outcomes, "the listener never reached the dual executor"
    outcome = outcomes[0]

    primary_outcome = outcome.get("primary") or {}
    assert isinstance(primary_outcome, dict), primary_outcome
    assert primary_outcome.get("status") != "planned", primary_outcome
    assert not admin.orders, "ADMIN has zero equity but an order was still transmitted"

    assert member.orders, "the member never fired even though the fallback reference was available"
    m = member.orders[0]
    assert m["ticker"] == TICKER, m["ticker"]
    assert m["side"] == "no", m["side"]
    assert m["action"] == "buy"
    assert int(m["count"]) >= 1, f"member contract count rounded to zero: {m}"
    signal = parse_kings_signal(WHALE_CALL)
    assert signal is not None
    # "no"-side ask = 1 - yes_bid(0.48) = 0.52, under the 0.636 + slippage ceiling.
    assert abs(float(m["price"]) - 0.52) < 0.011, m["price"]
    assert float(m["price"]) <= signal.max_entry_price + 0.16, m["price"]
    assert outcome.get("ticker") == TICKER, outcome.get("ticker")

    failures = execution_failures(outcome, tenants=outcome.get("tenants"))
    assert any(line.startswith("ADMIN") for line in failures), failures
    assert len(failures) == 1, failures

    dm = [s for s in sent if s.get("channel_type") == "admin_dm"]
    assert dm, "the dead ADMIN plan never reached the Admin DM"
    dm_text = dm[0]["text"]
    assert "LANE SKIPPED" in dm_text and "the call DID fire" in dm_text, dm_text
    assert "Lane outcomes" in dm_text, dm_text
    assert "reason=no live equity" in dm_text, dm_text
    assert "insufficient unlocked cash" not in dm_text.lower(), dm_text
    assert '{"status"' not in dm_text, dm_text

    accounts = {str(row["account_key"]) for row in ledger.open_entries()}
    assert accounts == {MEMBER_KEY}, accounts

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
    executor, admin, _member, store, ledger = _wire(monkeypatch, tmp_path)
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
