"""Dry-run trace: prove a completed wager is graded + announced EXACTLY once.

Feeds BOTH completion paths through the REAL ``WagerGrader`` with fake Kalshi
clients, a fake per-wallet ledger and a fake sender — zero network, zero money:

* **PATH A** — an early Whale/Knight exit grades from the SELL fills.
* **PATH B** — a 15m expiry grades from the settled market result.

Prints the exact Telegram card for each, then proves the
``(ticker, entry_batch_id)`` claim suppresses the duplicate alert.

Usage::

    .venv\\Scripts\\python.exe scripts/verify_wager_grader.py
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

# The cards carry emoji; a cp1252 console would crash on print without this.
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from btc_edge.kings_picks.wager_grader import (  # noqa: E402
    ACCOUNT_ADMIN,
    ACCOUNT_KAIDONNO,
    ACCOUNT_SHIPMATE,
    CLOSE_EARLY_EXIT,
    CLOSE_SETTLED,
    WagerGrader,
    WagerGradeStore,
    fee_cents_per_contract,
)

TICKER_A = "KXBTC15M-26NOV132000-T95000"  # early exit
TICKER_B = "KXBTC15M-26NOV132015-T95500"  # hold to expiry (win)
TICKER_C = "KXBTC15M-26NOV132030-T96000"  # hold to expiry (loss, shipmate skipped)
TICKER_D = "KXBTC15M-26NOV132045-T96500"  # UNSETTLED — must not grade
TICKER_E = "KXBTC15M-26NOV132100-T97000"  # watcher-inferred result
TICKER_F = "KXBTC15M-26NOV132115-T97500"  # NO ticket settling "no" (a WIN)
SIDE = "yes"


class FakeLedger:
    """Per-wallet OPEN rows + a real settle() signature (records the calls)."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows
        self.settled: list[dict[str, Any]] = []

    def open_entries(self, account_key: str | None = None) -> list[dict[str, Any]]:
        if account_key:
            return [r for r in self._rows if r["account_key"] == account_key]
        return list(self._rows)

    def settle(self, **kwargs: Any) -> bool:
        self.settled.append(kwargs)
        return True


class FakeGraderStore:
    """Stands in for WhaleGraderStore.settle_early."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def settle_early(self, **kwargs: Any) -> bool:
        self.calls.append(kwargs)
        return True


class FakeSender:
    """Captures every dispatched card so the routing can be asserted."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def __call__(self, text: str, markup: Any = None, **kwargs: Any) -> None:
        self.sent.append((kwargs.get("channel_type", "?"), text))

    async def send_shipmate(self, text: str) -> bool:
        """Stands in for the Shipmate DM transport (a chat-id send)."""
        self.sent.append(("shipmate_dm", text))
        return True


class FakeClient:
    """Minimal Kalshi client: a live balance and a settable market payload."""

    def __init__(self, market: dict[str, Any] | None = None) -> None:
        self.market = market or {}
        self.balance_calls = 0

    async def get_balance(self) -> dict[str, Any]:
        self.balance_calls += 1
        return {"balance": 5455, "portfolio_value": 0}

    async def get_market(self, ticker: str) -> dict[str, Any]:
        return self.market


ENTRY_CENTS = 65
EXIT_CENTS = 75
HELD = 4


def _open_rows(
    ticker: str, entry: int, side: str = SIDE, **counts: int
) -> list[dict[str, Any]]:
    """Per-wallet OPEN ledger rows for one wager."""
    rows: list[dict[str, Any]] = []
    for account, count in counts.items():
        if count <= 0:
            continue
        rows.append(
            {
                "call_id": f"{ticker}|{side}",
                "account_key": account.upper(),
                "ticker": ticker,
                "contracts": count,
                "entry_price_cents": entry,
                "settlement_status": "OPEN",
            }
        )
    return rows


def _expected_exit_net(contracts: int, entry: int, exit_cents: int) -> int:
    """Reference P&L so the assertions stay correct if the fee rate changes."""
    cost = contracts * entry + contracts * fee_cents_per_contract(entry)
    proceeds = contracts * exit_cents - contracts * fee_cents_per_contract(exit_cents)
    return proceeds - cost


