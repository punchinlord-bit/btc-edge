"""Brain lane: Wilson-score conviction filtering over the resolved-ticket ledger.

Two responsibilities:

1. **Pure math primitives** — Wilson lower bound, Kalshi V2 fee estimate and a
   per-bucket assessment. These never touch the network or the exchange.
2. **Ledger-driven signal evaluation** — ``load_resolved_tickets`` reads the historical
   ledger (``data/kings_picks_grader.db``), drops duplicate/incomplete rows, builds
   ``ASSET:TIER`` buckets with Wilson lower bounds, and ``evaluate_signal`` turns a
   signal into an allow/veto/boost verdict in ``OFF``, ``CONVICTION_FILTER`` or
   ``STANDALONE_LANE`` mode.

This module still never places an order: it only answers "should this signal trade?".
"""
from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class BucketAssessment:
    samples: int
    wins: int
    lower_bound: float
    fee_per_contract: Decimal
    net_edge: Decimal
    eligible: bool


def wilson_lower_bound(wins: int, samples: int, z: float = 1.959963984540054) -> float:
    """Wilson lower confidence limit for independent Bernoulli observations."""
    if isinstance(wins, bool) or isinstance(samples, bool):
        raise ValueError("wins and samples must be integers")
    if not isinstance(wins, int) or not isinstance(samples, int):
        raise ValueError("wins and samples must be integers")
    if samples < 0 or wins < 0 or wins > samples or not math.isfinite(z) or z <= 0:
        raise ValueError("invalid Wilson inputs")
    if samples == 0:
        return 0.0
    p = wins / samples
    z2 = z * z
    return max(0.0, (p + z2 / (2 * samples) - z * math.sqrt(
        (p * (1 - p) + z2 / (4 * samples)) / samples
    )) / (1 + z2 / samples))


def estimated_fee(count: int, price: Decimal, *, maker: bool = False,
                  maker_fee_series: bool = False) -> Decimal:
    """Fee estimate in dollars, rounded up to a centicent per requested formula.

    This is not a substitute for exchange-confirmed series fee schedules or actual
    settlement rounding. Do not use it alone to authorize a live order.
    """
    if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
        raise ValueError("count must be a positive integer")
    if not price.is_finite() or not Decimal(0) < price < Decimal(1):
        raise ValueError("price must be finite and strictly between 0 and 1")
    rate = Decimal("0.0175") if maker and maker_fee_series else (
        Decimal(0) if maker else Decimal("0.07")
    )
    fee = rate * count * price * (Decimal(1) - price)
    return fee.quantize(Decimal("0.0001"), rounding=ROUND_CEILING)


def assess_bucket(wins: int, samples: int, ask: Decimal, *, count: int = 1,
                  min_samples: int = 25, min_net_edge: Decimal = Decimal("0.06"),
                  maker: bool = False, maker_fee_series: bool = False) -> BucketAssessment:
    """Assess a bucket against a fee-adjusted contract price; no order is sent."""
    if min_samples < 25 or not min_net_edge.is_finite() or min_net_edge < 0:
        raise ValueError("invalid minimum sample count or edge")
    lower = wilson_lower_bound(wins, samples)
    fee = estimated_fee(count, ask, maker=maker, maker_fee_series=maker_fee_series) / count
    edge = Decimal(str(lower)) - ask - fee
    return BucketAssessment(samples, wins, lower, fee, edge,
                            samples >= min_samples and edge >= min_net_edge)

# ---------------------------------------------------------------------------
# Resolved-ticket ledger -> Wilson buckets -> evaluate_signal
# ---------------------------------------------------------------------------

DEFAULT_LEDGER_PATH = "data/kings_picks_grader.db"
MIN_SAMPLES = 25

MODE_OFF = "OFF"
MODE_CONVICTION_FILTER = "CONVICTION_FILTER"
MODE_STANDALONE_LANE = "STANDALONE_LANE"
MODES = (MODE_OFF, MODE_CONVICTION_FILTER, MODE_STANDALONE_LANE)

# A bucket must clear this after-fee edge to earn a size boost in filter mode, and
# this floor to trade at all in standalone mode.
BOOST_EDGE = 0.10
STANDALONE_EDGE = 0.06

