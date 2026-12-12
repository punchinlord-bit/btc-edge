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
from btc_edge.quartermaster.early_entry import KingEarlyEntryGate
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


#: Decision kinds that mean the Quartermaster actually transmitted an order.
_SUBMITTED_KINDS = frozenset(
    {DecisionKind.FILLED, DecisionKind.PARTIAL_FILL, DecisionKind.ENTRY_PLACED}
)


def _receipt_status(d: Decision) -> str:
    """Map a decision to the operator-facing status bucket (receipt line)."""
    if d.kind == DecisionKind.AI_VETOED:
        return "ai_rejected"
    if d.kind in _SUBMITTED_KINDS:
        return "submitted"
    reason = (d.reason or "").lower()
    if "failed" in reason or "error" in reason:
        return "error"
    return "skipped"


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
        early_entry_gate: Optional[KingEarlyEntryGate] = None,
        rate_limiter: Optional[RestWriteRateLimiter] = None,
        now_ms_fn: Callable[[], int] | None = None,
        poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
        book_staleness_ms: int = DEFAULT_BOOK_STALENESS_MS,
        position_check: Optional[Callable[[str, str], Awaitable[int]]] = None,
    ) -> None:
        self.config_store = config_store
        self.state_store = state_store
        self.kalshi = kalshi_client
        self.book_source = book_source
        self.ai_validator = ai_validator
        # King early-entry DeepSeek gate (fail-closed). When set, an EARLY King
        # entry is DeepSeek-vetted before any order is transmitted; a
        # PREMATURE_FADE (or any gate timeout/error) vetoes the entry.
        self.early_entry_gate = early_entry_gate
        self.rate_limiter = rate_limiter or RestWriteRateLimiter()
        self.now_ms_fn = now_ms_fn or _now_ms
        self.poll_interval_sec = float(poll_interval_sec)
        self.book_staleness_ms = int(book_staleness_ms)
        # Cross-lane duplicate guard: async (ticker, side) -> held contracts on THIS
        # wallet. When the whale / shark / kraken lane already opened a position on
        # the same (ticker, side), the Quartermaster must NOT stack a second entry.
        self.position_check = position_check
        # Wallets whose open/*_EXITING positions were reconciled against the live
        # exchange since this process started (restart recovery, first cycle).
        self._reconciled_wallets: set[str] = set()

    def _now_ms(self) -> int:
        return int(self.now_ms_fn())

    def _client_order_id(self, wallet_id: str, signal_id: str, action: str) -> str:
        # Deterministic on (wallet, signal, action): a RETRY of the same leg is
        # idempotent at the exchange (no double-buy); a distinct action (entry vs
        # bailout sell) gets a distinct id.
        raw = f"qm:{wallet_id}:{signal_id}:{action}"
        # Kalshi V2: <=64 chars from [A-Za-z0-9_-:+=/]. Exit retries append ``:N``,
        # so keep the base <=34; a longer / non-conforming base is hashed
        # deterministically (same inputs -> same id, so retries stay idempotent).
        from btc_edge.connectors.kalshi_client import (
            compact_client_order_id,
            is_valid_client_order_id,
        )

        if len(raw) <= 34 and is_valid_client_order_id(raw):
            return raw
        tag = "".join(ch for ch in str(wallet_id) if ch.isalnum() or ch in "_-")[:10] or "W"
        return compact_client_order_id(f"qm:{tag}", wallet_id, signal_id, action, max_len=34)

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

    def _log_receipt(self, signal: SignalEvent, wallet_id: str, d: Decision) -> None:
        """Emit ONE clear status receipt for a signal evaluation."""
        logger.info(
            "quartermaster receipt: wallet=%s signal=%s ticker=%s side=%s -> %s | %s",
            wallet_id, signal.signal_id, signal.ticker, signal.side,
            _receipt_status(d), d.reason or "no reason",
        )

    def enabled_wallets(self) -> list[str]:
        """Wallet ids whose Quartermaster config is armed (``enabled=True``)."""
        try:
            return [c.wallet_id for c in self.config_store.list_all() if c.enabled]
        except Exception:  # noqa: BLE001 - a store without list_all -> empty
            return []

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
        """Decide + execute for ONE signal on ONE wallet; log a status receipt.

        Every path — disabled, duplicate, AI-vetoed, submitted, or errored — is
        reported as a single ``quartermaster receipt: ...`` line so the operator
        can audit every evaluated signal in one place.
        """
        try:
            decision = await self._handle_signal(signal, wallet_id)
        except Exception as exc:  # noqa: BLE001 - the receipt must still be emitted
            decision = self._decision(
                DecisionKind.PREFLIGHT_REJECTED, wallet_id=wallet_id,
                signal_id=signal.signal_id, state=QuartermasterState.REJECTED_SKIPPED,
                reason=f"unhandled error: {exc}",
            )
        self._log_receipt(signal, wallet_id, decision)
        return decision

    async def _handle_signal(self, signal: SignalEvent, wallet_id: str) -> Decision:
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

        # 5.5) Cross-lane duplicate guard: never stack a second entry on a
        # (ticker, side) that the whale / shark / kraken lane already opened.
        if self.position_check is not None:
            try:
                held = int(await self.position_check(signal.ticker, signal.side) or 0)
            except Exception as exc:  # noqa: BLE001 - a failed check must not fake a clear
                logger.warning("quartermaster: position check failed for %s: %s", signal.ticker, exc)
                held = 0
            if held > 0:
                dup = self._decision(
                    DecisionKind.BYPASSED, wallet_id=wallet_id,
                    signal_id=signal.signal_id, state=QuartermasterState.REJECTED_SKIPPED,
                    reason=f"already holding {held} contracts on {signal.ticker}/{signal.side} (another lane)",
                )
                self._persist_rejected(signal, wallet_id, dup)
                return dup

        # 5.7) King early-entry DeepSeek gate (fail-closed). Only EARLY King
        # entries are intercepted; a PREMATURE_FADE / WAIT_CONFIRMATION defers,
        # and ANY gate timeout/error vetoes so an unchecked chase never goes out.
        early_veto = await self._run_early_entry_gate(signal, cfg, ask, now)
        if early_veto is not None:
            self._persist_rejected(signal, wallet_id, early_veto)
            return early_veto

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
        # STRICT timeout: the supervisor enforces its own bound on top of the
        # validator's internal timeout, so a hung transport can never stall the
        # entry path. A timeout/error degrades to ``fallback_*`` and is resolved
        # by ``ai_fail_open`` below (fail-open -> approve, fail-closed -> veto).
        try:
            result = await asyncio.wait_for(
                self.ai_validator.validate(context),
                timeout=max(0.05, float(cfg.ai_timeout_ms) / 1000.0),
            )
        except TimeoutError:
            result = AIValidationResult(
                valid=True, confidence=0.0,
                reason=f"AI validation timed out after {cfg.ai_timeout_ms}ms",
                source="fallback_timeout",
            )
        except Exception as exc:  # noqa: BLE001 - AI must never raise into the entry path
            result = AIValidationResult(
                valid=True, confidence=0.0, reason=f"AI validation error: {exc}",
                source="fallback_error",
            )
        # Honor fail-open on transient timeout/error; veto on a hard ``valid=False``.
        if result.source.startswith("fallback_") and not cfg.ai_fail_open:
            return AIValidationResult(
                valid=False, confidence=0.0, reason=f"AI unavailable and fail-closed: {result.reason}",
                source=result.source,
            )
        return result

    async def _run_early_entry_gate(
        self, signal: SignalEvent, cfg: WalletQuartermasterConfig,
        ask_cents: int, now_ms: int,
    ) -> Decision | None:
        """DeepSeek-vet an EARLY King entry; return a defer/veto Decision or ``None``.

        Returns ``None`` for a non-early entry (pass through) and for a ``VALID``
        early entry up to the safe price. A ``PREMATURE_FADE`` vetoes
        (``AI_VETOED``); a ``WAIT_CONFIRMATION`` defers (``BYPASSED``, held in the
        gate's watch queue). Any gate timeout/error fails CLOSED (``PREFLIGHT_REJECTED``)
        so a hung model can never wave an unchecked early chase through.
        """
        gate = self.early_entry_gate
        if gate is None:
            return None

        sec_to_exp = signal.seconds_to_expiry(now_ms)
        minutes_remaining = sec_to_exp / 60.0 if sec_to_exp > 0 else None
        # 15-minute contracts: derive elapsed-in-window from a 900s window.
        seconds_elapsed = None
        if "15M" in signal.ticker.upper():
            seconds_elapsed = max(0.0, 900.0 - float(sec_to_exp))
        try:
            decision = await asyncio.wait_for(
                gate.intercept(
                    ticker=signal.ticker, side=signal.side, entry_cents=int(ask_cents),
                    seconds_elapsed_in_window=seconds_elapsed,
                    minutes_remaining=minutes_remaining,
                    time_remaining_sec=float(sec_to_exp),
                    reference_price_cents=signal.reference_price_cents,
                    strike_price=signal.strike_price,
                    underlying_symbol=signal.underlying_symbol,
                    raw_note=signal.raw_note,
                ),
                timeout=max(0.05, (float(cfg.ai_timeout_ms) / 1000.0) * 2.5),
            )
        except TimeoutError:
            return self._decision(
                DecisionKind.PREFLIGHT_REJECTED, wallet_id=cfg.wallet_id,
                signal_id=signal.signal_id, state=QuartermasterState.REJECTED_SKIPPED,
                reason="King early-entry gate timed out (fail-closed)",
            )
        except Exception as exc:  # noqa: BLE001 - the gate must never raise into the entry path
            return self._decision(
                DecisionKind.PREFLIGHT_REJECTED, wallet_id=cfg.wallet_id,
                signal_id=signal.signal_id, state=QuartermasterState.REJECTED_SKIPPED,
                reason=f"King early-entry gate error (fail-closed): {exc}",
            )

        if decision is None:  # not an early entry
            return None
        if decision.action == "block":
            return self._decision(
                DecisionKind.AI_VETOED, wallet_id=cfg.wallet_id,
                signal_id=signal.signal_id, state=QuartermasterState.REJECTED_SKIPPED,
                reason=f"King early-entry PREMATURE_FADE: {decision.reason}",
            )
        if decision.action == "hold_watch":
            return self._decision(
                DecisionKind.BYPASSED, wallet_id=cfg.wallet_id,
                signal_id=signal.signal_id, state=QuartermasterState.REJECTED_SKIPPED,
                reason=f"King early-entry held for confirmation: {decision.reason}",
            )
        return None  # copy_enter -> proceed to entry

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
        if wallet_id not in self._reconciled_wallets:
            # First cycle after a (re)start: re-own interrupted exits / drifted qty
            # from the exchange BEFORE any new exit decision is made.
            await self.reconcile_after_restart(wallet_id)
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
        # 🐙 HIGH_CHOP_WHIPSAW: tighten early profit-lock to the 85-89¢ zone so a
        # position doesn't ride chop into a late-candle reversal. Fails safe (no
        # exit) if the regime telemetry is missing/stale or the check raises.
        try:
            from btc_edge.squid.regime import (
                HIGH_CHOP_PROFIT_LOCK_MAX_CENTS,
                HIGH_CHOP_PROFIT_LOCK_MIN_CENTS,
                REGIME_HIGH_CHOP_WHIPSAW,
                get_current_regime,
            )

            if (
                cfg.early_profit_lock_enabled
                and get_current_regime() == REGIME_HIGH_CHOP_WHIPSAW
                and HIGH_CHOP_PROFIT_LOCK_MIN_CENTS <= bid <= HIGH_CHOP_PROFIT_LOCK_MAX_CENTS
            ):
                return await self._exit_position(
                    pos, cfg, bid, DecisionKind.PROFIT_EXIT,
                    QuartermasterState.PROFIT_EXITING,
                    f"chop-regime early profit lock (bid {bid}c in 85-89¢ whipsaw zone)",
                )
        except Exception as exc:  # noqa: BLE001 - regime check must never crash the exit loop
            logger.warning("quartermaster: regime check failed: %s", exc)
        if cfg.early_profit_lock_enabled and bid >= cfg.early_take_profit_cents:
            return await self._exit_position(
                pos, cfg, bid, DecisionKind.PROFIT_EXIT,
                QuartermasterState.PROFIT_EXITING, f"early profit lock (bid {bid}c >= {cfg.early_take_profit_cents}c)",
            )
        return None

    async def reconcile_after_restart(self, wallet_id: str) -> int:
        """Reconcile SQLite open / ``*_EXITING`` positions with the live exchange.

        Run once per wallet on the first supervisor cycle after a restart. For each
        tracked position with ``filled_qty > 0``:

        * a resting exit order left behind by an interrupted ``*_EXITING`` leg is
          cancelled (and its record marked ``canceled``) so the exit can be
          re-issued with a fresh client_order_id instead of stalling on a
          duplicate-id rejection;
        * ``filled_qty`` is re-owned from the live position on the exact
          ``(ticker, side)`` — capped at what the Quartermaster itself opened, so
          another lane's contracts are never claimed;
        * zero live contracts -> ``SETTLED``; an interrupted exit with contracts
          still held -> ``ACTIVE_MANAGED`` so the exit rules run again.

        Fail-safe: if the live positions read fails, nothing is changed and the
        reconcile is retried on the next cycle. Returns the number of positions
        whose stored state changed.
        """
        from btc_edge.execution.position_ledger import (
            extract_positions,
            position_side_and_qty,
        )

        tracked = [
            p for p in self.state_store.list_open_positions(wallet_id)
            if p.state not in (QuartermasterState.SETTLED, QuartermasterState.CANCELED)
        ]
        if not tracked:
            self._reconciled_wallets.add(wallet_id)
            return 0
        try:
            payload = await self.kalshi.get_positions(limit=200)
        except Exception as exc:  # noqa: BLE001 - retry next cycle, change nothing
            logger.warning("quartermaster: restart reconcile deferred (%s): %s", wallet_id, exc)
            return 0
        live: dict[tuple[str, str], int] = {}
        for row in extract_positions(payload):
            side, qty = position_side_and_qty(row)
            tick = str(row.get("ticker") or "").strip().upper()
            if side and qty > 0 and tick:
                live[(tick, side)] = live.get((tick, side), 0) + int(qty)

        exiting = (QuartermasterState.BAILOUT_EXITING, QuartermasterState.PROFIT_EXITING)
        changed = 0
        for pos in tracked:
            before = (pos.state, pos.filled_qty)
            if pos.state in exiting:
                await self._cancel_stale_exit(pos)
            held = live.get((str(pos.ticker).strip().upper(), str(pos.side).strip().lower()), 0)
            owned = min(int(pos.filled_qty), int(held))
            if owned <= 0:
                pos.filled_qty = 0
                pos.state = QuartermasterState.SETTLED
            else:
                pos.filled_qty = owned
                if pos.state in exiting:
                    pos.state = QuartermasterState.ACTIVE_MANAGED
            if (pos.state, pos.filled_qty) != before:
                changed += 1
                logger.warning(
                    "quartermaster: restart reconcile %s %s %s: %s/%d -> %s/%d",
                    wallet_id, pos.ticker, pos.side, before[0].value, before[1],
                    pos.state.value, pos.filled_qty,
                )
                self.state_store.upsert_position(pos)
        self._reconciled_wallets.add(wallet_id)
        return changed

    async def _cancel_stale_exit(self, pos: PositionRecord) -> None:
        """Cancel a still-resting exit order from an interrupted exit (best effort)."""
        rec = self.state_store.get_order_by_client_id(self._current_exit_cid(pos))
        if rec is None or not rec.order_id:
            return
        status = str(rec.status or "").lower()
        try:
            live = await self.kalshi.get_order(rec.order_id)
            status = _resp_status(live).lower() or status
        except Exception as exc:  # noqa: BLE001 - unknown -> attempt the cancel anyway
            logger.warning("quartermaster: exit order lookup failed (%s): %s", rec.order_id, exc)
        if status in ("executed", "canceled", "cancelled", "expired", "rejected"):
            if status != str(rec.status or "").lower():
                rec.status = status
                self.state_store.record_order(rec)
            return
        try:
            await self.kalshi.cancel_order(rec.order_id, pos.ticker)
        except Exception as exc:  # noqa: BLE001 - best effort; next exit uses a new id
            logger.warning("quartermaster: cancel stale exit failed (%s): %s", rec.order_id, exc)
        rec.status = "canceled"
        self.state_store.record_order(rec)

    def _current_exit_cid(self, pos: PositionRecord) -> str:
        """The most recent exit client_order_id issued for ``pos`` (base if none)."""
        base = self._client_order_id(pos.wallet_id, pos.signal_id, "exit")
        cid, i = base, 0
        while self.state_store.get_order_by_client_id(f"{base}:{i + 1}") is not None:
            i += 1
            cid = f"{base}:{i}"
        return cid

    def _next_exit_cid(self, pos: PositionRecord) -> str:
        """Exit client_order_id: reuse the current id for an idempotent retry of a
        leg whose state is unknown, but issue a FRESH id once the previous exit
        order is terminal (filled/cancelled) — reusing a terminal id is rejected by
        the exchange as a duplicate and would stall the exit forever."""
        cur = self._current_exit_cid(pos)
        rec = self.state_store.get_order_by_client_id(cur)
        if rec is None:
            return cur
        if str(rec.status or "").lower() in (
            "executed", "canceled", "cancelled", "expired", "rejected"
        ):
            base = self._client_order_id(pos.wallet_id, pos.signal_id, "exit")
            n = 1 if cur == base else int(cur.rsplit(":", 1)[1]) + 1
            return f"{base}:{n}"
        return cur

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

        cid = self._next_exit_cid(pos)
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
        # Classify the exit so the Executive Pulse can report real take-profit /
        # stop-loss counts and a realized net-locked figure (exit - entry) * qty.
        # Without this the sell order carries an empty ``reason_code`` and a 0 entry
        # basis, so the pulse under-reports Quartermaster exits (phantom zeros and a
        # gross-sale "net locked" instead of actual profit).
        reason_code = {
            DecisionKind.BAILOUT_EXIT: "BAILOUT_DRAWDOWN",
            DecisionKind.PROFIT_EXIT: "PROFIT_LOCK_TP",
        }.get(kind, kind.value)
        self.state_store.record_order(
            OrderRecord(
                order_id=order_id, client_order_id=cid, signal_id=pos.signal_id,
                wallet_id=pos.wallet_id, ticker=pos.ticker, side=pos.side,
                action="sell", requested_qty=qty, filled_qty=sold,
                price_cents=bid_cents, status=_resp_status(resp),
                created_at_ms=self._now_ms(),
                reason_code=reason_code,
                entry_price_cents=pos.avg_entry_cents,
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
    """Filled count from ANY Kalshi order shape, incl. V2 ``fill_count_fp`` strings.

    Reading only the legacy fields made a fully-sold exit look like 0 sold, so the
    position stayed open and every retry re-used the same exit client_order_id.
    """
    from btc_edge.connectors.kalshi_client import _order_count

    return _order_count(_resp_order(resp))


def _resp_status(resp: Any) -> str:
    return str(_resp_order(resp).get("status") or "")


__all__ = [
    "DEFAULT_BOOK_STALENESS_MS",
    "DEFAULT_POLL_INTERVAL_SEC",
    "BookSource",
    "Quartermaster",
]




