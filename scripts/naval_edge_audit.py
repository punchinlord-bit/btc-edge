#!/usr/bin/env python
"""Naval-radar EDGE AUDIT — log the radar's microstructure signals vs 15m outcomes.

The radar's edge badge is driven by three normalised signals (all in [-1, 1]):

    score = 0.45*dN + 0.35*cvdN + 0.20*imb
      dN   = tanh(delta_bps / 6)          # spot-vs-strike drift (BPS_SCALE = 6)
      cvdN = tanh(cvd_30s / 4)            # rolling 30s aggregated-volume delta (CVD_SCALE = 4)
      imb  = (bid_sz - ask_sz)/(bid_sz+ask_sz)   # top-of-book imbalance

and a hysteresis latch turns ``score`` into the tri-state badge (PEARL / CHOP / NAVY).
This tool records that score at a decision point near each 15m close, labels it with
the realised outcome, then reports per-bucket win rate + Wilson CI + a two-sided
binomial p-value so you can prove — or falsify — that the edge holds.

Modes (no mocks, no placeholders):
  * ``--live``  relay ``/ws/telemetry`` (strike) + Coinbase (tape) -> append JSONL.
  * ``--log``   evaluate a previously recorded JSONL (fully offline, deterministic).

    python scripts/naval_edge_audit.py --live --token <DEV_BYPASS_TOKEN> --out data/naval_edge.jsonl
    python scripts/naval_edge_audit.py --log data/naval_edge.jsonl

JSONL sample: {"t","window_start","strike","spot","delta_bps","cvd","cvd_n","imb",
"score","edge","secs_to_close","p_up","outcome"}  (outcome = sign(spot_close - strike)).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import time
from collections import deque
from contextlib import suppress
from statistics import mean
from typing import Any

# --- EXACT radar constants (must match naval_battle_radar.html) --------------
WINDOW_MS = 900_000
WINDOW_SEC = WINDOW_MS / 1000.0
CVD_WINDOW_SEC = 30.0
CVD_SCALE = 4.0
BPS_SCALE = 6.0
COINBASE_WS = "wss://ws-feed.exchange.coinbase.com"
Z_95 = 1.959963984540054


def _tanh(x: float) -> float:
    return math.tanh(x)


def wilson_ci(wins: int, n: int, z: float = Z_95) -> tuple[float, float]:
    """Wilson score 95% interval for a binomial proportion (robust at small n)."""
    if n == 0:
        return (0.0, 1.0)
    p = wins / n
    denom = 1.0 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    margin = (z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / denom
    return (max(0.0, centre - margin), min(1.0, centre + margin))


def binom_p_two_sided(wins: int, n: int) -> float:
    """Two-sided exact binomial p-value vs p0=0.5 (the 'is this a coin flip?' test)."""
    if n == 0:
        return 1.0
    k = wins
    if n <= 4000:
        total = 0.0
        for i in range(0, n + 1):
            if abs(i - n / 2) >= abs(k - n / 2):
                total += math.comb(n, i)
        return min(1.0, total / (2.0 ** n))
    p = k / n
    z = (p - 0.5) / math.sqrt(0.25 / n)
    return max(0.0, min(1.0, 2.0 * (1.0 - 0.5 * (1.0 + math.erf(abs(z) / math.sqrt(2))))))


class RollingTape:
    """Rolling 30s aggregated-volume delta — the SAME math as the radar's ring."""

    def __init__(self, window_sec: float = CVD_WINDOW_SEC) -> None:
        self.window = window_sec
        self._t: deque[float] = deque()
        self._v: deque[float] = deque()
        self.cvd = 0.0

    def add(self, signed_size: float, now: float) -> None:
        self._t.append(now)
        self._v.append(signed_size)
        self.cvd += signed_size
        self.evict(now)

    def evict(self, now: float) -> None:
        while self._t and (now - self._t[0]) > self.window:
            self._t.popleft()
            self.cvd -= self._v.popleft()
        if not self._t:
            self.cvd = 0.0


