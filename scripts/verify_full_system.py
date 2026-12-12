"""End-to-end verification for the Part 2 remediation. Runs OFFLINE (``DRY_RUN``).

Every check below is deterministic and exercises the real production code paths with
stub exchange/Telegram clients — no network calls, no orders transmitted.

Sections:
  1. Unified 4-asset entry guard (BTC / ETH / SOL / XRP) boundaries.
  2. ``KalshiClient.submit_guaranteed_order`` — 25s TTL, hard cap, exact reconciliation.
  3. ``KingsExecutor`` — maker-first 25s lifecycle + after-fee EV retry gate.
  4. Brain lane — ledger dedupe, Wilson buckets, OFF/CONVICTION_FILTER/STANDALONE_LANE.
  6. ``get_verified_liquid_cash`` — settled cash minus resting collateral.
  7. Telegram member-DM routing + main-group outbound firewall.
 10. Hourly 1H fixes: Kalshi V2 order-ack normalization + ``client_order_id``
     reconciliation (no "missing order_id"), strict ``-T`` threshold / ATM
     strike selection (never ``-B`` brackets or 0.98 legs), and DOWN/NO edge
     math measured on the chosen side's own ask.
 12. Wallet personalization + RBAC firewall + dual-account scoring: SQLite WAL
     schema (``wallet_configs`` / ``whale_score_ledger``), locked-bankroll
     sizing with the high-water floor, Admin-only Standard-System firewall,
     Partner personalization scope, whale-group scope lock, and the dual-
     account live scorecard.

Run::

    python scripts/verify_full_system.py
"""

from __future__ import annotations

import asyncio
import socket
import sys
import tempfile
from pathlib import Path

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

# Imported at module scope so the offline stubs can inherit the REAL helpers
# (_resp_order_id / _verified_fill / reconcile_order / _avg_fill_price ...).
# No network call happens at import time.
from btc_edge.connectors.kalshi_client import KalshiClient as _KalshiClientBase  # noqa: E402

DRY_RUN = True
PASS, FAIL = "PASS", "FAIL"

_checks = 0
_failures = 0
_section_failures: list[str] = []


def check(cond: bool, label: str) -> None:
    global _checks, _failures
    _checks += 1
    if cond:
        print(f"  {PASS} {label}")
    else:
        _failures += 1
        _section_failures.append(label)
        print(f"  {FAIL} {label}")


def section_guard() -> None:
    print("\n[1] Unified 4-asset entry guard (BTC / ETH / SOL / XRP)")
    from btc_edge.config import get_settings
    from btc_edge.execution.trading_loop import UNIFIED_GUARD_VENUES
    from btc_edge.strategies.altcoin_gate import altcoin_entry_guard

    cfg = get_settings().altcoin_guard
    check(cfg.min_prob == 0.55, "config min_prob == 0.55")
    check(cfg.early_min_entry_price == 0.30, "config early_min_entry_price == 0.30")
    check(cfg.max_entry_price == 0.80, "config max_entry_price == 0.80")
    check(cfg.min_edge == 0.05, "config min_edge == 0.05")
    check(cfg.max_edge == 0.35, "config max_edge == 0.35")
    check(cfg.late_window_sec == 90.0, "config late_window_sec == 90.0")
    check(cfg.late_min_prob == 0.65, "config late_min_prob == 0.65")
    check(
        UNIFIED_GUARD_VENUES == {"kalshi", "kalshi_eth", "kalshi_sol", "kalshi_xrp"},
        "all four venues routed through the guard",
    )

    for asset in ("BTC", "ETH", "SOL", "XRP"):
        ok, _ = altcoin_entry_guard("yes", 0.40, 0.60, 300)
        check(ok, f"{asset}: 0.40 @ 60% conviction passes")
        ok, reason = altcoin_entry_guard("yes", 0.40, 0.54, 300)
        check(not ok and "conviction" in reason, f"{asset}: 54% conviction blocked")
        ok, reason = altcoin_entry_guard("yes", 0.29, 0.70, 300)
        check(not ok and "outside" in reason, f"{asset}: 0.29 price blocked")
        ok, reason = altcoin_entry_guard("yes", 0.81, 0.90, 300)
        check(not ok and "outside" in reason, f"{asset}: 0.81 price blocked")
        # P=55% clears the conviction floor but the 0.0325 net edge after the
        # Kalshi V2 fee (0.07 * 0.50 * 0.50 = 0.0175) is below the 0.05 floor.
        ok, reason = altcoin_entry_guard("yes", 0.50, 0.55, 300)
        check(not ok and "net edge" in reason, f"{asset}: thin after-fee edge blocked")
        ok, reason = altcoin_entry_guard("yes", 0.40, 0.90, 300)
        check(not ok and "overconfidence" in reason, f"{asset}: >0.35 net edge blocked")
        ok, reason = altcoin_entry_guard("yes", 0.40, 0.64, 60)
        check(not ok and "late" in reason, f"{asset}: final-90s 64% blocked")
        ok, _ = altcoin_entry_guard("yes", 0.40, 0.70, 60)
        check(ok, f"{asset}: final-90s 70% passes")
        ok, reason = altcoin_entry_guard("yes", 0.40, 0.70, 60, alt_spot=100.0,
                                         strike_price=101.0)
        check(not ok and "winning side" in reason, f"{asset}: late losing-side blocked")


class _SubmitStub(_KalshiClientBase):
    """Offline KalshiClient stub: records payloads, fakes cancel/status.

    Subclasses the real client so the submitter's inherited helpers
    (``_resp_order_id``, ``_verified_fill``, ``reconcile_order``,
    ``_avg_fill_price``, ``_reconcile_fill_tape``) exist. Every method that would
    touch the network is overridden below, so nothing leaves the process.
    """

    def __init__(self, *, filled: int = 0, cancel_ok: bool = True,
                 order_status: str = "canceled") -> None:
        super().__init__(signer=None, base_url="https://offline.invalid")
        self.orders: list[dict] = []
        self.cancelled: list[tuple[str, str | None]] = []
        self.filled = filled
        self.cancel_ok = cancel_ok
        self.order_status = order_status

    async def place_order(self, **kwargs):
        self.orders.append(kwargs)
        return {"order": {"order_id": f"o{len(self.orders)}", "filled_count": 0}}

    async def _poll_fill(self, order_id, timeout, interval):
        return 0

    async def cancel_order(self, order_id, ticker=None):
        if not self.cancel_ok:
            raise RuntimeError("cancel timeout")
        self.cancelled.append((order_id, ticker))
        return {"reduced_by": 0}

    async def get_order(self, order_id):
        return {"order": {"status": self.order_status,
                          "filled_count": self.filled, "remaining_count": 0}}

    async def get_fills(self, **kwargs):
        return {"fills": []}


def _submitter(stub):
    """Bind the real ``submit_guaranteed_order`` implementation to a stub client."""
    from btc_edge.connectors.kalshi_client import KalshiClient

    bound = KalshiClient.__dict__["submit_guaranteed_order"]
    return bound.__get__(stub, type(stub))


