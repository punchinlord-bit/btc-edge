"""Automated Whale Grader + the spectacular 3-Family Progress Showcase.

Every whale call is graded on Kalshi market settlement and permanently recorded
in ``whale_grader_ledger`` inside ``data/wallet_configs.db``. The result powers
the public "THE BLACK PEARL WHALE MODULE" leaderboard that new visitors and members
read in the channel, so the numbers must always be honest and always be live.

Grade lifecycle::

    PENDING      -- recorded when the call is accepted (auto or held)
    WIN          -- settled in our favour  (ROI = (100-entry)/entry)
    LOSS         -- settled against us     (ROI = -100)
    SHIELD_SAVED -- a HOLD_MANUAL longshot that settled as a loss. Nothing was
                    risked, so the shield "saved" the exact 15% wager that would
                    have been lost. This is a WIN for the risk engine, not the
                    trade.
    MISSED_WIN   -- a HOLD_MANUAL longshot that would have won. The shield cost
                    us a winner; tracked honestly but never counted as a save.

The three official families are ``REGULAR`` / ``EXPERIMENTAL`` / ``LONGSHOT`` and
every graded row belongs to exactly one of them (see ``longshot_arbiter``).
"""

from __future__ import annotations

import html
import logging
import sqlite3
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from btc_edge.kings_picks.longshot_arbiter import (
    FAMILY_EMOJI,
    classify_call_family,
)
from btc_edge.kings_picks.opsec_formatter import sanitize_outbound_text

logger = logging.getLogger(__name__)

# --- grade statuses ----------------------------------------------------------
GRADE_PENDING = "PENDING"
GRADE_WIN = "WIN"
GRADE_LOSS = "LOSS"
GRADE_SHIELD_SAVED = "SHIELD_SAVED"
GRADE_MISSED_WIN = "MISSED_WIN"
GRADE_STATUSES: tuple[str, ...] = (
    GRADE_PENDING,
    GRADE_WIN,
    GRADE_LOSS,
    GRADE_SHIELD_SAVED,
    GRADE_MISSED_WIN,
)
# Only these count toward the public win-rate / P&L leaderboard.
GRADED_STATUSES: frozenset[str] = frozenset({GRADE_WIN, GRADE_LOSS, GRADE_SHIELD_SAVED})

# Kalshi reports a settled market with one of these statuses.
SETTLED_STATUSES: frozenset[str] = frozenset({"settled", "finalized"})

DEFAULT_GRADER_DB_PATH = "data/wallet_configs.db"

GRADER_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS whale_grader_ledger (
        call_id TEXT PRIMARY KEY,
        ticker TEXT NOT NULL,
        asset TEXT NOT NULL DEFAULT 'BTC',
        strike_label TEXT NOT NULL DEFAULT '',
        side TEXT NOT NULL DEFAULT 'yes',
        entry_price_cents INTEGER NOT NULL DEFAULT 0,
        call_family TEXT NOT NULL DEFAULT 'REGULAR',
        is_extra_call INTEGER NOT NULL DEFAULT 0,
        arbiter_decision TEXT NOT NULL DEFAULT 'AUTO_STANDARD',
        grade_status TEXT NOT NULL DEFAULT 'PENDING',
        roi_pct REAL,
        admin_pnl_cents INTEGER,
        partner_pnl_cents INTEGER,
        shield_saved_cents INTEGER,
        graded_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_grader_status ON whale_grader_ledger(grade_status)",
    "CREATE INDEX IF NOT EXISTS idx_grader_ticker ON whale_grader_ledger(ticker)",
    "CREATE INDEX IF NOT EXISTS idx_grader_family ON whale_grader_ledger(call_family)",
)

