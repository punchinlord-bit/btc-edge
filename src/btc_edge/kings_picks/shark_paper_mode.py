"""Shark Paper Money Mode, WIN/LOSS ledger, low-spam digest, and Kaidonno/skubycx pin helper."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = Path(r"C:\Users\Admin\BTC\data\shark_paper_ledger.sqlite")
DEFAULT_KAIDONNO_STATE_PATH = Path(r"C:\Users\Admin\BTC\data\kaidonno_state.json")
KAIDONNO_USER_ID = 8276577597
KAIDONNO_USERNAME = "kaidonno"
SKUBYCX_USER_ID = 6141174343
SKUBYCX_USERNAME = "skubycx"


@dataclass
class PaperSignal:
    trade_id: str
    market_ticker: str
    side: str
    price_cents: int
    edge: float
    contracts: int
    source: str = "shark_ensemble"


class SharkPaperLedger:
    """SQLite WAL-backed paper ledger mirroring live guards with WIN/LOSS and digest rollup."""

    def __init__(
        self,
        db_path: Path = DEFAULT_DB_PATH,
        initial_bankroll: float = 1000.0,
        locked_reserve_pct: float = 0.35,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.initial_bankroll = float(initial_bankroll)
        self.locked_reserve_pct = max(0.0, min(1.0, float(locked_reserve_pct)))
        self._digest_queue: List[str] = []
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 10000;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_config (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_trades (
                    trade_id TEXT PRIMARY KEY,
                    market_ticker TEXT NOT NULL,
                    side TEXT NOT NULL,
                    entry_price_cents INTEGER NOT NULL,
                    contracts INTEGER NOT NULL,
                    cost_usd REAL NOT NULL,
                    fee_sim_usd REAL NOT NULL,
                    edge REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    outcome TEXT,
                    payout_usd REAL,
                    pnl_usd REAL,
                    opened_at TEXT NOT NULL,
                    settled_at TEXT
                )
                """
            )
            conn.execute(
                "INSERT OR IGNORE INTO paper_config (key, value) VALUES ('paper_mode', '0')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO paper_config (key, value) VALUES ('cash_usd', ?)",
                (f"{self.initial_bankroll:.4f}",),
            )
            conn.execute(
                "INSERT OR IGNORE INTO paper_config (key, value) VALUES ('locked_reserve_pct', ?)",
                (f"{self.locked_reserve_pct:.4f}",),
            )

    def is_paper_mode(self) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM paper_config WHERE key = 'paper_mode'"
            ).fetchone()
            return False if row is None else row["value"] == "1"

    def set_paper_mode(self, enabled: bool) -> bool:
        val = "1" if enabled else "0"
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO paper_config (key, value) VALUES ('paper_mode', ?)",
                (val,),
            )
        return bool(enabled)

    def toggle_paper_mode(self) -> bool:
        return self.set_paper_mode(not self.is_paper_mode())

    def get_cash_usd(self) -> float:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM paper_config WHERE key = 'cash_usd'"
            ).fetchone()
            return float(row["value"]) if row else self.initial_bankroll

    def _set_cash_usd(self, conn: sqlite3.Connection, cash: float) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO paper_config (key, value) VALUES ('cash_usd', ?)",
            (f"{cash:.4f}",),
        )

    def record_signal_read(
        self,
        sig: PaperSignal,
        maker_fee_rate: float = 0.0,
        taker_fee_rate: float = 0.0,
    ) -> Optional[str]:
        """Simulate a fill using identical price/edge/reserve rules without live order routing."""
        if 70 <= int(sig.price_cents) <= 90:
            return None
        if int(sig.contracts) <= 0 or int(sig.price_cents) <= 0:
            return None

        unit_price = int(sig.price_cents) / 100.0
        contracts = int(sig.contracts)
        cost_usd = round(unit_price * contracts, 4)
        # Fee simulation: $0 post-only maker, OR linear ``cost * rate``, OR the
        # parabolic Kalshi taker fee ``rate * C * P * (1 - P)``.
        if float(maker_fee_rate) > 0:
            fee_usd = round(cost_usd * float(maker_fee_rate), 4)
        elif float(taker_fee_rate) > 0:
            fee_usd = round(float(taker_fee_rate) * contracts * unit_price * (1.0 - unit_price), 4)
        else:
            fee_usd = 0.0
        debit_usd = round(cost_usd + fee_usd, 4)
        min_reserve = round(self.initial_bankroll * self.locked_reserve_pct, 4)

        with self._connect() as conn:
            cash = float(
                conn.execute(
                    "SELECT value FROM paper_config WHERE key = 'cash_usd'"
                ).fetchone()["value"]
            )
            if cash - debit_usd < min_reserve:
                return None

            now = datetime.now(timezone.utc).isoformat()
            conn.execute(
                """
                INSERT OR IGNORE INTO paper_trades (
                    trade_id, market_ticker, side, entry_price_cents, contracts,
                    cost_usd, fee_sim_usd, edge, status, opened_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
                """,
                (
                    sig.trade_id,
                    sig.market_ticker,
                    sig.side,
                    int(sig.price_cents),
                    int(sig.contracts),
                    cost_usd,
                    fee_usd,
                    float(sig.edge),
                    now,
                ),
            )
            self._set_cash_usd(conn, round(cash - debit_usd, 4))

        return (
            f"PAPER OPEN | {sig.market_ticker} {sig.side} @ {sig.price_cents}c "
            f"x{sig.contracts} (edge {sig.edge:+.1%})"
        )

    def settle_trade(self, trade_id: str, won: bool) -> Optional[str]:
        """Settle an open paper position as WIN or LOSS and queue a concise digest line."""
        outcome = "WIN" if won else "LOSS"
        now = datetime.now(timezone.utc).isoformat()

        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM paper_trades WHERE trade_id = ? AND status = 'OPEN'",
                (trade_id,),
            ).fetchone()
            if not row:
                return None

            contracts = int(row["contracts"])
            cost_usd = float(row["cost_usd"])
            fee_usd = float(row["fee_sim_usd"])
            payout_usd = float(contracts * 1.00) if won else 0.0
            pnl_usd = round(payout_usd - cost_usd - fee_usd, 4)

            cash = float(
                conn.execute(
                    "SELECT value FROM paper_config WHERE key = 'cash_usd'"
                ).fetchone()["value"]
            )
            self._set_cash_usd(conn, round(cash + payout_usd, 4))

            conn.execute(
                """
                UPDATE paper_trades
                SET status = 'SETTLED',
                    outcome = ?,
                    payout_usd = ?,
                    pnl_usd = ?,
                    settled_at = ?
                WHERE trade_id = ?
                """,
                (outcome, payout_usd, pnl_usd, now, trade_id),
            )

        line = f"{outcome} | {row['market_ticker']} {row['side']} | PnL {pnl_usd:+.2f} USD"
        self._digest_queue.append(line)
        return line

    def summary(self) -> Dict[str, Any]:
        with self._connect() as conn:
            agg = conn.execute(
                """
                SELECT
                    COUNT(*) AS settled_cnt,
                    SUM(CASE WHEN outcome = 'WIN' THEN 1 ELSE 0 END) AS wins,
                    SUM(CASE WHEN outcome = 'LOSS' THEN 1 ELSE 0 END) AS losses,
                    COALESCE(SUM(pnl_usd), 0.0) AS net_pnl
                FROM paper_trades
                WHERE status = 'SETTLED'
                """
            ).fetchone()
            open_cnt = conn.execute(
                "SELECT COUNT(*) AS cnt FROM paper_trades WHERE status = 'OPEN'"
            ).fetchone()["cnt"]
            deployed = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM paper_trades WHERE status = 'OPEN'"
            ).fetchone()["total"]
            recent = conn.execute(
                """
                SELECT market_ticker, side, outcome, pnl_usd
                FROM paper_trades
                WHERE status = 'SETTLED'
                ORDER BY settled_at DESC
                LIMIT 5
                """
            ).fetchall()

        wins = int(agg["wins"] or 0)
        losses = int(agg["losses"] or 0)
        total = int(agg["settled_cnt"] or 0)
        net_pnl = float(agg["net_pnl"] or 0.0)
        win_rate = round((wins / total) * 100.0, 1) if total > 0 else 0.0
        roi_pct = round((net_pnl / self.initial_bankroll) * 100.0, 2) if self.initial_bankroll > 0 else 0.0
        paper_on = self.is_paper_mode()

        return {
            "paper_mode": paper_on,
            "mode_label": "PAPER" if paper_on else "LIVE",
            "cash_usd": round(self.get_cash_usd(), 2),
            "open_positions": int(open_cnt),
            "wins": wins,
            "losses": losses,
            "win_rate_pct": win_rate,
            "net_pnl_usd": round(net_pnl, 2),
            "roi_pct": roi_pct,
            "locked_reserve_pct": self.locked_reserve_pct,
            "reserve_floor_usd": round(self.initial_bankroll * self.locked_reserve_pct, 2),
            "deployed_usd": round(float(deployed), 2),
            "recent": [dict(r) for r in recent],
        }

    def format_panel_text(self) -> str:
        s = self.summary()
        recent_lines = [
            f"  - {r['outcome']} {r['market_ticker']} {r['side']} ({float(r['pnl_usd']):+.2f} USD)"
            for r in s["recent"]
        ]
        recent_block = "\n".join(recent_lines) if recent_lines else "  - No settled paper trades yet"
        return (
            f"Shark Mode: {s['mode_label']} "
            f"(Reads ON | Live orders {'OFF' if s['paper_mode'] else 'ON'})\n"
            f"Record: {s['wins']}W-{s['losses']}L ({s['win_rate_pct']}%) | Open: {s['open_positions']}\n"
            f"Paper Cash: ${s['cash_usd']:.2f} | Deployed: ${s['deployed_usd']:.2f} | Net PnL: {float(s['net_pnl_usd']):+.2f} USD\n"
            f"ROI: {s['roi_pct']:+.2f}% | Reserve floor: ${s['reserve_floor_usd']:.2f} ({s['locked_reserve_pct']*100:.0f}%)\n"
            f"Recent:\n{recent_block}"
        )

    def pop_digest(self) -> Optional[str]:
        """Flush buffered WIN/LOSS lines as a single low-spam summary message."""
        if not self._digest_queue:
            return None
        lines = list(self._digest_queue)
        self._digest_queue.clear()
        s = self.summary()
        header = (
            f"Shark Paper Digest ({s['wins']}W-{s['losses']}L | {s['win_rate_pct']}% | "
            f"Net {float(s['net_pnl_usd']):+.2f} USD | Cash ${s['cash_usd']:.2f})"
        )
        return header + "\n" + "\n".join(lines[-10:])


