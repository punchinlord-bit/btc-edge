"""Backfill + fuse ~2 months of historical data into the unified BrainStore.

Idempotent and resumable: every ingest stage upserts by its natural primary key
(``INSERT OR REPLACE``) and the spot / settlement stages are cached to disk, so a
re-run after an interruption only re-fetches what was not yet fused.

Five fused sources, zero placeholders:

1. Legacy shadow DB (``data/btc_15m_brain.db``) — BTC/ETH/SOL/PM settled windows.
2. Gold settled markets (``data/gold_settled_markets.json``) — GLD windows.
3. Knights Ledger (``data/kings_picks_audit.db``) — Discord/tunnel picks.
4. Public spot candles (Kraken OHLC, Coinbase fallback) — 1m candles fused with
   STRICT zero-lookahead (only candles fully closed before the signal timestamp).
5. Official Kalshi settlements — ``GET /markets/{ticker}`` for any window/pick
   missing a definitive outcome, keyed off the official ``result`` (yes/no) only.

Usage:
    python scripts/backfill_brain_history.py [--dataset data/brain_dataset.db]
        [--legacy data/btc_15m_brain.db] [--kings data/kings_picks_audit.db]
        [--gold data/gold_settled_markets.json] [--no-spot] [--no-settle]
"""

from __future__ import annotations

import argparse
import asyncio
import bisect
import json
import math
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from btc_edge.ml.brain_dataset import _SCHEMA, _migrate_schema

DEFAULT_DATASET = Path("data/brain_dataset.db")
DEFAULT_LEGACY = Path("data/btc_15m_brain.db")
DEFAULT_KINGS = Path("data/kings_picks_audit.db")
DEFAULT_GOLD = Path("data/gold_settled_markets.json")
CACHE_DIR = Path("data/cache")

FEATURE_V0 = "v0_backfill"
SLEEVE_CORE = "shark_core"

# venue -> (asset, strike col, close col, outcome col, spot pair, coinbase product)
LEGACY_LANES: tuple[tuple[str, str, str, str, str, str, str], ...] = (
    ("kalshi", "BTC", "kalshi_strike", "kalshi_close", "kalshi_outcome", "XBTUSD", "BTC-USD"),
    ("polymarket", "BTC", "poly_strike", "poly_close", "poly_outcome", "XBTUSD", "BTC-USD"),
    ("kalshi_eth", "ETH", "eth_strike", "eth_close", "eth_outcome", "XETHZUSD", "ETH-USD"),
    ("kalshi_sol", "SOL", "sol_strike", "sol_close", "sol_outcome", "SOLUSD", "SOL-USD"),
)

_TICKER_RE = re.compile(r"Market\s+`([A-Z0-9\-]+)`")
_ENTRY_RE = re.compile(r"Entry\s*\*\*\s*([0-9.]+)\s*¢\s*\*\*")
_UP_RE = re.compile(r"#\s*⬆️\s*Up")
_DOWN_RE = re.compile(r"#\s*⬇️\s*Down")
_CLOSE_RE = re.compile(r"Closes\s*<t:(\d+):R>")

# Exhaustion / opposite-trend inflection thresholds (1-minute returns, in bps).
STRETCH_CANDLES = 5
STRETCH_BPS = 40.0
REVERSAL_BPS = 5.0


def _ret_bps(prev: float, cur: float) -> float:
    if prev <= 0:
        return 0.0
    return (cur - prev) / prev * 10_000.0


def exhaustion_flag(returns_bps: list[float]) -> int:
    """1 when a sharp stretch is followed by a stall/reversal tick, else 0."""
    if len(returns_bps) < STRETCH_CANDLES + 1:
        return 0
    stretch = sum(returns_bps[-(STRETCH_CANDLES + 1):-1])
    reversal = returns_bps[-1]
    if abs(stretch) < STRETCH_BPS:
        return 0
    if abs(reversal) < REVERSAL_BPS:
        return 0
    if (stretch > 0 and reversal < 0) or (stretch < 0 and reversal > 0):
        return 1
    return 0