def _edge_latch(prev: int, score: float) -> int:
    """Reproduce the radar's hysteresis: score -> tri-state edge (-1/0/1)."""
    if prev == 0:
        return 1 if score > 0.32 else (-1 if score < -0.32 else 0)
    if prev == 1:
        if score < -0.32:
            return -1
        return 0 if score < 0.15 else 1
    if score > 0.32:
        return 1
    return 0 if score > -0.15 else -1


def _mean(xs: list[float]) -> float | None:
    return mean(xs) if xs else None


def summarize(samples: list[dict[str, Any]], decision_sec: float = 60.0) -> dict[str, Any]:
    """Per-edge-bucket win rate + Wilson CI + binomial p, at the decision point."""
    usable = [
        s for s in samples
        if s.get("outcome") in (1, -1)
        and s.get("secs_to_close") is not None
        and abs(float(s["secs_to_close"])) <= decision_sec
    ]
    out: dict[str, Any] = {"n_total": len(samples), "n_usable": len(usable), "buckets": {}}
    for name, pred in (("PEARL", 1), ("CHOP", 0), ("NAVY", -1)):
        rows = [s for s in usable if int(s.get("edge", 0)) == pred]
        if pred == 0 or not rows:
            out["buckets"][name] = {"n": len(rows), "wins": 0, "win_rate": None,
                                    "wilson_lo": None, "wilson_hi": None, "p_two_sided": None}
            continue
        wins = sum(1 for s in rows if s["outcome"] == pred)
        lo, hi = wilson_ci(wins, len(rows))
        out["buckets"][name] = {
            "n": len(rows), "wins": wins, "win_rate": round(wins / len(rows), 4),
            "wilson_lo": round(lo, 4), "wilson_hi": round(hi, 4),
            "mean_delta_bps": round(_mean([float(s["delta_bps"]) for s in rows]) or 0.0, 3),
            "mean_cvd": round(_mean([float(s["cvd"]) for s in rows]) or 0.0, 4),
            "p_two_sided": round(binom_p_two_sided(wins, len(rows)), 4),
        }
    return out


def format_report(summary: dict[str, Any], decision_sec: float) -> str:
    lines = [
        f"Naval-radar edge audit  (decision point = {decision_sec:.0f}s before close)",
        f"  samples: {summary['n_total']} total / {summary['n_usable']} labelled @ decision",
        "  edge      n    wins  win-rate   95% Wilson CI     p(2-sided)  verdict",
    ]
    for name in ("PEARL", "CHOP", "NAVY"):
        b = summary["buckets"][name]
        if b["n"] == 0 or b["win_rate"] is None:
            blanks = "      --      --        --               --        (no data)"
            lines.append(f"  {name:<6} {b['n']:>5}{blanks}")
            continue
        ci = f"[{b['wilson_lo']:.3f},{b['wilson_hi']:.3f}]"
        # Tradeable only when the whole 95% interval sits above a coin flip AND the
        # two-sided binomial p clears 0.05 (wilson_lo>0.5 implies p<0.05; kept explicit).
        verdict = (
            "EDGE" if (b["wilson_lo"] > 0.5 and b["p_two_sided"] < 0.05)
            else ("FADE?" if b["wilson_hi"] < 0.5 else "INCONCLUSIVE")
        )
        lines.append(
            f"  {name:<6} {b['n']:>5} {b['wins']:>6}   {b['win_rate']:.3f}   {ci:<15}  "
            f"{b['p_two_sided']:.3f}     {verdict}"
        )
    lines += [
        "",
        "  Pivot rules: a bucket is TRADEABLE only when the Wilson lower bound > 0.50 and",
        "  p < 0.05. If PEARL/NAVY stay INCONCLUSIVE after ~60 windows, or the point estimate",
        "  is < 0.50 with n >= 40, retire that signal and re-tune the weights / thresholds",
        "  (BPS_SCALE, CVD_SCALE, and the 0.32 / 0.15 latency latches in the radar).",
    ]
    return "\n".join(lines)