_ASSET_PREFIXES = (("BTC", "KXBTC"), ("ETH", "KXETH"), ("SOL", "KXSOL"), ("XRP", "KXXRP"))


@dataclass(frozen=True, slots=True)
class Bucket:
    """One resolved-ticket bucket (asset + call tier) with its Wilson lower bound."""

    key: str
    samples: int
    wins: int
    lower_bound: float
    avg_entry: float
    avg_pnl: float
    fee_per_contract: float
    net_edge: float

    @property
    def eligible(self) -> bool:
        """True only when the bucket has enough independent resolved tickets."""
        return self.samples >= MIN_SAMPLES


@dataclass(frozen=True, slots=True)
class SignalVerdict:
    """Brain lane decision for one signal."""

    allow: bool
    mode: str
    reason: str
    bucket: Bucket | None = None
    multiplier: float = 1.0
    boost: bool = False
    veto: bool = False

def asset_of(ticker: str) -> str:
    """Map a Kalshi ticker to BTC / ETH / SOL / XRP (OTHER when unknown)."""
    upper = (ticker or "").upper()
    for asset, prefix in _ASSET_PREFIXES:
        if upper.startswith(prefix):
            return asset
    return "OTHER"


def tier_of(raw_text: str) -> str:
    """Classify a resolved call as EXPERIMENTAL (bomb/degen) or STANDARD."""
    low = (raw_text or "").lower()
    if any(k in low for k in ("bomb", "experimental", "degen", "lotto")):
        return "EXPERIMENTAL"
    return "STANDARD"


def _row_ok(row: dict[str, Any]) -> bool:
    """True when a ledger row is complete enough to count as a resolved ticket."""
    if not str(row.get("ticker") or "").strip():
        return False
    won = row.get("won")
    if won is None:
        return False
    try:
        entry = float(row.get("entry_price") or 0.0)
    except (TypeError, ValueError):
        return False
    if not 0.0 < entry < 1.0:
        return False
    try:
        int(row.get("graded") or 0)
    except (TypeError, ValueError):
        return False
    return True