def realized_vol(returns_bps: list[float], window: int) -> float | None:
    """Std of the last ``window`` 1-minute returns (fraction), or None."""
    r = returns_bps[-window:]
    if len(r) < 2:
        return None
    mean = sum(r) / len(r)
    var = sum((x - mean) ** 2 for x in r) / (len(r) - 1)
    return math.sqrt(max(0.0, var)) / 10_000.0


def features_at(series: "SpotSeries", ts: float, strike: float | None) -> dict[str, float] | None:
    """Fused spot features at ``ts`` using only candles closed strictly before it."""
    idx = series.closed_before(ts)
    if idx < 1:
        return None
    closes = series.closes[: idx + 1]
    spot = closes[-1]
    ret_1m = _ret_bps(closes[-2], closes[-1])
    velocity_15s = ret_1m / 4.0  # 1m-resolution backfill: linear 1m -> 15s scaling
    rets = [_ret_bps(a, b) for a, b in zip(closes[:-1], closes[1:])]
    feats: dict[str, float] = {
        "1m_return_bps": round(ret_1m, 4),
        "btc_velocity_15s_bps": round(velocity_15s, 4),
        "exhaustion_flag": float(exhaustion_flag(rets)),
    }
    rv15 = realized_vol(rets, 15)
    rv60 = realized_vol(rets, 60)
    if rv15 is not None:
        feats["realized_vol_15m"] = round(rv15, 8)
    if rv60 is not None:
        feats["realized_vol_60m"] = round(rv60, 8)
    if strike is not None and strike > 0:
        feats["distance_from_strike_pct"] = round((spot - strike) / strike * 100.0, 6)
    return feats


class SpotSeries:
    """A time-sorted 1-minute candle series with a zero-lookahead index."""

    def __init__(self, candles: list[tuple[int, float]]) -> None:
        self.candles = sorted(candles)
        self.opens = [c[0] for c in self.candles]
        self.closes = [c[1] for c in self.candles]

    def __len__(self) -> int:
        return len(self.candles)

    def closed_before(self, ts: float) -> int:
        """Index of the last candle whose close (open + 60s) is <= ``ts``."""
        return bisect.bisect_right(self.opens, ts - 60.0) - 1


def _fetch_kraken(pair: str, since: int | None = None) -> tuple[list[list[Any]], int | None]:
    params: dict[str, Any] = {"pair": pair, "interval": 1}
    if since is not None:
        params["since"] = since
    r = httpx.get("https://api.kraken.com/0/public/OHLC", params=params, timeout=25.0)
    r.raise_for_status()
    data = r.json()
    result = data.get("result") or {}
    candles: list[list[Any]] = []
    for key, value in result.items():
        if key == "last":
            continue
        if isinstance(value, list):
            candles = value
    return candles, result.get("last")


def _fetch_coinbase(product: str, start: datetime, end: datetime) -> list[tuple[int, float]]:
    """Fetch 1m candles from Coinbase in <=300-candle chunks (oldest -> newest)."""
    out: list[tuple[int, float]] = []
    cursor = end
    chunk = timedelta(minutes=290)
    while cursor > start:
        chunk_start = max(start, cursor - chunk)
        r = httpx.get(
            "https://api.exchange.coinbase.com/products/{}/candles".format(product),
            params={"granularity": 60, "start": chunk_start.isoformat(), "end": cursor.isoformat()},
            timeout=25.0,
        )
        r.raise_for_status()
        rows = r.json()
        if not rows:
            cursor = chunk_start - timedelta(seconds=1)
            continue
        for row in rows:
            out.append((int(row[0]), float(row[4])))
        earliest = min(int(row[0]) for row in rows)
        cursor = datetime.fromtimestamp(earliest - 1, tz=timezone.utc)
        time.sleep(0.2)
    return out