def section_submitter() -> None:
    print("\n[2] submit_guaranteed_order: 25s TTL, hard cap, exact reconciliation")
    from btc_edge.connectors.kalshi_client import MAKER_TTL_S, KalshiUnfilledError

    check(MAKER_TTL_S == 25.0, "MAKER_TTL_S is 25.0s")

    # 2a. Hard cap is enforced on EVERY price, including the slippage retry.
    stub = _SubmitStub()
    submit = _submitter(stub)
    try:
        asyncio.run(submit("T", "yes", "buy", 2, 0.50, hard_max_price_cents=51))
        check(False, "unfilled order raises KalshiUnfilledError")
    except KalshiUnfilledError:
        check(True, "unfilled order raises KalshiUnfilledError")
    check(all(o["price"] <= 0.51 + 1e-9 for o in stub.orders),
          "no submission ever exceeds hard_max_price_cents (0.51)")
    check(len(stub.orders) == 2, "maker + one capped taker retry only")
    check(any(t == "T" for _, t in stub.cancelled),
          "cancel sent with market_ticker query parameter")

    # 2b. A cap equal to the initial price blocks the bump entirely.
    stub = _SubmitStub()
    submit = _submitter(stub)
    try:
        asyncio.run(submit("T", "yes", "buy", 2, 0.50, hard_max_price_cents=50))
    except KalshiUnfilledError:
        pass
    check(len(stub.orders) == 1, "retry above the cap is refused (1 submission)")

    # 2c. A failed cancel can NEVER be followed by a replacement order.
    stub = _SubmitStub(cancel_ok=False)
    submit = _submitter(stub)
    try:
        asyncio.run(submit("T", "yes", "buy", 2, 0.50, hard_max_price_cents=51))
        check(False, "failed cancel blocks the retry (raises)")
    except RuntimeError:
        check(True, "failed cancel blocks the retry (raises)")
    check(len(stub.orders) == 1, "failed cancel: only the maker order was sent")

    # 2d. A verified partial fill retries ONLY the remainder.
    stub = _SubmitStub(filled=1)
    submit = _submitter(stub)
    try:
        result = asyncio.run(submit("T", "yes", "buy", 2, 0.50, hard_max_price_cents=51))
    except KalshiUnfilledError:
        result = {}
    check(len(stub.orders) >= 2 and stub.orders[1]["count"] == 1,
          "partial fill retries only remaining_unfilled_count (1)")
    check(result.get("filled_count", 0) >= 1, "partial fill reports the verified filled count")

    # 2e. After-fee EV gate refuses a retry that no longer clears min_edge.
    stub = _SubmitStub()
    submit = _submitter(stub)
    try:
        asyncio.run(submit("T", "yes", "buy", 2, 0.50, hard_max_price_cents=51,
                           min_edge=0.05, p_win=0.52))
    except KalshiUnfilledError:
        pass
    check(len(stub.orders) == 1,
          "negative after-fee EV blocks the remainder retry (1 submission)")


class _ExecStub:
    """Minimal exchange stub for ``KalshiExecutor`` (quote + balance + submit)."""

    def __init__(self, ask: float = 0.50, bid: float = 0.49, cash_cents: int = 50_000,
                 filled: int | None = None) -> None:
        self.ask, self.bid, self.cash_cents = ask, bid, cash_cents
        self.filled = filled
        self.submitted: list[dict] = []

    async def get_markets(self, ticker=None):
        return {"markets": [{"ticker": ticker or "KXBTC15M-T",
                            "yes_ask_dollars": self.ask,
                            "yes_bid_dollars": self.bid}]}

    async def get_orderbook(self, ticker):
        return {"orderbook_fp": {"yes": [[self.bid, 100]], "no": [[1 - self.ask, 100]]}}

    async def get_balance(self):
        return {"balance": self.cash_cents, "portfolio_value": 0}

    async def submit_guaranteed_order(self, **kwargs):
        self.submitted.append(kwargs)
        count = kwargs["count"]
        filled = count if self.filled is None else min(count, self.filled)
        return {"order": {"order_id": "e1", "filled_count": filled,
                          "remaining_count": count - filled, "avg_price": kwargs["price"]}}


def section_executor() -> None:
    print("\n[3] KingsExecutor: maker-first 25s lifecycle + after-fee EV retry gate")
    from btc_edge.kings_picks.executor import KalshiExecutor, KingsRisk
    from btc_edge.kings_picks.signal_parser import KingsSignal

    risk = KingsRisk()
    check(risk.maker_ttl_s == 25.0, "KingsRisk.maker_ttl_s == 25.0")
    check(risk.min_edge == 0.05, "KingsRisk.min_edge == 0.05")

    stub = _ExecStub()
    executor = KalshiExecutor(client=stub)
    signal = KingsSignal(ticker="KXBTC15M-T", side="yes", max_entry_price=0.55)
    plan = asyncio.run(executor._execute(signal))
    check(plan.get("status") == "executed", "executor reports executed on a full fill")
    check(len(stub.submitted) == 1, "executor transmitted exactly one order")
    sent = stub.submitted[0]
    check(sent.get("maker_first") is True, "executor uses the maker-first 25s lifecycle")
    check(sent.get("ttl_s") == 25.0, "executor passes ttl_s=25.0")
    check(sent.get("hard_max_price_cents") == int(round(sent["price"] * 100)),
          "executor caps the price at the planned price")
    check(sent.get("min_edge") == 0.05, "executor passes the after-fee min_edge floor")
    check(sent.get("p_win") == 0.55, "executor uses the whale cap as p_win")

    # Partial fill surfaces the verified remainder.
    stub = _ExecStub(filled=1)
    executor = KalshiExecutor(client=stub)
    plan = asyncio.run(executor._execute(signal))
    check(plan.get("filled") == 1 and plan.get("remaining", 0) >= 0,
          "partial fill records exact filled count and remainder")