def _expected_expiry_net(contracts: int, entry: int, won: bool) -> int:
    cost = contracts * entry + contracts * fee_cents_per_contract(entry)
    return (contracts * 100 if won else 0) - cost


async def _run() -> int:
    tmp = tempfile.mkdtemp(prefix="wager-grade-")
    store = WagerGradeStore(Path(tmp) / "claims.db")
    sender = FakeSender()
    checks: list[tuple[bool, str]] = []

    def check(ok: bool, label: str) -> None:
        checks.append((bool(ok), label))

    # ---------------- PATH A: early Whale/Knight exit -----------------------
    ledger_a = FakeLedger(_open_rows(TICKER_A, ENTRY_CENTS, admin=HELD, kaidonno=HELD, shipmate=HELD))
    grader_a = FakeGraderStore()
    client = FakeClient()
    clients = {ACCOUNT_ADMIN: client, ACCOUNT_KAIDONNO: client, ACCOUNT_SHIPMATE: client}
    exit_result = {
        "status": "ok",
        "ticker": TICKER_A,
        "side": SIDE,
        "admin": {"status": "filled", "contracts": HELD, "price": EXIT_CENTS / 100},
        "kaidonno": {"status": "filled", "contracts": HELD, "price": EXIT_CENTS / 100},
        "shipmate": {"status": "filled", "contracts": HELD, "price": EXIT_CENTS / 100},
    }
    grader = WagerGrader(
        ledger=ledger_a,
        grader_store=grader_a,
        store=store,
        send=sender,
        shipmate_send=sender.send_shipmate,
    )
    result_a = await grader.grade_and_announce_wager(
        ticker=TICKER_A,
        side=SIDE,
        close_type=CLOSE_EARLY_EXIT,
        exit_result=exit_result,
        clients=clients,
    )
    print("=== PATH A — EARLY WHALE/KNIGHT EXIT ===")
    print(result_a.get("card"))
    print()

    per_leg_a = _expected_exit_net(HELD, ENTRY_CENTS, EXIT_CENTS)
    crew_a = per_leg_a * 3
    check(result_a.get("status") == "graded", "PATH A graded")
    check(result_a.get("verdict") == "WIN", f"PATH A verdict WIN (crew {crew_a}c)")
    check(result_a.get("crew_net_pnl_cents") == crew_a, "PATH A crew total is exact")
    check(
        all(leg["net_pnl_cents"] == per_leg_a for leg in result_a["legs"]),
        f"PATH A every wallet P&L == {per_leg_a}c (fees included)",
    )
    check(
        f"Early Whale Exit @ {EXIT_CENTS}¢" in (result_a.get("card") or ""),
        "PATH A card shows the exit price",
    )
    check(len(ledger_a.settled) == 3, "PATH A settled 3 ledger rows")
    check(
        all(row["net_pnl_cents"] == per_leg_a for row in ledger_a.settled),
        "PATH A ledger rows carry the EXACT (non-binary) P&L",
    )
    check(
        bool(grader_a.calls) and grader_a.calls[0].get("close_type") == CLOSE_EARLY_EXIT,
        "PATH A marked the grader row settled_early",
    )
    check(len(sender.sent) == 3, "PATH A dispatched group + admin + shipmate")
    check(
        [c for c, _ in sender.sent] == ["knights_group", "admin_dm", "shipmate_dm"],
        "PATH A routed to the exact three channels",
    )
    check(client.balance_calls >= 3, "PATH A read live balances")

    # ---------------- DEDUPE: same wager, both paths ------------------------
    dup = await grader.grade_and_announce_wager(
        ticker=TICKER_A,
        side=SIDE,
        close_type=CLOSE_EARLY_EXIT,
        exit_result=exit_result,
        clients=clients,
    )
    cross = await grader.grade_and_announce_wager(
        ticker=TICKER_A,
        side=SIDE,
        close_type=CLOSE_SETTLED,
        market_result="yes",
        clients=clients,
    )
    print("=== DEDUPE — same (ticker, entry_batch_id) ===")
    print(f"repeat early-exit : {dup.get('status')}")
    print(f"later 15m expiry  : {cross.get('status')}")
    print(f"cards dispatched  : {len(sender.sent)} (must stay 3)")
    print()
    check(dup.get("status") == "duplicate", "repeat early exit is a no-op")
    check(cross.get("status") == "duplicate", "15m expiry SKIPS an early-exited wager")
    check(len(sender.sent) == 3, "no duplicate alert was ever dispatched")
    check(len(ledger_a.settled) == 3, "no double ledger settle")

    # ---------------- PATH B: hold to the 15m expiry (WIN) ------------------
    sender_b = FakeSender()
    ledger_b = FakeLedger(
        _open_rows(TICKER_B, ENTRY_CENTS, admin=HELD, kaidonno=HELD, shipmate=HELD)
    )
    grader_b = FakeGraderStore()
    grader_bot = WagerGrader(
        ledger=ledger_b,
        grader_store=grader_b,
        store=store,
        send=sender_b,
        shipmate_send=sender_b.send_shipmate,
    )
    result_b = await grader_bot.grade_and_announce_wager(
        ticker=TICKER_B,
        side=SIDE,
        close_type=CLOSE_SETTLED,
        market={"ticker": TICKER_B, "status": "settled", "result": "yes"},
        clients=clients,
    )
    print("=== PATH B — HELD TO 15m EXPIRY (WIN) ===")
    print(result_b.get("card"))
    print()
    per_leg_b = _expected_expiry_net(HELD, ENTRY_CENTS, won=True)
    check(result_b.get("status") == "graded", "PATH B graded")
    check(result_b.get("verdict") == "WIN", "PATH B verdict WIN")
    check(result_b.get("crew_net_pnl_cents") == per_leg_b * 3, "PATH B crew total is exact")
    check(
        "Settled at Expiry ($1.00)" in (result_b.get("card") or ""),
        "PATH B card shows the $1.00 payout",
    )
    check(len(sender_b.sent) == 3, "PATH B dispatched 3 channels")

    # ---------------- PATH B: expiry LOSS, Shipmate skipped -----------------
    sender_c = FakeSender()
    ledger_c = FakeLedger(_open_rows(TICKER_C, ENTRY_CENTS, admin=HELD, kaidonno=HELD, shipmate=0))
    grader_c = FakeGraderStore()
    grader_c_bot = WagerGrader(
        ledger=ledger_c,
        grader_store=grader_c,
        store=store,
        send=sender_c,
        shipmate_send=sender_c.send_shipmate,
    )
    result_c = await grader_c_bot.grade_and_announce_wager(
        ticker=TICKER_C,
        side=SIDE,
        close_type=CLOSE_SETTLED,
        market={"ticker": TICKER_C, "status": "settled", "result": "no"},
        clients=clients,
    )
    print("=== PATH B — HELD TO 15m EXPIRY (LOSS, SHIPMATE SKIPPED) ===")
    print(result_c.get("card"))
    print()
    per_leg_c = _expected_expiry_net(HELD, ENTRY_CENTS, won=False)
    card_c = result_c.get("card") or ""
    check(result_c.get("verdict") == "LOSS", "PATH B loss verdict")
    check(
        result_c.get("crew_net_pnl_cents") == per_leg_c * 2,
        "LOSS crew total excludes the skipped wallet",
    )
    check("Settled at Expiry ($0.00)" in card_c, "LOSS card shows the $0.00 payout")
    check(
        "Skipped (0x)" in card_c and "Bal:$54.55" in card_c,
        "skipped wallet still shows its live balance",
    )
    check(len(sender_c.sent) == 2, "a skipped Shipmate gets NO DM")

    # ---------------- PATH B: UNSETTLED market (Kalshi silent) ---------------
    # FIX 2a REGRESSION. A market whose ``result`` is still empty must NOT be
    # graded. The old code inferred a result from the settlement price vs the
    # strike and booked a phantom $0.00 loss the moment the :45 clock rolled over.
    sender_d = FakeSender()
    ledger_d = FakeLedger(_open_rows(TICKER_D, ENTRY_CENTS, admin=HELD))
    grader_d = FakeGraderStore()
    grader_d_bot = WagerGrader(
        ledger=ledger_d,
        grader_store=grader_d,
        store=store,
        send=sender_d,
        shipmate_send=sender_d.send_shipmate,
    )
    result_d = await grader_d_bot.grade_and_announce_wager(
        ticker=TICKER_D,
        side=SIDE,
        close_type=CLOSE_SETTLED,
        market={
            "ticker": TICKER_D,
            "status": "open",
            "floor_strike": 95000,
            "settlement_value": 95100,
        },
        clients=clients,
    )
    print("=== PATH B — UNSETTLED (Kalshi has not stamped a result) ===")
    print(result_d)
    print()
    check(result_d.get("status") == "pending", "unsettled market is NOT graded")
    check(
        result_d.get("reason") == "market_not_settled",
        "unsettled market reports market_not_settled",
    )
    check(not sender_d.sent, "unsettled market posts NO card (no phantom $0.00 loss)")
    check(not grader_d.calls, "unsettled market writes NO grader row")
    check(not ledger_d.settled, "unsettled market settles NO ledger row")

    # ---------------- PATH B: watcher-INFERRED result ------------------------
    # The watcher only infers AFTER the contract's close_time, and it stamps the
    # inferred side onto the payload itself — which is what the card marks.
    sender_e = FakeSender()
    ledger_e = FakeLedger(_open_rows(TICKER_E, ENTRY_CENTS, admin=HELD))
    grader_e = WagerGrader(
        ledger=ledger_e,
        grader_store=FakeGraderStore(),
        store=store,
        send=sender_e,
        shipmate_send=sender_e.send_shipmate,
    )
    result_e = await grader_e.grade_and_announce_wager(
        ticker=TICKER_E,
        side=SIDE,
        close_type=CLOSE_SETTLED,
        market={"ticker": TICKER_E, "status": "settled", "result": "yes"},
        market_result="yes",
        inferred=True,
        clients=clients,
    )
    print("=== PATH B — WATCHER-INFERRED RESULT (side stamped by the watcher) ===")
    print(result_e.get("card"))
    print()
    check(
        result_e.get("verdict") == "WIN",
        "inferred result graded once the watcher stamps the side",
    )
    check("(inferred)" in (result_e.get("card") or ""), "inferred card is marked")
    check(
        [channel for channel, _ in sender_e.sent] == ["knights_group", "admin_dm"],
        "ADMIN-only wager: group + admin only, NO Shipmate DM",
    )

    # ---------------- PATH B: a NO contract settles "no" ---------------------
    # FIX 2b REGRESSION (the reported bug). A NO ticket settling "no" pays $1.00
    # per contract. The old math compared the market's result to "yes" and
    # reported "-$24.32 (-100.0%)" on a WINNING 30x 74c NO book.
    sender_f = FakeSender()
    ledger_f = FakeLedger(_open_rows(TICKER_F, 74, side="no", admin=30, kaidonno=30))
    grader_f = WagerGrader(
        ledger=ledger_f,
        grader_store=FakeGraderStore(),
        store=store,
        send=sender_f,
        shipmate_send=sender_f.send_shipmate,
    )
    result_f = await grader_f.grade_and_announce_wager(
        ticker=TICKER_F,
        side="no",
        close_type=CLOSE_SETTLED,
        market={"ticker": TICKER_F, "status": "settled", "result": "no"},
        market_result="no",
        clients=clients,
    )
    card_f = result_f.get("card") or ""
    print('=== PATH B — NO CONTRACT SETTLES "no" (must be a WIN) ===')
    print(card_f)
    print()
    expected_no = _expected_expiry_net(30, 74, won=True)
    check(result_f.get("verdict") == "WIN", "NO settling 'no' grades a WIN")
    check(
        result_f.get("crew_net_pnl_cents") == expected_no * 2,
        "NO settling 'no' pays $1.00/contract (not a -100% loss)",
    )
    check(
        "Settled at Expiry ($1.00)" in card_f,
        "NO settling 'no' shows the $1.00 payout",
    )
    check("-$24.32" not in card_f and "-100.0%" not in card_f, "no phantom -100% loss")
    check("Skipped (0x)" in card_f, "SHIPMATE with 0 fills renders as Skipped (0x)")

    # ---------------- summary ----------------------------------------------
    print("=== CHECKS ===")
    for ok, label in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}")
    all_ok = all(ok for ok, _ in checks)
    print("\n" + ("WAGER_GRADE_OK" if all_ok else "WAGER_GRADE_FAILED"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_run()))


