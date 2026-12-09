#!/usr/bin/env python
"""Standalone Whale Shark execution bot (own process, own DBs, own feeds).

Runs ``WhaleSharkOrderEngine`` on its own asyncio loop with its own Coinbase +
Kraken spot feeds. PAPER by default. LIVE needs ALL of: ``--live``, env
``WHALE_SHARK_CONFIRM_LIVE=YES``, valid Kalshi credentials, AND the adapter's own
tripwire (lane_status LIVE, paper_mode False). Any missing piece -> paper.

* stale-feed breaker is fed by REAL Coinbase+Kraken buffers (fails closed if dead);
* strike anchor is resolved from buffered ticks at window open (a bot started
  mid-window gets an unusable anchor and abstains until the next window);
* orphan recovery runs every cycle via Kalshi ``get_order_by_client_id``;
* paper positions settle on spot-vs-open; live positions are NOT auto-settled here;
* a reconciliation mismatch HALTS the lane.

Usage:
  python scripts/run_whale_shark_standalone.py --once
  python scripts/run_whale_shark_standalone.py --poll 15
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))

from whale_shark_wallet_bridge import make_order_lookup, make_wallet_balance_source  # noqa: E402

from btc_edge.connectors.coinbase_ws import (  # noqa: E402
    CandleBuilder,
    CoinbaseWSClient,
    RollingPriceBuffer,
    SettlementTracker,
)
from btc_edge.connectors.kalshi_client import KalshiClient, build_kalshi_signer_from_env  # noqa: E402
from btc_edge.connectors.kraken_ws import KrakenSpotFeed  # noqa: E402
from btc_edge.features.strike_anchor import StrikeAnchorResolver, StrikeAnchorStore  # noqa: E402
from btc_edge.lanes.whale_shark.audit_jsonl import AuditLog  # noqa: E402
from btc_edge.lanes.whale_shark.circuit_breakers import WhaleSharkCircuitBreakers  # noqa: E402
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig, load_config  # noqa: E402
from btc_edge.lanes.whale_shark.execution_adapter import WhaleSharkExecutionAdapter  # noqa: E402
from btc_edge.lanes.whale_shark.guards import WhaleSharkGuards  # noqa: E402
from btc_edge.lanes.whale_shark.idempotency import IdempotencyStore  # noqa: E402
from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger  # noqa: E402
from btc_edge.lanes.whale_shark.live_feeds import WhaleSharkLiveFeeds  # noqa: E402
from btc_edge.lanes.whale_shark.order_engine import WhaleSharkOrderEngine  # noqa: E402
from btc_edge.lanes.whale_shark.reconciliation import reconcile  # noqa: E402
from btc_edge.lanes.whale_shark.research.edges import LateWindowConfluenceEdge  # noqa: E402
from btc_edge.lanes.whale_shark.state_machine import PositionStateStore  # noqa: E402
from btc_edge.lanes.whale_shark.window_source import build_window_source  # noqa: E402

logger = logging.getLogger("whale_shark.standalone")
WINDOW_SEC = 900


def live_requested(args: argparse.Namespace) -> bool:
    return bool(args.live) and os.getenv("WHALE_SHARK_CONFIRM_LIVE", "") == "YES"


def resolve_config(args: argparse.Namespace) -> WhaleSharkConfig:
    """Lane YAML config; forced PAPER unless live is explicitly confirmed."""
    cfg = load_config()
    if not live_requested(args):
        cfg.paper_mode = True
    return cfg


def _paper_balance() -> float:
    return float(os.getenv("WHALE_SHARK_PAPER_BANKROLL", "1000"))


async def _maybe_await(value: Any) -> Any:
    return await value if asyncio.iscoroutine(value) else value


class Stack:
    """Everything the loop needs, built once."""

    def __init__(self, cfg: WhaleSharkConfig) -> None:
        self.cfg = cfg
        signer = build_kalshi_signer_from_env()
        from btc_edge.config import load_settings

        self.kalshi = KalshiClient(signer=signer, base_url=load_settings().kalshi.active_base_url)
        if cfg.live_execution_allowed and signer is None:
            logger.error("live requested but no Kalshi credentials; forcing PAPER")
            cfg.paper_mode = True
        self.live = cfg.live_execution_allowed
        self.coinbase_buf = RollingPriceBuffer(window_seconds=60.0)
        self.coinbase = CoinbaseWSClient(
            self.coinbase_buf, SettlementTracker(), CandleBuilder(60), CandleBuilder(300))
        self.kraken = KrakenSpotFeed()
        self.ledger = WhaleSharkLedger()
        self.idem, self.state, self.audit = IdempotencyStore(), PositionStateStore(), AuditLog()
        self.guards = WhaleSharkGuards(cfg)
        self.breakers = WhaleSharkCircuitBreakers(cfg, self.guards, state_store=self.state)
        self.feeds = WhaleSharkLiveFeeds(
            cfg, coinbase_buffer=self.coinbase_buf, kraken_buffer=self.kraken.buffer,
            kalshi_client=self.kalshi, ledger=self.ledger)
        adapter = WhaleSharkExecutionAdapter(
            cfg, ledger=self.ledger, kalshi_client=self.kalshi if self.live else None)
        self.engine = WhaleSharkOrderEngine(
            cfg, adapter=adapter, guards=self.guards, edge=LateWindowConfluenceEdge(),
            breakers=self.breakers, idempotency=self.idem, state_store=self.state,
            audit=self.audit, live_feeds=self.feeds,
            order_lookup=make_order_lookup(self.kalshi) if signer is not None else None)
        self.balance_src = (make_wallet_balance_source(self.kalshi) if self.live
                            else _paper_balance)
        self.source = build_window_source(
            kalshi_client=self.kalshi, spot_source=self.feeds.spot_anchor_price,
            gross_edge_cents=float(os.getenv("WHALE_SHARK_GROSS_EDGE_CENTS", "0")))
        self.resolver = StrikeAnchorResolver(
            store=StrikeAnchorStore("data/whale_shark_anchor.db"))

    def close(self) -> None:
        for s in (self.ledger, self.idem, self.state):
            s.close()


async def cycle(st: Stack, open_spot: dict[int, float], start: list[float], now: float) -> bool:
    """One engine cycle. Returns False when reconciliation fails (lane halted)."""
    balance = float(await _maybe_await(st.balance_src()))
    if not start:
        start.append(balance)
    for wid in [w for w in open_spot if w + WINDOW_SEC <= now]:
        opened, close = open_spot.pop(wid), st.feeds.spot_anchor_price()
        if close is not None and not st.live:
            st.engine.settle_window(wid, "yes" if close >= opened else "no",
                                    ticker=f"KXBTC15M-{wid}", now=now)
    await st.engine.recover_orphans(now=now)
    row = await st.source(now)
    if row:
        wid = int(row["window_id"])
        ticks = list(getattr(st.coinbase_buf, "_samples", []))
        anchor = st.resolver.resolve(
            t0=float(wid), ticks=ticks, spot=row.get("spot"), spot_ts=now, now=now)
        res = await st.engine.handle_window(row, wallet_balance=balance, anchor=anchor, now=now)
        if res["action"] == "submitted" and anchor.usable:
            open_spot[wid] = float(anchor.anchor_price)
        logger.info("window=%s action=%s reason=%s", wid, res["action"], res.get("reason", ""))
    rep = reconcile(ledger=st.ledger, state_store=st.state, is_paper=not st.live)
    if not rep.ok:
        st.breakers.halt(f"reconciliation mismatch: {rep.problems}")
        st.audit.record("reconciliation_mismatch", **rep.to_dict())
    return rep.ok


async def main_async(args: argparse.Namespace) -> int:
    st = Stack(resolve_config(args))
    logger.info("mode=%s lane_status=%s", "LIVE" if st.live else "PAPER", st.cfg.lane_status.value)
    tasks = [st.coinbase.start_background(), asyncio.ensure_future(st.kraken.run())]
    open_spot: dict[int, float] = {}
    start: list[float] = []
    try:
        while True:
            ok = await cycle(st, open_spot, start, time.time())
            if args.once:
                return 0 if ok else 1
            await asyncio.sleep(args.poll)
    finally:
        st.kraken.stop()
        for t in tasks:
            t.cancel()
        st.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--poll", type=float, default=15.0)
    ap.add_argument("--once", action="store_true", help="run a single cycle then exit")
    ap.add_argument("--live", action="store_true",
                    help="request LIVE (also needs WHALE_SHARK_CONFIRM_LIVE=YES + credentials)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
