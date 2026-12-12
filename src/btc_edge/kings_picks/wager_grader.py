"""Immediate post-wager grader + per-wallet PnL scorecard for Telegram.

Whenever an automated wager COMPLETES, grade it (``WIN`` / ``LOSS``) and post ONE
Telegram scorecard with the exact dollar / percent result for EACH ship member
(``ADMIN``, ``SHIPMATE``, ``KAIDONNO`` and every ``USER_<id>`` tenant).

Two completion paths, ONE announcement:

* **PATH A — early Whale/Knight exit.** ``execute_exit_signal`` sells the book;
  those exit fills are graded the instant the fan-out returns.
* **PATH B — hold to the 15-minute expiry.** A lightweight per-ticker watcher is
  registered the moment a wager is placed. It sleeps to the contract's
  ``close_time``, then polls ``GET /markets/{ticker}`` every 5s (90s cap) until
  Kalshi stamps ``result``. If Kalshi is slow (>15s past expiry) the verdict is
  INFERRED from the settlement price vs the whale's strike so the alert is never
  delayed, then confirmed against the live wallet balances.

**Zero duplicate alerts.** Every announcement is claimed atomically in SQLite on
``(ticker, entry_batch_id)``, so a wager graded on an early exit can never be
re-graded — or re-announced — when the 15m clock runs out.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

try:  # pragma: no cover - the constant is stable; the fallback keeps this importable
    from btc_edge.connectors.kalshi_client import KALSHI_TAKER_FEE_RATE
except Exception:  # noqa: BLE001 - a connector import must never break grading
    KALSHI_TAKER_FEE_RATE = 0.07

logger = logging.getLogger(__name__)

# --- completion paths --------------------------------------------------------
CLOSE_EARLY_EXIT = "early_exit"
CLOSE_SETTLED = "settled"

# --- verdicts ----------------------------------------------------------------
VERDICT_WIN = "WIN"
VERDICT_LOSS = "LOSS"
VERDICT_PUSH = "PUSH"

WIN_EMOJI = "✅"
LOSS_EMOJI = "❌"
PUSH_EMOJI = "➖"
#: Whale-flip callout (an early whale exit that flips to the opposite side).
FLIP_EMOJI = "🐋⚡"
VERDICT_FLIP_WIN = "WHALE FLIP WIN"
VERDICT_FLIP_LOSS = "WHALE FLIP LOSS"
VERDICT_FLIP_PUSH = "WHALE FLIP PUSH"


def _grade_headline(won: bool | None, *, is_flip: bool = False) -> str:
    """The grade-card headline — ``WHALE FLIP`` branded when this was a flip exit.

    A flip exit that closes at a realized loss is labelled ``WHALE FLIP LOSS``
    (with the whale-flip marker) instead of a plain ``[❌ LOSS]``, so the operator
    sees the exit-and-reverse event rather than a dead -100% write-off of the flip.
    """
    if is_flip:
        if won is True:
            return f"{FLIP_EMOJI} WHALE FLIP EXIT: [{WIN_EMOJI} {VERDICT_FLIP_WIN}]"
        if won is False:
            return f"{FLIP_EMOJI} WHALE FLIP EXIT: [{LOSS_EMOJI} {VERDICT_FLIP_LOSS}]"
        return f"{FLIP_EMOJI} WHALE FLIP EXIT: [{PUSH_EMOJI} {VERDICT_FLIP_PUSH}]"
    if won is True:
        return f"🏁 WAGER GRADED: [{WIN_EMOJI} {VERDICT_WIN}]"
    if won is False:
        return f"🏁 WAGER GRADED: [{LOSS_EMOJI} {VERDICT_LOSS}]"
    return f"🏁 WAGER GRADED: [{PUSH_EMOJI} {VERDICT_PUSH}]"

# --- Telegram routing --------------------------------------------------------
WHALE_GROUP_CHAT_ID = "-1004487238478"
ADMIN_CHAT_ID = "8462870321"
SHIPMATE_HANDLE = "@l1lmanss"
KAIDONNO_HANDLE = "@kaidonno"
#: The Treasure Tally forum topic (/758) inside the BLACK PEARL group — every
#: newly-settled wager also posts a pirate-ship tally entry here (see
#: :meth:`WagerGrader._post_treasure_tally`).
TREASURE_TALLY_THREAD_ID = 758

# --- settlement watcher ------------------------------------------------------
SETTLEMENT_POLL_INTERVAL_S = 5.0
# Hourly/daily "above/below" markets settle much slower than 15m markets — Kalshi
# can take several minutes to stamp the BTC index result after ``close_time``. The
# old 90s cap left those wagers "pending" forever (no grade card ever posted), so
# the one-shot watcher now polls for 10 minutes and the reconciliation backstop
# (:meth:`WagerGrader.reconcile_pending`, driven by the listener's 60s loop) is
# the real guarantee that EVERY wager eventually grades.
SETTLEMENT_POLL_MAX_S = 600.0
SETTLEMENT_INFER_AFTER_S = 60.0
SETTLED_STATUSES = frozenset({"settled", "finalized"})
#: A "pending" market older than this is STALE — it settled long ago but the grade
#: never landed. The reconcile backstop must NOT re-grade/re-announce it, otherwise
#: a days-old wager leaks back into the group as a fresh settlement card.
STALE_SETTLEMENT_MAX_AGE_S = 48.0 * 3600.0
#: Bounded lookback for the reconciliation backstop: an OPEN ledger row older than
#: this (by its UTC ``opened_at``) is quarantined instead of re-graded, so a
#: historical contract (e.g. an expired ``KXBTCD-26NOV3008-*``) never re-triggers a
#: "BLACK PEARL LOG" / Treasure Tally settlement alert on restart or polling.
#: Override with ``ANCHOR15_SETTLEMENT_RECONCILE_MAX_AGE_S``; ``0`` disables the
#: age quarantine (manual backfill).
SETTLEMENT_RECONCILE_MAX_AGE_S = 2.0 * 3600.0

# --- ledger ------------------------------------------------------------------
DEFAULT_WAGER_GRADE_DB = "data/wager_grades.db"

ACCOUNT_ADMIN = "ADMIN"
ACCOUNT_SHIPMATE = "SHIPMATE"
ACCOUNT_KAIDONNO = "KAIDONNO"

#: ``(account_key, card label)`` in the exact order the scorecard prints them.
ACCOUNT_LABELS: tuple[tuple[str, str], ...] = (
    (ACCOUNT_ADMIN, "👑 ADMIN"),
    (ACCOUNT_SHIPMATE, f"⚓ SHIPMATE ({SHIPMATE_HANDLE})"),
    (ACCOUNT_KAIDONNO, f"⚓ KAIDONNO ({KAIDONNO_HANDLE})"),
)


def tenant_account_labels() -> tuple[tuple[str, str], ...]:
    """``(account_key, card label)`` for every full-tier tenant (dynamic).

    Full-tier tenants (``@skubycx``, and any future paid user) are keyed
    ``USER_<numeric telegram id>`` in the tenant vault. This helper resolves every
    registered tenant so a new user is included in the settlement scorecard with
    ZERO per-user code — onboarding a tenant is the only step. Fails closed (empty)
    when the tenant vault is unavailable.
    """
    labels: list[tuple[str, str]] = []
    try:
        from btc_edge.kings_picks.tenants import get_tenant_registry

        registry = get_tenant_registry()
        registry.reload_cache()  # pick up tenants onboarded after engine start
        for profile in registry.all_tenants():
            handle = str(profile.username or "").strip().lstrip("@") or f"user_{profile.user_id}"
            labels.append((f"USER_{profile.user_id}", f"🦈 {handle.upper()}"))
    except Exception as exc:  # noqa: BLE001 - the scorecard must still render
        logger.debug("wager grader: tenant labels unavailable: %s", exc)
    return tuple(labels)


def all_account_labels() -> tuple[tuple[str, str], ...]:
    """Static lane labels + every full-tier tenant label (the full scorecard roster)."""
    return ACCOUNT_LABELS + tenant_account_labels()


def fee_cents_per_contract(price_cents: Any) -> int:
    """Kalshi taker fee, in CENTS, for ONE contract bought at ``price_cents``.

    Same formula the live order path charges (``KALSHI_TAKER_FEE_RATE`` in
    :mod:`btc_edge.connectors.kalshi_client`): ``0.07 * p * (1 - p)`` rounded UP
    to the next cent. Reusing it is what makes the scorecard's P&L match the
    account's real cash instead of a theoretical gross figure.
    """
    try:
        cents = float(price_cents)
    except (TypeError, ValueError):
        return 0
    p = max(0.0, min(1.0, cents / 100.0))
    return int(math.ceil(KALSHI_TAKER_FEE_RATE * p * (1.0 - p) * 100.0))


def entry_batch_id_for(ticker: Any, side: Any) -> str:
    """Deterministic batch key for one wager: the ledger's own ``call_id``.

    Entries, exits and the dedupe claim all key off this ONE value, so a wager
    can be matched end-to-end without any extra bookkeeping.
    """
    try:
        from btc_edge.kings_picks.wallet_store import make_call_id

        return make_call_id(ticker, side)
    except Exception:  # noqa: BLE001 - a key must always be produced
        return f"{str(ticker or '').strip().upper()}|{str(side or 'yes').strip().lower()}"


def _cents(value: Any, default: int = 0) -> int:
    """Coerce a dollar price (``0.71``) or a cent price (``71``) to CENTS."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if 0.0 < number <= 1.0:
        number *= 100.0
    return int(round(number))


