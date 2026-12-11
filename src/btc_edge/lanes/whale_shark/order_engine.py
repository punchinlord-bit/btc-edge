"""Whale Shark production order engine.

``handle_window`` is the single, deterministic path from a raw window row to an
order, wiring together:

    edge signal -> fee/slippage-aware sizing -> circuit breakers
        -> idempotency CLAIM (before any network call)
        -> persisted state machine (IDLE .. ORDER_SUBMITTED persisted BEFORE submit)
        -> adapter.submit (paper-guarded) -> fill handling
        -> JSONL audit receipt for EVERY outcome (including blocks/abstains)

Crash-safety: the claim row and the ``ORDER_SUBMITTED`` state are durable before
the network call, so a crash mid-submit leaves a PENDING claim that
:meth:`WhaleSharkOrderEngine.recover_orphans` resolves against exchange truth
(never a blind resubmit). Any unexpected exception HALTS the lane (fail closed).

``WhaleSharkStrategyLoop`` is untouched and remains for backward compatibility.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

from btc_edge.features.strike_anchor import StrikeAnchor
from btc_edge.lanes.whale_shark.audit_jsonl import AuditLog, raw_input_hash
from btc_edge.lanes.whale_shark.circuit_breakers import RateLimitTracker, WhaleSharkCircuitBreakers
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig
from btc_edge.lanes.whale_shark.execution_adapter import (
    LiveExecutionBlocked,
    WhaleSharkExecutionAdapter,
    WhaleSharkOrder,
)
from btc_edge.lanes.whale_shark.guards import WhaleSharkGuards, exact_taker_fee_cents
from btc_edge.lanes.whale_shark.idempotency import (
    STATUS_FAILED,
    STATUS_SUBMITTED,
    IdempotencyStore,
    client_order_id_for,
)
from btc_edge.lanes.whale_shark.sizing import SIZE_OK, size_position
from btc_edge.lanes.whale_shark.state_machine import (
    OrderState,
    OrderStateMachine,
    PositionRecord,
    PositionStateStore,
)

logger = logging.getLogger(__name__)

VENUE = "kalshi"
#: Adverse cents a taker pays crossing the book (matches PaperFillSimulator).
DEFAULT_TAKER_SLIPPAGE_CENTS = 1.0
#: A PENDING claim older than this is treated as a crash orphan.
DEFAULT_ORPHAN_TTL_SEC = 120.0

OrderLookup = Callable[[str], Awaitable[dict[str, Any] | None]]



def _v2_filled(order: Any) -> int:
    """Filled contracts from a found exchange order (V2 ``fill_count_fp`` aware)."""
    from btc_edge.connectors.kalshi_client import order_fill_snapshot

    return order_fill_snapshot(order)["filled"]

class WhaleSharkOrderEngine:
    """Deterministic, idempotent, crash-safe, audited order engine."""

    def __init__(
        self,
        config: WhaleSharkConfig,
        *,
        adapter: WhaleSharkExecutionAdapter,
        guards: WhaleSharkGuards,
        edge: Any,
        breakers: WhaleSharkCircuitBreakers,
        idempotency: IdempotencyStore,
        state_store: PositionStateStore,
        audit: AuditLog,
        live_feeds: Any | None = None,
        order_lookup: OrderLookup | None = None,
        taker_slippage_cents: float = DEFAULT_TAKER_SLIPPAGE_CENTS,
        min_net_edge_cents: float = 0.0,
        orphan_ttl_sec: float = DEFAULT_ORPHAN_TTL_SEC,
    ) -> None:
        self.config = config
        self.adapter = adapter
        self.guards = guards
        self.edge = edge
        self.breakers = breakers
        self.idempotency = idempotency
        self.state_store = state_store
        self.audit = audit
        self.live_feeds = live_feeds
        self.order_lookup = order_lookup
        self.taker_slippage_cents = float(taker_slippage_cents)
        self.min_net_edge_cents = float(min_net_edge_cents)
        self.orphan_ttl_sec = float(orphan_ttl_sec)
        self.counters: Counter[str] = Counter()

    @property
    def rate_limiter(self) -> RateLimitTracker:
        return self.breakers.rate_limiter

    # -- helpers --------------------------------------------------------------
    def _result(self, action: str, *, submitted: bool = False, **extra: Any) -> dict[str, Any]:
        self.counters[action] += 1
        return {"action": action, "submitted": submitted, **extra}

    def _persist(
        self, sm: OrderStateMachine, dst: OrderState, *, ts: float, reason: str = "", **fields: Any
    ) -> None:
        src = sm.state
        sm.transition(dst, reason=reason, now=ts, **fields)
        self.state_store.upsert(sm.record, src_state=src)

    @staticmethod
    def _limit_cents(sig: Any) -> int:
        mid = int(round(float(sig.price) * 100))
        if sig.is_maker:
            return max(1, min(99, mid))
        return max(1, min(99, mid + 1 if sig.side == "yes" else mid - 1))

    @staticmethod
    def _own_price_cents(sig: Any) -> int:
        """Price in cents of the contract we BUY (a NO contract costs 100 - YES mid)."""
        yes_cents = int(round(float(sig.price) * 100))
        return yes_cents if sig.side == "yes" else 100 - yes_cents

    def _plan_order(self, sig: Any) -> tuple[int, dict[str, int]]:
        """(limit_cents, book_snapshot) in the bought contract's own price terms.

        ``PaperFillSimulator`` keys NO-side taker fills off ``best_bid``; feeding it
        the contract's own ASK there prevents an optimistic 1c-better NO fill.
        """
        own = max(1, min(99, self._own_price_cents(sig)))
        if sig.is_maker:
            return own, {"best_bid": max(1, own - 1), "best_ask": min(99, own + 1)}
        ask = min(99, own + 1)
        bid = ask if sig.side == "no" else max(1, own - 1)
        return ask, {"best_bid": bid, "best_ask": ask}

    def _audit(self, event: str, **fields: Any) -> dict[str, Any]:
        return self.audit.record(event, lane="whale_shark", paper_mode=self.config.paper_mode, **fields)

    async def handle_window(
        self,
        window_row: dict[str, Any],
        *,
        wallet_balance: float,
        gross_edge_cents: float | None = None,
        anchor: StrikeAnchor | None = None,
        live_mid_usd: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Process one window end-to-end. NEVER raises; any exception HALTS the lane."""
        ts = float(now if now is not None else time.time())
        raw_hash = raw_input_hash(window_row)
        try:
            return await self._handle(
                window_row, wallet_balance=float(wallet_balance),
                gross_edge_cents=gross_edge_cents, anchor=anchor,
                live_mid_usd=live_mid_usd, ts=ts, raw_hash=raw_hash,
            )
        except Exception as exc:  # noqa: BLE001 - fail closed on ANY unexpected error
            logger.exception("whale_shark engine: unhandled error, HALTING lane")
            self.breakers.halt(f"engine exception: {exc!r}")
            self._audit(
                "engine_exception", raw_input_hash=raw_hash,
                gate_reasons=["breaker_exception_fail_closed"], error=repr(exc),
            )
            return self._result("halted", reason="engine_exception", error=str(exc))

    async def _handle(
        self,
        row: dict[str, Any],
        *,
        wallet_balance: float,
        gross_edge_cents: float | None,
        anchor: StrikeAnchor | None,
        live_mid_usd: float | None,
        ts: float,
        raw_hash: str,
    ) -> dict[str, Any]:
        base = {"raw_input_hash": raw_hash}
        halted = self.breakers.check_halted()
        if not halted.ok:
            self._audit("blocked", gate_reasons=[halted.reason], **base)
            return self._result("blocked", reason=halted.reason)

        # The drawdown kill-switch is inert until a day-start equity is recorded.
        self.guards.record_equity(wallet_balance, int(ts))

        signals = self.edge.generate([row])
        sig = signals[0] if signals else None
        if sig is None or sig.side is None:
            self._audit("abstain", **base)
            return self._result("abstain")
        scan = {
            "edge": getattr(self.edge, "name", ""), "side": sig.side,
            "price": float(sig.price), "is_maker": bool(sig.is_maker),
            "meta": dict(getattr(sig, "meta", {}) or {}),
        }
        asset = str(row.get("asset") or sig.asset).upper()
        window_id = str(sig.window_id)
        ticker = str(row.get("ticker") or f"KXBTC15M-{window_id}").upper()

        limit_cents, book = self._plan_order(sig)
        slip = 0.0 if sig.is_maker else self.taker_slippage_cents
        raw_gross = gross_edge_cents if gross_edge_cents is not None else row.get("gross_edge_cents")
        gross = float(raw_gross or 0.0)
        sizing = size_position(
            self.config, wallet_balance=wallet_balance,
            contract_price=limit_cents / 100.0,
            gross_edge_cents=gross - slip, is_maker=bool(sig.is_maker),
        )
        ev = {
            "gross_edge_cents": gross, "slippage_cents": slip, "est_fee_cents": sizing.fee_cents,
            "ev_net_cents": sizing.net_edge_cents, "contracts": sizing.contracts,
        }
        if sizing.status != SIZE_OK:
            self._audit("size_skip", scan_scores=scan, gate_reasons=[sizing.reason], **ev, **base)
            return self._result("size_skip", reason=sizing.reason)
        if sizing.net_edge_cents / sizing.contracts < self.min_net_edge_cents:
            self._audit("ev_gate", scan_scores=scan, gate_reasons=["ev_below_floor"], **ev, **base)
            return self._result("ev_gate", reason="ev_below_floor")

        verdict = self.breakers.run_pretrade(
            live_feeds=self.live_feeds, anchor=anchor, window_id=window_id,
            additional_contracts=sizing.contracts, venue=VENUE, asset=asset,
            wallet_balance=wallet_balance, order_cost_usd=sizing.order_cost_usd,
            live_mid_usd=live_mid_usd, now=ts,
        )
        if not verdict.ok:
            self._audit(
                "blocked", scan_scores=scan, gate_reasons=[verdict.reason],
                gate_detail=verdict.detail, **ev, **base,
            )
            return self._result("blocked", reason=verdict.reason, detail=verdict.detail)

        mode = anchor.resolution_mode.value if anchor is not None else ""
        coid = client_order_id_for(
            window_id=window_id, asset=asset, side=sig.side, edge_name=scan["edge"],
            price_cents=limit_cents, contracts=sizing.contracts,
            is_maker=bool(sig.is_maker), resolution_mode=mode,
        )
        claim = self.idempotency.claim(
            coid, window_id=window_id, asset=asset, side=sig.side,
            edge_name=scan["edge"], sig_hash=coid.rsplit("-", 1)[-1], now=ts,
        )
        if not claim.is_new:
            self._audit(
                "duplicate_suppressed", idempotency_key=coid, prior_status=claim.status,
                order_id=claim.order_id, scan_scores=scan, **base,
            )
            return self._result(
                "duplicate", idempotency_key=coid, prior_status=claim.status,
                order_id=claim.order_id,
            )
        order = WhaleSharkOrder(
            ticker=ticker, asset=asset, side=sig.side, contracts=sizing.contracts,
            limit_price_cents=limit_cents, post_only=bool(sig.is_maker),
            edge_name=scan["edge"], book_snapshot=book, client_order_id=coid,
        )
        return await self._submit(order, coid, window_id, sizing, scan, ev, base, ts)

    async def _submit(
        self, order: WhaleSharkOrder, coid: str, window_id: str, sizing: Any,
        scan: dict[str, Any], ev: dict[str, Any], base: dict[str, Any], ts: float,
    ) -> dict[str, Any]:
        rec = PositionRecord(
            client_order_id=coid, window_id=window_id, asset=order.asset, side=order.side,
            requested_qty=order.contracts, created_at=ts, updated_at=ts,
        )
        self.state_store.upsert(rec)
        sm = OrderStateMachine(rec)
        self._persist(sm, OrderState.SIGNAL_VALIDATED, ts=ts, reason="edge_signal")
        self._persist(sm, OrderState.RISK_APPROVED, ts=ts, reason="breakers_ok")
        # Durable BEFORE the network call: a crash from here on is an orphan, not a dup.
        self._persist(sm, OrderState.ORDER_SUBMITTED, ts=ts, reason="submitting")
        common = {"idempotency_key": coid, "scan_scores": scan, **ev, **base}
        try:
            result = await self.adapter.submit(order)
        except LiveExecutionBlocked as exc:
            self._persist(sm, OrderState.REJECTED, ts=ts, reason=f"live_blocked: {exc}")
            self.idempotency.resolve(coid, status=STATUS_FAILED, reason="live_blocked", now=ts)
            self._audit("rejected", gate_reasons=["live_blocked"], error=str(exc), **common)
            return self._result("rejected", reason="live_blocked", idempotency_key=coid)
        except Exception as exc:  # noqa: BLE001 - timeout/429/transport: outcome is UNKNOWN
            backoff = self.rate_limiter.record_failure(now=ts)
            if self.rate_limiter.tripped_open():
                self.breakers.halt("api failures exceeded consecutive cap")
            self._audit(
                "submit_error_unknown_outcome", gate_reasons=["api_rate_limit_backoff"],
                error=repr(exc), backoff_sec=backoff, **common,
            )
            return self._result(
                "submit_error", reason="unknown_outcome", idempotency_key=coid,
                backoff_sec=backoff,
            )
        self.rate_limiter.record_success()
        filled = int(result.get("filled_contracts") or 0)
        order_id = str(result.get("order_id") or result.get("reason") or "")
        is_paper = bool(result.get("is_paper", True))
        price = int(result.get("fill_price_cents") or order.limit_price_cents)
        if filled < 1:
            if is_paper:
                self._persist(sm, OrderState.REJECTED, ts=ts, reason="unfilled")
                self.idempotency.resolve(
                    coid, status=STATUS_FAILED, reason="unfilled", is_paper=True, now=ts)
                self._audit("rejected", gate_reasons=["unfilled"], **common)
                return self._result("rejected", reason="unfilled", idempotency_key=coid)
            # Live order acknowledged but resting: keep ORDER_SUBMITTED, recovery owns it.
            self.idempotency.resolve(
                coid, status=STATUS_SUBMITTED, order_id=order_id, is_paper=False,
                reason="resting", now=ts)
            self._audit("resting", order_id=order_id, **common)
            return self._result("resting", submitted=True, idempotency_key=coid, order_id=order_id)
        fee = int(result.get("fee_cents") or (
            0 if order.post_only else exact_taker_fee_cents(filled, price / 100.0)))
        if filled < order.contracts:
            self._persist(sm, OrderState.PARTIAL_FILL, ts=ts, reason="partial",
                          filled_qty=filled, avg_entry_cents=price, order_id=order_id)
        self._persist(sm, OrderState.FILLED, ts=ts, reason="filled", filled_qty=filled,
                      avg_entry_cents=price, fee_cents=fee, order_id=order_id)
        self._persist(sm, OrderState.POSITION_OPEN, ts=ts, reason="position_open")
        self.guards.open(venue=VENUE, asset=order.asset,
                         order_cost_usd=(filled * price + fee) / 100.0, now=int(ts))
        self.idempotency.resolve(
            coid, status=STATUS_SUBMITTED, order_id=order_id, filled_contracts=filled,
            fill_price_cents=price, is_paper=is_paper, now=ts)
        self._audit(
            "filled" if filled >= order.contracts else "partial_fill", order_id=order_id,
            fill_price_cents=price, filled_contracts=filled, fee_cents=fee, **common)
        return self._result(
            "submitted", submitted=True, idempotency_key=coid, order_id=order_id,
            filled_contracts=filled, fill_price_cents=price, result=result)

    # -- settlement -----------------------------------------------------------
    def settle_window(
        self, window_id: Any, winning_side: str, *, ticker: str | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Close every open position of ``window_id`` against the winning side.

        Computes PnL = payout - entry cost - fee, persists CLOSED, releases the
        guard slot (``guards.close`` - previously never called anywhere in the
        lane, which left the per-day position cap stuck after the first fill),
        feeds realized PnL to the drawdown kill-switch and settles the ledger.
        """
        ts = float(now if now is not None else time.time())
        side_won = str(winning_side).lower()
        closed: list[dict[str, Any]] = []
        for rec in self.state_store.non_terminal_in_window(window_id):
            if not rec.is_open_position:
                continue
            won = rec.side == side_won
            payout = rec.filled_qty * 100 if won else 0
            pnl = payout - rec.filled_qty * rec.avg_entry_cents - rec.fee_cents
            sm = OrderStateMachine(rec)
            if rec.state is OrderState.POSITION_OPEN:
                self._persist(sm, OrderState.EXIT_PENDING, ts=ts, reason="window_closed")
            self._persist(sm, OrderState.CLOSED, ts=ts, reason="won" if won else "lost",
                          exit_price_cents=100 if won else 0, pnl_cents=pnl)
            cost = (rec.filled_qty * rec.avg_entry_cents + rec.fee_cents) / 100.0
            self.guards.close(venue=VENUE, asset=rec.asset, order_cost_usd=cost)
            self.guards.record_pnl(pnl / 100.0, int(ts))
            self._audit("closed", idempotency_key=rec.client_order_id, won=won,
                        pnl_cents=pnl, filled_contracts=rec.filled_qty,
                        fill_price_cents=rec.avg_entry_cents, fee_cents=rec.fee_cents)
            closed.append({"client_order_id": rec.client_order_id, "won": won, "pnl_cents": pnl})
        if ticker:
            self.adapter.ledger.settle_open_fills(ticker, side_won)
        return closed

    # -- orphan / partial-fill recovery --------------------------------------
    async def recover_orphans(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """Resolve crash orphans against exchange truth. NEVER blindly resubmits.

        A PENDING claim older than the TTL has an UNKNOWN outcome. With an
        ``order_lookup`` (client_order_id -> exchange order dict or None) we ask the
        exchange: found -> mark SUBMITTED, not found -> FAILED (safe to re-decide
        under a new id). Without a lookup the claim is flagged and the lane HALTS
        rather than guessing.
        """
        ts = float(now if now is not None else time.time())
        out: list[dict[str, Any]] = []
        for row in self.idempotency.pending_older_than(self.orphan_ttl_sec, now=ts):
            coid = str(row["client_order_id"])
            if self.order_lookup is None:
                self.breakers.halt(f"orphan claim {coid} with no order_lookup")
                self._audit("orphan_unresolved", idempotency_key=coid,
                            gate_reasons=["orphan_requires_manual_review"])
                out.append({"client_order_id": coid, "resolution": "halted"})
                continue
            try:
                found = await self.order_lookup(coid)
            except Exception as exc:  # noqa: BLE001 - "could not check" != "does not exist"
                # Indeterminate: leave the claim PENDING (never retry blind) and re-scan later.
                self._audit("orphan_lookup_failed", idempotency_key=coid, error=repr(exc),
                            gate_reasons=["orphan_indeterminate"])
                out.append({"client_order_id": coid, "resolution": "indeterminate"})
                continue
            if found:
                self.idempotency.resolve(
                    coid, status=STATUS_SUBMITTED, order_id=str(found.get("order_id") or ""),
                    filled_contracts=_v2_filled(found),
                    is_paper=False, reason="orphan_found_on_exchange", now=ts)
                resolution = "submitted"
            else:
                self.idempotency.resolve(
                    coid, status=STATUS_FAILED, reason="orphan_not_on_exchange", now=ts)
                rec = self.state_store.resume(coid)
                if rec is not None and not rec.is_terminal:
                    self._persist(OrderStateMachine(rec), OrderState.REJECTED, ts=ts,
                                  reason="orphan_not_on_exchange")
                resolution = "failed"
            self._audit("orphan_recovered", idempotency_key=coid, resolution=resolution)
            out.append({"client_order_id": coid, "resolution": resolution})
        return out


__all__ = [
    "DEFAULT_ORPHAN_TTL_SEC",
    "DEFAULT_TAKER_SLIPPAGE_CENTS",
    "WhaleSharkOrderEngine",
]