def load_resolved_tickets(
    path: str | Path = DEFAULT_LEDGER_PATH,
) -> list[dict[str, Any]]:
    """Read deduplicated, complete resolved tickets from the historical ledger.

    Filters applied, in order:

    1. ``graded = 1`` only (the row has an exchange-settled outcome).
    2. Incomplete rows are dropped: no ticker, no ``won`` flag, or an entry price
       outside ``(0, 1)``.
    3. Duplicate ticket ids are collapsed — the most recent row per ticker wins — so
       a shadow row and an executed row for the same contract count as ONE observation
       (double-counting would inflate the sample size and the Wilson bound).

    Returns ``[]`` when the ledger does not exist yet (fail-open: no evidence).
    """
    ledger = Path(path)
    if not ledger.is_file():
        return []
    conn = sqlite3.connect(f"file:{ledger}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT ticker, side, entry_price, contracts, won, pnl, status, graded, raw_text "
            "FROM kings_trades WHERE graded = 1 ORDER BY id DESC"
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()

    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for raw in rows:
        row = dict(raw)
        if not _row_ok(row):
            continue
        ticker = str(row.get("ticker") or "").strip().upper()
        if ticker in seen:
            continue
        seen.add(ticker)
        out.append(row)
    return out

def build_buckets(rows: list[dict[str, Any]]) -> dict[str, Bucket]:
    """Aggregate resolved tickets into ``ASSET:TIER`` buckets with Wilson bounds."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        key = f"{asset_of(str(row.get("ticker") or ""))}:{tier_of(str(row.get("raw_text") or ""))}"
        grouped.setdefault(key, []).append(row)
    buckets: dict[str, Bucket] = {}
    for key, bucket_rows in grouped.items():
        samples = len(bucket_rows)
        if samples <= 0:
            continue
        wins = sum(1 for r in bucket_rows if int(r.get("won") or 0) == 1)
        entries = [float(r.get("entry_price") or 0.0) for r in bucket_rows]
        pnls = [float(r.get("pnl") or 0.0) for r in bucket_rows]
        avg_entry = sum(entries) / samples
        avg_pnl = sum(pnls) / samples
        lower = wilson_lower_bound(wins, samples)
        fee = float(estimated_fee(1, Decimal(str(max(0.01, min(0.99, avg_entry))))))
        buckets[key] = Bucket(
            key=key,
            samples=samples,
            wins=wins,
            lower_bound=lower,
            avg_entry=round(avg_entry, 4),
            avg_pnl=round(avg_pnl, 4),
            fee_per_contract=round(fee, 4),
            net_edge=round(lower - avg_entry - fee, 4),
        )
    return buckets

def _pick_bucket(
    buckets: dict[str, Bucket], asset: str, tier: str
) -> Bucket | None:
    """Prefer the exact ``ASSET:TIER`` bucket, else the asset-wide bucket."""
    for key in (f"{asset}:{tier}", f"{asset}:STANDARD", f"{asset}:EXPERIMENTAL"):
        bucket = buckets.get(key)
        if bucket is not None and bucket.eligible:
            return bucket
    return None


def evaluate_signal(
    signal: Any,
    mode: str = MODE_CONVICTION_FILTER,
    *,
    buckets: dict[str, Bucket] | None = None,
    ledger_path: str | Path = DEFAULT_LEDGER_PATH,
) -> SignalVerdict:
    """Brain-lane verdict for one signal.

    Modes:

    * ``OFF`` — no gating; the signal proceeds untouched.
    * ``CONVICTION_FILTER`` — veto signals whose ``ASSET:TIER`` bucket has negative
      after-fee EV, and boost (1.5x) signals from proven buckets (net edge >= 0.10).
      Buckets with fewer than ``MIN_SAMPLES`` resolved tickets never gate.
    * ``STANDALONE_LANE`` — only trade when an eligible bucket clears
      ``STANDALONE_EDGE`` (0.06) after fees; otherwise the lane stays flat.

    ``buckets`` may be supplied directly (tests/backtests); otherwise the historical
    ledger is loaded, deduplicated and re-bucketed on demand.
    """
    normalized = str(mode or MODE_OFF).upper()
    if normalized not in MODES:
        return SignalVerdict(False, normalized, f"unknown brain mode {mode!r}")
    if normalized == MODE_OFF:
        return SignalVerdict(True, MODE_OFF, "brain lane off")

    if buckets is None:
        buckets = build_buckets(load_resolved_tickets(ledger_path))

    ticker = str(getattr(signal, "ticker", None) or "")
    asset = str(getattr(signal, "asset", None) or asset_of(ticker)).upper()
    tier = tier_of(str(getattr(signal, "raw_text", "") or ""))
    bucket = _pick_bucket(buckets, asset, tier)

    if bucket is None:
        if normalized == MODE_STANDALONE_LANE:
            return SignalVerdict(
                False, normalized,
                f"standalone lane: no proven {asset} bucket (need {MIN_SAMPLES} resolved)",
            )
        return SignalVerdict(
            True, normalized,
            f"no evidence for {asset}:{tier} (need {MIN_SAMPLES} resolved tickets)",
        )

    if bucket.net_edge < 0.0:
        return SignalVerdict(
            False, normalized,
            f"veto: {bucket.key} net edge {bucket.net_edge:+.3f} after fees "
            f"(n={bucket.samples}, lower={bucket.lower_bound:.3f})",
            bucket=bucket, veto=True,
        )

    if normalized == MODE_STANDALONE_LANE:
        if bucket.net_edge < STANDALONE_EDGE:
            return SignalVerdict(
                False, normalized,
                f"standalone lane: {bucket.key} net edge {bucket.net_edge:+.3f} "
                f"< {STANDALONE_EDGE:.2f}",
                bucket=bucket,
            )
        return SignalVerdict(
            True, normalized,
            f"standalone lane: {bucket.key} net edge {bucket.net_edge:+.3f} "
            f"(n={bucket.samples})",
            bucket=bucket,
        )

    if bucket.net_edge >= BOOST_EDGE:
        return SignalVerdict(
            True, normalized,
            f"boost 1.5x: {bucket.key} net edge {bucket.net_edge:+.3f} (n={bucket.samples})",
            bucket=bucket, multiplier=1.5, boost=True,
        )

    return SignalVerdict(
        True, normalized,
        f"allowed: {bucket.key} net edge {bucket.net_edge:+.3f} (n={bucket.samples})",
        bucket=bucket,
    )