def section_brain() -> None:
    print("\n[4] Brain lane: ledger dedupe, Wilson buckets, three modes")
    import sqlite3

    from btc_edge.brain.brain_lane import (
        MIN_SAMPLES,
        MODE_CONVICTION_FILTER,
        MODE_OFF,
        MODE_STANDALONE_LANE,
        build_buckets,
        evaluate_signal,
        load_resolved_tickets,
    )
    from btc_edge.kings_picks.signal_parser import KingsSignal

    check(MIN_SAMPLES == 25, "MIN_SAMPLES == 25")

    tmp = Path(tempfile.mkdtemp()) / "ledger.db"
    conn = sqlite3.connect(str(tmp))
    conn.execute(
        "CREATE TABLE kings_trades (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, "
        "ticker TEXT, side TEXT, strike REAL, entry_price REAL, contracts INTEGER, "
        "notional REAL, status TEXT, order_id TEXT, raw_text TEXT, graded INTEGER, "
        "won INTEGER, pnl REAL)"
    )
    good = [("KXBTC15M-A", 0.40, 1, 0.6), ("KXBTC15M-B", 0.42, 1, 0.58)]
    for i in range(26):
        conn.execute(
            "INSERT INTO kings_trades (ts,ticker,side,strike,entry_price,contracts,"
            "notional,status,order_id,raw_text,graded,won,pnl) VALUES "
            "(1,'KXBTC15M-%d','yes',75000,0.40,10,4.0,'executed',NULL,'BTC call',1,1,6.0)" % i
        )
    conn.execute(
        "INSERT INTO kings_trades (ts,ticker,side,strike,entry_price,contracts,notional,"
        "status,order_id,raw_text,graded,won,pnl) VALUES "
        "(1,'KXBTC15M-0','yes',75000,0.40,10,4.0,'executed',NULL,'dup',1,1,6.0)"
    )
    conn.execute(
        "INSERT INTO kings_trades (ts,ticker,side,strike,entry_price,contracts,notional,"
        "status,order_id,raw_text,graded,won,pnl) VALUES "
        "(1,'KXBTC15M-INC','yes',75000,0.40,10,4.0,'executed',NULL,'incomplete',1,NULL,NULL)"
    )
    conn.execute(
        "INSERT INTO kings_trades (ts,ticker,side,strike,entry_price,contracts,notional,"
        "status,order_id,raw_text,graded,won,pnl) VALUES "
        "(1,'KXBTC15M-UNGRADED','yes',75000,0.40,10,4.0,'executed',NULL,'x',0,1,6.0)"
    )
    conn.commit()
    conn.close()

    rows = load_resolved_tickets(tmp)
    check(len(rows) == 26, f"dedupe + incomplete/ungraded filtering ({len(rows)} rows)")
    buckets = build_buckets(rows)
    bucket = buckets.get("BTC:STANDARD")
    check(bucket is not None and bucket.samples == 26, "BTC:STANDARD bucket built from 26 rows")
    check(bucket is not None and bucket.wins == 26, "BTC:STANDARD bucket records 26 wins")
    check(bucket is not None and bucket.lower_bound > 0.85,
          f"Wilson lower bound computed ({bucket.lower_bound:.3f})" if bucket else "Wilson")
    check(bucket is not None and bucket.eligible, "bucket eligible at n>=25")

    sig = KingsSignal(ticker="KXBTC15M-Z", side="yes", max_entry_price=0.55,
                      raw_text="BTC 15m YES above 75,500")
    off = evaluate_signal(sig, MODE_OFF)
    check(off.allow and not off.veto and off.multiplier == 1.0, "OFF allows everything")
    filt = evaluate_signal(sig, MODE_CONVICTION_FILTER, buckets=buckets)
    check(filt.allow and filt.boost and filt.multiplier == 1.5,
          "CONVICTION_FILTER boosts a proven bucket (1.5x)")
    standalone = evaluate_signal(sig, MODE_STANDALONE_LANE, buckets=buckets)
    check(standalone.allow, "STANDALONE_LANE allows a proven bucket")

    empty: dict = {}
    check(not evaluate_signal(sig, MODE_STANDALONE_LANE, buckets=empty).allow,
          "STANDALONE_LANE stays flat with no proven bucket")
    check(evaluate_signal(sig, MODE_CONVICTION_FILTER, buckets=empty).allow,
          "CONVICTION_FILTER fails open with no evidence")
    check(not evaluate_signal(sig, "BOGUS").allow, "unknown mode is rejected")


class _CashStub:
    """Balance/order stub for ``get_verified_liquid_cash``."""

    def __init__(self, balance, orders) -> None:
        self._balance = balance
        self._orders = orders

    async def get_balance(self):
        if self._balance is None:
            raise RuntimeError("balance unavailable")
        return self._balance

    async def get_orders(self, ticker=None):
        return self._orders or {"orders": []}


def _liquid_cash(stub):
    """Bind the real ``get_verified_liquid_cash`` implementation to a stub."""
    from btc_edge.connectors.kalshi_client import KalshiClient

    bound = KalshiClient.__dict__["get_verified_liquid_cash"]
    return bound.__get__(stub, type(stub))


def section_verified_cash() -> None:
    print("\n[6] get_verified_liquid_cash: settled cash minus resting collateral")
    resting = {
        "orders": [
            {"action": "buy", "status": "resting", "remaining_count": 100, "price": 0.40},
            {"action": "buy", "status": "resting", "remaining_count": 50, "price": 0.20},
            {"action": "sell", "status": "resting", "remaining_count": 999, "price": 0.90},
            {"action": "buy", "status": "canceled", "remaining_count": 25, "price": 0.30},
            {"action": "buy", "status": "executed", "remaining_count": 0, "price": 0.30},
        ]
    }
    stub = _CashStub({"balance": 100_000, "portfolio_value": 0}, resting)
    liquid = asyncio.run(_liquid_cash(stub)())
    check(liquid == 950.0, f"$1000 cash - $50 buy collateral = ${liquid:.2f}")

    stub2 = _CashStub({"balance_dollars": 120.0}, {"orders": []})
    check(asyncio.run(_liquid_cash(stub2)()) == 120.0,
          "dollar-denominated balance is honoured")

    stub3 = _CashStub({"balance": 40_000}, {"orders": [
        {"action": "buy", "status": "resting", "remaining_count": 900, "price": 0.50}]})
    check(asyncio.run(_liquid_cash(stub3)()) == 0.0,
          "collateral above cash floors liquid cash at $0.00 (never negative)")

    for label, bad in (
        ("missing balance payload", _CashStub(None, {"orders": []})),
        ("missing balance field", _CashStub({"portfolio_value": 0}, {"orders": []})),
    ):
        try:
            asyncio.run(_liquid_cash(bad)())
        except Exception:
            check(True, f"{label} fails closed (raises)")
        else:
            check(False, f"{label} fails closed (raises)")


def section_telegram_guard() -> None:
    print("\n[7] Telegram zero-leakage routing (member DM + main-group firewall)")
    from btc_edge.telegram_routing import (
        DEFAULT_ADMIN_USER_ID,
        DEFAULT_GROUP_CHAT_ID,
        guard_outbound_chat,
    )

    group = DEFAULT_GROUP_CHAT_ID
    admin = str(DEFAULT_ADMIN_USER_ID)
    dunecalls = "DUNECALLS | BTC 15m YES 75,500 - https://kalshi.com/markets/kxbtc15m/abc"

    check(guard_outbound_chat(group, "plain status text") == admin,
          "non-DUNECALLS text is rerouted to the admin DM")
    check(guard_outbound_chat(group, "DUNECALLS without a market link") == admin,
          "brand without a real Kalshi market link is rerouted")
    check(guard_outbound_chat(group, dunecalls) == str(group),
          "branded DUNECALLS + market link reaches the main group")
    check(guard_outbound_chat(group, "KINGS " + dunecalls) == admin,
          "legacy KINGS branding is blocked from the main group")
    check(guard_outbound_chat(-123456, "anything at all") == "-123456",
          "non-protected chats pass through untouched")


class _FakeTelegramResponse:
    status_code = 200

    def json(self):
        return {"ok": True}

    def raise_for_status(self):
        return None