def load_log(path: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    return rows


class NavalEdgeAudit:
    """Live auditor: relay telemetry (strike) + Coinbase tape (CVD / imbalance)."""

    def __init__(
        self,
        telemetry_url: str,
        out_path: str,
        decision_sec: float = 60.0,
        max_windows: int = 0,
        dedup: bool = True,
    ) -> None:
        self.telemetry_url = telemetry_url
        self.out_path = out_path
        self.decision_sec = decision_sec
        self.max_windows = max_windows
        self.dedup = dedup
        self.tape = RollingTape()
        self.strike: float | None = None
        self.spot: float | None = None
        self.p_up: float | None = None
        self.window_start: int | None = None
        self.market_ticker: str | None = None
        self.bid_sz = 0.0
        self.ask_sz = 0.0
        self.edge = 0
        self.samples: list[dict[str, Any]] = []
        #: Keys of records already on disk so a restart never double-writes a window.
        self.seen: set[tuple[int, Any]] = set()
        self.windows_done = 0
        self._load_seen()

    @staticmethod
    def _key(sample: dict[str, Any]) -> tuple[int, Any] | None:
        """Stable per-window identity: ``(window_start, market_ticker)``."""
        ws = sample.get("window_start")
        if ws is None:
            return None
        return (int(ws), sample.get("market_ticker"))

    def _load_seen(self) -> None:
        """Pre-load recorded window keys so ``--live`` restarts stay idempotent."""
        if not self.dedup:
            return
        with suppress(OSError):
            for row in load_log(self.out_path):
                key = self._key(row)
                if key is not None:
                    self.seen.add(key)

    def _score(self) -> tuple[float, float, float]:
        delta_bps = 0.0
        if self.strike and self.spot:
            delta_bps = (self.spot - self.strike) / self.strike * 1e4
        cvd_n = _tanh(self.tape.cvd / CVD_SCALE)
        imb = 0.0
        if self.bid_sz + self.ask_sz > 0:
            imb = (self.bid_sz - self.ask_sz) / (self.bid_sz + self.ask_sz)
        score = 0.45 * _tanh(delta_bps / BPS_SCALE) + 0.35 * cvd_n + 0.20 * imb
        return score, delta_bps, imb

    async def _coinbase(self) -> None:
        import websockets

        while True:
            try:
                async with websockets.connect(COINBASE_WS, ping_interval=20) as ws:
                    await ws.send(json.dumps({
                        "type": "subscribe", "product_ids": ["BTC-USD"],
                        "channels": ["matches", "ticker"],
                    }))
                    async for raw in ws:
                        m = json.loads(raw)
                        now = time.time()
                        if m.get("type") == "ticker":
                            if m.get("price"):
                                self.spot = float(m["price"])
                            try:
                                self.bid_sz = float(m.get("best_bid_size") or 0.0)
                                self.ask_sz = float(m.get("best_ask_size") or 0.0)
                            except (TypeError, ValueError):
                                pass
                        elif m.get("type") == "match" and float(m.get("size") or 0) > 0:
                            if m.get("price"):
                                self.spot = float(m["price"])
                            # maker sell lifted = aggressive BUY (+); maker buy hit = SELL (-)
                            signed = float(m["size"]) * (1 if m.get("side") == "sell" else -1)
                            self.tape.add(signed, now)
            except Exception as exc:  # noqa: BLE001 - reconnect forever
                print(f"[audit] coinbase reconnect: {exc}")
                await asyncio.sleep(1.0)

    async def _telemetry(self) -> None:
        import websockets

        while True:
            try:
                async with websockets.connect(self.telemetry_url, ping_interval=20) as ws:
                    async for raw in ws:
                        m = json.loads(raw)
                        if m.get("strike"):
                            self.strike = float(m["strike"])
                        if m.get("spot") and not self.spot:
                            self.spot = float(m["spot"])
                        if m.get("p_up") is not None:
                            self.p_up = float(m["p_up"])
                        if m.get("window_start") is not None:
                            self.window_start = int(m["window_start"])
                        if m.get("market_ticker"):
                            self.market_ticker = m["market_ticker"]
            except Exception as exc:  # noqa: BLE001 - reconnect forever
                print(f"[audit] telemetry reconnect: {exc}")
                await asyncio.sleep(1.0)

    def _write(self, sample: dict[str, Any]) -> bool:
        """Append one record per (window, ticker); returns False when it's a dupe."""
        key = self._key(sample)
        if self.dedup and key is not None and key in self.seen:
            return False
        with open(self.out_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(sample, separators=(",", ":"), default=str) + "\n")
        if key is not None:
            self.seen.add(key)
        return True

    async def _sampler(self) -> None:
        """Sample once per window at the decision point; label it at the window close."""
        pending: dict[str, Any] | None = None
        while True:
            await asyncio.sleep(0.5)
            now = time.time()
            if self.window_start is None:
                continue
            secs_to_close = (self.window_start + WINDOW_SEC) - now
            score, delta_bps, imb = self._score()
            self.edge = _edge_latch(self.edge, score)
            if pending is None and 0 < secs_to_close <= self.decision_sec and self.strike and self.spot:
                pending = {
                    "t": round(now, 3),
                    "window_start": self.window_start,
                    "market_ticker": self.market_ticker,
                    "strike": self.strike,
                    "spot": self.spot,
                    "delta_bps": round(delta_bps, 4),
                    "cvd": round(self.tape.cvd, 6),
                    "cvd_n": round(_tanh(self.tape.cvd / CVD_SCALE), 4),
                    "imb": round(imb, 4),
                    "score": round(score, 4),
                    "edge": self.edge,
                    "secs_to_close": round(secs_to_close, 2),
                    "p_up": self.p_up,
                    "outcome": None,
                }
            if pending is not None and secs_to_close <= 0:
                close_spot = self.spot
                if close_spot and pending["strike"]:
                    pending["outcome"] = 1 if close_spot >= pending["strike"] else -1
                    pending["close_spot"] = close_spot
                if self._write(pending):
                    self.samples.append(pending)
                    print(
                        f"[audit] {pending['window_start']} edge={pending['edge']:+d} "
                        f"delta_bps={pending['delta_bps']:+.1f} outcome={pending['outcome']}"
                    )
                else:
                    print(f"[audit] {pending['window_start']} already recorded — skipped")
                pending = None
                self.windows_done += 1
                if self.max_windows and self.windows_done >= self.max_windows:
                    print(f"[audit] reached --windows {self.max_windows}; stopping")
                    return

    async def run(self) -> None:
        await asyncio.gather(self._coinbase(), self._telemetry(), self._sampler())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", action="store_true", help="record from the live relay + Coinbase")
    ap.add_argument("--log", default="", help="evaluate an existing JSONL instead of recording")
    ap.add_argument("--out", default="data/naval_edge.jsonl", help="JSONL output path (--live)")
    ap.add_argument("--telemetry", default="", help="relay telemetry WS URL")
    ap.add_argument("--token", default="", help="DEV_BYPASS_TOKEN for the telemetry WS")
    ap.add_argument("--init-data", default="", help="Telegram initData for the telemetry WS")
    ap.add_argument("--decision-sec", type=float, default=60.0, help="sample N seconds before close")
    ap.add_argument("--windows", type=int, default=0, help="stop after N recorded windows (0 = forever)")
    ap.add_argument("--no-dedup", action="store_true", help="append even if the window is already recorded")
    ap.add_argument("--json-out", default="", help="also write the summary JSON to this path")
    args = ap.parse_args()

    if args.log:
        summary = summarize(load_log(args.log), args.decision_sec)
        print(format_report(summary, args.decision_sec))
        if args.json_out:
            with open(args.json_out, "w", encoding="utf-8") as fh:
                json.dump(summary, fh, indent=2)
        return 0
    if not args.live:
        ap.error("pass --live to record or --log <file> to evaluate")

    base = args.telemetry or "ws://127.0.0.1:8080/ws/telemetry"
    if args.token:
        base += ("&" if "?" in base else "?") + f"token={args.token}"
    elif args.init_data:
        base += ("&" if "?" in base else "?") + f"initData={args.init_data}"
    audit = NavalEdgeAudit(base, args.out, args.decision_sec, args.windows, dedup=not args.no_dedup)
    print(f"[audit] recording -> {args.out}  (Ctrl-C to stop)")
    with suppress(KeyboardInterrupt):
        asyncio.run(audit.run())
    # Evaluate the WHOLE accumulated file so an earlier run's windows still count.
    summary = summarize(load_log(audit.out_path) or audit.samples, args.decision_sec)
    print(format_report(summary, args.decision_sec))
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(summary, fh, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
