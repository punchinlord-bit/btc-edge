"""The Quartermaster supervisor — the execution state machine + position guard.

This is the core. It ties the per-wallet config, the book cache, the DeepSeek
validator, the rate limiter, and the Kalshi client into one decision flow:

    EVALUATING -> STALKING_DIP -> SUBMITTING_ENTRY -> (PARTIALLY_FILLED) ->
    ACTIVE_MANAGED -> BAILOUT_EXITING / PROFIT_EXITING -> SETTLED / CANCELED /
    REJECTED_SKIPPED

Every rule here is deterministic and fail-closed: a stale/empty book, a missing
opposite-side bid, a DeepSeek veto, or a rate-limit trip never produces a blind
order.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Optional

from btc_edge.quartermaster.ai_validator import DeepSeekValidator
from btc_edge.quartermaster.market import (
    book_stale,
    effective_ask,
    effective_bid,
    has_valid_quote,
)
from btc_edge.quartermaster.models import (
    AIValidationResult,
    Decision,
    DecisionKind,
    OrderRecord,
    PositionRecord,
    QuartermasterState,
    SignalEvent,
    WalletQuartermasterConfig,
)
from btc_edge.quartermaster.rate_limiter import RestWriteRateLimiter
from btc_edge.quartermaster.stores import (
    QuartermasterConfigStore,
    QuartermasterStateStore,
)

logger = logging.getLogger(__name__)

#: async (ticker) -> (book, updated_at_ms) | None
BookSource = Callable[[str], Awaitable[Optional[tuple[Any, int]]]]

DEFAULT_BOOK_STALENESS_MS = 3000
DEFAULT_POLL_INTERVAL_SEC = 0.25


def _now_ms() -> int:
    import time

    return int(time.time() * 1000)


class Quartermaster:
    """Per-wallet execution supervisor + position guard."""

    def __init__(
        self,
        *,
        config_store: QuartermasterConfigStore,
        state_store: QuartermasterStateStore,
        kalshi_client: Any,
        book_source: BookSource,
        ai_validator: Optional[DeepSeekValidator] = None,
        rate_limiter: Optional[RestWriteRateLimiter] = None,
        now_ms_fn: Callable[[], int] | None = None,
        poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
        book_staleness_ms: int = DEFAULT_BOOK_STALENESS_MS,
    ) -> None:
        self.config_store = config_store
        self.state_store = state_store
        self.kalshi = kalshi_client
        self.book_source = book_source
        self.ai_validator = ai_validator
        self.rate_limiter = rate_limiter or RestWriteRateLimiter()
        self.now_ms_fn = now_ms_fn or _now_ms
        self.poll_interval_sec = float(poll_interval_sec)
        self.book_staleness_ms = int(book_staleness_ms)

    def _now_ms(self) -> int:
        return int(self.now_ms_fn())

    def _client_order_id(self, wallet_id: str, signal_id: str, action: str) -> str:
        # Deterministic on (wallet, signal, action): a RETRY of the same leg is
        # idempotent at the exchange (no double-buy); a distinct action (entry vs
        # bailout sell) gets a distinct id.
        return f"qm:{wallet_id}:{signal_id}:{action}"

    def _decision(
        self, kind: DecisionKind, *, wallet_id: str, signal_id: str,
        state: QuartermasterState, reason: str = "", qty: int = 0,
        price_cents: int = 0, order_id: str = "", client_order_id: str = "",
    ) -> Decision:
        return Decision(
            kind=kind, wallet_id=wallet_id, signal_id=signal_id, state=state,
            reason=reason, qty=qty, price_cents=price_cents, order_id=order_id,
            client_order_id=client_order_id,
        )

    async def _resolve_book(self, ticker: str) -> tuple[Any, int] | None:
        """Fetch the book and return ``(book, updated_ms)`` or ``None`` if stale/absent."""
        try:
            snap = await self.book_source(ticker)
        except Exception as exc:  # noqa: BLE001 - a book failure must not raise
            logger.warning("quartermaster: book source failed for %s: %s", ticker, exc)
            return None
        if snap is None:
            return None
        book, updated_ms = snap
        now = self._now_ms()
        if book_stale(updated_ms, now, self.book_staleness_ms):
            logger.info("quartermaster: stale book for %s (age %sms)", ticker, now - updated_ms)
            return None
        return book, updated_ms

    # -- entry -----------------------------------------------------------------
    async def handle_signal(self, signal: SignalEvent, wallet_id: str) -> Decision:
        """Decide + execute for ONE signal on ONE wallet. Returns the decision."""
        cfg = self.config_store.get(wallet_id)

        # 1) Disabled -> bypass entirely (baseline flow, no Quartermaster).
        if not cfg.enabled:
            return self._decision(
                DecisionKind.BYPASSED, wallet_id=wallet_id, signal_id=signal.signal_id,
                state=QuartermasterState.EVALUATING, reason="quartermaster disabled",
            )

        # 2) Dedup: same signal already seen for this wallet -> idempotent.
        existing = self.state_store.get_position(wallet_id, signal.signal_id)
        if existing is not None:
            return self._decision(
                DecisionKind.BYPASSED, wallet_id=wallet_id, signal_id=signal.signal_id,
                state=existing.state, reason=f"already handled (state={existing.state.value})",
            )

        now = self._now_ms()

        # 3) Pre-flight gate.
        reject = self._preflight(signal, cfg, now)
        if reject is not None:
            self._persist_rejected(signal, wallet_id, reject)
            return reject

        # 4) Book.
        snap = await self._resolve_book(signal.ticker)
        if snap is None or not has_valid_quote(snap[0], signal.side):
            reject = self._decision(
                DecisionKind.PREFLIGHT_REJECTED, wallet_id=wallet_id,
                signal_id=signal.signal_id, state=QuartermasterState.REJECTED_SKIPPED,
                reason="stale/empty orderbook (no valid quote)",
            )
            self._persist_rejected(signal, wallet_id, reject)
            return reject
        ask = effective_ask(snap[0], signal.side)

        # 5) AI validity gate.
        if cfg.ai_validation_enabled:
            ai = await self._run_ai(signal, cfg, ask, snap[0])
            if not ai.valid:
                veto = self._decision(
                    DecisionKind.AI_VETOED, wallet_id=wallet_id,
                    signal_id=signal.signal_id, state=QuartermasterState.REJECTED_SKIPPED,
                    reason=f"AI veto: {ai.reason}",
                )
                self._persist_rejected(signal, wallet_id, veto)
                return veto

        # 6) Entry vs dip-stalk.
        ceiling = cfg.target_buy_ceiling_cents(signal.reference_price_cents)
        if ask <= ceiling:
            return await self._place_entry(signal, wallet_id, cfg, ask, now)
        if cfg.dip_stalking_enabled:
            return await self._stalk_dip(signal, wallet_id, cfg, ask, now)
        reject = self._decision(
            DecisionKind.PREFLIGHT_REJECTED, wallet_id=wallet_id,
            signal_id=signal.signal_id, state=QuartermasterState.REJECTED_SKIPPED,
            reason=f"ask {ask}c above ceiling {ceiling}c and dip-stalking off",
        )
        self._persist_rejected(signal, wallet_id, reject)
        return reject

    def _preflight(
        self, signal: SignalEvent, cfg: WalletQuartermasterConfig, now_ms: int
    ) -> Decision | None:
        """Deterministic pre-flight gate. Returns a rejection Decision or ``None``."""
        # Expiry / near-settlement.
        if signal.contract_expires_at_ms > 0 and signal.seconds_to_expiry(now_ms) < cfg.min_seconds_to_expiry_to_enter:
            return self._decision(
                DecisionKind.PREFLIGHT_REJECTED, wallet_id=cfg.wallet_id,
                signal_id=signal.signal_id, state=QuartermasterState.REJECTED_SKIPPED,
                reason=(
                    f"too close to expiry "
                    f"({signal.seconds_to_expiry(now_ms)}s < {cfg.min_seconds_to_expiry_to_enter}s)"
                ),
            )
        # Contract limit.
        if cfg.max_contracts_per_signal <= 0:
            return self._decision(
                DecisionKind.PREFLIGHT_REJECTED, wallet_id=cfg.wallet_id,
                signal_id=signal.signal_id, state=QuartermasterState.REJECTED_SKIPPED,
                reason="max_contracts_per_signal is zero",
            )
        return None

    async def _run_ai(
        self, signal: SignalEvent, cfg: WalletQuartermasterConfig,
        ask_cents: int, book: Any,
    ) -> AIValidationResult:
        if self.ai_validator is None:
            return AIValidationResult(valid=True, reason="AI not configured", source="disabled")
        bid = effective_bid(book, signal.side)
        context = {
            "signal_id": signal.signal_id,
            "ticker": signal.ticker,
            "side": signal.side,
            "reference_price_cents": signal.reference_price_cents,
            "current_ask_cents": ask_cents,
            "current_bid_cents": bid,
            "seconds_since_signal": signal.seconds_since_signal(self._now_ms()),
            "seconds_to_expiry": signal.seconds_to_expiry(self._now_ms()),
            "underlying_symbol": signal.underlying_symbol,
            "spot_price": None,
            "strike_price": signal.strike_price,
            "raw_note": signal.raw_note,
        }
        result = await self.ai_validator.validate(context)
        # Honor fail-open on transient timeout/error; veto on a hard ``valid=False``.
        if result.source.startswith("fallback_") and not cfg.ai_fail_open:
            return AIValidationResult(
                valid=False, confidence=0.0, reason=f"AI unavailable and fail-closed: {result.reason}",
                source=result.source,
            )
        return result

    def _persist_rejected(self, signal: SignalEvent, wallet_id: str, d: Decision) -> None:
        self.state_store.upsert_position(
            PositionRecord(
                signal_id=signal.signal_id, wallet_id=wallet_id,
                ticker=signal.ticker, side=signal.side, state=d.state,
                requested_qty=0, filled_qty=0, last_updated_ms=self._now_ms(),
            )
        )

    async def _place_entry(
        self, signal: SignalEvent, wallet_id: str, cfg: WalletQuartermasterConfig,
        ask_cents: int, now_ms: int,
    ) -> Decision:
        if not self.rate_limiter.allow_write(wallet_id):
            return self._decision(
                DecisionKind.PREFLIGHT_REJECTED, wallet_id=wallet_id,
                signal_id=signal.signal_id, state=QuartermasterState.REJECTED_SKIPPED,
                reason="rate limited",
            )

        qty = cfg.max_contracts_per_signal
        cid = self._client_order_id(wallet_id, signal.signal_id, "entry")
        try:
            resp = await self.kalshi.place_order(
                ticker=signal.ticker, side=signal.side, action="buy",
                count=qty, price=ask_cents / 100.0, order_type="limit",
                post_only=False, client_order_id=cid,
            )
        except Exception as exc:  # noqa: BLE001
            reject = self._decision(
                DecisionKind.PREFLIGHT_REJECTED, wallet_id=wallet_id,
                signal_id=signal.signal_id, state=QuartermasterState.REJECTED_SKIPPED,
                reason=f"place order failed: {exc}",
            )
            self._persist_rejected(signal, wallet_id, reject)
            return reject

        order_id = _resp_order_id(resp)
        filled = _resp_filled(resp)
        status = _resp_status(resp)

        self.state_store.record_order(
            OrderRecord(
                order_id=order_id, client_order_id=cid, signal_id=signal.signal_id,
                wallet_id=wallet_id, ticker=signal.ticker, side=signal.side,
                action="buy", requested_qty=qty, filled_qty=filled,
                price_cents=ask_cents, status=status, created_at_ms=now_ms,
            )
        )

        if filled >= qty:
            state, kind = QuartermasterState.ACTIVE_MANAGED, DecisionKind.FILLED
        elif filled > 0:
            state, kind = QuartermasterState.PARTIALLY_FILLED, DecisionKind.PARTIAL_FILL
        else:
            state, kind = QuartermasterState.SUBMITTING_ENTRY, DecisionKind.ENTRY_PLACED

        self.state_store.upsert_position(
            PositionRecord(
                signal_id=signal.signal_id, wallet_id=wallet_id,
                ticker=signal.ticker, side=signal.side, state=state,
                requested_qty=qty, filled_qty=filled, avg_entry_cents=ask_cents,
                entry_client_order_id=cid, entry_order_id=order_id,
                filled_at_ms=now_ms if filled > 0 else 0, last_updated_ms=now_ms,
            )
        )
        return self._decision(
            kind, wallet_id=wallet_id, signal_id=signal.signal_id, state=state,
            qty=filled, price_cents=ask_cents, order_id=order_id, client_order_id=cid,
        )

    async def _stalk_dip(
        self, signal: SignalEvent, wallet_id: str, cfg: WalletQuartermasterConfig,
        ask_cents: int, now_ms: int,
    ) -> Decision:
        """Wait for the ask to dip to ``target``, aborting on adverse invalidation/timeout."""
        target = cfg.target_buy_price_cents(ask_cents)
        start_ms = now_ms
        self.state_store.upsert_position(
            PositionRecord(
                signal_id=signal.signal_id, wallet_id=wallet_id,
                ticker=signal.ticker, side=signal.side,
                state=QuartermasterState.STALKING_DIP, requested_qty=0, filled_qty=0,
                last_updated_ms=now_ms,
            )
        )

        while True:
            await asyncio.sleep(self.poll_interval_sec)
            cur = self._now_ms()
            snap = await self._resolve_book(signal.ticker)
            if snap is None or not has_valid_quote(snap[0], signal.side):
                if cur - start_ms >= int(cfg.stalk_timeout_sec * 1000):
                    break
                continue  # stale book -> never blind-decide, keep waiting

            cur_ask = effective_ask(snap[0], signal.side)
            cur_bid = effective_bid(snap[0], signal.side)

            # Adverse invalidation #1: ask spiked past the ceiling (don't chase).
            if cur_ask >= cfg.invalidation_price_cents:
                return self._finish_stalk(
                    signal, wallet_id, DecisionKind.INVALIDATION_ABORT,
                    reason=f"ask {cur_ask}c >= invalidation {cfg.invalidation_price_cents}c",
                )
            # Adverse invalidation #2: bid collapsed (falling knife / thesis break).
            if 0 < cur_bid <= cfg.bailout_bid_cents:
                return self._finish_stalk(
                    signal, wallet_id, DecisionKind.INVALIDATION_ABORT,
                    reason=f"bid collapsed to {cur_bid}c <= floor {cfg.bailout_bid_cents}c",
                )
            # Dip reached -> enter.
            if cur_ask <= target:
                return await self._place_entry(signal, wallet_id, cfg, cur_ask, cur)
            # Near-expiry -> abort.
            if signal.contract_expires_at_ms > 0 and signal.seconds_to_expiry(cur) < cfg.min_seconds_to_expiry_to_enter:
                return self._finish_stalk(
                    signal, wallet_id, DecisionKind.STALK_TIMEOUT,
                    reason="too close to expiry while stalking",
                )

        return self._finish_stalk(
            signal, wallet_id, DecisionKind.STALK_TIMEOUT,
            reason=f"stalk window elapsed ({cfg.stalk_timeout_sec}s)",
        )

    def _finish_stalk(self, signal: SignalEvent, wallet_id: str, kind: DecisionKind, reason: str) -> Decision:
        d = self._decision(
            kind, wallet_id=wallet_id, signal_id=signal.signal_id,
            state=QuartermasterState.REJECTED_SKIPPED, reason=reason,
        )
        self._persist_rejected(signal, wallet_id, d)
        return d

    # -- post-fill supervision -------------------------------------------------
    async def supervise_positions(self, wallet_id: str) -> list[Decision]:
        """Run the bailout + profit-lock supervisor over a wallet's open positions."""
        cfg = self.config_store.get(wallet_id)
        if not cfg.enabled:
            return []
        out: list[Decision] = []
        for pos in self.state_store.list_open_positions(wallet_id):
            d = await self._supervise_one(pos, cfg)
            if d is not None:
                out.append(d)
        return out

    async def _supervise_one(
        self, pos: PositionRecord, cfg: WalletQuartermasterConfig
    ) -> Decision | None:
        if pos.filled_qty <= 0 or pos.state in (QuartermasterState.SETTLED, QuartermasterState.CANCELED):
            return None
        if not (cfg.dead_money_bailout_enabled or cfg.early_profit_lock_enabled):
            return None

        now = self._now_ms()
        # Grace period: ignore noise right after the fill.
        if pos.filled_at_ms > 0 and (now - pos.filled_at_ms) < int(cfg.bailout_min_hold_sec * 1000):
            return None

        snap = await self._resolve_book(pos.ticker)
        if snap is None or not has_valid_quote(snap[0], pos.side):
            return None  # stale book -> never blind-exit
        bid = effective_bid(snap[0], pos.side)
        if bid <= 0:
            return None

        # Exit orders have priority over non-urgent stalking actions.
        if cfg.dead_money_bailout_enabled and bid <= cfg.bailout_bid_cents:
            return await self._exit_position(
                pos, cfg, bid, DecisionKind.BAILOUT_EXIT,
                QuartermasterState.BAILOUT_EXITING, f"dead-money bailout (bid {bid}c <= {cfg.bailout_bid_cents}c)",
            )
        if cfg.early_profit_lock_enabled and bid >= cfg.early_take_profit_cents:
            return await self._exit_position(
                pos, cfg, bid, DecisionKind.PROFIT_EXIT,
                QuartermasterState.PROFIT_EXITING, f"early profit lock (bid {bid}c >= {cfg.early_take_profit_cents}c)",
            )
        return None

    async def _exit_position(
        self, pos: PositionRecord, cfg: WalletQuartermasterConfig,
        bid_cents: int, kind: DecisionKind, exit_state: QuartermasterState, reason: str,
    ) -> Decision:
        if not self.rate_limiter.allow_write(pos.wallet_id):
            return self._decision(
                kind, wallet_id=pos.wallet_id, signal_id=pos.signal_id,
                state=pos.state, reason="rate limited on exit",
            )
        # Cancel any resting entry remainder BEFORE selling the held qty, so a
        # partial-fill position can never re-fill the unfilled leg after exit.
        if pos.requested_qty > pos.filled_qty and pos.entry_order_id:
            try:
                await self.kalshi.cancel_order(pos.entry_order_id, pos.ticker)
            except Exception as exc:  # noqa: BLE001 - best-effort cancel
                logger.warning("quartermaster: cancel entry remainder failed: %s", exc)

        cid = self._client_order_id(pos.wallet_id, pos.signal_id, "exit")
        qty = pos.filled_qty
        try:
            resp = await self.kalshi.place_order(
                ticker=pos.ticker, side=pos.side, action="sell",
                count=qty, price=bid_cents / 100.0, order_type="limit",
                post_only=False, client_order_id=cid,
            )
        except Exception as exc:  # noqa: BLE001
            return self._decision(
                kind, wallet_id=pos.wallet_id, signal_id=pos.signal_id,
                state=pos.state, reason=f"exit failed: {exc}",
            )

        order_id = _resp_order_id(resp)
        sold = _resp_filled(resp)
        self.state_store.record_order(
            OrderRecord(
                order_id=order_id, client_order_id=cid, signal_id=pos.signal_id,
                wallet_id=pos.wallet_id, ticker=pos.ticker, side=pos.side,
                action="sell", requested_qty=qty, filled_qty=sold,
                price_cents=bid_cents, status=_resp_status(resp),
                created_at_ms=self._now_ms(),
            )
        )

        remaining = max(0, pos.filled_qty - sold)
        pos.filled_qty = remaining
        pos.state = QuartermasterState.SETTLED if remaining <= 0 else exit_state
        pos.last_updated_ms = self._now_ms()
        self.state_store.upsert_position(pos)
        return self._decision(
            kind, wallet_id=pos.wallet_id, signal_id=pos.signal_id, state=pos.state,
            reason=reason, qty=sold, price_cents=bid_cents, order_id=order_id,
            client_order_id=cid,
        )


def _resp_order(resp: Any) -> dict[str, Any]:
    if isinstance(resp, dict):
        o = resp.get("order")
        if isinstance(o, dict):
            return o
        orders = resp.get("orders")
        if isinstance(orders, list) and orders and isinstance(orders[0], dict):
            return orders[0]
        return resp
    return {}


def _resp_order_id(resp: Any) -> str:
    return str(_resp_order(resp).get("order_id") or "")


def _resp_filled(resp: Any) -> int:
    o = _resp_order(resp)
    try:
        return int(
            o.get("filled_count")
            or o.get("yes_fill_count")
            or o.get("no_fill_count")
            or 0
        )
    except (TypeError, ValueError):
        return 0


def _resp_status(resp: Any) -> str:
    return str(_resp_order(resp).get("status") or "")


__all__ = [
    "DEFAULT_BOOK_STALENESS_MS",
    "DEFAULT_POLL_INTERVAL_SEC",
    "BookSource",
    "Quartermaster",
]