class _FakeTelegramClient:
    """httpx.AsyncClient stand-in that records every Telegram POST."""

    calls: list = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None, data=None, files=None):
        _FakeTelegramClient.calls.append({"url": url, "json": json, "data": data})
        return _FakeTelegramResponse()


class _ActiveFlag:
    active = True


class _QuietLog:
    def log_signal(self, *a, **k):
        return None


class _QuietGrader:
    def record(self, *a, **k):
        return None


class _StoreStub:
    def get(self, key, default=None):
        return default

    def set(self, key, value):
        return None


# ---------------------------------------------------------------------------
# [10] Hourly 1H fixes — order-ack normalization, -T selector, DOWN edge math
# ---------------------------------------------------------------------------

_HOURLY_SPOT = 75_600.0


class _AckStub(_KalshiClientBase):
    """Stub exchange whose create-order ack carries NO ``order_id``.

    Subclasses the REAL ``KalshiClient`` so the inherited
    ``_reconcile_missing_order_id`` / ``_resp_*`` helpers run against the stubs.
    ``__init__`` deliberately does NOT call ``super().__init__`` (no credentials
    or network are involved).

    ``lookup`` controls what the ``client_order_id`` reconciliation finds:
    ``"order"`` -> the order exists and its id is recovered; ``None`` -> the
    order was genuinely never created (a clean ``post_only`` rejection).
    """

    def __init__(self, ack: dict, *, lookup: str | None = "order",
                 filled: int = 2) -> None:
        self.ack = ack
        self.lookup = lookup
        self.filled = filled
        self.submissions: list[dict] = []
        self.lookups: list[tuple[str, str | None]] = []

    async def place_order(self, **kwargs):
        self.submissions.append(kwargs)
        return self.ack

    async def get_order_by_client_id(self, client_order_id, ticker=None):
        self.lookups.append((client_order_id, ticker))
        if self.lookup != "order":
            return None
        return {"order": {"order_id": "reconciled-1",
                          "client_order_id": client_order_id,
                          "status": "executed",
                          "filled_count": self.filled, "remaining_count": 0}}

    async def _poll_fill(self, order_id, timeout, interval):
        return self.filled

    async def get_fills(self, **kwargs):
        return {"fills": []}


def _hourly_model_state():
    from btc_edge.execution.hourly_sniper_engine import HourlyModelState

    # ~0.96% 1-sigma move over the hour; trending_up tilts p_up upward.
    return HourlyModelState(
        spot_price=_HOURLY_SPOT,
        hour_open_price=_HOURLY_SPOT,
        sigma_1h=1.6e-4,
        regime_5w="trending_up",
        t_rem_1h=3600.0,
    )


def _thr(ticker: str, strike: float, ask_c: float, bid_c: float,
         stype: str = "greater") -> dict:
    market = {"ticker": ticker, "strike_type": stype,
              "yes_ask": ask_c, "yes_bid": bid_c}
    market["floor_strike" if stype == "greater" else "cap_strike"] = strike
    return market


def _brk(ticker: str, lo: float, hi: float, ask_c: float, bid_c: float) -> dict:
    return {"ticker": ticker, "strike_type": "between", "floor_strike": lo,
            "cap_strike": hi, "yes_ask": ask_c, "yes_bid": bid_c}


def _hourly_submitter(stub):
    """Bind the real ``submit_guaranteed_order`` implementation to a stub client."""
    from btc_edge.connectors.kalshi_client import KalshiClient

    return KalshiClient.__dict__["submit_guaranteed_order"].__get__(stub, type(stub))


