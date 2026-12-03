#!/usr/bin/env python3
"""Kalshi Gold edge verification -- Section 1 of the Gold audit.

Answers ONE question with evidence: **is the observed "continuous downs" pattern
in Kalshi Gold an exploitable structural edge, or is it (a) binary theta decay,
(b) underlying drift, or (c) nothing at all?**

It separates the three candidates with independent statistics:

* **Theta**      -- analytic time decay of the digital's fair value (zero for the
                    RELATIVE ``KXGOLD15M`` contract, non-zero for the FIXED-strike
                    ``KXGOLDH`` digital).
* **Serial**     -- Lo-MacKinlay variance ratio (the load-bearing test at the traded
                    horizon), plus a Wald-Wolfowitz runs test on the sign sequence.
* **Hurst**      -- variogram exponent, reported as corroboration only (it is a
                    weak discriminator in the short-memory AR(1) regime).
* **Lead-lag**   -- cross-correlation of the settlement path against an optional
                    benchmark (GC=F / XAUUSD / DXY) to see whether the oracle LAGS
                    a tradeable reference.

Then it nets Kalshi's DOCUMENTED fee model and tick-aware slippage off the gross
edge and applies the Section 1 kill-criteria.

Usage::

    python scripts/verify_gold_edge.py                       # offline, synthetic
    python scripts/verify_gold_edge.py --source live         # public Kalshi API
    python scripts/verify_gold_edge.py --benchmark gc.csv    # + lead-lag
    python scripts/verify_gold_edge.py --shadow --shadow-arm # record paper calls

The live path uses ONLY the public, unauthenticated market-data endpoints; it
never signs a request and never places an order.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

import numpy as np

PROJ_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJ_ROOT / "src"))

from btc_edge.gold.gold_quant import (  # noqa: E402
    GOLD_15M_MECHANICS,
    GOLD_HOURLY_MECHANICS,
    GOLD_SERIES_15M,
    GOLD_SERIES_HOURLY,
    GoldMechanics,
    evaluate_gold_edge,
    lead_lag_corr,
    log_returns,
)
from btc_edge.gold.gold_shadow import GoldShadowTrainer  # noqa: E402

KALSHI_PUBLIC_BASE = "https://api.elections.kalshi.com/trade-api/v2"
# Pinned host. The fetch helper refuses any URL that does not resolve to this
# exact HTTPS origin, so a crafted ``path`` can never steer urlopen at file://,
# an internal metadata endpoint, or a look-alike domain (classic SSRF).
KALSHI_HOST = "api.elections.kalshi.com"
SYNTHETIC_SEED = 20261110
# The live 15m payload advertises expected_expiration ~5 min after close but a
# latest_expiration a full WEEK out. That gap is dead capital and is a kill input.
DEFAULT_SETTLEMENT_DELAY_HOURS = 168.0


def mechanics_for(series: str) -> GoldMechanics:
    """Certified mechanics for a series ticker (defaults to the 15m contract)."""
    s = str(series or "").upper()
    if s.startswith(GOLD_SERIES_HOURLY):
        return GOLD_HOURLY_MECHANICS
    return GOLD_15M_MECHANICS


def _http_json(path: str, timeout: float = 25.0) -> dict[str, Any]:
    """GET a public Kalshi endpoint over HTTPS. Raises on any transport failure.

    Hardened against SSRF (bandit B310): the fully-resolved URL must be HTTPS and
    must point at the pinned exchange host before urlopen is ever called.
    """
    url = KALSHI_PUBLIC_BASE + path
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != KALSHI_HOST:
        raise ValueError(f"refusing non-approved URL: {url!r}")
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
        data = json.loads(resp.read().decode("utf-8"))
    return data if isinstance(data, dict) else {}


def fetch_settlement_path(
    series: str, *, limit: int = 200, timeout: float = 25.0
) -> list[float]:
    """Chronological ``expiration_value`` path from SETTLED markets of ``series``.

    The exchange's own settlement prints are the ONLY price series that matters:
    the rules name the Pyth GOLD 1-minute candle, so benchmarking against CME
    ``GC=F`` or spot ``XAUUSD`` measures basis risk, not the traded asset.
    """
    data = _http_json(
        f"/markets?series_ticker={series}&limit={limit}&status=settled", timeout=timeout
    )
    rows = data.get("markets") or []
    pairs: list[tuple[float, float]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        value = row.get("expiration_value")
        close = row.get("close_time")
        if value in (None, "") or not close:
            continue
        try:
            pairs.append((float(value), str(close)))
        except (TypeError, ValueError):
            continue
    pairs.sort(key=lambda p: p[1])
    return [v for v, _ in pairs]


def build_synthetic_path(
    n: int = 1500,
    *,
    phi: float = 0.0,
    sigma: float = 0.0012,
    drift: float = 0.0,
    seed: int = SYNTHETIC_SEED,
) -> list[float]:
    """Deterministic AR(1)-return price path, for offline runs and known answers.

    ``phi`` is the serial-correlation knob: ``0.0`` is a random walk, ``+0.3`` is
    momentum (the "continuous downs" hypothesis), ``-0.3`` is mean reversion.
    Fixed seed => byte-identical output on every machine, which is what makes the
    CLI usable as a verification harness rather than a demo.
    """
    rng = np.random.default_rng(seed)
    shocks = rng.normal(0.0, sigma, size=max(2, int(n)))
    rets = np.zeros_like(shocks)
    for i in range(1, shocks.size):
        rets[i] = phi * rets[i - 1] + shocks[i] + drift
    return list(np.exp(np.cumsum(rets)) * 4000.0)


def load_benchmark_csv(path: Path | str) -> list[float]:
    """Load a benchmark close series from CSV (``close``/``Close``/last column)."""
    rows: list[float] = []
    with Path(path).open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            if not row:
                continue
            value = None
            for key in ("close", "Close", "CLOSE", "adj close", "Adj Close"):
                if key in row and row[key] not in (None, ""):
                    value = row[key]
                    break
            if value is None:
                value = list(row.values())[-1]
            try:
                rows.append(float(value))
            except (TypeError, ValueError):
                continue
    return rows


def _jsonable(obj: Any) -> Any:
    """Recursively convert dataclasses/tuples into JSON-safe structures."""
    if is_dataclass(obj) and not isinstance(obj, type):
        return {k: _jsonable(v) for k, v in asdict(obj).items()}
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, float) and not np.isfinite(obj):
        return str(obj)
    return obj


def conditional_down_probability(prices: list[float]) -> dict[str, float]:
    """Empirical P(down | previous down) and the raw continuation rate.

    This IS the operator's hypothesis stated as a number. A relative 15-minute
    binary is priced at ~0.50, so the edge is ``p_down_given_down - 0.50`` before
    any cost. If that number is not meaningfully above 0.50 the "continuous
    downs" pattern is a coincidence, not an edge.
    """
    rets = log_returns(prices)
    if rets.size < 3:
        return {"p_down_given_down": 0.5, "p_up_given_up": 0.5, "continuation": 0.5}
    down = (rets <= 0.0).astype(np.int8)
    prev = down[:-1]
    curr = down[1:]
    dd = prev == 1
    uu = prev == 0
    p_dd = float(curr[dd].mean()) if dd.any() else 0.5
    p_uu = float((curr[uu] == 0).mean()) if uu.any() else 0.5
    continuation = float((curr == prev).mean())
    return {
        "p_down_given_down": round(p_dd, 6),
        "p_up_given_up": round(p_uu, 6),
        "continuation": round(continuation, 6),
    }


def analyse(
    *,
    series: str,
    prices: list[float],
    benchmark: list[float] | None = None,
    settlement_delay_hours: float = DEFAULT_SETTLEMENT_DELAY_HOURS,
    win_prob: float | None = None,
    entry_price: float = 0.50,
    is_maker: bool = False,
    slippage_ticks: float = 1.0,
    moneyness: float = 0.0,
    tau_hours: float = 0.25,
    q: int = 4,
) -> dict[str, Any]:
    """Run the full Section 1 analysis for one series and return a JSON-safe report."""
    mech = mechanics_for(series)
    rets = log_returns(prices)
    cond = conditional_down_probability(prices)
    # The hypothesis is "after a down, the next 15m is more likely down". The
    # market prices the relative binary at ~0.50, so P(down|down) IS the model
    # probability for a NO entry. Anything else must be passed explicitly.
    model_prob = float(win_prob) if win_prob is not None else cond["p_down_given_down"]

    lead = None
    if benchmark:
        bench_rets = log_returns(benchmark)
        lead = lead_lag_corr(bench_rets, rets, max_lag=8)

    verdict = evaluate_gold_edge(
        series=series,
        returns=rets,
        win_prob=model_prob,
        entry_price=entry_price,
        settlement_delay_hours=settlement_delay_hours,
        is_maker=is_maker,
        slippage_ticks=slippage_ticks,
        moneyness=moneyness,
        tau_hours=tau_hours,
        q=q,
        lead_lag=lead,
    )
    # ``reason`` is a @property, so ``asdict`` would drop it from the JSON.
    # The operator reads this field first, so inject it explicitly.
    verdict_json = _jsonable(verdict)
    verdict_json["reason"] = verdict.reason
    return {
        "series": series,
        "mechanics": _jsonable(mech),
        "theta_applies": mech.theta_applies,
        "n_prices": len(prices),
        "n_returns": int(rets.size),
        "conditional": cond,
        "model_prob": model_prob,
        "entry_price": entry_price,
        "is_maker": is_maker,
        "slippage_ticks": slippage_ticks,
        "verdict": verdict_json,
    }


def _print_report(report: dict[str, Any]) -> None:
    """Human-readable Section 1 report."""
    v = report["verdict"]
    theta = v.get("theta") or {}
    vr = theta.get("vr") or {}
    runs = theta.get("runs") or {}
    mech = report["mechanics"]
    line = "=" * 78
    print(line)
    print(f"KALSHI GOLD EDGE AUDIT -- {report['series']}")
    print(line)
    print(f"settlement source : {mech['settlement_source']}")
    print(f"strike            : {mech['strike_type']} (relative={mech['relative_strike']})")
    print(f"theta applies     : {report['theta_applies']}")
    print(f"observations      : {report['n_returns']} returns from {report['n_prices']} settlements")
    print(f"tick regime       : {mech['tick_small']} tails / {mech['tick_wide']} body")
    print(line)
    print("HYPOTHESIS  P(down | previous down)")
    print(f"  p_down_given_down : {report['conditional']['p_down_given_down']:.4f}")
    print(f"  p_up_given_up     : {report['conditional']['p_up_given_up']:.4f}")
    print(f"  continuation rate : {report['conditional']['continuation']:.4f}")
    print(f"  model probability : {report['model_prob']:.4f}  (market entry {report['entry_price']:.2f})")
    print(line)
    print("DECOMPOSITION")
    print(f"  theta/hour        : {theta.get('theta_per_hour')}")
    print(f"  drift/hour        : {theta.get('drift_per_hour')}")
    print(f"  autocorr(1)       : {theta.get('autocorr_1')}")
    print(f"  hurst             : {theta.get('hurst')}")
    if vr:
        print(f"  variance ratio q  : {vr.get('vr')}  (z={vr.get('z')}, p={vr.get('p_value')})")
    if runs:
        print(f"  runs test         : {runs.get('runs')} runs vs {runs.get('expected')} (z={runs.get('z')})")
    if v.get("lead_lag"):
        ll = v["lead_lag"]
        print(f"  lead-lag          : best_lag={ll['best_lag']} corr={ll['best_corr']}")
    print(line)
    print("ECONOMICS (after documented Kalshi fee + tick-aware slippage)")
    print(f"  gross edge        : {v['gross_edge_per_contract']:+.4f} /contract")
    print(f"  fee + slippage    : {v['fee_drag_per_contract']:.4f} /contract ({v['fee_drag_pct']}%)")
    print(f"  NET EV            : {v['net_ev_per_contract']:+.4f} /contract")
    print(line)
    print(f"VERDICT: {'DEPLOYABLE' if v['deployable'] else 'ABORT'}")
    for breach in v["breaches"]:
        print(f"  - {breach}")
    print(f"  {v['summary']}")
    print(line)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Exit 0 = deployable, 2 = kill-criteria breached."""
    parser = argparse.ArgumentParser(
        description="Kalshi Gold edge verification (Section 1: market mechanics + quant validation)"
    )
    parser.add_argument("--source", choices=("synthetic", "live"), default="synthetic")
    parser.add_argument("--series", default=GOLD_SERIES_15M)
    parser.add_argument("--benchmark", default=None, help="CSV of GC=F / XAUUSD / DXY closes")
    parser.add_argument("--phi", type=float, default=0.0, help="synthetic serial-correlation knob")
    parser.add_argument("--n", type=int, default=1500, help="synthetic sample size")
    parser.add_argument("--win-prob", type=float, default=None)
    parser.add_argument("--entry-price", type=float, default=0.50)
    parser.add_argument("--slippage-ticks", type=float, default=1.0)
    parser.add_argument("--maker", action="store_true", help="assume a resting maker fill")
    parser.add_argument("--q", type=int, default=4, help="variance-ratio horizon")
    parser.add_argument("--json", action="store_true", help="emit the full JSON report")
    parser.add_argument("--shadow", action="store_true", help="record a paper call when armed")
    parser.add_argument("--shadow-arm", action="store_true", help="arm the shadow lane first")
    parser.add_argument("--shadow-ledger", default=None)
    parser.add_argument("--shadow-state", default=None)
    args = parser.parse_args(argv)

    if args.source == "live":
        try:
            prices = fetch_settlement_path(args.series, limit=200)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            print(f"[warn] live fetch failed ({exc}); falling back to synthetic", file=sys.stderr)
            prices = build_synthetic_path(args.n, phi=args.phi)
    else:
        prices = build_synthetic_path(args.n, phi=args.phi)

    benchmark = load_benchmark_csv(args.benchmark) if args.benchmark else None
    report = analyse(
        series=args.series,
        prices=prices,
        benchmark=benchmark,
        win_prob=args.win_prob,
        entry_price=args.entry_price,
        is_maker=args.maker,
        slippage_ticks=args.slippage_ticks,
        q=args.q,
    )

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        _print_report(report)

    if args.shadow or args.shadow_arm:
        kwargs: dict[str, Any] = {}
        if args.shadow_ledger:
            kwargs["ledger_path"] = args.shadow_ledger
        if args.shadow_state:
            kwargs["state_path"] = args.shadow_state
        trainer = GoldShadowTrainer(**kwargs)
        if args.shadow_arm:
            trainer.arm(on=True)
        call = trainer.record(
            ticker=f"{args.series}-VERIFY",
            series=args.series,
            side="no",
            entry_price=args.entry_price,
            model_prob=report["model_prob"],
            market_prob=args.entry_price,
            note=report["verdict"]["summary"],
        )
        print(trainer.status_line())
        if call is None:
            print("[shadow] disarmed -- nothing recorded (pass --shadow-arm to arm)")

    return 0 if report["verdict"]["deployable"] else 2


if __name__ == "__main__":
    raise SystemExit(main())