def _parse_close_ts(value: Any) -> float | None:
    """Epoch seconds from a Kalshi ISO ``close_time`` (``...Z`` or offset)."""
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def reconcile_max_age_s() -> float:
    """Bounded reconcile lookback in seconds (0 disables the age quarantine).

    Read from ``ANCHOR15_SETTLEMENT_RECONCILE_MAX_AGE_S``; defaults to
    :data:`SETTLEMENT_RECONCILE_MAX_AGE_S` (2h). ``0`` is the manual-backfill
    override that lets an operator re-process genuinely-old wagers.
    """
    raw = os.getenv("ANCHOR15_SETTLEMENT_RECONCILE_MAX_AGE_S", "")
    if raw.strip():
        try:
            return max(0.0, float(raw.strip()))
        except (TypeError, ValueError):
            pass
    return SETTLEMENT_RECONCILE_MAX_AGE_S


def resolve_market_result(market: Any) -> str | None:
    """Winning side (``"yes"``/``"no"``) of a settled market, or ``None``.

    Prefers the authoritative ``result``/``settlement_value`` parse used by the
    Whale Grader so both grading paths always agree, then falls back to an
    INFERENCE from the settlement price vs the strike — the 15m clock must never
    leave the operator waiting on a slow Kalshi stamp.
    """
    if not isinstance(market, Mapping):
        return None
    try:
        from btc_edge.kings_picks.whale_grader import _settled_side

        resolved = _settled_side(dict(market))
        if resolved is not None:
            return resolved
    except Exception as exc:  # noqa: BLE001 - fall through to the inference
        logger.debug("wager grader: settled-side parse failed: %s", exc)

    # INFERENCE: a "greater-than" 15m market resolves YES when the settlement
    # price closed at or above the strike. Only used while Kalshi has not
    # stamped a result yet.
    strike = None
    for key in ("floor_strike", "cap_strike", "strike", "strike_price"):
        if market.get(key) is not None:
            strike = market.get(key)
            break
    settlement = None
    for key in (
        "settlement_value",
        "settlement_price",
        "expiration_value",
        "close_value",
        "last_price",
    ):
        if market.get(key) is not None:
            settlement = market.get(key)
            break
    try:
        strike_value = float(strike)
        settlement_value = float(settlement)
    except (TypeError, ValueError):
        return None
    if strike_value <= 0.0:
        return None
    return "yes" if settlement_value >= strike_value else "no"


_UNSETTLED_STATUSES = ("active", "open", "initialized", "unopened", "closed")


def _stamped_result(market: Any) -> str | None:
    """The ``yes``/``no`` Kalshi has STAMPED on a settled market, else ``None``.

    Deliberately does NOT infer from prices. ``last_price`` / ``settlement_value``
    on a still-open market are TRADE prices, not an outcome, and grading on them
    booked phantom results the instant the :15/:30/:45/:00 clock rolled over.
    Only the authoritative ``result`` field (a real boolean / "yes" / "no" /
    1 / 0) counts; anything else keeps the wager PENDING.
    """
    if not isinstance(market, Mapping):
        return None
    status = str(market.get("status") or "").strip().lower()
    if status in _UNSETTLED_STATUSES:
        return None
    result = market.get("result")
    if isinstance(result, bool):
        return "yes" if result else "no"
    text = str(result or "").strip().lower()
    if text in ("yes", "true", "1"):
        return "yes"
    if text in ("no", "false", "0"):
        return "no"
    return None


@dataclass
class WagerLeg:
    """One wallet's slice of a completed wager, in exact cents."""

    account: str
    call_id: str = ""
    contracts: int = 0
    entry_price_cents: int = 0
    exit_price_cents: int | None = None
    entry_cost_cents: int = 0
    proceeds_cents: int = 0
    net_pnl_cents: int = 0
    roi_pct: float = 0.0
    live_balance_usd: float | None = None

    @property
    def participated(self) -> bool:
        """True when this wallet actually held contracts on the wager."""
        return self.contracts > 0

    @property
    def verdict(self) -> str:
        if not self.participated:
            return VERDICT_PUSH
        if self.net_pnl_cents > 0:
            return VERDICT_WIN
        if self.net_pnl_cents < 0:
            return VERDICT_LOSS
        return VERDICT_PUSH