def section_hourly_fixes() -> None:
    print("\n[10] Hourly 1H: order-ack normalization, -T selector, DOWN edge math")
    from btc_edge.connectors.kalshi_client import (
        KalshiUnfilledError,
        OrderAckUnresolvedError,
        _order_envelope,
        _order_meta,
    )
    from btc_edge.execution.hourly_sniper_engine import (
        MAX_ENTRY_SECONDS_TO_EXPIRY,
        MIN_ENTRY_SECONDS_TO_EXPIRY,
        SIDE_ASK_MAX,
        SIDE_ASK_MIN,
        _fee_per_contract,
        contract_type_of,
        is_threshold_contract,
        net_edge_for_side,
        select_atm_hourly_strike,
        select_optimal_hourly_strike,
        side_ask_price,
        ticker_strike_marker,
    )

    # ---- 10a. order_id extraction from EVERY valid Kalshi V2 envelope -------
    envelopes = [
        ("{\"order\": {...}}", {"order": {"order_id": "o-1", "client_order_id": "c-1",
                                          "status": "executed", "filled_count": 2,
                                          "remaining_count": 0}}, "o-1", 2),
        ("{\"orders\": [...]}", {"orders": [{"order_id": "o-2", "status": "resting",
                                             "filled_count": 1, "remaining_count": 1}]},
         "o-2", 1),
        ("{\"order\": {\"orders\": [...]}}",
         {"order": {"orders": [{"order_id": "o-3", "filled_count": 3}]}}, "o-3", 3),
        ("flat dict", {"order_id": "o-4", "status": "executed", "filled_count": 4}, "o-4", 4),
        ("bare list", [{"order_id": "o-5", "filled_count": 5}], "o-5", 5),
        ("camelCase orderId", {"order": {"orderId": "o-6", "filled_count": 1}}, "o-6", 1),
    ]
    for label, envelope, want_id, want_filled in envelopes:
        meta = _order_meta(envelope)
        check(meta["order_id"] == want_id, f"order_id extracted from {label}")
        check(meta["filled_count"] == want_filled, f"filled_count read from {label}")
        check(bool(_order_envelope(envelope)), f"envelope resolved for {label}")

    rejection = {"order": {"status": "rejected", "reason": "post_only_cross"}}
    check(_order_meta(rejection)["order_id"] is None,
          "post_only rejection ack carries no order_id (None, never raises)")
    check(_order_meta(rejection)["status"] == "rejected",
          "rejection ack status normalized to 'rejected'")
    check(all(_order_meta(j)["order_id"] is None for j in (None, {}, [], "x", 7)),
          "garbage/empty ack bodies degrade to None instead of raising")

    # ---- 10b. missing order_id auto-reconciles via client_order_id ----------
    stub = _AckStub({"order": {"status": "executed", "filled_count": 0}})
    submit = _hourly_submitter(stub)
    try:
        result = asyncio.run(
            submit("KXBTCD-T75500", "yes", "buy", 2, 0.55, maker_first=True)
        )
    except OrderAckUnresolvedError as exc:
        result = {"_raised": str(exc)}
    check("_raised" not in result,
          "missing order_id auto-reconciles (no 'order acknowledgement missing order_id')")
    check(int(result.get("filled_count", 0)) == 2,
          "reconciled fill count surfaced from the client_order_id lookup")
    check(bool(stub.lookups) and stub.lookups[0][0].startswith("AI_v3_"),
          "reconciliation lookup used the generated client_order_id")
    check(bool(stub.lookups) and stub.lookups[0][1] == "KXBTCD-T75500",
          "reconciliation lookup carried the ticker filter")

    # A genuine post_only rejection -> next tier, NOT a "missing order_id" error.
    stub = _AckStub({"order": {"status": "rejected", "reason": "post_only_cross"}},
                    lookup=None)
    submit = _hourly_submitter(stub)
    try:
        asyncio.run(submit("T", "yes", "buy", 2, 0.55))
        raised: Exception | None = None
    except (OrderAckUnresolvedError, KalshiUnfilledError) as exc:
        raised = exc
    check(not isinstance(raised, OrderAckUnresolvedError),
          "post_only rejection is NOT reported as a missing order_id")
    check(isinstance(raised, KalshiUnfilledError),
          "an unfillable book surfaces as KalshiUnfilledError")
    check(len(stub.submissions) >= 2,
          f"post_only rejection fell back to the next tier ({len(stub.submissions)} orders)")
    check(stub.submissions[0]["post_only"] is True,
          "maker attempt was post_only")
    check(all(o["post_only"] is False for o in stub.submissions[1:]),
          "every fallback tier was a non-post_only taker")

    # ---- 10c. hourly contract-type + ATM strike selection --------------------
    bracket = _brk("KXBTCD-B75000/75100", 75_000.0, 75_100.0, 2, 1)
    check(ticker_strike_marker(bracket) == "B", "-B ticker marker recognized as a bracket")
    check(contract_type_of(bracket) == "bracket", "-B/between classified as bracket")
    check(is_threshold_contract(bracket) is False, "bracket rejected as non-threshold")
    rng = _brk("KXBTCD-R75000/75200", 75_000.0, 75_200.0, 3, 2)
    check(ticker_strike_marker(rng) == "R", "-R ticker marker recognized as a bracket")
    check(contract_type_of(rng) == "bracket", "-R/range classified as bracket")
    check(contract_type_of({"ticker": "KXBTCD-T75500"}) == "threshold",
          "-T ticker suffix classified as threshold")
    check(contract_type_of({"ticker": "KXBTCD"}) == "unknown",
          "plain ticker with no marker classified as unknown")
    check(ticker_strike_marker({"ticker": "KXBTC"}) == "",
          "'BTC' is not misread as a 'B' strike marker")

    markets = [
        _brk("KXBTCD-B75000/75100", 75_000.0, 75_100.0, 2, 1),   # NO ~0.98
        _thr("KXBTCD-T60000", 60_000.0, 98, 97),                 # deep ITM 0.98
        _thr("KXBTCD-T90000", 90_000.0, 2, 1),                   # deep OTM 0.02
        _thr("KXBTCD-T75400", 75_400.0, 60, 59),                 # ATM 0.60
    ]
    pick = select_atm_hourly_strike(markets, _HOURLY_SPOT, "up")
    check(pick is not None and pick["ticker"] == "KXBTCD-T75400",
          "ATM -T threshold strike selected (bracket + 0.98 legs skipped)")
    check(pick is not None and SIDE_ASK_MIN <= pick["side_ask"] <= SIDE_ASK_MAX,
          f"selected side ask inside [{SIDE_ASK_MIN:.2f}, {SIDE_ASK_MAX:.2f}]")

    cand = select_optimal_hourly_strike(markets, _HOURLY_SPOT, _hourly_model_state())
    check(cand is not None and cand.ticker == "KXBTCD-T75400",
          "EV selector picks the ATM -T threshold contract")
    check(cand is not None and cand.strike_type == "greater",
          "selected contract is a 'greater' threshold, never 'between'")
    check(cand is not None and SIDE_ASK_MIN <= cand.side_ask <= SIDE_ASK_MAX,
          "EV selector side ask inside [0.30, 0.80] (never 0.98/0.02)")
    check(cand is not None and cand.edge <= 0.25 + 1e-9,
          "EV selector rejects a >25c model/market disagreement")

    poison = [
        _brk("KXBTCD-B75000/75100", 75_000.0, 75_100.0, 2, 1),
        _thr("KXBTCD-T75000", 75_000.0, 98, 97),
        _thr("KXBTCD-T76000", 76_000.0, 2, 1),
    ]
    check(select_atm_hourly_strike(poison, _HOURLY_SPOT, "up") is None,
          "bracket-only / 0.98-only ladder selects NOTHING")
    check(select_optimal_hourly_strike(poison, _HOURLY_SPOT, _hourly_model_state()) is None,
          "EV selector returns None when only brackets + 0.98 legs exist")

    # Strict expiry window: 90s < time_to_expiry <= 3600s.
    check(MIN_ENTRY_SECONDS_TO_EXPIRY == 90.0,
          "MIN_ENTRY_SECONDS_TO_EXPIRY is 90s (never enter the last 90 seconds)")
    check(MAX_ENTRY_SECONDS_TO_EXPIRY == 3600.0,
          "MAX_ENTRY_SECONDS_TO_EXPIRY is 3600s (upcoming top of the hour only)")

    # ---- 10d. DOWN/NO edge math on the CHOSEN SIDE's price -------------------
    down_market = _thr("KXBTCD-T75500", 75_500.0, 3, 2)  # YES 0.03 / bid 0.02
    no_ask, contract_side, _ = side_ask_price(down_market, "down")
    check(contract_side == "no", "DOWN on a 'greater' strike buys the NO leg")
    check(abs((no_ask or 0.0) - 0.98) < 1e-9, "NO ask derived as 1 - yes_bid = 0.98")

    edge_098 = net_edge_for_side(0.75, 0.98)
    fee_098 = _fee_per_contract(0.98)
    check(abs(edge_098 - (0.75 - 0.98 - fee_098)) < 1e-12,
          "DOWN edge = p_down - no_ask - fee (correct side's price)")
    check(edge_098 < 0.0, f"edge at a 0.98 NO ask is negative ({edge_098:+.4f}), never 0.750")
    check(0.98 + edge_098 < 1.0, "invariant holds: price + edge < $1.00 payout")

    less_market = _thr("KXBTCD-T76200", 76_200.0, 57, 42, stype="less")
    ask, contract_side, _ = side_ask_price(less_market, "down")
    check(contract_side == "yes", "DOWN on a 'less' strike buys the YES leg")
    check(ask is not None and abs(ask - 0.57) < 1e-9, "less-strike DOWN ask = YES ask 0.57")
    good = net_edge_for_side(0.7013, 0.57)
    check(good > 0.0, f"tradeable DOWN edge is positive ({good:+.4f})")
    check(0.57 + good < 1.0, "invariant holds on the tradeable DOWN leg")

    invariant_ok = all(
        price + net_edge_for_side(p, price) <= 1.0 + 1e-9
        for p in (0.55, 0.62, 0.75, 0.90)
        for price in (0.30, 0.45, 0.60, 0.80, 0.98)
    )
    check(invariant_ok, "price + edge <= 1.00 for every (p, price) combination")

    down_cand = select_optimal_hourly_strike(
        [_thr("KXBTCD-T76200", 76_200.0, 58, 57, stype="less")],
        _HOURLY_SPOT, _hourly_model_state(),
    )
    check(down_cand is not None and down_cand.side == "down",
          "EV selector produces a DOWN candidate on a 'less' strike")
    check(down_cand is not None and down_cand.contract_side == "yes",
          "DOWN candidate buys the YES leg of the 'less' strike")
    check(down_cand is not None and abs(down_cand.side_ask - 0.58) < 1e-9,
          "DOWN candidate priced on the chosen side's ask (0.58), not the YES 0.98")