# Process-wide singleton so the Telegram controls + engine share ONE ledger.
_ledger: Optional[SharkPaperLedger] = None
_ledger_lock = threading.Lock()


def get_shark_paper_ledger(db_path: Path = DEFAULT_DB_PATH) -> SharkPaperLedger:
    global _ledger
    if _ledger is None:
        with _ledger_lock:
            if _ledger is None:
                _ledger = SharkPaperLedger(db_path=db_path)
    return _ledger


def reset_shark_paper_ledger() -> None:
    global _ledger
    _ledger = None


def ensure_kaidonno_and_skubycx_bound(
    state_path: Path = DEFAULT_KAIDONNO_STATE_PATH,
) -> Dict[str, Any]:
    """Ensure Kaidonno (8276577597) is pinned in kaidonno_state.json and wallet store if available."""
    result: Dict[str, Any] = {
        "kaidonno_user_id": KAIDONNO_USER_ID,
        "skubycx_user_id": SKUBYCX_USER_ID,
        "state_pinned": False,
        "wallet_bound": False,
    }
    p = Path(state_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    data: Dict[str, Any] = {
        "enabled": True,
        "normal_alloc_pct": 0.5,
        "experimental_alloc_pct": 0.25,
        "brain_lane_enabled": False,
        "max_bet_usd": 250.0,
        "chat_id": None,
        "user_id": KAIDONNO_USER_ID,
    }
    if p.exists():
        try:
            loaded = json.loads(p.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                data.update(loaded)
        except Exception as exc:
            logger.warning("Could not parse %s, using defaults: %s", p, exc)
    data["user_id"] = KAIDONNO_USER_ID
    p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    result["state_pinned"] = True

    try:
        from btc_edge.kings_picks.wallet_store import get_wallet_config_store

        store = get_wallet_config_store()
        store.bind_telegram("KAIDONNO", KAIDONNO_USER_ID, KAIDONNO_USERNAME)
        result["wallet_bound"] = True
    except Exception as exc:
        logger.debug("Wallet store bind skipped/unavailable: %s", exc)

    return result


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        ledger = SharkPaperLedger(db_path=tmp_path / "test_paper.sqlite", initial_bankroll=1000.0)
        assert ledger.is_paper_mode() is False
        assert ledger.toggle_paper_mode() is False
        assert ledger.toggle_paper_mode() is False

        opened = ledger.record_signal_read(
            PaperSignal(
                trade_id="paper-1",
                market_ticker="KXBTC15M-TEST",
                side="YES",
                price_cents=45,
                edge=0.11,
                contracts=10,
            )
        )
        assert opened is not None and "PAPER OPEN" in opened
        settled = ledger.settle_trade("paper-1", won=True)
        assert settled is not None and "WIN" in settled
        st = ledger.summary()
        assert st["wins"] == 1 and st["losses"] == 0 and st["net_pnl_usd"] == 5.5
        digest = ledger.pop_digest()
        assert digest is not None and "1W-0L" in digest
        assert ledger.pop_digest() is None

        pinned = ensure_kaidonno_and_skubycx_bound(state_path=tmp_path / "kaidonno_state.json")
        assert pinned["kaidonno_user_id"] == 8276577597
        assert pinned["skubycx_user_id"] == 6141174343
        print("SHARK_PAPER_MODE_VERIFIED:", st)