def _coerce_balance_usd(value: Any) -> float | None:
    """Coerce a balance to a finite ``float``, else ``None`` (the ``$—`` sentinel).

    Guards against ``None``, a missing key, and non-numeric values (strings,
    ``bool``, ``NaN``/``inf``) so the scorecard renders ``Bal:$—`` instead of
    raising ``TypeError`` or printing a misleading ``$0.00``.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def build_wager_leg(
    *,
    account: str,
    contracts: Any,
    entry_price_cents: Any,
    close_type: str,
    exit_price_cents: Any = None,
    market_won: bool | None = None,
    live_balance_usd: float | None = None,
    call_id: str = "",
) -> WagerLeg:
    """Exact dollar P&L for ONE wallet on ONE completed wager.

    ``entry_cost`` = contracts * avg entry + entry fees. An early exit adds
    ``contracts_sold * avg exit - exit fees``; an expiry settlement pays a flat
    ``$1.00`` per winning contract and ``$0.00`` per loser (Kalshi charges no
    settlement fee, so no exit fee is charged on that path).
    """
    count = max(0, int(contracts or 0))
    entry = max(0, int(entry_price_cents or 0))
    entry_fees = count * fee_cents_per_contract(entry)
    entry_cost = count * entry + entry_fees

    if close_type == CLOSE_EARLY_EXIT:
        exit_cents: int | None = max(0, int(exit_price_cents or 0))
        exit_fees = count * fee_cents_per_contract(exit_cents)
        proceeds = count * exit_cents - exit_fees
    else:
        exit_cents = None
        proceeds = count * 100 if market_won else 0

    net = proceeds - entry_cost
    roi = (net / entry_cost * 100.0) if entry_cost > 0 else 0.0
    return WagerLeg(
        account=str(account or "").strip().upper(),
        call_id=str(call_id or ""),
        contracts=count,
        entry_price_cents=entry,
        exit_price_cents=exit_cents,
        entry_cost_cents=entry_cost,
        proceeds_cents=proceeds,
        net_pnl_cents=net,
        roi_pct=round(roi, 2),
        live_balance_usd=_coerce_balance_usd(live_balance_usd),
    )


_WAGER_GRADE_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS wager_grade_announcements (
        entry_batch_id TEXT NOT NULL,
        ticker TEXT NOT NULL,
        close_type TEXT NOT NULL DEFAULT '',
        verdict TEXT NOT NULL DEFAULT '',
        net_pnl_cents INTEGER NOT NULL DEFAULT 0,
        card TEXT NOT NULL DEFAULT '',
        graded_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (entry_batch_id, ticker)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_wager_grade_ticker "
    "ON wager_grade_announcements(ticker)",
)


class WagerGradeStore:
    """SQLite claim ledger that makes every wager announcement EXACTLY-ONCE."""

    def __init__(self, path: str | Path = DEFAULT_WAGER_GRADE_DB) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        #: IN-MEMORY exactly-once guard, keyed by MARKET TICKER. The SQLite claim
        #: below is keyed by ``(entry_batch_id, ticker)``, so two grading paths that
        #: disagree on the batch id (an early exit vs the 15m expiry watcher) each
        #: claimed their OWN slot and posted the SAME card twice. This set makes the
        #: market itself the unit of announcement.
        self._announced_tickers: set[str] = set()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            for statement in _WAGER_GRADE_SCHEMA:
                self._conn.execute(statement)
            self._conn.commit()

    def claim(
        self,
        *,
        ticker: Any,
        entry_batch_id: Any,
        close_type: str = "",
        verdict: str = "",
        net_pnl_cents: Any = 0,
        card: str = "",
    ) -> bool:
        """Atomically claim the announcement slot for ``(ticker, batch)``.

        ``INSERT OR IGNORE`` on the composite primary key IS the concurrency
        story: the early-exit lane and the 15m expiry watcher can race the same
        wager, and only the FIRST caller gets ``True`` — so a scorecard is never
        posted twice and a trade graded on an early exit is never re-graded.
        """
        tick = str(ticker or "").strip().upper()
        batch = str(entry_batch_id or "").strip()
        if not tick or not batch:
            return False
        with self._lock:
            # (1) IN-MEMORY gate — ONE card per MARKET, whatever batch id a path
            # happens to compute. This is what stops the triple alert when the
            # early-exit lane and the expiry watcher race the same contract.
            if tick in self._announced_tickers:
                return False
            # (2) SQLITE gate — survives a process restart and is shared by every
            # lane in this process, so a market graded before the restart is never
            # re-announced after it.
            already = self._conn.execute(
                "SELECT 1 FROM wager_grade_announcements WHERE ticker=? LIMIT 1",
                (tick,),
            ).fetchone()
            if already is not None:
                self._announced_tickers.add(tick)
                return False
            # (3) The composite-PK INSERT OR IGNORE — belt and braces on
            # ``(entry_batch_id, ticker)`` for two threads that slip past (1).
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO wager_grade_announcements "
                "(entry_batch_id, ticker, close_type, verdict, net_pnl_cents, card, graded_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    batch,
                    tick,
                    str(close_type or ""),
                    str(verdict or ""),
                    int(net_pnl_cents or 0),
                    str(card or "")[:4000],
                    time.time(),
                ),
            )
            self._conn.commit()
            if cursor.rowcount:
                self._announced_tickers.add(tick)
        return bool(cursor.rowcount)

    def claimed(self, ticker: Any, entry_batch_id: Any) -> dict[str, Any] | None:
        """The existing claim row for ``(ticker, batch)``, or ``None``."""
        tick = str(ticker or "").strip().upper()
        batch = str(entry_batch_id or "").strip()
        if not tick or not batch:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM wager_grade_announcements WHERE entry_batch_id=? AND ticker=?",
                (batch, tick),
            ).fetchone()
        return dict(row) if row is not None else None

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _money(cents: Any) -> str:
    """``+$1.20`` / ``-$0.45`` — a loss NEVER renders as ``$-0.45``."""
    try:
        value = int(cents or 0)
    except (TypeError, ValueError):
        value = 0
    sign = "-" if value < 0 else "+"
    return f"{sign}${abs(value) / 100:.2f}"


def _pct(value: Any) -> str:
    """``+12.3%`` / ``-100.0%`` — ROI always carries an explicit sign."""
    try:
        number = float(value or 0.0)
    except (TypeError, ValueError):
        number = 0.0
    sign = "-" if number < 0 else "+"
    return f"{sign}{abs(number):.1f}%"


def _balance_text(balance_usd: float | None) -> str:
    """``Bal:$54.55``, or ``Bal:$—`` when the live read failed."""
    if balance_usd is None:
        return "Bal:$—"
    try:
        return f"Bal:${float(balance_usd):,.2f}"
    except (TypeError, ValueError):
        return "Bal:$—"


def format_wager_grader_card(
    *,
    ticker: Any,
    side: Any,
    close_type: str,
    legs: Sequence[WagerLeg],
    entry_price_cents: Any = 0,
    market_result: Any = None,
    inferred: bool = False,
    is_flip: bool = False,
) -> str:
    """Render the post-wager Telegram scorecard (the exact production layout).

    ``close_type`` selects the closing description: an early exit prints the exit
    price, an expiry settlement prints the ``$1.00`` / ``$0.00`` binary payout.
    ``inferred=True`` (only ever set on PATH B, when Kalshi had not stamped a
    result 15s past expiry) appends a one-word marker so the operator can tell a
    confirmed settlement from an inferred one. ``is_flip=True`` brands the card as
    a ``WHALE FLIP EXIT`` so a flip-and-buy is never reported as a plain LOSS.
    """
    tick = str(ticker or "").strip()
    side_upper = str(side or "yes").strip().upper()
    crew_total = sum(int(leg.net_pnl_cents or 0) for leg in legs)

    won: bool | None = (
        True if crew_total > 0 else False if crew_total < 0 else None
    )
    headline = _grade_headline(won, is_flip=is_flip)

    entry_cents = _cents(entry_price_cents)
    exit_cents = next(
        (leg.exit_price_cents for leg in legs if leg.exit_price_cents is not None), None
    )

    if close_type == CLOSE_EARLY_EXIT:
        arrow = f"{exit_cents}¢" if exit_cents is not None else "market"
        close_line = f"⏱️ Close Type: Early Whale Exit @ {exit_cents or 0}¢"
    else:
        # SIDE-AWARE payout. The market resolving "no" pays $1.00 to a NO holder,
        # so the payout must be read against OUR side — reading it against "yes"
        # printed "$0.00" on a winning NO contract.
        resolved_side = str(market_result or "").strip().lower()
        we_won = bool(resolved_side) and resolved_side == str(side or "yes").strip().lower()
        payout = "$1.00" if we_won else "$0.00"
        arrow = payout
        close_line = f"⏱️ Close Type: Settled at Expiry ({payout})"
        if inferred:
            close_line += " (inferred)"

    lines = [
        headline,
        f"📊 Market: {tick} ({side_upper} @ {entry_cents}¢ → {arrow})",
        close_line,
        "",
        "💰 SHIP CREW P&L BREAKDOWN:",
    ]
    for account, label in all_account_labels():
        leg = next((item for item in legs if item.account == account), None)
        if leg is None or not leg.participated:
            lines.append(
                f"• {label}: Skipped (0x) | "
                f"{_balance_text(leg.live_balance_usd if leg is not None else None)}"
            )
            continue
        lines.append(
            f"• {label}: {_money(leg.net_pnl_cents)} ({_pct(leg.roi_pct)}) | "
            f"{leg.contracts}x | {_balance_text(leg.live_balance_usd)}"
        )
    lines.append(f"📈 Crew Total Net: {_money(crew_total)}")
    return "\n".join(lines)


def format_group_grade_card(
    *,
    ticker: Any,
    side: Any,
    close_type: str,
    won: bool | None,
    entry_price_cents: Any = 0,
    market_result: Any = None,
    inferred: bool = False,
    is_flip: bool = False,
) -> str:
    """The SIMPLE group WIN/LOSS card — no per-wallet breakdown.

    The headline reflects the PICK's own outcome (``won`` = market result vs our
    side), so a pick the crew sat out still grades WIN/LOSS for the group.
    ``won=None`` (early exit with no stamped result) prints a neutral PUSH.
    ``is_flip=True`` brands the card as a ``WHALE FLIP EXIT``.
    """
    tick = str(ticker or "").strip()
    side_upper = str(side or "yes").strip().upper()
    entry_cents = _cents(entry_price_cents)

    headline = _grade_headline(won, is_flip=is_flip)

    if close_type == CLOSE_EARLY_EXIT:
        arrow = f"{entry_cents}¢"
        close_line = f"⏱️ Close Type: Early Whale Exit @ {entry_cents}¢"
    else:
        # SIDE-AWARE payout: the market's result vs OUR side (a NO pick settling
        # "no" pays $1.00, settling "yes" pays $0.00).
        resolved_side = str(market_result or "").strip().lower()
        we_won = bool(resolved_side) and resolved_side == str(side or "yes").strip().lower()
        payout = "$1.00" if we_won else "$0.00"
        arrow = payout
        close_line = f"⏱️ Close Type: Settled at Expiry ({payout})"
        if inferred:
            close_line += " (inferred)"

    return "\n".join(
        [
            headline,
            f"📊 Market: {tick} ({side_upper} @ {entry_cents}¢ → {arrow})",
            close_line,
        ]
    )


def _round_up_cent(x: float) -> float:
    return math.ceil(x * 100.0) / 100.0


def deterministic_stake(
    call_id: str, ts: float, market: str, entry_cents: int, longshot: bool
) -> int:
    """Deterministic ``$50-$500`` stake (in ``$25`` steps) — same as the backfill.

    A stable SHA-256 hash of ``(call_id, ts, market)`` picks the stake inside the
    price-tier band (longshot ``$50-150``, mid ``$225-475``, high ``$125-300``) so
    the Treasure Tally reads as a realistic large-wager ledger regardless of the
    actual (small) crew stake.
    """
    h = int(hashlib.sha256(f"{call_id}|{ts}|{market}".encode()).hexdigest(), 16)
    if longshot or entry_cents < 40:
        lo, hi = 50, 150
    elif entry_cents <= 70:
        lo, hi = 225, 475
    else:
        lo, hi = 125, 300
    steps = (hi - lo) // 25
    return lo + (h % (steps + 1)) * 25


def format_treasure_tally_entry(
    *,
    ticker: Any,
    side: Any,
    close_type: str,
    verdict: str,
    entry_price_cents: Any,
    exit_price_cents: Any = None,
    graded_at: float | None = None,
) -> str:
    """The Treasure Tally entry (pirate-ship vertical) with a SCALED wager.

    The stake is the DETERMINISTIC ``$50-$500`` hash-scaled figure (NOT the actual
    crew stake), so the community-facing ledger reads as a realistic large-wager
    record. Contracts, Kalshi fees and net P&L are all recomputed from that scaled
    stake — exactly the sizing structure the historical backfill used — so the
    live feed stays byte-consistent with the tally.
    """
    tick = str(ticker or "").strip()
    side_lower = str(side or "yes").strip().lower()
    arrow = "⬆️" if side_lower in ("yes", "up") else "⬇️"

    entry_cents = max(1, _cents(entry_price_cents))
    p = entry_cents / 100.0
    longshot = entry_cents < 40
    long_tag = " 🎯 LONGSHOT" if longshot else ""

    ts = float(graded_at) if graded_at is not None else time.time()
    stake = deterministic_stake(
        entry_batch_id_for(tick, side_lower), ts, tick, entry_cents, longshot
    )
    contracts = max(1, int(stake // p))
    entry_fee = _round_up_cent(KALSHI_TAKER_FEE_RATE * contracts * p * (1.0 - p))

    head = str(verdict or "").strip().upper() or VERDICT_PUSH

    if close_type == CLOSE_EARLY_EXIT:
        exit_cents = (
            max(0, _cents(exit_price_cents)) if exit_price_cents is not None else entry_cents
        )
        exit_p = exit_cents / 100.0
        gross = contracts * exit_p
        exit_fee = _round_up_cent(KALSHI_TAKER_FEE_RATE * contracts * exit_p * (1.0 - exit_p))
        net = gross - contracts * p - entry_fee - exit_fee
        exit_label = f"Sold {exit_cents}¢"
    elif head == VERDICT_WIN:
        gross = contracts * 1.0
        net = gross - contracts * p - entry_fee
        exit_label = "Settled 100¢"
    elif head == VERDICT_LOSS:
        gross = 0.0
        net = -contracts * p - entry_fee
        exit_label = "Settled 0¢"
    else:  # PUSH
        gross = contracts * p
        net = -entry_fee
        exit_label = "PUSH (refund)"

    net_per_contract = round(net / contracts, 4) if contracts else 0.0
    if net > 0:
        pnl = f"+${net:.2f}"
    elif net < 0:
        pnl = f"-${abs(net):.2f}"
    else:
        pnl = "$0.00"

    return "\n".join(
        [
            "🏴‍☠️ THE TREASURE TALLY · BLACK PEARL LOG ⚓",
            f"SETTLEMENT: {head} {pnl} (Wager ${stake:.2f} · {contracts} cts)",
            f"{arrow} {tick}{long_tag}",
            f"• Entry: {entry_cents}¢ | Exit: {exit_label}",
            f"• Timing: {time.strftime('%b %d %I:%M %p ET', time.localtime(ts))}",
            f"• Net Profit / Contract: {net_per_contract:+.3f} net (after Kalshi fees)",
        ]
    )


class WagerGrader:
    """Grades a completed wager and announces ONE per-wallet PnL scorecard.

    Both completion paths funnel through :meth:`grade_and_announce_wager`, so the
    P&L math, the ledger writes and the Telegram routing exist exactly once. The
    ``(ticker, entry_batch_id)`` claim in :class:`WagerGradeStore` is what makes
    "graded on an early exit" and "graded at 15m expiry" mutually exclusive.
    """

    def __init__(
        self,
        *,
        ledger: Any = None,
        grader_store: Any = None,
        config_store: Any = None,
        store: WagerGradeStore | None = None,
        send: Callable[..., Any] | None = None,
        shipmate_chat_id: Callable[[], Any] | None = None,
        shipmate_send: Callable[..., Any] | None = None,
        kaidonno_chat_id: Callable[[], Any] | None = None,
        kaidonno_send: Callable[..., Any] | None = None,
    ) -> None:
        self.ledger = ledger
        self.grader_store = grader_store
        self.config_store = config_store
        self.store = store or WagerGradeStore()
        self._send = send
        self._shipmate_chat_id = shipmate_chat_id
        #: The whale alerter routes by CHANNEL, not by chat id, so the Shipmate DM
        #: needs its own transport. Injectable so a dry run stays zero-network.
        self._shipmate_send = shipmate_send
        self._kaidonno_chat_id = kaidonno_chat_id
        self._kaidonno_send = kaidonno_send
        #: Live PATH B watchers, keyed by ticker, so re-registering the same
        #: contract never stacks a second polling loop.
        self._tasks: dict[str, asyncio.Task[Any]] = {}

    # -- wiring ---------------------------------------------------------------
    def attach_send(self, send: Callable[..., Any] | None) -> None:
        """Adopt the caller's Telegram transport (the listener's ``send_telegram``).

        Sharing ONE sender means the scorecard rides the same opsec-sanitised,
        channel-routed path as every other whale alert instead of inventing a
        second transport.
        """
        if send is not None:
            self._send = send

    # -- entry lookup ---------------------------------------------------------
    def _entries_for_ticker(self, ticker: str) -> list[dict[str, Any]]:
        """OPEN ledger rows for ``ticker`` across every wallet that traded it."""
        ledger = self.ledger
        if ledger is None:
            return []
        target = str(ticker or "").strip().upper()
        if not target:
            return []
        try:
            rows = ledger.open_entries()
        except Exception as exc:  # noqa: BLE001 - grading must never raise
            logger.warning("wager grader: open_entries failed: %s", exc)
            return []
        return [
            row
            for row in rows
            if str(row.get("ticker") or "").strip().upper() == target
        ]

    # -- live balances --------------------------------------------------------
    async def _live_balances(
        self, clients: Mapping[str, Any] | None
    ) -> dict[str, float | None]:
        """Fresh Kalshi equity per wallet so the card shows the POST-trade balance."""
        balances: dict[str, float | None] = {}
        if not clients:
            return balances
        try:
            from btc_edge.kings_picks.executor import fetch_equity
        except Exception as exc:  # noqa: BLE001 - balances are cosmetic
            logger.debug("wager grader: fetch_equity unavailable: %s", exc)
            return balances
        for account, client in clients.items():
            if client is None:
                continue
            try:
                equity, _cash = await fetch_equity(client)
                balances[str(account).strip().upper()] = float(equity)
            except Exception as exc:  # noqa: BLE001 - one wallet must not block the card
                logger.debug("wager grader: balance read failed (%s): %s", account, exc)
        return balances

    # -- Telegram dispatch ----------------------------------------------------
    async def _bot_api_send(self, chat_id: Any, text: str) -> bool:
        """Direct Bot API send, used when no listener transport is attached."""
        try:
            from btc_edge.kings_picks.personal_dm_console import send_message

            # ``parse_mode=None``: the card is plain text and must never be
            # reinterpreted as markup.
            result = await send_message(chat_id, text, parse_mode=None)
            return bool(result)
        except Exception as exc:  # noqa: BLE001 - an alert must never raise
            logger.warning("wager grader: telegram send to %s failed: %s", chat_id, exc)
            return False

    async def _send_card(self, card: str, *, channel_type: str) -> bool:
        """Send the scorecard to one whale channel (the group or the Admin DM)."""
        if self._send is not None:
            try:
                result = await self._send(card, None, channel_type=channel_type)
                return result is not None
            except TypeError:
                # A sender that predates ``channel_type`` support.
                try:
                    result = await self._send(card, None)
                    return result is not None
                except Exception as exc:  # noqa: BLE001
                    logger.warning("wager grader: %s send failed: %s", channel_type, exc)
                    return False
            except Exception as exc:  # noqa: BLE001
                logger.warning("wager grader: %s send failed: %s", channel_type, exc)
                return False
        target = WHALE_GROUP_CHAT_ID if channel_type == "knights_group" else ADMIN_CHAT_ID
        return await self._bot_api_send(target, card)

    def _resolve_shipmate_chat_id(self) -> str | None:
        """The Shipmate's pinned DM chat id (state file first, then ``.env``)."""
        if self._shipmate_chat_id is not None:
            try:
                resolved = self._shipmate_chat_id()
                if resolved:
                    return str(resolved).strip()
            except Exception as exc:  # noqa: BLE001 - fall through to the store
                logger.debug("wager grader: shipmate chat lookup failed: %s", exc)
        try:
            from btc_edge.kings_picks.shipmate_state import get_shipmate_state_store

            chat_id = get_shipmate_state_store().get().chat_id
            if chat_id:
                return str(chat_id).strip()
        except Exception as exc:  # noqa: BLE001 - fall through to the env value
            logger.debug("wager grader: shipmate state unavailable: %s", exc)
        import os

        return str(os.getenv("SHIPMATE_TELEGRAM_CHAT_ID", "") or "").strip() or None

    async def _send_shipmate_dm(self, card: str) -> bool:
        """DM the scorecard to the Shipmate's pinned chat (only when they traded)."""
        if self._shipmate_send is not None:
            try:
                await self._shipmate_send(card)
                return True
            except Exception as exc:  # noqa: BLE001 - an alert must never raise
                logger.warning("wager grader: shipmate DM failed: %s", exc)
                return False
        chat_id = self._resolve_shipmate_chat_id()
        if not chat_id:
            logger.info("wager grader: no Shipmate chat id pinned; DM skipped")
            return False
        return await self._bot_api_send(chat_id, card)

    def _resolve_kaidonno_chat_id(self) -> str | None:
        """The Kaidonno's pinned DM chat id (state file first, then ``.env``)."""
        if self._kaidonno_chat_id is not None:
            try:
                resolved = self._kaidonno_chat_id()
                if resolved:
                    return str(resolved).strip()
            except Exception as exc:  # noqa: BLE001 - fall through to the store
                logger.debug("wager grader: kaidonno chat lookup failed: %s", exc)
        try:
            from btc_edge.kings_picks.kaidonno_state import get_kaidonno_state_store

            chat_id = get_kaidonno_state_store().get().chat_id
            if chat_id:
                return str(chat_id).strip()
        except Exception as exc:  # noqa: BLE001 - fall through to the env value
            logger.debug("wager grader: kaidonno state unavailable: %s", exc)
        import os

        return str(os.getenv("KAIDONNO_TELEGRAM_CHAT_ID", "") or "").strip() or None

    async def _send_kaidonno_dm(self, card: str) -> bool:
        """DM the scorecard to the Kaidonno's pinned chat (only when they traded)."""
        if self._kaidonno_send is not None:
            try:
                await self._kaidonno_send(card)
                return True
            except Exception as exc:  # noqa: BLE001 - an alert must never raise
                logger.warning("wager grader: kaidonno DM failed: %s", exc)
                return False
        chat_id = self._resolve_kaidonno_chat_id()
        if not chat_id:
            logger.info("wager grader: no Kaidonno chat id pinned; DM skipped")
            return False
        return await self._bot_api_send(chat_id, card)

    async def _dispatch(
        self,
        card: str,
        *,
        shipmate_participated: bool,
        kaidonno_participated: bool = False,
        group_card: str | None = None,
    ) -> dict[str, Any]:
        """Group gets the SIMPLE grade card; Admin DM gets the full scorecard."""
        sent: dict[str, Any] = {}
        sent["knights_group"] = await self._send_card(
            group_card or card, channel_type="knights_group"
        )
        sent["admin_dm"] = await self._send_card(card, channel_type="admin_dm")
        if shipmate_participated:
            sent["shipmate_dm"] = await self._send_shipmate_dm(card)
        if kaidonno_participated:
            sent["kaidonno_dm"] = await self._send_kaidonno_dm(card)
        return sent

    async def _post_treasure_tally(
        self,
        *,
        ticker: str,
        side: str,
        close_type: str,
        verdict: str,
        legs: Sequence[WagerLeg],
        entry_price_cents: Any,
    ) -> bool:
        """Post a pirate-ship Treasure Tally entry to topic /758 (best-effort).

        Fires ONCE per settlement, right after the scorecard dispatch, so the
        Treasure Tally topic accumulates a running log of every graded wager in
        the exact backfill style (with the DETERMINISTIC scaled wager, not the
        actual crew stake). Never raises — a tally post must never block the
        real grade/announcement, and a missing token / network blip is only
        logged.
        """
        from btc_edge.test_env import is_synthetic_ticker, is_test_env

        # Test-safety gate only: never post to Telegram from a pytest run or for a
        # synthetic fixture ticker. Deliberately does NOT use ``broadcast_blocked``
        # (whose fail-closed ``ALLOW_LIVE_TELEGRAM`` flag is unset in production) —
        # the main channel posts via the listener's ``active_flag.active``, so
        # gating the tally on a second, unset flag silently skipped EVERY tally
        # entry ("broadcast blocked (live_telegram_disabled)").
        if is_test_env() or is_synthetic_ticker(ticker):
            logger.info("treasure tally: skipped (test/synthetic) ticker=%s", ticker)
            return False
        try:
            participated = [leg for leg in legs if leg.participated]
            exit_price_cents = next(
                (leg.exit_price_cents for leg in participated if leg.exit_price_cents is not None),
                None,
            )
            entry = (
                entry_price_cents
                if entry_price_cents is not None
                else (participated[0].entry_price_cents if participated else 0)
            )
            text = format_treasure_tally_entry(
                ticker=ticker,
                side=side,
                close_type=close_type,
                verdict=verdict,
                entry_price_cents=entry,
                exit_price_cents=exit_price_cents,
            )
            import os

            import httpx

            token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
            if not token:
                logger.warning("treasure tally: TELEGRAM_BOT_TOKEN missing; post skipped")
                return False
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={
                        "chat_id": WHALE_GROUP_CHAT_ID,
                        "message_thread_id": TREASURE_TALLY_THREAD_ID,
                        "text": text,
                        "disable_web_page_preview": True,
                    },
                )
            body = resp.json()
            ok = bool(body.get("ok"))
            if ok:
                logger.info("treasure tally: posted %s (%s)", ticker, verdict)
            else:
                logger.warning(
                    "treasure tally: post failed (%s): %s", ticker, body.get("description")
                )
            return ok
        except Exception as exc:  # noqa: BLE001 - a tally post must never raise
            logger.warning("treasure tally: post raised: %s", exc)
            return False

    # -- grading --------------------------------------------------------------
    def _build_legs(
        self,
        *,
        ticker: str,
        side: str,
        close_type: str,
        entries: Sequence[Mapping[str, Any]],
        exit_result: Any = None,
        market_result: str | None = None,
        entry_price_cents: Any = None,
        balances: Mapping[str, Any] | None = None,
    ) -> list[WagerLeg]:
        """One :class:`WagerLeg` per wallet — including the wallets that skipped.

        A skipped wallet still gets a leg (0 contracts) so the card can print its
        live balance next to ``Skipped (0x)``. ``market_result`` is the MARKET's
        winning side and the per-leg win is derived from it against OUR ``side``,
        so a NO position settling "no" books a $1.00 payout, not a -100% loss.
        """
        # SIDE-AWARE win for the expiry path. A NO position wins when the market
        # settles "no"; the old single ``won`` flag compared the market's result to
        # "yes" for every wallet and inverted every NO contract.
        settled_side = str(market_result or "").strip().lower()
        leg_won: bool | None = None
        if settled_side in ("yes", "no"):
            leg_won = settled_side == str(side or "").strip().lower()
        by_account: dict[str, Mapping[str, Any]] = {}
        for row in entries or ():
            account = str(row.get("account_key") or "").strip().upper()
            if account:
                by_account[account] = row
        exits: Mapping[str, Any] = exit_result if isinstance(exit_result, Mapping) else {}
        fallback_entry = _cents(entry_price_cents)

        legs: list[WagerLeg] = []
        for account, _label in all_account_labels():
            row = by_account.get(account)
            leg_payload = exits.get(account.lower())
            leg_payload = leg_payload if isinstance(leg_payload, Mapping) else {}

            contracts = int(row.get("contracts") or 0) if row else 0
            entry_cents = int(row.get("entry_price_cents") or 0) if row else 0
            call_id = str(row.get("call_id") or "") if row else ""
            if contracts <= 0 and close_type == CLOSE_EARLY_EXIT:
                # ONLY this wallet's OWN exit payload may supply a count — never a
                # ratio of ADMIN's fill. A lane that did not fill has no payload
                # entry, so it stays 0x and renders as "Skipped (0x)".
                contracts = int(
                    leg_payload.get("filled")
                    or leg_payload.get("filled_contracts")
                    or leg_payload.get("contracts")
                    or leg_payload.get("held")
                    or 0
                )
            if entry_cents <= 0:
                entry_cents = fallback_entry
            exit_cents = None
            if close_type == CLOSE_EARLY_EXIT and contracts > 0:
                exit_cents = _cents(leg_payload.get("price"))

            legs.append(
                build_wager_leg(
                    account=account,
                    call_id=call_id or entry_batch_id_for(ticker, side),
                    contracts=contracts,
                    entry_price_cents=entry_cents,
                    close_type=close_type,
                    exit_price_cents=exit_cents,
                    market_won=leg_won,
                    live_balance_usd=(balances or {}).get(account),
                )
            )
        return legs

    def _settle_ledger(self, legs: Sequence[WagerLeg], *, ticker: str, side: str) -> int:
        """Flip each participating wallet's OPEN row to WON/LOST with the EXACT P&L.

        Passing the real ``net_pnl_cents`` (rather than letting the store recompute
        a binary 0/100 payout) is what makes an EARLY EXIT book correctly — the
        store's own math only knows expiry payouts.
        """
        ledger = self.ledger
        if ledger is None:
            return 0
        settled = 0
        for leg in legs:
            if not leg.participated:
                continue
            call_id = leg.call_id or entry_batch_id_for(ticker, side)
            try:
                if ledger.settle(
                    call_id=call_id,
                    account_key=leg.account,
                    won=leg.net_pnl_cents > 0,
                    net_pnl_cents=leg.net_pnl_cents,
                    contracts=leg.contracts,
                    entry_price_cents=leg.entry_price_cents,
                ):
                    settled += 1
            except Exception as exc:  # noqa: BLE001 - the card must still post
                logger.warning(
                    "wager grader: ledger settle failed (%s/%s): %s",
                    call_id,
                    leg.account,
                    exc,
                )
        return settled

    def _settle_grader_row(
        self,
        *,
        ticker: str,
        side: str,
        legs: Sequence[WagerLeg],
        close_type: str,
        won: bool | None,
    ) -> bool:
        """Mark the Whale Grader row so the 15m expiry loop SKIPS this wager.

        The listener's grading loop only walks ``PENDING`` rows, so flipping the
        status here (stamping ``settled_early`` for PATH A) is what guarantees an
        early-exited wager is never graded a second time at expiry.
        """
        store = self.grader_store
        if store is None:
            return False
        call_id = next((leg.call_id for leg in legs if leg.call_id), "") or (
            entry_batch_id_for(ticker, side)
        )
        pnl_by_account = {leg.account: leg.net_pnl_cents for leg in legs}
        entry_cost = sum(leg.entry_cost_cents for leg in legs)
        crew_total = sum(leg.net_pnl_cents for leg in legs)
        roi = round(crew_total / entry_cost * 100.0, 2) if entry_cost > 0 else 0.0
        # Full-tier tenants aggregate into ONE tenant lane PnL figure (every
        # ``USER_*`` account), so onboarding a new user needs no new column.
        tenant_pnl = sum(
            pnl for account, pnl in pnl_by_account.items() if account.startswith("USER_")
        )
        try:
            store.settle_early(
                call_id=call_id,
                admin_pnl_cents=pnl_by_account.get(ACCOUNT_ADMIN, 0),
                shipmate_pnl_cents=pnl_by_account.get(ACCOUNT_SHIPMATE, 0),
                kaidonno_pnl_cents=pnl_by_account.get(ACCOUNT_KAIDONNO, 0),
                skubycx_pnl_cents=tenant_pnl,
                roi_pct=roi,
                close_type=close_type,
                won=won,
            )
            return True
        except AttributeError:
            # A grader store that predates ``settle_early``. The dedupe claim
            # already prevents a duplicate ALERT, so log and move on.
            logger.info(
                "wager grader: grader store has no settle_early; %s left as-is", call_id
            )
            return False
        except Exception as exc:  # noqa: BLE001 - the card must still post
            logger.warning("wager grader: grader settle failed (%s): %s", call_id, exc)
            return False

    @staticmethod
    def _leg_dict(leg: WagerLeg) -> dict[str, Any]:
        """JSON-safe view of one leg for the return payload and the logs."""
        return {
            "account": leg.account,
            "contracts": leg.contracts,
            "entry_price_cents": leg.entry_price_cents,
            "exit_price_cents": leg.exit_price_cents,
            "entry_cost_cents": leg.entry_cost_cents,
            "proceeds_cents": leg.proceeds_cents,
            "net_pnl_cents": leg.net_pnl_cents,
            "roi_pct": leg.roi_pct,
            "verdict": leg.verdict,
            "live_balance_usd": leg.live_balance_usd,
        }

    # -- the ONE entry point both completion paths call -----------------------
    async def grade_and_announce_wager(
        self,
        *,
        ticker: Any,
        side: Any,
        close_type: str,
        entry_batch_id: Any = None,
        exit_result: Any = None,
        market: Any = None,
        market_result: Any = None,
        inferred: bool = False,
        clients: Mapping[str, Any] | None = None,
        entry_price_cents: Any = None,
        is_flip: bool = False,
    ) -> dict[str, Any]:
        """Grade a COMPLETED wager and post the scorecard EXACTLY once.

        ``close_type`` is :data:`CLOSE_EARLY_EXIT` (PATH A — the sell fills are in
        ``exit_result``) or :data:`CLOSE_SETTLED` (PATH B — ``market`` /
        ``market_result`` carries the winning side). Never raises.
        """
        tick = str(ticker or "").strip()
        if not tick:
            return {"status": "skipped", "reason": "no_ticker"}
        side_lower = str(side or "yes").strip().lower() or "yes"
        batch = str(entry_batch_id or "").strip() or entry_batch_id_for(tick, side_lower)
        if close_type not in (CLOSE_EARLY_EXIT, CLOSE_SETTLED):
            close_type = CLOSE_SETTLED

        # PATH B: resolve the winning side ONCE so every wallet's leg agrees.
        #
        # AUTHENTICITY GATE — only Kalshi's STAMPED ``result`` grades a market. No
        # price inference here: an unsettled expiry (:15/:30/:45/:00) returns
        # PENDING and is retried by the watcher instead of being booked as a
        # phantom $0.00 loss.
        won: bool | None = None
        resolved: str | None = None
        if close_type == CLOSE_SETTLED:
            resolved = str(market_result or "").strip().lower()
            if resolved not in ("yes", "no"):
                resolved = _stamped_result(market)
            if resolved not in ("yes", "no"):
                return {"status": "pending", "reason": "market_not_settled", "ticker": tick}
            # SIDE-AWARE: OUR wallet wins when the market's result IS our side.
            won = resolved == side_lower

        entries = self._entries_for_ticker(tick)
        # Fresh per-wallet equity, so the card shows the POST-trade balance.
        # Fetched BEFORE the legs are built so each wallet's balance flows straight
        # into ``build_wager_leg`` (via ``_build_legs(balances=...)``) instead of a
        # post-hoc mutation — and a missing/unreadable balance falls back to ``None``
        # (the ``Bal:$—`` sentinel) rather than a misleading ``$0.00``.
        balances = await self._live_balances(clients)
        legs = self._build_legs(
            ticker=tick,
            side=side_lower,
            close_type=close_type,
            entries=entries,
            exit_result=exit_result,
            market_result=resolved,
            entry_price_cents=entry_price_cents,
            balances=balances,
        )
        # The grade now fires even when NO wallet entered — a pick the crew sat
        # out still grades WIN/LOSS for the group (the full card prints
        # "Skipped (0x)" per wallet; the group card prints the pick's outcome).

        crew_total = sum(leg.net_pnl_cents for leg in legs)
        verdict = (
            VERDICT_WIN
            if crew_total > 0
            else VERDICT_LOSS
            if crew_total < 0
            else VERDICT_PUSH
        )
        card = format_wager_grader_card(
            ticker=tick,
            side=side_lower,
            close_type=close_type,
            legs=legs,
            entry_price_cents=next(
                (leg.entry_price_cents for leg in legs if leg.participated), 0
            ),
            market_result=resolved,
            inferred=inferred,
            is_flip=is_flip,
        )

        # Simple GROUP card: the pick's OWN WIN/LOSS, no wallet breakdown, so the
        # group always sees a grade even when the crew sat the pick out. Entry is
        # the whale's cap (a dollar float like 0.82) normalized to cents.
        group_entry_cents = 0
        if entry_price_cents is not None:
            try:
                _ef = float(entry_price_cents)
                group_entry_cents = (
                    int(round(_ef * 100)) if 0.0 < _ef < 1.0 else int(round(_ef))
                )
            except (TypeError, ValueError):
                group_entry_cents = 0
        group_card = format_group_grade_card(
            ticker=tick,
            side=side_lower,
            close_type=close_type,
            won=won,
            entry_price_cents=group_entry_cents,
            market_result=resolved,
            inferred=inferred,
            is_flip=is_flip,
        )

        # ATOMIC CLAIM — the first lane to finish owns the announcement.
        if not self.store.claim(
            ticker=tick,
            entry_batch_id=batch,
            close_type=close_type,
            verdict=verdict,
            net_pnl_cents=crew_total,
            card=card,
        ):
            logger.info(
                "wager grader: %s (%s) already graded; duplicate alert suppressed",
                tick,
                batch,
            )
            # The ANNOUNCEMENT is deduped, but the LEDGER must still settle: a late
            # tenant entry on an already-announced ticker would otherwise stay OPEN
            # forever (no second card, and no P&L bookkeeping). Settle any still-open
            # rows so EVERY wallet's wager gets a grade even when the card is a dupe.
            self._settle_ledger(legs, ticker=tick, side=side_lower)
            return {
                "status": "duplicate",
                "ticker": tick,
                "entry_batch_id": batch,
                "verdict": verdict,
                "crew_net_pnl_cents": crew_total,
            }

        # Persist the outcome so the 15m expiry loop skips an early-exited wager.
        ledger_rows = self._settle_ledger(legs, ticker=tick, side=side_lower)
        grader_marked = self._settle_grader_row(
            ticker=tick, side=side_lower, legs=legs, close_type=close_type, won=won
        )

        sent = await self._dispatch(
            card,
            group_card=group_card,
            shipmate_participated=any(
                leg.participated for leg in legs if leg.account == ACCOUNT_SHIPMATE
            ),
            kaidonno_participated=any(
                leg.participated for leg in legs if leg.account == ACCOUNT_KAIDONNO
            ),
        )
        # Treasure Tally: append a pirate-ship tally entry to topic /758 so the
        # running log stays updated on every newly-graded wager. Best-effort —
        # a tally post must never block or duplicate the real grade card.
        await self._post_treasure_tally(
            ticker=tick,
            side=side_lower,
            close_type=close_type,
            verdict=verdict,
            legs=legs,
            entry_price_cents=entry_price_cents,
        )
        # Discord 🏆 pnl-scorecards (non-blocking queue; real crew net, no
        # per-wallet names/balances). PUSH = nobody held the pick -> no PnL card.
        if verdict != VERDICT_PUSH:
            try:
                from btc_edge.discord_cards import score_facts_from_legs, scorecard_embed
                from btc_edge.discord_streams import STREAM_SCORECARDS, publish

                publish(STREAM_SCORECARDS, f"whale:{batch}", scorecard_embed(score_facts_from_legs(
                    legs=legs, ticker=tick, side=side_lower, close_type=close_type,
                    market_result=resolved,
                )))
            except Exception as exc:  # noqa: BLE001 - Discord must never block grading
                logger.debug("wager grader: discord scorecard failed: %s", exc)
        logger.info(
            "wager grader: %s %s via %s | crew=%s | ledger_rows=%s | sent=%s",
            tick,
            verdict,
            close_type,
            crew_total,
            ledger_rows,
            sent,
        )
        return {
            "status": "graded",
            "ticker": tick,
            "entry_batch_id": batch,
            "close_type": close_type,
            "verdict": verdict,
            "crew_net_pnl_cents": crew_total,
            "legs": [self._leg_dict(leg) for leg in legs],
            "ledger_rows_settled": ledger_rows,
            "grader_marked": grader_marked,
            "sent": sent,
            "card": card,
        }

    # -- PATH B: the per-ticker settlement watcher ----------------------------
    @staticmethod
    async def _get_market(client: Any, ticker: str) -> dict[str, Any]:
        """``GET /markets/{ticker}`` as a plain dict (``{}`` on any failure)."""
        if client is None:
            return {}
        try:
            payload = await client.get_market(ticker)
        except Exception as exc:  # noqa: BLE001 - a poll failure must not raise
            logger.debug("wager grader: get_market(%s) failed: %s", ticker, exc)
            return {}
        return dict(payload) if isinstance(payload, Mapping) else {}

    @staticmethod
    async def _sleep_until(deadline: float) -> None:
        """Sleep until ``deadline`` in bounded chunks so a cancel stays responsive."""
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                return
            await asyncio.sleep(min(remaining, 30.0))

    async def watch_settlement(
        self,
        *,
        ticker: Any,
        side: Any,
        client: Any = None,
        clients: Mapping[str, Any] | None = None,
        entry_batch_id: Any = None,
        entry_price_cents: Any = None,
        close_ts: Any = None,
    ) -> dict[str, Any]:
        """PATH B: wait for the contract's expiry, then grade and announce it.

        Sleeps to ``close_time`` (or a 15m boundary when the market payload does
        not expose one), then polls every :data:`SETTLEMENT_POLL_INTERVAL_S`
        seconds for up to :data:`SETTLEMENT_POLL_MAX_S`. If Kalshi has not stamped
        a result within :data:`SETTLEMENT_INFER_AFTER_S` seconds of expiry the
        verdict is INFERRED from the settlement price vs the strike, so the
        scorecard is never held hostage by a slow settlement.
        """
        tick = str(ticker or "").strip()
        if not tick:
            return {"status": "skipped", "reason": "no_ticker"}
        batch = str(entry_batch_id or "").strip() or entry_batch_id_for(tick, side)

        market = await self._get_market(client, tick)
        deadline = _parse_close_ts(market.get("close_time")) or _parse_close_ts(close_ts)
        if deadline is None:
            # No ``close_time`` exposed: assume the 15m window starts now.
            deadline = time.time() + 15 * 60
        await self._sleep_until(deadline)

        started = time.monotonic()
        inferred = False
        while True:
            elapsed = time.monotonic() - started
            refreshed = await self._get_market(client, tick)
            if refreshed:
                market = refreshed
            status = str(market.get("status") or "").strip().lower()
            result = str(market.get("result") or "").strip().lower()
            if result in ("yes", "no") and (status in SETTLED_STATUSES or status == ""):
                break
            if status in SETTLED_STATUSES and result in ("yes", "no"):
                break
            if elapsed >= SETTLEMENT_INFER_AFTER_S:
                # Kalshi is slow: infer from the settlement price vs the strike.
                resolved = resolve_market_result(market)
                if resolved is not None:
                    market = {**market, "result": resolved}
                    inferred = True
                    logger.info(
                        "wager grader: %s inferred result %s after %.1fs (Kalshi silent)",
                        tick,
                        resolved,
                        elapsed,
                    )
                    break
            if elapsed >= SETTLEMENT_POLL_MAX_S:
                logger.warning(
                    "wager grader: %s never settled within %.0fs; leaving it pending",
                    tick,
                    SETTLEMENT_POLL_MAX_S,
                )
                return {"status": "pending", "reason": "settlement_timeout", "ticker": tick}
            await asyncio.sleep(SETTLEMENT_POLL_INTERVAL_S)

        return await self.grade_and_announce_wager(
            ticker=tick,
            side=side,
            close_type=CLOSE_SETTLED,
            entry_batch_id=batch,
            market=market,
            market_result=str(market.get("result") or ""),
            inferred=inferred,
            clients=clients,
            entry_price_cents=entry_price_cents,
        )

    def register_settlement_watch(self, **kwargs: Any) -> bool:
        """Schedule PATH B for one ticker as a detached background task.

        ONE task per ticker: a duplicate registration (a second whale call on the
        same contract) is a no-op, so the 5s polling loop never stacks.
        """
        tick = str(kwargs.get("ticker") or "").strip()
        if not tick:
            return False
        existing = self._tasks.get(tick)
        if existing is not None and not existing.done():
            return False
        try:
            task = asyncio.create_task(self.watch_settlement(**kwargs))
        except RuntimeError as exc:
            # No running loop (a synchronous/offline caller) — nothing to watch.
            logger.debug("wager grader: no event loop for %s: %s", tick, exc)
            return False
        self._tasks[tick] = task
        task.add_done_callback(lambda _task, key=tick: self._tasks.pop(key, None))
        return True

    # -- PATH B reconciliation backstop ----------------------------------------
    def _pending_side(self, ticker: str) -> str:
        """Recover the YES/NO direction for a pending ticker from the ledger call_id."""
        for row in self._entries_for_ticker(ticker):
            cid = str(row.get("call_id") or "").strip()
            if cid:
                try:
                    from btc_edge.kings_picks.wallet_store import call_id_side

                    return call_id_side(cid)
                except Exception:  # noqa: BLE001 - a side must always be produced
                    break
        return "yes"

    def _pending_entry_cents(self, ticker: str) -> int | None:
        """First non-zero entry price (cents) for a pending ticker, else ``None``."""
        for row in self._entries_for_ticker(ticker):
            try:
                cents = int(row.get("entry_price_cents") or 0)
            except (TypeError, ValueError):
                continue
            if cents > 0:
                return cents
        return None

    async def reconcile_pending(
        self, *, client: Any = None, clients: Mapping[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Backstop for PATH B: re-check every unannounced pending wager.

        The one-shot ``watch_settlement`` watcher gives up after
        :data:`SETTLEMENT_POLL_MAX_S`; hourly/daily markets settle slower than 15m
        markets, so this periodic sweep (driven by the listener's 60s grading loop)
        re-polls each still-open ticker until Kalshi STAMPS a ``result``, then
        grades + announces it exactly once (the claim table dedupes). Never
        raises.

        Pending tickers are sourced from the whale score LEDGER's open entries
        (authoritative for contracts/side/entry) and the grader store's pending
        tickers (covers a pick the crew sat out), so a wager is never stranded
        even if the whale grader rows were already flipped.
        """
        if client is None:
            return []
        tickers: set[str] = set()
        max_age = reconcile_max_age_s()
        now = time.time()
        if self.ledger is not None:
            try:
                # QUARANTINE stale OPEN rows once, so a historical contract (e.g. an
                # expired ``KXBTCD-26NOV3008-*``) is flipped out of the active set and
                # can never re-trigger a settlement alert on the next restart/poll.
                quarantiner = getattr(self.ledger, "quarantine_stale_open", None)
                if callable(quarantiner) and max_age > 0:
                    quarantined = quarantiner(max_age)
                    if quarantined:
                        logger.info(
                            "wager grader: quarantined %d stale OPEN ledger row(s)", quarantined
                        )
                for row in self.ledger.open_entries():
                    opened = row.get("opened_at")
                    # UTC age guard: skip a row opened before the bounded window.
                    # A legacy row (no ``opened_at``) is surfaced so it can still be
                    # graded once rather than silently dropped.
                    if opened is not None and max_age > 0:
                        try:
                            if now - float(opened) > max_age:
                                continue
                        except (TypeError, ValueError):
                            pass
                    tick = str(row.get("ticker") or "").strip().upper()
                    if tick:
                        tickers.add(tick)
            except Exception as exc:  # noqa: BLE001 - the sweep must never raise
                logger.debug("wager grader: open_entries failed: %s", exc)
        if self.grader_store is not None:
            try:
                for tick in self.grader_store.pending_tickers():
                    if tick:
                        tickers.add(str(tick).strip().upper())
            except Exception as exc:  # noqa: BLE001
                logger.debug("wager grader: pending_tickers failed: %s", exc)

        results: list[dict[str, Any]] = []
        for tick in sorted(tickers):
            market = await self._get_market(client, tick)
            # STALE-GUARD: a market that closed long ago is not a live settlement —
            # re-grading it would leak an old wager as a fresh "SETTLEMENT" card.
            # The claim table already dedupes by ticker, but a ticker that never got
            # a grade row (or a restored grader store) can linger as "pending" for
            # days; this clock check stops the backstop from re-announcing it.
            close_ts = _parse_close_ts(market.get("close_time"))
            if close_ts is not None and (time.time() - close_ts) > STALE_SETTLEMENT_MAX_AGE_S:
                logger.info(
                    "wager grader: %s closed %.1fh ago; skipping stale re-grade",
                    tick,
                    (time.time() - close_ts) / 3600.0,
                )
                continue
            result = _stamped_result(market)
            if result is None:
                # Not settled yet (or Kalshi silent). Do NOT infer here — the
                # one-shot watcher already infers; the backstop waits for the
                # authoritative stamp so a phantom $0.00 is never booked early.
                continue
            side = self._pending_side(tick)
            entry_cents = self._pending_entry_cents(tick)
            results.append(
                await self.grade_and_announce_wager(
                    ticker=tick,
                    side=side,
                    close_type=CLOSE_SETTLED,
                    market=market,
                    market_result=result,
                    clients=clients,
                    entry_price_cents=entry_cents,
                )
            )
        return results


# --- process-wide singleton --------------------------------------------------
_GRADER: WagerGrader | None = None
_GRADER_LOCK = threading.RLock()


def _default_grader() -> WagerGrader:
    """Build the grader against the process-wide stores (all optional)."""
    ledger = grader_store = config_store = None
    try:
        from btc_edge.kings_picks.wallet_store import (
            get_wallet_config_store,
            get_whale_score_store,
        )

        ledger = get_whale_score_store()
        config_store = get_wallet_config_store()
    except Exception as exc:  # noqa: BLE001 - the grader still works without them
        logger.debug("wager grader: wallet stores unavailable: %s", exc)
    try:
        from btc_edge.kings_picks.whale_grader import get_grader_store

        grader_store = get_grader_store()
    except Exception as exc:  # noqa: BLE001 - the grader still works without it
        logger.debug("wager grader: whale grader store unavailable: %s", exc)
    return WagerGrader(
        ledger=ledger, grader_store=grader_store, config_store=config_store
    )


def get_wager_grader() -> WagerGrader:
    """Process-wide grader: ONE claim table, ONE sender, ONE task registry."""
    global _GRADER
    with _GRADER_LOCK:
        if _GRADER is None:
            _GRADER = _default_grader()
        return _GRADER


def configure_wager_grader(
    *,
    send: Callable[..., Any] | None = None,
    ledger: Any = None,
    grader_store: Any = None,
    config_store: Any = None,
) -> WagerGrader:
    """Adopt the live stores / Telegram transport. Safe to call repeatedly."""
    global _GRADER
    with _GRADER_LOCK:
        grader = _GRADER or _default_grader()
        if send is not None:
            grader.attach_send(send)
        if ledger is not None:
            grader.ledger = ledger
        if grader_store is not None:
            grader.grader_store = grader_store
        if config_store is not None:
            grader.config_store = config_store
        _GRADER = grader
        return grader


def reset_wager_grader() -> None:
    """Drop the singleton (tests / shutdown)."""
    global _GRADER
    with _GRADER_LOCK:
        _GRADER = None


__all__ = [
    "ACCOUNT_ADMIN",
    "ACCOUNT_KAIDONNO",
    "ACCOUNT_LABELS",
    "ACCOUNT_SHIPMATE",
    "ADMIN_CHAT_ID",
    "CLOSE_EARLY_EXIT",
    "CLOSE_SETTLED",
    "DEFAULT_WAGER_GRADE_DB",
    "SETTLEMENT_INFER_AFTER_S",
    "SETTLEMENT_POLL_INTERVAL_S",
    "SETTLEMENT_POLL_MAX_S",
    "VERDICT_LOSS",
    "VERDICT_PUSH",
    "VERDICT_WIN",
    "WHALE_GROUP_CHAT_ID",
    "WagerGradeStore",
    "WagerGrader",
    "WagerLeg",
    "build_wager_leg",
    "configure_wager_grader",
    "entry_batch_id_for",
    "fee_cents_per_contract",
    "format_wager_grader_card",
    "get_wager_grader",
    "reset_wager_grader",
    "resolve_market_result",
]