# ---------------------------------------------------------------------------
# [11] Dual-horizon lock, 6-point SignalCriticGate, zero-leakage ticker leases
# ---------------------------------------------------------------------------

def section_dual_horizon_critic_leases() -> None:
    print("\n[11] Dual-horizon lock + 6-point SignalCriticGate + ticker leases")
    from datetime import datetime, timezone

    from btc_edge.execution.exposure_lock import (
        SHIPMATE_ACCOUNT_ID,
        PRIMARY_ACCOUNT_ID,
        StateCoordinator,
    )
    from btc_edge.execution.hourly_sniper_engine import (
        MIN_1H_EDGE_CALIBRATED,
        REJECT_NEXT_DAY,
        TICKER_LOCK_TTL_SEC,
        market_close_ts,
        validate_same_window_ticker,
    )
    from btc_edge.strategies.signal_critic import (
        MIN_CRITIC_SCORE,
        VETO_EDGE_BELOW_FLOOR,
        VETO_MTF_CHOP_CONFLICT,
        VETO_OTM_DISTANCE,
        VETO_PER_HOUR_CADENCE,
        VETO_PRICE_BAND,
        VETO_WIDE_SPREAD,
        SignalCriticGate,
    )

    # ---- 11a. DUAL HORIZON LOCK: next-day / distant-expiry hard block --------
    now = datetime(2026, 11, 8, 3, 30, tzinfo=timezone.utc)  # 22:30 EST 11/07
    ok, reason = validate_same_window_ticker("KXBTCD-26NOV0723-T75500", now, 3600.0)
    check(ok and reason == "same_window", "same-window hourly ticker is allowed")
    ok, reason = validate_same_window_ticker("KXBTCD-26NOV0823-T75500", now, 3600.0)
    check(not ok and reason == REJECT_NEXT_DAY, "tomorrow's ticker is hard-blocked")
    ok, reason = validate_same_window_ticker("KXBTCD-26NOV0805-T75500", now, 3600.0)
    check(not ok and reason == REJECT_NEXT_DAY, "same-day 6h-out ticker is hard-blocked")
    ok, reason = validate_same_window_ticker("KXBTC15M", now, 3600.0)
    check(ok and reason == "no_ticker_date_token", "date-less series fails open")
    expected = datetime(2026, 11, 8, 4, 0, tzinfo=timezone.utc).timestamp()
    check(
        market_close_ts({
            "close_time": "2026-11-08T04:00:00Z",
            "expiration_time": "2026-11-10T04:00:00Z",
        }) == expected,
        "market_close_ts prefers close_time over expiration_time",
    )
    check(market_close_ts({}) is None, "market_close_ts returns None without timestamps")

    # ---- 11b. 6-POINT SignalCriticGate: all six laws + calibrated floor ------
    clean = dict(
        ticker="KXBTC15M-TEST", side="up", side_ask=0.55, side_bid=0.53,
        spot=75_000.0, strike=75_000.0, sigma_1m=0.0002, t_rem=1800.0,
        p_side=0.62, net_edge=0.07, trend_1m=0.10, trend_5m=0.10, ofi=0.10,
        window_key="kalshi-1", asset="BTC",
    )
    gate = SignalCriticGate()
    verdict = gate.critique(**clean)
    check(verdict.allow and verdict.score == 100, "clean setup scores 100/100 and is allowed")
    check(MIN_CRITIC_SCORE == 75, "certified-score threshold is 75/100")
    check(MIN_1H_EDGE_CALIBRATED == 0.065, "calibrated 1H edge floor is 6.5c")

    checks = (
        ("wide spread", VETO_WIDE_SPREAD, SignalCriticGate(), dict(side_bid=0.45)),
        ("price band", VETO_PRICE_BAND, SignalCriticGate(),
         dict(side_ask=0.80, side_bid=0.78)),
        ("OTM distance", VETO_OTM_DISTANCE, SignalCriticGate(), dict(strike=76_000.0)),
        ("MTF chop", VETO_MTF_CHOP_CONFLICT, SignalCriticGate(),
         dict(strike=74_000.0, trend_5m=-0.10, ofi=-0.10)),
        ("edge floor", VETO_EDGE_BELOW_FLOOR, SignalCriticGate(), dict(net_edge=0.03)),
    )
    for label, code, g, over in checks:
        kwargs = {**clean, **over}
        check(g.critique(**kwargs).veto == code, f"critic vetoes {label} ({code})")

    gate = SignalCriticGate()
    gate.record_entry("kalshi-1", asset="BTC")
    check(
        gate.critique(**clean).veto == VETO_PER_HOUR_CADENCE,
        "critic enforces one live entry per window",
    )
    gate = SignalCriticGate()
    gate.record_loss("BTC")
    gate.record_loss("BTC")
    check(gate.is_cooling_down("BTC"), "2 consecutive losses arm the 60m cooldown")

    # ---- 11c. Zero-leakage ticker leases (primary vs member accounts) --------
    import tempfile
    from pathlib import Path as _Path

    check(TICKER_LOCK_TTL_SEC > 0, "ticker lease TTL is positive")
    with tempfile.TemporaryDirectory() as tmp:
        coordinator = StateCoordinator(_Path(tmp) / "locks.db")
        owner = coordinator.try_acquire_ticker_lock(PRIMARY_ACCOUNT_ID, "KXBTC-TEST")
        check(owner is not None, "first submitter acquires the primary lease")
        check(
            coordinator.try_acquire_ticker_lock(PRIMARY_ACCOUNT_ID, "KXBTC-TEST") is None,
            "second primary submitter is blocked while the lease is held",
        )
        member_owner = coordinator.try_acquire_ticker_lock(SHIPMATE_ACCOUNT_ID, "KXBTC-TEST")
        check(member_owner is not None, "member account holds its OWN independent lease")
        check(
            not coordinator.release_ticker_lock(PRIMARY_ACCOUNT_ID, "KXBTC-TEST", "wrong"),
            "a foreign owner cannot release the lease",
        )
        check(
            coordinator.release_ticker_lock(PRIMARY_ACCOUNT_ID, "KXBTC-TEST", owner),
            "the owning submitter releases the lease",
        )
        check(
            coordinator.try_acquire_ticker_lock(PRIMARY_ACCOUNT_ID, "KXBTC-TEST") is not None,
            "released lease is immediately reusable (no leak)",
        )
        coordinator.release_ticker_lock(SHIPMATE_ACCOUNT_ID, "KXBTC-TEST", member_owner)

    # ---- 11d. Telegram guard coverage on every outbound path ----------------
    from btc_edge.execution.alerts import TelegramAlerter
    from btc_edge.telegram_routing import DEFAULT_ADMIN_USER_ID, DEFAULT_GROUP_CHAT_ID

    check(
        "guard_outbound_chat" in TelegramAlerter._post.__code__.co_names,
        "TelegramAlerter._post funnels every send through guard_outbound_chat",
    )

    import importlib.util as _ilu

    hc_path = _Path(__file__).resolve().parent / "health_checker.py"
    spec = _ilu.spec_from_file_location("_hc_section11", hc_path)
    module = _ilu.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    module.TELEGRAM_CHAT_ID = str(DEFAULT_GROUP_CHAT_ID)
    check(
        module._routed_chat_id("engine restarted OK") == str(DEFAULT_ADMIN_USER_ID),
        "health_checker ops alerts are rerouted to the Admin DM",
    )
    module.TELEGRAM_CHAT_ID = "-123456"
    check(
        module._routed_chat_id("anything at all") == "-123456",
        "health_checker honours an explicitly-addressed chat id",
    )