def load_spot_series(pair: str, product: str, start_ts: int, end_ts: int) -> SpotSeries | None:
    """Fetch (and cache) a 1-minute series; None when no candles are available.

    Coinbase is the primary source: its ``/candles`` endpoint supports arbitrary
    historical ranges (``start``/``end`` ISO timestamps, 300 candles/page). Kraken's
    ``OHLC`` caps at ~720 *recent* candles and ignores ``since`` for old data, so it
    is only used as a fallback for the trailing window.
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path = CACHE_DIR / f"ohlc_{pair}_{start_ts}_{end_ts}.json"
    if cache_path.exists():
        return SpotSeries([(int(a), float(b)) for a, b in json.loads(cache_path.read_text())])

    candles: dict[int, float] = {}
    try:
        for ts, close in _fetch_coinbase(
            product,
            datetime.fromtimestamp(start_ts - 90 * 60, tz=timezone.utc),
            datetime.fromtimestamp(end_ts, tz=timezone.utc),
        ):
            candles[ts] = close
    except Exception as exc:  # noqa: BLE001 - fall back to Kraken (recent only)
        print(f"  [spot] coinbase {product} failed ({exc}); trying Kraken")
        try:
            rows, _ = _fetch_kraken(pair, start_ts)
            for row in rows:
                candles[int(row[0])] = float(row[4])
        except Exception as exc2:  # noqa: BLE001
            print(f"  [spot] kraken {pair} failed ({exc2})")
    if not candles:
        return None
    ordered = [(ts, close) for ts, close in sorted(candles.items())]
    cache_path.write_text(json.dumps(ordered))
    return SpotSeries(ordered)


def _open_dataset(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(_SCHEMA)
    _migrate_schema(conn)
    conn.commit()
    return conn


def _upsert_snapshot(
    conn: sqlite3.Connection,
    *,
    window_id: int,
    asset: str,
    venue: str,
    features: dict[str, Any],
    market_mid: float | None,
    velocity: float | None,
    ts: float,
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO window_snapshots "
        "(window_id, asset, venue, feature_schema_version, features_json, raw_prob, "
        " calibrated_prob, market_mid, bid_ask_spread, book_imbalance, "
        " btc_velocity_15s_bps, ts, sleeve) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            window_id, asset, venue, FEATURE_V0, json.dumps(features),
            None, None, market_mid, None, None, velocity, ts, SLEEVE_CORE,
        ),
    )


def _upsert_outcome(
    conn: sqlite3.Connection,
    *,
    window_id: int,
    asset: str,
    venue: str,
    outcome: int,
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO window_outcomes "
        "(window_id, asset, venue, outcome, net_ev_per_contract, brier_score, oracle_basis) "
        "VALUES (?,?,?,?,?,?,?)",
        (window_id, asset, venue, outcome, None, None, None),
    )
def ingest_legacy_shadow(conn: sqlite3.Connection, legacy_db: Path, spot: dict[str, SpotSeries]) -> int:
    """Stitch the legacy shadow DB windows into the unified dataset. Returns count."""
    if not legacy_db.exists():
        return 0
    src = sqlite3.connect(str(legacy_db))
    src.row_factory = sqlite3.Row
    rows = src.execute("SELECT * FROM window_outcomes").fetchall()
    src.close()
    n = 0
    for r in rows:
        window_id = int(r["window_start_ts"])
        for venue, asset, strike_col, close_col, outcome_col, pair, _prod in LEGACY_LANES:
            outcome = r[outcome_col]
            if outcome is None:
                continue
            strike = r[strike_col]
            close = r[close_col]
            feats: dict[str, Any] = {}
            if strike is not None and close is not None:
                # ``strike`` + ``close`` are kept ONLY as reference/audit fields.
                # ``close`` is the SETTLEMENT close — it must NEVER be turned into a
                # feature (``distance_from_strike_pct`` computed from it leaked the
                # outcome at 99.7% and manufactured the phantom 91.6% win rate).
                feats["strike"] = float(strike)
                feats["settlement_close"] = float(close)
            velocity = None
            series = spot.get(pair)
            if series is not None:
                # Fuse velocity/vol/exhaustion AND the distance-from-strike at window
                # OPEN, using the spot STRICTLY BEFORE the window (zero-lookahead). The
                # settlement distance is never written as a feature.
                fused = features_at(series, float(window_id), float(strike) if strike else None)
                if fused is not None:
                    feats.update(fused)
                    velocity = fused.get("btc_velocity_15s_bps")
            _upsert_snapshot(
                conn, window_id=window_id, asset=asset, venue=venue, features=feats,
                market_mid=None, velocity=velocity, ts=float(window_id),
            )
            _upsert_outcome(
                conn, window_id=window_id, asset=asset, venue=venue,
                outcome=1 if str(outcome).lower() == "up" else 0,
            )
            n += 1
    conn.commit()
    return n


def ingest_gold(conn: sqlite3.Connection, gold_json: Path) -> int:
    """Stitch the settled GLD markets JSON into the dataset. Returns count."""
    if not gold_json.exists():
        return 0
    markets = json.loads(gold_json.read_text(encoding="utf-8"))
    n = 0
    for m in markets:
        if not isinstance(m, dict):
            continue
        result = str(m.get("result") or "").strip().lower()
        if result not in ("yes", "no"):
            continue
        open_time = m.get("open_time")
        close_time = m.get("close_time")
        if not open_time or not close_time:
            continue
        try:
            window_id = int(datetime.fromisoformat(
                str(open_time).replace("Z", "+00:00")
            ).timestamp())
        except (ValueError, TypeError):
            continue
        strike = m.get("floor_strike")
        try:
            settle = float(m.get("expiration_value") or m.get("settlement_value") or 0)
        except (TypeError, ValueError):
            settle = 0.0
        feats: dict[str, Any] = {"strike": strike}
        if strike and settle:
            # Reference only — ``settle`` is the settlement value and must NEVER be
            # turned into ``distance_from_strike_pct`` (settlement-price leak).
            feats["settlement_close"] = settle
        # No reliable gold spot feed -> velocity/vol stay NULL (never fabricated).
        _upsert_snapshot(
            conn, window_id=window_id, asset="GLD", venue="kalshi_gld", features=feats,
            market_mid=None, velocity=None, ts=float(window_id),
        )
        _upsert_outcome(
            conn, window_id=window_id, asset="GLD", venue="kalshi_gld",
            outcome=1 if result == "yes" else 0,
        )
        n += 1
    conn.commit()
    return n


def _parse_knight_row(row: dict[str, Any]) -> dict[str, Any]:
    """Extract ticker / entry / direction / strike from a Knights Ledger row."""
    raw = str(row.get("raw_text") or "")
    ticker = (_TICKER_RE.search(raw) or [None, None])[1] if _TICKER_RE.search(raw) else None
    entry = None
    m = _ENTRY_RE.search(raw)
    if m:
        entry = float(m.group(1))  # cents
    side = str(row.get("side") or "").strip().lower()  # yes | no
    direction = None
    if _UP_RE.search(raw):
        direction = "up"
    elif _DOWN_RE.search(raw):
        direction = "down"
    strike = row.get("strike_price")
    return {
        "ticker": ticker,
        "entry_cents": entry,
        "side": side,
        "direction": direction,
        "strike_price": strike,
    }


def ingest_knights(
    conn: sqlite3.Connection,
    kings_db: Path,
    spot: dict[str, SpotSeries],
    strikes: dict[int, float],
) -> int:
    """Parse Knights Ledger picks into ``knights_ledger_signals``. Returns count."""
    if not kings_db.exists():
        return 0
    src = sqlite3.connect(str(kings_db))
    src.row_factory = sqlite3.Row
    rows = src.execute(
        "SELECT ts, source, asset, contract_type, side, strike_price, raw_text "
        "FROM kings_signals"
    ).fetchall()
    src.close()
    n = 0
    for r in rows:
        ts = float(r["ts"])
        asset = str(r["asset"] or "BTC")
        parsed = _parse_knight_row(dict(r))
        window_id = (int(ts) // 900) * 900
        features = None
        series = spot.get("XBTUSD")
        # The source ``kings_signals.strike_price`` is unreliable (often ``15.0`` or
        # NULL). Use the window's real BTC floor_strike (legacy ``kalshi_strike``) so
        # distance-to-strike is honest; fall back to the parsed strike only if absent.
        strike = strikes.get(window_id, parsed["strike_price"])
        # A real BTC floor_strike is in the tens of thousands of dollars. Treat any
        # strike below $1,000 as a mis-parse -> leave distance-to-strike NULL (never
        # fabricate a 507,000% "distance" from a ``15.0`` artifact).
        if strike is not None and float(strike) < 1000.0:
            strike = None
        if series is not None:
            fused = features_at(series, ts, strike)
            if fused is not None:
                features = fused
        conn.execute(
            "INSERT OR REPLACE INTO knights_ledger_signals "
            "(window_id, asset, signal_ts, side, ticker, entry_cents, strike_price, "
            " contract_type, source, raw_text, features_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                window_id, asset, ts,
                parsed["direction"] or parsed["side"],
                parsed["ticker"], parsed["entry_cents"], parsed["strike_price"],
                r["contract_type"], r["source"], r["raw_text"],
                json.dumps(features) if features is not None else None,
            ),
        )
        n += 1
    conn.commit()
    return n


class _RateLimiter:
    """Min-interval async rate limiter (<= rate req/sec)."""

    def __init__(self, rate_per_sec: float = 5.0) -> None:
        self._interval = 1.0 / rate_per_sec
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            wait = self._last + self._interval - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()


async def resolve_settlements(conn: sqlite3.Connection, dataset: Path) -> dict[str, int]:
    """Resolve Knights Ledger picks against Kalshi's official ``result`` field.

    Rate-limited at <=5 req/sec with the client's built-in exponential backoff on
    429. Returns ``{settled, unreconciled}``.
    """
    from btc_edge.connectors.kalshi_client import KalshiClient

    tickers = [
        r[0] for r in conn.execute(
            "SELECT DISTINCT ticker FROM knights_ledger_signals "
            "WHERE ticker IS NOT NULL AND reconciliation_status IS NULL"
        ).fetchall()
    ]
    if not tickers:
        return {"settled": 0, "unreconciled": 0}

    client = KalshiClient(signer=None, base_url="https://external-api.kalshi.com/trade-api/v2")
    limiter = _RateLimiter(5.0)
    results: dict[str, str | None] = {}
    for ticker in tickers:
        await limiter.acquire()
        try:
            market = await client.get_market(ticker)
        except Exception:  # noqa: BLE001 - API error -> unreconciled, never guess
            results[ticker] = None
            continue
        result = str((market or {}).get("result") or "").strip().lower()
        results[ticker] = result if result in ("yes", "no") else None
    await client.aclose()

    settled = unreconciled = 0
    for ticker, result in results.items():
        if result in ("yes", "no"):
            conn.execute(
                "UPDATE knights_ledger_signals SET result=?, reconciliation_status='settled' "
                "WHERE ticker=?",
                (result, ticker),
            )
            settled += 1
        else:
            conn.execute(
                "UPDATE knights_ledger_signals SET reconciliation_status='unreconciled' "
                "WHERE ticker=?",
                (ticker,),
            )
            unreconciled += 1
    conn.commit()
    return {"settled": settled, "unreconciled": unreconciled}


def _report(conn: sqlite3.Connection, settle: dict[str, int]) -> str:
    snap = conn.execute(
        "SELECT COUNT(*) FROM window_snapshots WHERE feature_schema_version='v0_backfill'"
    ).fetchone()[0]
    snap_null = conn.execute(
        "SELECT COUNT(*) FROM window_snapshots "
        "WHERE feature_schema_version='v0_backfill' AND book_imbalance IS NULL"
    ).fetchone()[0]
    knights = conn.execute("SELECT COUNT(*) FROM knights_ledger_signals").fetchone()[0]
    with_spot = conn.execute(
        "SELECT COUNT(*) FROM window_snapshots "
        "WHERE feature_schema_version='v0_backfill' AND btc_velocity_15s_bps IS NOT NULL"
    ).fetchone()[0]
    lines = [
        "=== Historical Data Fusion Backfill ===",
        f"  legacy windows stitched       : {snap} (all book_imbalance NULL: {snap_null == snap})",
        f"  Knights Ledger picks stitched : {knights}",
        f"  spot-fused snapshots          : {with_spot}",
        f"  official Kalshi settlements   : {settle['settled']} resolved",
        f"  unreconciled                  : {settle['unreconciled']}",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    parser = argparse.ArgumentParser(description="Fuse 2 months of history into BrainStore")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET))
    parser.add_argument("--legacy", default=str(DEFAULT_LEGACY))
    parser.add_argument("--kings", default=str(DEFAULT_KINGS))
    parser.add_argument("--gold", default=str(DEFAULT_GOLD))
    parser.add_argument("--no-spot", action="store_true")
    parser.add_argument("--no-settle", action="store_true")
    args = parser.parse_args(argv)

    conn = _open_dataset(Path(args.dataset))

    spot: dict[str, SpotSeries] = {}
    if not args.no_spot:
        lo: float | None = None
        hi: float | None = None
        legacy = Path(args.legacy)
        if legacy.exists():
            src = sqlite3.connect(str(legacy))
            row = src.execute("SELECT MIN(window_start_ts), MAX(window_start_ts) FROM window_outcomes").fetchone()
            src.close()
            if row and row[0] is not None:
                lo, hi = float(row[0]), float(row[1])
        kings = Path(args.kings)
        if kings.exists():
            src = sqlite3.connect(str(kings))
            row = src.execute("SELECT MIN(ts), MAX(ts) FROM kings_signals").fetchone()
            src.close()
            if row and row[0] is not None:
                lo = min(lo, float(row[0])) if lo is not None else float(row[0])
                hi = max(hi, float(row[1])) if hi is not None else float(row[1])
        if lo is not None and hi is not None:
            for pair, product in (("XBTUSD", "BTC-USD"), ("XETHZUSD", "ETH-USD"), ("SOLUSD", "SOL-USD")):
                s = load_spot_series(pair, product, int(lo), int(hi))
                if s is not None:
                    spot[pair] = s
            print(f"  [spot] loaded {len(spot)} candle series")
        else:
            print("  [spot] no timestamps found — skipping fusion")

    legacy_n = ingest_legacy_shadow(conn, Path(args.legacy), spot)
    gold_n = ingest_gold(conn, Path(args.gold))
    # window_id -> BTC floor_strike map (honest distance-to-strike for the picks).
    strikes: dict[int, float] = {}
    _legacy = Path(args.legacy)
    if _legacy.exists():
        _src = sqlite3.connect(str(_legacy))
        for _wid, _strike in _src.execute(
            "SELECT window_start_ts, kalshi_strike FROM window_outcomes WHERE kalshi_strike IS NOT NULL"
        ):
            strikes[int(_wid)] = float(_strike)
        _src.close()
    knights_n = ingest_knights(conn, Path(args.kings), spot, strikes)
    print(f"  legacy windows stitched: {legacy_n}")
    print(f"  GLD windows stitched   : {gold_n}")
    print(f"  Knights picks stitched : {knights_n}")

    settle = {"settled": 0, "unreconciled": 0}
    if not args.no_settle:
        settle = asyncio.run(resolve_settlements(conn, Path(args.dataset)))
    print(_report(conn, settle))
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