# Additive columns (beyond the spec's list) that make the P&L math exact without
# a join back to whale_score_ledger. Applied to pre-existing DBs by migration.
_ADDITIVE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("admin_contracts", "INTEGER NOT NULL DEFAULT 0"),
    ("partner_contracts", "INTEGER NOT NULL DEFAULT 0"),
    # Tier-3 SHIPMATE wallet (@l1lmanss). Additive so an upgraded production DB
    # gains the column without a table rebuild.
    ("shipmate_contracts", "INTEGER NOT NULL DEFAULT 0"),
    # Tier-4 KAIDONNO wallet (@kaidonno). Additive so an upgraded production DB
    # gains the column without a table rebuild.
    ("kaidonno_contracts", "INTEGER NOT NULL DEFAULT 0"),
    # Full-tier tenant @skubycx. Additive so an upgraded production DB gains the
    # column without a table rebuild.
    ("skubycx_contracts", "INTEGER NOT NULL DEFAULT 0"),
    # Immediate post-wager grader (PATH A): an early Whale/Knight exit grades the
    # row from the SELL fills, so the 15m expiry loop must SKIP it entirely.
    ("shipmate_pnl_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("kaidonno_pnl_cents", "INTEGER NOT NULL DEFAULT 0"),
    # Full-tier tenant @skubycx PnL (settlement/early-exit) — same additive pattern.
    ("skubycx_pnl_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("settled_early", "INTEGER NOT NULL DEFAULT 0"),
)

PROGRESS_BLOCKS = 10
BAR_FILLED = "\U0001f7e9"
BAR_EMPTY = "\u2b1c"
HRULE = "\u2501" * 22


def _utcnow_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def money(cents: Any) -> str:
    """Format cents as a signed dollar string -- never ``$-18.00``.

    Positive values get a ``+`` prefix; negatives keep the minus BEFORE the
    dollar sign (``-$18.00``), which is what an operator expects to read.
    """
    value = _as_int(cents) / 100.0
    if value < 0:
        return f"-${abs(value):,.2f}"
    return f"+${value:,.2f}"


def progress_bar(win_rate: Any, blocks: int = PROGRESS_BLOCKS) -> str:
    """Build a 10-block emoji progress bar from a 0-1 win rate."""
    rate = _as_float(win_rate, 0.0)
    # Accept a 0-100 percentage too.
    if rate > 1.0:
        rate = rate / 100.0
    rate = max(0.0, min(1.0, rate))
    total = max(1, int(blocks))
    filled = max(0, min(total, int(round(rate * total))))
    return BAR_FILLED * filled + BAR_EMPTY * (total - filled)


def grade_letter(win_rate: Any, net_pnl_cents: Any = 0) -> str:
    """Dynamic letter grade from win rate, nudged by realised P&L.

    ``A+`` for >=75% WR *or* a strongly positive book; then A / B+ / B / C+ / C /
    D. The P&L nudge lets a 70% WR book with a big negative net drop to A instead
    of A+, so the grade never flatters a losing account.
    """
    rate = _as_float(win_rate, 0.0)
    if rate > 1.0:
        rate = rate / 100.0
    pnl = _as_int(net_pnl_cents)
    if rate >= 0.75 or (rate >= 0.65 and pnl > 0):
        return "A+"
    if rate >= 0.65:
        return "A"
    if rate >= 0.55:
        return "B+"
    if rate >= 0.45:
        return "B"
    if rate >= 0.35:
        return "C+"
    if rate >= 0.25:
        return "C"
    return "D"


@dataclass(frozen=True)
class FamilyStats:
    """Aggregated record for ONE module family."""

    family: str
    wins: int = 0
    losses: int = 0
    shield_saves: int = 0
    missed_wins: int = 0
    pnl_cents: int = 0
    shield_saved_cents: int = 0
    roi_sum: float = 0.0

    @property
    def graded(self) -> int:
        return self.wins + self.losses

    @property
    def win_rate(self) -> float:
        return (self.wins / self.graded) if self.graded else 0.0

    @property
    def win_rate_pct(self) -> float:
        return self.win_rate * 100.0

    @property
    def avg_roi_pct(self) -> float:
        return (self.roi_sum / self.graded) if self.graded else 0.0

    @property
    def bar(self) -> str:
        return progress_bar(self.win_rate)

    @property
    def pnl_str(self) -> str:
        return money(self.pnl_cents)

    @property
    def emoji(self) -> str:
        return FAMILY_EMOJI.get(self.family, "\U0001f48e")


@dataclass(frozen=True)
class OverallStats:
    """Aggregated record across all three families."""

    wins: int = 0
    losses: int = 0
    shield_saves: int = 0
    missed_wins: int = 0
    pnl_cents: int = 0
    shield_saved_cents: int = 0

    @property
    def graded(self) -> int:
        return self.wins + self.losses

    @property
    def win_rate(self) -> float:
        return (self.wins / self.graded) if self.graded else 0.0

    @property
    def win_rate_pct(self) -> float:
        return self.win_rate * 100.0

    @property
    def bar(self) -> str:
        return progress_bar(self.win_rate)

    @property
    def pnl_str(self) -> str:
        return money(self.pnl_cents)

    @property
    def letter(self) -> str:
        return grade_letter(self.win_rate, self.pnl_cents)

    @property
    def saved_dollars(self) -> float:
        return _as_int(self.shield_saved_cents) / 100.0


def _settled_side(market: Any) -> str | None:
    """Return ``"yes"``/``"no"`` for the winning side of a settled market.

    Kalshi exposes the outcome as ``result`` ("yes"/"no") and/or
    ``settlement_value`` (0 or 100 cents). Both shapes are handled; anything
    unresolvable returns ``None`` so the row stays PENDING instead of being
    graded on a guess.
    """
    if not isinstance(market, dict):
        return None
    result = market.get("result")
    if isinstance(result, str):
        text = result.strip().lower()
        if text in ("yes", "true", "1"):
            return "yes"
        if text in ("no", "false", "0"):
            return "no"
    for key in ("settlement_value", "settlement_value_dollars", "last_price"):
        if key not in market:
            continue
        raw = market.get(key)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        # Dollar fractions (0.0/1.0) vs cents (0/100) -- normalise to cents.
        if 0.0 < value <= 1.0:
            value *= 100.0
        if value >= 50.0:
            return "yes"
        if value <= 0.0:
            return "no"
    return None


def _pnl_for(row: dict[str, Any], won: bool, account: str) -> int:
    """Realised P&L in cents for one account on one graded call.

    A winning binary pays ``(100 - entry)`` per contract; a losing one returns
    zero, so the loss is ``-entry`` per contract.
    """
    contracts = max(0, _as_int(row.get(f"{account}_contracts")))
    if contracts <= 0:
        return 0
    entry = max(1, _as_int(row.get("entry_price_cents")))
    if won:
        return contracts * (100 - entry)
    return -(contracts * entry)


class WhaleGraderStore:
    """SQLite WAL store for the automated Whale Grader ledger."""

    def __init__(self, path: str | Path = DEFAULT_GRADER_DB_PATH) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            for statement in GRADER_SCHEMA:
                self._conn.execute(statement)
            self._migrate()
            self._conn.commit()

    # -- schema -----------------------------------------------------------
    def _migrate(self) -> None:
        """Add the additive columns to a pre-existing ledger (idempotent)."""
        existing = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(whale_grader_ledger)").fetchall()
        }
        for name, ddl in _ADDITIVE_COLUMNS:
            if name in existing:
                continue
            try:
                self._conn.execute(f"ALTER TABLE whale_grader_ledger ADD COLUMN {name} {ddl}")
                logger.info("whale grader: added column %s", name)
            except sqlite3.OperationalError as exc:
                logger.warning("whale grader: column %s not added: %s", name, exc)

    # -- writes -----------------------------------------------------------
    def record_call(
        self,
        *,
        call_id: Any,
        ticker: Any,
        asset: Any = "BTC",
        strike_label: Any = "",
        side: Any = "yes",
        entry_price_cents: Any = 0,
        call_family: Any = None,
        arbiter_decision: Any = "AUTO_STANDARD",
        is_extra_call: bool = False,
        admin_contracts: Any = 0,
        partner_contracts: Any = 0,
        shipmate_contracts: Any = 0,
        kaidonno_contracts: Any = 0,
        skubycx_contracts: Any = 0,
        shield_saved_cents: Any = None,
    ) -> bool:
        """Upsert a PENDING grader row the moment a call is accepted.

        ``call_family`` is auto-classified from the entry price + tier when not
        supplied, so a caller can never accidentally mis-file a longshot.
        """
        cid = str(call_id or "").strip()
        tick = str(ticker or "").strip()
        if not cid or not tick:
            return False
        family = str(call_family or "").strip().upper()
        if family not in FAMILY_EMOJI:
            family = classify_call_family(entry_price_cents, tier=None, text=None)
        with self._lock:
            self._conn.execute(
                "INSERT INTO whale_grader_ledger("
                "call_id, ticker, asset, strike_label, side, entry_price_cents, "
                "call_family, is_extra_call, arbiter_decision, grade_status, "
                "admin_contracts, partner_contracts, shipmate_contracts, "
                "kaidonno_contracts, skubycx_contracts, shield_saved_cents"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(call_id) DO UPDATE SET "
                "ticker=excluded.ticker, asset=excluded.asset, "
                "strike_label=excluded.strike_label, side=excluded.side, "
                "entry_price_cents=excluded.entry_price_cents, "
                "call_family=excluded.call_family, is_extra_call=excluded.is_extra_call, "
                "arbiter_decision=excluded.arbiter_decision, "
                "admin_contracts=excluded.admin_contracts, "
                "partner_contracts=excluded.partner_contracts, "
                "shipmate_contracts=excluded.shipmate_contracts, "
                "kaidonno_contracts=excluded.kaidonno_contracts, "
                "skubycx_contracts=excluded.skubycx_contracts, "
                "shield_saved_cents=COALESCE(excluded.shield_saved_cents, "
                "whale_grader_ledger.shield_saved_cents)",
                (
                    cid,
                    tick,
                    str(asset or "BTC").strip().upper() or "BTC",
                    str(strike_label or "").strip(),
                    str(side or "yes").strip().lower(),
                    _as_int(entry_price_cents),
                    family,
                    1 if is_extra_call else 0,
                    str(arbiter_decision or "AUTO_STANDARD").strip().upper(),
                    GRADE_PENDING,
                    max(0, _as_int(admin_contracts)),
                    max(0, _as_int(partner_contracts)),
                    max(0, _as_int(shipmate_contracts)),
                    max(0, _as_int(kaidonno_contracts)),
                    max(0, _as_int(skubycx_contracts)),
                    None if shield_saved_cents is None else max(0, _as_int(shield_saved_cents)),
                ),
            )
            self._conn.commit()
        return True

    def record_held(
        self,
        *,
        call_id: Any,
        ticker: Any,
        shield_saved_cents: Any = 0,
        **kwargs: Any,
    ) -> bool:
        """Record a HOLD_MANUAL longshot so the Grader can later prove the save."""
        return self.record_call(
            call_id=call_id,
            ticker=ticker,
            arbiter_decision="HOLD_MANUAL",
            shield_saved_cents=shield_saved_cents,
            **kwargs,
        )

    # -- settlement -------------------------------------------------------
    def pending_tickers(self) -> list[str]:
        """Distinct tickers still awaiting a settlement grade."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT ticker FROM whale_grader_ledger WHERE grade_status=?",
                (GRADE_PENDING,),
            ).fetchall()
        return [str(r["ticker"]) for r in rows if r["ticker"]]

    def entry(self, call_id: Any) -> dict[str, Any] | None:
        """Fetch one grader row as a plain dict."""
        cid = str(call_id or "").strip()
        if not cid:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM whale_grader_ledger WHERE call_id=?", (cid,)
            ).fetchone()
        return dict(row) if row is not None else None

    def rows(self, *, status: Any = None, limit: int = 200) -> list[dict[str, Any]]:
        """Fetch grader rows, newest first, optionally filtered by status."""
        sql = "SELECT * FROM whale_grader_ledger"
        params: list[Any] = []
        if status:
            sql += " WHERE grade_status=?"
            params.append(str(status).strip().upper())
        sql += " ORDER BY rowid DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            fetched = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in fetched]

    def grade_from_market(self, market: Any) -> list[dict[str, Any]]:
        """Grade every PENDING row for the market's ticker. Returns graded rows.

        ``market`` is a Kalshi market payload. Grading only happens when
        ``status`` is ``settled``/``finalized``; anything else is skipped so a
        still-open contract is never graded early.
        """
        if not isinstance(market, dict):
            return []
        ticker = str(market.get("ticker") or "").strip()
        if not ticker:
            return []
        status = str(market.get("status") or "").strip().lower()
        if status not in SETTLED_STATUSES:
            return []
        winning_side = _settled_side(market)
        if winning_side is None:
            logger.info("whale grader: %s settled without a resolvable result", ticker)
            return []

        with self._lock:
            pending = self._conn.execute(
                "SELECT * FROM whale_grader_ledger WHERE ticker=? AND grade_status=?",
                (ticker, GRADE_PENDING),
            ).fetchall()

        graded: list[dict[str, Any]] = []
        for row in pending:
            result = self._grade_row(dict(row), winning_side)
            if result is not None:
                graded.append(result)
        return graded

    def grade_ticker(self, ticker: Any, winning_side: Any) -> list[dict[str, Any]]:
        """Grade all PENDING rows for ``ticker`` against an explicit winning side."""
        tick = str(ticker or "").strip()
        side = str(winning_side or "").strip().lower()
        if not tick or side not in ("yes", "no"):
            return []
        with self._lock:
            pending = self._conn.execute(
                "SELECT * FROM whale_grader_ledger WHERE ticker=? AND grade_status=?",
                (tick, GRADE_PENDING),
            ).fetchall()
        graded: list[dict[str, Any]] = []
        for row in pending:
            result = self._grade_row(dict(row), side)
            if result is not None:
                graded.append(result)
        return graded

    def settle_early(
        self,
        *,
        call_id: Any,
        admin_pnl_cents: Any = 0,
        partner_pnl_cents: Any = 0,
        shipmate_pnl_cents: Any = 0,
        kaidonno_pnl_cents: Any = 0,
        skubycx_pnl_cents: Any = 0,
        roi_pct: Any = None,
        close_type: Any = "early_exit",
        won: bool | None = None,
    ) -> bool:
        """Grade a row from an EARLY EXIT and stamp ``settled_early``.

        The 15m expiry loop only walks ``PENDING`` rows, so flipping
        ``grade_status`` here is what guarantees an early-exited wager is never
        graded — or announced — a second time when the contract clock runs out.

        ``won`` may be ``None``: an early exit has no market result, so the verdict
        is derived from the realised P&L, which is the honest signal for a position
        that was closed BEFORE settlement. ``close_type`` is accepted for the
        audit trail (the exactly-once claim table also records it).
        """
        cid = str(call_id or "").strip()
        if not cid:
            return False
        del close_type  # recorded by the wager-grade claim table
        admin = _as_int(admin_pnl_cents)
        partner = _as_int(partner_pnl_cents)
        shipmate = _as_int(shipmate_pnl_cents)
        kaidonno = _as_int(kaidonno_pnl_cents)
        skubycx = _as_int(skubycx_pnl_cents)
        total = admin + partner + shipmate + kaidonno + skubycx
        if won is None:
            won = total > 0
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE whale_grader_ledger SET grade_status=?, roi_pct=?, "
                "admin_pnl_cents=?, partner_pnl_cents=?, shipmate_pnl_cents=?, "
                "kaidonno_pnl_cents=?, skubycx_pnl_cents=?, settled_early=1, graded_at=? "
                "WHERE call_id=?",
                (
                    GRADE_WIN if won else GRADE_LOSS,
                    _as_float(roi_pct, 0.0),
                    admin,
                    partner,
                    shipmate,
                    kaidonno,
                    skubycx,
                    _utcnow_iso(),
                    cid,
                ),
            )
            self._conn.commit()
        return bool(cursor.rowcount)

    def _grade_row(self, row: dict[str, Any], winning_side: str) -> dict[str, Any] | None:
        """Compute and persist the grade for ONE row. Returns the updated row."""
        cid = str(row.get("call_id") or "").strip()
        if not cid:
            return None
        our_side = str(row.get("side") or "yes").strip().lower()
        won = our_side == winning_side
        held = str(row.get("arbiter_decision") or "").strip().upper() == "HOLD_MANUAL"
        entry = max(1, _as_int(row.get("entry_price_cents")))

        if held:
            # The shield blocked this call: nothing was risked on either wallet.
            if won:
                # A blocked winner -- honest bookkeeping, not a save.
                grade = GRADE_MISSED_WIN
                roi = round((100.0 - entry) / entry * 100.0, 2)
                shield = 0
            else:
                grade = GRADE_SHIELD_SAVED
                roi = -100.0
                shield = max(0, _as_int(row.get("shield_saved_cents")))
            admin_pnl = 0
            partner_pnl = 0
            shipmate_pnl = 0
            kaidonno_pnl = 0
            skubycx_pnl = 0
        else:
            grade = GRADE_WIN if won else GRADE_LOSS
            admin_pnl = _pnl_for(row, won, "admin")
            partner_pnl = _pnl_for(row, won, "partner")
            shipmate_pnl = _pnl_for(row, won, "shipmate")
            kaidonno_pnl = _pnl_for(row, won, "kaidonno")
            skubycx_pnl = _pnl_for(row, won, "skubycx")
            shield = 0
            roi = round((100.0 - entry) / entry * 100.0, 2) if won else -100.0

        with self._lock:
            self._conn.execute(
                "UPDATE whale_grader_ledger SET grade_status=?, roi_pct=?, "
                "admin_pnl_cents=?, partner_pnl_cents=?, shipmate_pnl_cents=?, "
                "kaidonno_pnl_cents=?, skubycx_pnl_cents=?, shield_saved_cents=?, "
                "graded_at=? WHERE call_id=?",
                (
                    grade,
                    roi,
                    admin_pnl,
                    partner_pnl,
                    shipmate_pnl,
                    kaidonno_pnl,
                    skubycx_pnl,
                    shield,
                    _utcnow_iso(),
                    cid,
                ),
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM whale_grader_ledger WHERE call_id=?", (cid,)
            ).fetchone()
        return dict(updated) if updated is not None else None

    # -- stats ------------------------------------------------------------
    def family_stats(self, family: Any = None) -> FamilyStats:
        """Aggregate the graded record for ONE family (or all when None)."""
        sql = (
            "SELECT call_family, grade_status, "
            "COALESCE(admin_pnl_cents,0) AS a, COALESCE(partner_pnl_cents,0) AS p, "
            "COALESCE(shipmate_pnl_cents,0) AS sh, COALESCE(kaidonno_pnl_cents,0) AS k, "
            "COALESCE(skubycx_pnl_cents,0) AS sk, "
            "COALESCE(shield_saved_cents,0) AS s, COALESCE(roi_pct,0) AS r "
            "FROM whale_grader_ledger"
        )
        params: list[Any] = []
        if family:
            sql += " WHERE call_family=?"
            params.append(str(family).strip().upper())
        with self._lock:
            fetched = self._conn.execute(sql, params).fetchall()

        wins = losses = saves = missed = pnl = saved = 0
        roi_sum = 0.0
        for row in fetched:
            status = str(row["grade_status"] or "").strip().upper()
            crew_pnl = (
                _as_int(row["a"])
                + _as_int(row["p"])
                + _as_int(row["sh"])
                + _as_int(row["k"])
                + _as_int(row["sk"])
            )
            if status == GRADE_WIN:
                wins += 1
                pnl += crew_pnl
                roi_sum += _as_float(row["r"])
            elif status == GRADE_LOSS:
                losses += 1
                pnl += crew_pnl
                roi_sum += _as_float(row["r"])
            elif status == GRADE_SHIELD_SAVED:
                saves += 1
                saved += _as_int(row["s"])
            elif status == GRADE_MISSED_WIN:
                missed += 1
        return FamilyStats(
            family=str(family or "ALL").strip().upper() or "ALL",
            wins=wins,
            losses=losses,
            shield_saves=saves,
            missed_wins=missed,
            pnl_cents=pnl,
            shield_saved_cents=saved,
            roi_sum=round(roi_sum, 4),
        )

    def all_family_stats(self) -> dict[str, FamilyStats]:
        """Per-family stats keyed by family name (all three always present)."""
        return {fam: self.family_stats(fam) for fam in FAMILY_EMOJI}

    def overall_stats(self) -> OverallStats:
        """Aggregate the graded record across all three families."""
        agg = self.family_stats(None)
        return OverallStats(
            wins=agg.wins,
            losses=agg.losses,
            shield_saves=agg.shield_saves,
            missed_wins=agg.missed_wins,
            pnl_cents=agg.pnl_cents,
            shield_saved_cents=agg.shield_saved_cents,
        )

    def showcase_stats(self) -> tuple[dict[str, FamilyStats], OverallStats]:
        """Convenience pair for the showcase card."""
        return self.all_family_stats(), self.overall_stats()

    def ledger_counts(self) -> dict[str, int]:
        """Raw ledger counters for the ONE unified hourly recap card.

        Returns ``{"processed", "filled", "graded", "pending"}``:

        * ``processed`` — every whale call the Grader ever recorded (PENDING or graded).
        * ``filled`` — calls that actually put contracts on the book on either
          account (``admin_contracts`` or ``partner_contracts`` > 0).
        * ``graded`` — calls resolved to WIN or LOSS.
        * ``pending`` — calls still awaiting settlement.

        The digest only needs ``processed`` + ``filled``; the rest is exposed so
        the operator can see whether the ledger is falling behind on grading.
        """
        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS total, "
                    "COALESCE(SUM(CASE WHEN COALESCE(admin_contracts,0) + "
                    "COALESCE(partner_contracts,0) + "
                    "COALESCE(shipmate_contracts,0) + COALESCE(kaidonno_contracts,0) + "
                    "COALESCE(skubycx_contracts,0) > 0 THEN 1 ELSE 0 END),0) AS filled, "
                    "COALESCE(SUM(CASE WHEN grade_status IN (?,?) THEN 1 ELSE 0 END),0) "
                    "AS graded, "
                    "COALESCE(SUM(CASE WHEN grade_status=? THEN 1 ELSE 0 END),0) AS pending "
                    "FROM whale_grader_ledger",
                    (GRADE_WIN, GRADE_LOSS, GRADE_PENDING),
                ).fetchone()
            except sqlite3.Error as exc:
                logger.debug("whale grader: ledger_counts failed: %s", exc)
                return {"processed": 0, "filled": 0, "graded": 0, "pending": 0}
        if row is None:
            return {"processed": 0, "filled": 0, "graded": 0, "pending": 0}
        return {
            "processed": _as_int(row["total"]),
            "filled": _as_int(row["filled"]),
            "graded": _as_int(row["graded"]),
            "pending": _as_int(row["pending"]),
        }

    # -- maintenance ------------------------------------------------------
    def reset(self, call_id: Any = None) -> None:
        """Delete one grader row, or the whole ledger when ``call_id`` is None."""
        with self._lock:
            if call_id:
                self._conn.execute(
                    "DELETE FROM whale_grader_ledger WHERE call_id=?",
                    (str(call_id).strip(),),
                )
            else:
                self._conn.execute("DELETE FROM whale_grader_ledger")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()


# --- the spectacular showcase card ------------------------------------------
GRADER_WIN_HEADER = (
    "\U0001f3c6\U0001f525\U0001f4b0 <b><u>THE BLACK PEARL WHALE GRADER \u2014 "
    "OFFICIAL VERDICT: WIN!</u></b> \U0001f4b0\U0001f525\U0001f3c6"
)
GRADER_SHIELD_HEADER = (
    "\U0001f6e1\ufe0f\U0001f9e0\U0001f4b0 <b><u>THE BLACK PEARL WHALE GRADER \u2014 "
    "OFFICIAL VERDICT: SHIELD SAVED LOSS!</u></b> \U0001f4b0\U0001f9e0\U0001f6e1\ufe0f"
)
GRADER_LOSS_HEADER = (
    "\U0001f9ca\U0001f4c9 <b><u>THE BLACK PEARL WHALE GRADER \u2014 "
    "OFFICIAL VERDICT: LOSS</u></b> \U0001f4c9\U0001f9ca"
)
GRADER_MISSED_HEADER = (
    "\u23ed\ufe0f\U0001f9e0 <b><u>THE BLACK PEARL WHALE GRADER \u2014 "
    "OFFICIAL VERDICT: SHIELD MISSED A WINNER</u></b> \U0001f9e0\u23ed\ufe0f"
)
SHOWCASE_HEADER = (
    "\U0001f3db\ufe0f\u2728 <b><u>THE BLACK PEARL WHALE MODULE \u2014 3-FAMILY PROGRESS SHOWCASE</u></b> "
    "\u2728\U0001f3db\ufe0f"
)

FAMILY_TITLE: dict[str, str] = {
    "REGULAR": "\U0001f48e <b>REGULAR CALLS (50-60\u00a2 Core):</b>",
    "EXPERIMENTAL": "\U0001f9ea <b>EXPERIMENTAL CALLS (25% Tier):</b>",
    "LONGSHOT": "\U0001f3af <b>LONGSHOT CALLS (\u226435\u00a2 @ 15%):</b>",
}


def _fmt_pct(value: Any, digits: int = 0) -> str:
    try:
        return f"{float(value):.{digits}f}%"
    except (TypeError, ValueError):
        return "0%"


def _grade_banner(entry: dict[str, Any]) -> list[str]:
    """Section A -- the official call grade banner."""
    status = str(entry.get("grade_status") or GRADE_PENDING).strip().upper()
    asset = str(entry.get("asset") or "BTC").strip().upper() or "BTC"
    strike = str(entry.get("strike_label") or entry.get("ticker") or "").strip()
    side = str(entry.get("side") or "yes").strip().upper()
    entry_cents = _as_int(entry.get("entry_price_cents"))
    family = str(entry.get("call_family") or "REGULAR").strip().upper()
    fam_emoji = FAMILY_EMOJI.get(family, "\U0001f48e")
    roi = _as_float(entry.get("roi_pct"))
    play = f"{asset} {strike} ({side})"

    if status == GRADE_WIN:
        return [
            GRADER_WIN_HEADER,
            f"\U0001f3af <b>GRADED PLAY:</b> <b>{_esc(play)} \u2014 SETTLED $1.00!</b>",
            f"\U0001f3f7\ufe0f <b>MODULE FAMILY:</b> <b>{fam_emoji} {_esc(family)} CALL "
            f"({entry_cents}\u00a2 \u2794 100\u00a2 | +{_fmt_pct(roi)} ROI)</b> \U0001f525\U0001f4b0",
        ]
    if status == GRADE_SHIELD_SAVED:
        saved = _as_int(entry.get("shield_saved_cents")) / 100.0
        return [
            GRADER_SHIELD_HEADER,
            f"\U0001f3af <b>GRADED PLAY:</b> <b>{_esc(play)} @ "
            f"{entry_cents}\u00a2 \u2014 EXPIRED 0\u00a2</b>",
            f"\u26a1 <b>ARBITER SAVE:</b> <b>SUB-5MS SHIELD BLOCKED THIS LONGSHOT &amp; "
            f"SAVED +${saved:,.2f}!</b> \U0001f525\U0001f6e1\ufe0f",
        ]
    if status == GRADE_MISSED_WIN:
        return [
            GRADER_MISSED_HEADER,
            f"\U0001f3af <b>GRADED PLAY:</b> <b>{_esc(play)} @ "
            f"{entry_cents}\u00a2 \u2014 SETTLED 100\u00a2</b>",
            "\u26a1 <b>ARBITER NOTE:</b> <b>THE SHIELD HELD A WINNER \u2014 "
            "NO CAPITAL WAS RISKED</b> \U0001f9e0",
        ]
    if status == GRADE_LOSS:
        return [
            GRADER_LOSS_HEADER,
            f"\U0001f3af <b>GRADED PLAY:</b> <b>{_esc(play)} @ "
            f"{entry_cents}\u00a2 \u2014 SETTLED 0\u00a2</b>",
            f"\U0001f3f7\ufe0f <b>MODULE FAMILY:</b> <b>{fam_emoji} {_esc(family)} CALL</b>",
        ]
    return [
        "\u23f3 <b><u>THE BLACK PEARL WHALE GRADER \u2014 AWAITING SETTLEMENT</u></b>",
        f"\U0001f3af <b>GRADED PLAY:</b> <b>{_esc(play)} @ {entry_cents}\u00a2</b>",
        f"\U0001f3f7\ufe0f <b>MODULE FAMILY:</b> <b>{fam_emoji} {_esc(family)} CALL</b>",
    ]


def _esc(value: Any) -> str:
    """Escape text for Telegram ``parse_mode='HTML'``."""
    return html.escape(str(value if value is not None else ""), quote=False)


def _payout_block(label: str, payout: Any) -> list[str]:
    """One dual-account live vault payout line."""
    info = payout if isinstance(payout, dict) else {}
    pnl = _as_int(info.get("pnl_cents", info.get("net_pnl_cents", 0)))
    locked = _as_int(info.get("locked_cents", 0))
    tradable = _as_int(info.get("tradable_cents", 0))
    wins = _as_int(info.get("wins", 0))
    losses = _as_int(info.get("losses", 0))
    cum = _as_int(info.get("cum_pnl_cents", pnl))
    emoji = "\U0001f525\U0001f4b0" if pnl >= 0 else "\U0001f9ca"
    return [
        f"\U0001f3e6 <b>{_esc(label)}</b> {money(pnl)} {emoji} \u2022 "
        f"\U0001f512 Vault ${locked / 100:,.2f} \u2022 "
        f"Tradable ${tradable / 100:,.2f}",
        f"\U0001f4ca <b>W-L:</b> <b>{wins}W-{losses}L</b> \u2022 "
        f"<b>Session Net:</b> <b>{money(cum)}</b>",
    ]


def _family_showcase_lines(stats: Mapping[str, Any]) -> list[str]:
    """Section C -- one leaderboard line per module family."""
    lines: list[str] = [SHOWCASE_HEADER]
    for family in ("REGULAR", "EXPERIMENTAL", "LONGSHOT"):
        fam = stats.get(family) if isinstance(stats, Mapping) else None
        if fam is None:
            fam = FamilyStats(family=family)
        title = FAMILY_TITLE.get(family, f"<b>{family} CALLS:</b>")
        tail = {
            "REGULAR": "\U0001f525\U0001f4b0",
            "EXPERIMENTAL": "\u26a1",
            "LONGSHOT": "\U0001f680",
        }.get(family, "\U0001f525")
        lines.append(
            f"{title} <b>{fam.wins}W - {fam.losses}L "
            f"({fam.win_rate_pct:.0f}%)</b> {fam.bar} <b>{fam.pnl_str}</b> {tail}"
        )
    # Shield saves summary (the risk engine's own scoreboard).
    total_saves = 0
    total_saved = 0
    for family in ("REGULAR", "EXPERIMENTAL", "LONGSHOT"):
        fam = stats.get(family) if isinstance(stats, Mapping) else None
        if fam is None:
            continue
        total_saves += fam.shield_saves
        total_saved += fam.shield_saved_cents
    lines.append(
        f"\U0001f6e1\ufe0f <b>LONGSHOT SHIELD SAVES:</b> <b>{total_saves} Dodged Losses "
        f"(+${total_saved / 100:,.2f} Saved!)</b> \U0001f9e0\U0001f4b0"
    )
    return lines


def _overall_line(overall: Any) -> str:
    """The single overall whale-grade line."""
    stats = overall if isinstance(overall, OverallStats) else OverallStats()
    return (
        f"\U0001f31f <b>OVERALL WHALE GRADE:</b> <b>{stats.letter} "
        f"({stats.wins}W-{stats.losses}L | {stats.win_rate_pct:.1f}% Win Rate | "
        f"Net: {stats.pnl_str})</b> \U0001f525\U0001f4b0"
    )


def format_whale_grader_showcase_card(
    entry: Any,
    *,
    family_stats: Mapping[str, Any] | None = None,
    overall: Any = None,
    admin_payout: Mapping[str, Any] | None = None,
    partner_payout: Mapping[str, Any] | None = None,
    shipmate_payout: Mapping[str, Any] | None = None,
    kaidonno_payout: Mapping[str, Any] | None = None,
    skubycx_payout: Mapping[str, Any] | None = None,
) -> str:
    """Render the full "OFFICIAL VERDICT & 3-FAMILY SHOWCASE" card (HTML).

    ``entry`` is one ``whale_grader_ledger`` row (a dict). ``family_stats`` maps
    family name -> :class:`FamilyStats`, ``overall`` is an :class:`OverallStats`,
    and ``admin_payout`` / ``partner_payout`` carry the live per-account payout
    dicts (``pnl_cents``, ``locked_cents``, ``tradable_cents``, ``wins``,
    ``losses``, ``cum_pnl_cents``).

    Every section degrades gracefully: a missing stat block renders zeros rather
    than raising, so the card always posts.
    """
    row = entry if isinstance(entry, Mapping) else {}
    stats = family_stats or {}
    lines: list[str] = []

    # --- Section A: the official call grade banner ---
    lines.extend(_grade_banner(dict(row)))
    lines.append(HRULE)

    # --- Section B: dual-account live vault payouts ---
    lines.append("\U0001f3e6\u2728 <b><u>DUAL-ACCOUNT LIVE VAULT PAYOUTS</u></b> \u2728\U0001f3e6")
    lines.extend(_payout_block("ADMIN", admin_payout))
    lines.extend(_payout_block("PARTNER", partner_payout))
    lines.extend(_payout_block("SHIPMATE", shipmate_payout))
    lines.extend(_payout_block("KAIDONNO", kaidonno_payout))
    lines.extend(_payout_block("SKUBYCX", skubycx_payout))
    lines.append(HRULE)

    # --- Section C: the 3-family progress showcase ---
    lines.extend(_family_showcase_lines(stats))
    lines.append(_overall_line(overall))

    return sanitize_outbound_text("\n".join(lines))


def format_showcase_only(
    *,
    family_stats: Mapping[str, Any] | None = None,
    overall: Any = None,
    admin_payout: Mapping[str, Any] | None = None,
    partner_payout: Mapping[str, Any] | None = None,
    shipmate_payout: Mapping[str, Any] | None = None,
    kaidonno_payout: Mapping[str, Any] | None = None,
    skubycx_payout: Mapping[str, Any] | None = None,
) -> str:
    """The on-demand ``/showcase`` card: Sections B + C only (no call verdict)."""
    stats = family_stats or {}
    lines: list[str] = []
    lines.append("\U0001f3e6\u2728 <b><u>DUAL-ACCOUNT LIVE VAULT PAYOUTS</u></b> \u2728\U0001f3e6")
    lines.extend(_payout_block("ADMIN", admin_payout))
    lines.extend(_payout_block("PARTNER", partner_payout))
    lines.extend(_payout_block("SHIPMATE", shipmate_payout))
    lines.extend(_payout_block("KAIDONNO", kaidonno_payout))
    lines.extend(_payout_block("SKUBYCX", skubycx_payout))
    lines.append(HRULE)
    lines.extend(_family_showcase_lines(stats))
    lines.append(_overall_line(overall))
    return sanitize_outbound_text("\n".join(lines))


# --- process-wide singleton --------------------------------------------------
_GRADER_STORE: WhaleGraderStore | None = None
_GRADER_LOCK = threading.Lock()


def get_grader_store(path: str | Path = DEFAULT_GRADER_DB_PATH) -> WhaleGraderStore:
    """Process-wide Whale Grader store (created lazily, thread-safe)."""
    global _GRADER_STORE
    with _GRADER_LOCK:
        if _GRADER_STORE is None:
            _GRADER_STORE = WhaleGraderStore(path)
        return _GRADER_STORE


def reset_grader_store() -> None:
    """Drop the process-wide singleton (tests / hot reload)."""
    global _GRADER_STORE
    with _GRADER_LOCK:
        if _GRADER_STORE is not None:
            try:
                _GRADER_STORE.close()
            except Exception as exc:  # noqa: BLE001 - closing must never raise
                logger.debug("whale grader: close failed: %s", exc)
        _GRADER_STORE = None


__all__ = [
    "BAR_EMPTY",
    "BAR_FILLED",
    "DEFAULT_GRADER_DB_PATH",
    "FAMILY_TITLE",
    "GRADED_STATUSES",
    "GRADE_LOSS",
    "GRADE_MISSED_WIN",
    "GRADE_PENDING",
    "GRADE_SHIELD_SAVED",
    "GRADE_STATUSES",
    "GRADE_WIN",
    "GRADER_SCHEMA",
    "HRULE",
    "PROGRESS_BLOCKS",
    "SETTLED_STATUSES",
    "SHOWCASE_HEADER",
    "FamilyStats",
    "OverallStats",
    "WhaleGraderStore",
    "format_showcase_only",
    "format_whale_grader_showcase_card",
    "get_grader_store",
    "grade_letter",
    "money",
    "progress_bar",
    "reset_grader_store",
]