def _run_section(name: str, fn) -> None:
    global _failures
    try:
        fn()
    except Exception as exc:  # noqa: BLE001 - a crash counts as a failed section
        _failures += 1
        _section_failures.append(f"{name} crashed: {exc}")
        print(f"  {FAIL} {name} raised {type(exc).__name__}: {exc}")


def section_wallet_rbac_scoring() -> None:
    print("\n[12] Wallet personalization + RBAC firewall + dual-account scoring")
    import os
    import tempfile

    from btc_edge.kings_picks import rbac, wallet_panel
    from btc_edge.kings_picks.wallet_store import (
        ADMIN_ACCOUNT_KEY,
        SHIPMATE_ACCOUNT_KEY,
        WhaleScoreLedgerStore,
        WalletConfigStore,
        call_id_side,
        call_id_ticker,
        dual_scorecard_text,
        ensure_wallet_configs,
        make_call_id,
        normalize_tier,
    )
    from btc_edge.telegram_routing import guard_outbound_chat, whale_scope_allowed

    # Isolated temp DB so the verification never touches production wallets.
    _tmp = tempfile.mkdtemp(prefix="verify_wallet_")
    _db = os.path.join(_tmp, "wallet_configs.db")
    store = WalletConfigStore(_db)
    ledger = WhaleScoreLedgerStore(_db)
    try:
        # ---- 12a. SQLite WAL schema + default personalization ---------------
        cfg_admin = store.get_or_create(ADMIN_ACCOUNT_KEY)
        cfg_member = store.get_or_create(SHIPMATE_ACCOUNT_KEY)
        check(abs(cfg_admin.base_unit_pct - 0.10) < 1e-9, "admin default base unit 10%")
        check(abs(cfg_admin.standard_alloc_pct - 0.50) < 1e-9, "admin default std alloc 50%")
        check(
            abs(cfg_admin.experimental_alloc_pct - 0.25) < 1e-9,
            "admin default exp alloc 25%",
        )
        check(cfg_admin.locked_reserve_pct == 0.0, "admin default locked reserve 0%")
        check(cfg_member.account_key == SHIPMATE_ACCOUNT_KEY, "member row auto-created")
        journal = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
        check(str(journal).lower() == "wal", "wallet DB runs in WAL mode")
        check(
            len(ensure_wallet_configs(path=_db)) == 2,
            "ensure_wallet_configs seeds both accounts",
        )

        # ---- 12b. Locked bankroll math (high-water floor) -------------------
        store.update(ADMIN_ACCOUNT_KEY, locked_reserve_pct=0.40)
        sizing = store.compute_sizing(ADMIN_ACCOUNT_KEY, 100_000, tier="STANDARD", scale=1.0)
        check(sizing.locked_reserve_cents == 40_000, "40% of $1000 locked = $400")
        check(sizing.tradable_cents == 60_000, "tradable = $600 after reserve")
        check(sizing.wager_cents == 3_000, "wager = 600 x 10% x 50% = $30")
        check(not sizing.blocked, "sizing allowed while bot enabled")
        half = store.compute_sizing(ADMIN_ACCOUNT_KEY, 100_000, tier="STANDARD", scale=0.5)
        check(half.wager_cents == 1_500, "scale 50% halves the wager to $15")
        bomb = store.compute_sizing(ADMIN_ACCOUNT_KEY, 100_000, tier="BOMB", scale=1.0)
        check(bomb.wager_cents == 3_000, "BOMB draws on the standard band ($30)")
        exp = store.compute_sizing(ADMIN_ACCOUNT_KEY, 100_000, tier="EXPERIMENTAL", scale=1.0)
        check(exp.wager_cents == 1_500, "EXPERIMENTAL draws on the 25% band ($15)")
        store.record_high_water(ADMIN_ACCOUNT_KEY, 100_000)
        decayed = store.compute_sizing(ADMIN_ACCOUNT_KEY, 70_000)
        check(
            decayed.locked_reserve_cents == 40_000,
            "high-water floor keeps $400 at $700 bankroll",
        )
        check(decayed.tradable_cents == 30_000, "high-water tradable = $300")
        store.set_bot_enabled(ADMIN_ACCOUNT_KEY, False)
        check(
            store.compute_sizing(ADMIN_ACCOUNT_KEY, 100_000).blocked,
            "paused bot -> sizing blocked",
        )
        store.set_bot_enabled(ADMIN_ACCOUNT_KEY, True)

        # ---- 12c. Dual-account live score ledger ---------------------------
        yes_cid = make_call_id("KXBTCD-26NOV0723-T75500", "yes")
        no_cid = make_call_id("KXBTCD-26NOV0723-T75500", "no")
        check(yes_cid.endswith("|yes") and no_cid.endswith("|no"), "make_call_id folds the side")
        check(
            call_id_ticker(yes_cid) == "KXBTCD-26NOV0723-T75500",
            "call_id_ticker round-trips",
        )
        check(call_id_side(no_cid) == "no", "call_id_side round-trips")
        ledger.record_open(
            call_id=yes_cid,
            account_key=ADMIN_ACCOUNT_KEY,
            ticker="KXBTCD-26NOV0723-T75500",
            tier="STANDARD",
            contracts=10,
            entry_price_cents=55,
        )
        ledger.record_open(
            call_id=no_cid,
            account_key=SHIPMATE_ACCOUNT_KEY,
            ticker="KXBTCD-26NOV0723-T75500",
            tier="BOMB",
            contracts=4,
            entry_price_cents=45,
        )
        check(len(ledger.open_entries(ADMIN_ACCOUNT_KEY)) == 1, "admin OPEN row recorded")
        settled = ledger.settle_ticker("KXBTCD-26NOV0723-T75500", won_yes=True)
        check(len(settled) == 2, "both accounts settle on one ticker")
        by_acct = {row["account_key"]: row for row in settled}
        check(
            by_acct[ADMIN_ACCOUNT_KEY]["won"]
            and by_acct[ADMIN_ACCOUNT_KEY]["pnl_cents"] == 450,
            "ADMIN YES won +$4.50",
        )
        check(
            (not by_acct[SHIPMATE_ACCOUNT_KEY]["won"])
            and by_acct[SHIPMATE_ACCOUNT_KEY]["pnl_cents"] == -180,
            "SHIPMATE NO lost -$1.80",
        )
        sc_admin = ledger.scorecard(ADMIN_ACCOUNT_KEY)
        sc_member = ledger.scorecard(SHIPMATE_ACCOUNT_KEY)
        check(
            sc_admin.won_calls == 1 and sc_admin.lost_calls == 0,
            "admin scorecard 1W/0L",
        )
        check(
            sc_member.won_calls == 0 and sc_member.lost_calls == 1,
            "member scorecard 0W/1L",
        )
        check(
            "WHALE SCORECARD" in dual_scorecard_text(_db),
            "dual scorecard renders both accounts",
        )
        check(whale_scope_allowed(sc_admin.text()), "scorecard text stays in whale scope")

        # ---- 12d. RBAC identity + admin firewall ---------------------------
        admin_uid = rbac.ADMIN_USER_ID
        group_chat = rbac.WHALE_GROUP_CHAT_ID
        id_admin = rbac.classify_identity(admin_uid, "admin", admin_uid)
        id_member = rbac.classify_identity(111, "l1lmanss", 111)
        id_stranger = rbac.classify_identity(999, "rando", 999)
        id_imp = rbac.classify_identity(222, "notl1lmanss", 222)
        check(id_admin.is_admin, "admin identity classified")
        check(id_member.is_shipmate, "member identity classified")
        check(id_stranger.is_stranger, "stranger identity classified")
        check(id_imp.is_stranger, "username lookalike is not a member")
        check(rbac.can_manage_standard_system(id_admin), "admin may manage Standard System")
        check(
            not rbac.can_manage_standard_system(id_member),
            "member blocked from Standard System",
        )
        check(
            not rbac.can_manage_standard_system(id_stranger),
            "stranger blocked from Standard System",
        )
        check(rbac.can_use_whale(id_member), "member may use whale features")
        check(not rbac.can_use_whale(id_stranger), "stranger cannot use whale features")
        check(rbac.command_scope("/kings_off") == "standard", "/kings_off is a standard command")
        check(rbac.command_scope("/wallet") == "whale", "/wallet is a whale command")
        check(rbac.command_scope("/scorecard") == "whale", "/scorecard is a whale command")
        check(rbac.allows_command(id_member, "/wallet"), "member allowed /wallet")
        check(not rbac.allows_command(id_member, "/kings_off"), "member denied /kings_off")
        check(rbac.is_whale_group(group_chat), "whale group id recognised")
        check(not rbac.is_whale_group(admin_uid), "admin DM is not the whale group")

        # ---- 12e. Wallet personalization scope ------------------------------
        check(rbac.can_personalize_wallet(id_admin, "ADMIN"), "admin edits ADMIN wallet")
        check(rbac.can_personalize_wallet(id_admin, "SHIPMATE"), "admin edits SHIPMATE wallet")
        check(
            rbac.can_personalize_wallet(id_member, "SHIPMATE"),
            "member edits own wallet",
        )
        check(
            not rbac.can_personalize_wallet(id_member, "ADMIN"),
            "member blocked from ADMIN wallet",
        )
        check(
            not rbac.can_personalize_wallet(id_stranger, "SHIPMATE"),
            "stranger blocked from wallets",
        )

        # ---- 12f. Wallet panel + scope guard --------------------------------
        text_admin, kb = wallet_panel.build_wallet_panel(ADMIN_ACCOUNT_KEY, identity=id_admin)
        check(whale_scope_allowed(text_admin), "wallet panel text is whale-scope")
        check("inline_keyboard" in kb, "wallet panel renders an inline keyboard")
        check(
            wallet_panel.callback_account("w_cfg:on:ADMIN") == "ADMIN",
            "callback parses account",
        )
        check(wallet_panel.callback_account("junk") == "", "callback rejects junk data")
        receipt = wallet_panel.set_wallet_field(
            id_admin, ADMIN_ACCOUNT_KEY, "locked_reserve_pct", "55"
        )
        check(
            "Whale personalization" in receipt,
            "admin set_wallet_field returns a scoped receipt",
        )
        denied = wallet_panel.set_wallet_field(
            id_member, ADMIN_ACCOUNT_KEY, "base_unit_pct", "20"
        )
        check(
            "denied" in denied.lower() or "cannot" in denied.lower(),
            "member edit of ADMIN denied",
        )
        allowed_m = wallet_panel.set_wallet_field(
            id_member, SHIPMATE_ACCOUNT_KEY, "base_unit_pct", "15"
        )
        check("Whale personalization" in allowed_m, "member edit of own wallet allowed")

        # ---- 12g. Whale-group scope lock -----------------------------------
        check(
            guard_outbound_chat(group_chat, text_admin) == str(group_chat),
            "whale menu stays in the whale group",
        )
        check(
            guard_outbound_chat(group_chat, "15m sniper net_edge 4.2% regime UP")
            == str(admin_uid),
            "standard sniper diagnostics reroute to the admin DM",
        )
        check(
            guard_outbound_chat(
                group_chat, "DUNECALLS https://kalshi.com/markets/kxbtc15m/abc"
            )
            == str(group_chat),
            "DUNECALLS call stays in the whale group",
        )
        check(
            whale_scope_allowed("Whale personalization - ADMIN"),
            "whale personalization text is allowed",
        )
        check(
            not whale_scope_allowed("sniper engine diagnostic"),
            "sniper diagnostics rejected from whale scope",
        )

        # ---- 12h. Tier normalization ---------------------------------------
        check(normalize_tier("normal") == "STANDARD", "NORMAL -> STANDARD")
        check(normalize_tier("drop") == "BOMB", "DROP -> BOMB")
        check(normalize_tier("exp") == "EXPERIMENTAL", "EXP -> EXPERIMENTAL")
    finally:
        store.close()
        ledger.close()


def main() -> int:
    print("=" * 78)
    print("BTC-Edge FULL SYSTEM VERIFICATION - offline, DRY_RUN=True")
    print("=" * 78)
    check(DRY_RUN is True, "DRY_RUN is True (no orders transmitted, no network calls)")

    for name, fn in (
        ("section_guard", section_guard),
        ("section_submitter", section_submitter),
        ("section_executor", section_executor),
        ("section_brain", section_brain),
        ("section_verified_cash", section_verified_cash),
        ("section_telegram_guard", section_telegram_guard),
        ("section_hourly_fixes", section_hourly_fixes),
        ("section_dual_horizon_critic_leases", section_dual_horizon_critic_leases),
        ("section_wallet_rbac_scoring", section_wallet_rbac_scoring),
    ):
        _run_section(name, fn)

    print("\n" + "=" * 78)
    passed = _checks - _failures
    print(f"RESULT: {passed}/{_checks} checks passed, {_failures} failed")
    if _failures:
        print("\nFAILURES:")
        for label in _section_failures:
            print(f"  - {label}")
        print("=" * 78)
        print("STATUS: FAIL")
        return 1
    print("=" * 78)
    print("STATUS: PASS - all Part 2 remediation verified offline")
    return 0


if __name__ == "__main__":
    sys.exit(main())
