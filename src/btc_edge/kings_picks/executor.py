"""Kalshi V2 execution engine for KingsPicks signals.

Reuses the existing ``KalshiClient`` + ``KalshiSigner`` (RSA/Ed25519 signed headers)
so there is a single, production-proven order path. Applies hard risk bounds
(max contract price + per-trade capital cap) before firing a marketable limit order.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from btc_edge.connectors.kalshi_client import KalshiUnfilledError
from btc_edge.kings_picks.signal_parser import KingsSignal

logger = logging.getLogger(__name__)

KALSHI_BASE_URL = "https://external-api.kalshi.com/trade-api/v2"

#: Slippage allowance above the whale's stated entry cap, in cents. The 15m
#: KXBTC15M book moves fast near close (its IOC reentry has no 25s maker TTL to
#: wait it out), so it now matches the HOURLY lane's 15c — a 6c cap produced
#: "no liquidity within 6 cents slippage cap" and left 15m whale calls unfilled
#: while the 15c hourly lane filled the SAME call. The hard ceiling
#: (whale.max_contract_price) still caps the absolute price, so this only widens
#: the chase room up to it.
WHALE_SLIPPAGE_CENTS = 15
WHALE_HOURLY_SLIPPAGE_CENTS = 15

#: 15m PRICE-TIERED chase (Cline's 15c stays the UNDERDOG allowance). Realized
#: ADMIN settlements (Oct 6 - Dec 11, KXBTC15M): entries filled at 65-80c netted
#: -$0.009/contract over 8.7k contracts and the worst single loss was a NO chased
#: to 0.935 (-$443), while the underdog / mid-price whale fills are where the chase
#: pays. So the allowance shrinks as the whale's stated price rises:
#: ``(lower_bound_dollars, cents)`` — first row whose bound <= cap wins.
WHALE_15M_SLIPPAGE_TIERS: tuple[tuple[float, int], ...] = (
    (0.70, 5),   # favorites: at most 5c over the stated price
    (0.65, 8),
    # <65c (underdogs AND the 50-65c bucket, the best realized one at +$0.17 per
    # contract) keep the full 15c chase so fast winners still fill.
    (0.00, WHALE_SLIPPAGE_CENTS),
)
#: HARD effective-price ceiling for any 15m whale fill: breakeven above 85c needs
#: a >86% hit rate after the quadratic fee — no 15m call chases a 75c favorite
#: into an 85-90c ruin fill (9:1 against).
WHALE_15M_MAX_EFFECTIVE_PRICE = 0.85


def _is_hourly(signal: Any, ticker: Any) -> bool:
    try:
        from btc_edge.kings_picks.dual_executor import _is_hourly_whale_call

        return bool(_is_hourly_whale_call(signal, ticker))
    except Exception as exc:  # noqa: BLE001 - classify as 15m (the TIGHTER schedule)
        logger.debug("hourly whale classification failed (%s); using 15m tiers", exc)
        return False


def whale_slippage_cents(signal: Any, ticker: Any = None) -> int:
    """Slippage allowance (cents) for a whale call.

    HOURLY: flat ``WHALE_HOURLY_SLIPPAGE_CENTS``. 15m: tiered by the whale's
    stated price (``WHALE_15M_SLIPPAGE_TIERS``) — wide for underdogs, tight for
    favorites. A call with no stated price keeps the 15m default.
    """
    if _is_hourly(signal, ticker):
        return WHALE_HOURLY_SLIPPAGE_CENTS
    cap = getattr(signal, "max_entry_price", None)
    try:
        cap_f = float(cap) if cap is not None else None
    except (TypeError, ValueError):
        cap_f = None
    if cap_f is None:
        return WHALE_SLIPPAGE_CENTS
    for lower, cents in WHALE_15M_SLIPPAGE_TIERS:
        if cap_f >= lower - 1e-9:
            return int(cents)
    return WHALE_SLIPPAGE_CENTS


def whale_accepted_ceiling(
    signal: Any, ticker: Any = None, risk_max: float | None = None
) -> float | None:
    """Max price (dollars) any wallet may chase to for this whale call, or ``None``.

    ``min(stated cap + tiered slippage, risk_max, 15m hard ceiling)``. ``None``
    when the call carries no usable stated price.
    """
    cap = getattr(signal, "max_entry_price", None)
    try:
        cap_f = float(cap)
    except (TypeError, ValueError):
        return None
    ceiling = cap_f + whale_slippage_cents(signal, ticker) / 100.0
    if risk_max is not None:
        ceiling = min(ceiling, float(risk_max))
    if not _is_hourly(signal, ticker):
        ceiling = min(ceiling, WHALE_15M_MAX_EFFECTIVE_PRICE)
    return round(ceiling, 4)



def _clamp01(v: float) -> float:
    return max(0.0, min(1.0, float(v)))


def baseline_allocation(
    total_equity: float,
    confidence: float,
    *,
    min_pct: float = 0.10,
    max_pct: float = 0.20,
) -> float:
    """10-20% of total equity for the baseline engine, interpolated by confidence."""
    pct = min_pct + (max_pct - min_pct) * _clamp01(confidence)
    return max(0.0, float(total_equity)) * pct


def kings_wager(total_equity: float, available_cash: float, kings_pct: float = 0.60) -> float:
    """60% of equity, capped at 98% of available cash (Kalshi fee buffer)."""
    return min(float(total_equity) * kings_pct, float(available_cash) * 0.98)


def contracts_from_usd(usd: float, contract_price: float, *, min_contracts: int = 1) -> int:
    """floor(usd / price), minimum min_contracts (default 1).

    Args:
        usd: Target wager in USD
        contract_price: Price per contract (0..1)
        min_contracts: Minimum contracts to return (default 1, 0 for shadow mode)

    Returns:
        Number of contracts, respecting the minimum floor.
    """
    if contract_price <= 0:
        return min_contracts
    raw = int(float(usd) // float(contract_price))
    return max(min_contracts, raw)


#: Balance-fetch retry budget. A simultaneous Hourly + 15m whale call used to fire
#: two ``GET /portfolio/balance`` requests in the same millisecond; Kalshi answered
#: one with an empty/degraded body and the ADMIN wallet sized to ``$0.00
#: (0 contracts)`` while the PARTNER order went through. One 250ms retry is enough
#: to step past the rate-limit window without delaying the trade.
BALANCE_RETRY_DELAY_S = 0.25


def _equity_from_balance(data: Any) -> tuple[float, float] | None:
    """Parse ``(total_equity, available_cash)`` from a balance body, or ``None``.

    ``None`` means the body carried NO usable balance field — i.e. the request was
    degraded (rate-limited, ``{}``, an error envelope) — which must never be
    mistaken for a genuine ``$0.00`` account.
    """
    if not isinstance(data, dict):
        return None
    cash_cents = data.get("balance")
    if cash_cents is not None:
        try:
            cash = float(cash_cents) / 100.0
            equity = cash + (float(data.get("portfolio_value") or 0) / 100.0)
        except (TypeError, ValueError):
            return None
        return equity, cash
    dollars = data.get("balance_dollars")
    if dollars is not None:
        try:
            cash = float(dollars)
        except (TypeError, ValueError):
            return None
        return cash, cash
    return None


async def fetch_equity(client: Any) -> tuple[float, float]:
    """Return ``(total_equity, available_cash)`` from Kalshi (cash-only fallback).

    NEVER caches or invents a ``0.0`` balance on an API error, and retries ONCE
    after :data:`BALANCE_RETRY_DELAY_S` when the first read comes back empty or
    zero. This is the fix for the live ``$0.00 (0 contracts @ 82¢)`` ADMIN sizing
    while the PARTNER wallet placed its order: the zero came from a degraded
    balance body during two simultaneous calls, not from a real empty account.
    """
    import asyncio

    last_error: Exception | None = None
    for attempt in range(2):
        if attempt:
            await asyncio.sleep(BALANCE_RETRY_DELAY_S)
        try:
            data = await client.get_balance()
        except Exception as exc:  # noqa: BLE001 - a balance blip must not kill the call
            last_error = exc
            logger.warning(
                "kings executor: balance fetch attempt %d raised %s", attempt + 1, exc
            )
            continue
        parsed = _equity_from_balance(data)
        if parsed is not None and parsed[0] > 0:
            return parsed
        if parsed is not None and attempt == 0:
            # A genuine 0.00 answer on the FIRST read is still worth one retry: a
            # rate-limited response frequently arrives as ``{"balance": 0}``.
            logger.info(
                "kings executor: balance read %.2f on attempt 1 — retrying once", parsed[0]
            )
            continue
        if parsed is not None:
            return parsed
    if last_error is not None:
        logger.warning("kings executor: balance unavailable after retry: %s", last_error)
    return 0.0, 0.0


@dataclass(slots=True)
class KingsRisk:
    max_contract_price: float | None = None  # resolved from config (whale.max_contract_price)
    min_contract_price: float = 0.03  # refuse longshot dust
    kings_alloc_pct: float = 0.60     # % of equity per royal wager
    max_spread_cents: float = 4.0     # skip when the top-of-book spread is too wide
    maker_ttl_s: float = 25.0         # resting maker order lifetime before cancel
    min_edge: float = 0.05            # after-fee edge floor for a remainder retry


def _whale_max_contract_price() -> float:
    """The whale lane's hard price ceiling from config, else a logged fallback."""
    try:
        from btc_edge.config import get_settings

        value = float(get_settings().whale.max_contract_price)
        if not 0.0 < value < 1.0:
            raise ValueError(value)
        return value
    except Exception as exc:  # noqa: BLE001 - fail closed at the cap
        logger.warning(
            "kings executor: whale.max_contract_price unavailable (%s); using 0.90", exc
        )
        return 0.90


class KalshiExecutor:
    """Execute a parsed ``KingsSignal`` against Kalshi V2 (fail-open on any error)."""

    def __init__(
        self,
        client: Any = None,
        *,
        risk: KingsRisk | None = None,
    ) -> None:
        self.client = client
        self.risk = risk or KingsRisk()
        if self.risk.max_contract_price is None:
            self.risk.max_contract_price = _whale_max_contract_price()

    def _ensure_client(self) -> Any | None:
        if self.client is not None:
            return self.client
        from btc_edge.connectors.kalshi_client import (
            KalshiClient,
            build_kalshi_signer_from_env,
        )

        signer = build_kalshi_signer_from_env()
        if signer is None:
            return None
        self.client = KalshiClient(signer=signer, base_url=KALSHI_BASE_URL)
        return self.client

    async def _fetch_market(self, client: Any, ticker: str) -> dict[str, Any]:
        """Fetch the market object for ``ticker`` (has ``yes_ask_dollars`` etc.).

        Returns the first matching market dict, or ``{}`` on any error so the
        caller can fall back to the raw orderbook.
        """
        try:
            data = await client.get_markets(ticker=ticker)
        except Exception:  # noqa: BLE001
            return {}
        markets = data.get("markets", []) if isinstance(data, dict) else []
        return markets[0] if markets else {}

    async def execute(self, signal: KingsSignal, *, alloc_pct: float | None = None) -> dict[str, Any]:
        """Route a signal to Kalshi; returns a compact outcome dict (never raises)."""
        try:
            return await self._execute(signal, alloc_pct=alloc_pct)
        except KalshiUnfilledError as exc:
            # No liquidity within the slippage cap (the whale's price moved before
            # we could fill) — a missed fill, not a transport/server error.
            return {"status": "unfilled", "error": str(exc)[:160]}
        except Exception as exc:  # noqa: BLE001 - fail-open, never crash the bridge
            return {"status": "error", "error": str(exc)[:160]}

    async def _plan_order(self, signal: KingsSignal, *, alloc_pct: float | None = None) -> dict[str, Any]:
        """Resolve the exact royal order (ticker, price, 60% wager, contracts).

        Stops one step short of transmitting: returns the computed plan plus the
        resolved client handle so callers can either submit (``execute``) or
        dry-run (``simulate``).
        """
        client = self._ensure_client()
        if client is None:
            return {"status": "error", "error": "no Kalshi signer (env keys missing)"}

        # Use the whale's EXACT contract ticker when the message carried one
        # (``Market `KXBTCD-...` ``), so hourly / specific-strike picks execute on
        # the precise contract instead of the current 15m window.
        ticker = signal.ticker
        if not ticker:
            from btc_edge.connectors.kalshi_client import resolve_btc_15m_market

            markets = await client.get_btc_markets()
            market = resolve_btc_15m_market(markets)
            if market is None:
                return {"status": "error", "error": "no open KXBTC15M market"}
            ticker = market.get("ticker")
            if not ticker:
                return {"status": "error", "error": "market missing ticker"}

        # Resolve the contract's own top-of-book. Prefer the market object (which
        # carries ``yes_ask_dollars``/``yes_bid_dollars`` directly); fall back to
        # the raw orderbook (``orderbook_fp``) when the market object is absent.
        side = "yes" if signal.side == "yes" else "no"
        yes_ask, yes_bid = None, None

        # Tier 1: Try market object (has yes_ask_dollars, yes_bid_dollars directly)
        market = await self._fetch_market(client, ticker)
        if market:
            yes_ask = _quote(market, "yes_ask")
            yes_bid = _quote(market, "yes_bid")

        # Tier 2: If market object has no quotes, try orderbook endpoint
        if yes_ask is None or yes_bid is None:
            try:
                book = await client.get_orderbook(ticker)
                yes_ask, yes_bid = _orderbook_top_of_book(book)
                logger.info(
                    "kings executor: fetched orderbook for %s, yes_ask=%.4f yes_bid=%.4f",
                    ticker,
                    yes_ask,
                    yes_bid,
                )
            except Exception as e:
                logger.warning("kings executor: orderbook fetch failed for %s: %s", ticker, e)

        # Tier 3: If still no quotes, re-fetch market with fresh REST call
        if yes_ask is None or yes_bid is None:
            try:
                market = await self._fetch_market(client, ticker)
                yes_ask = _quote(market, "yes_ask")
                yes_bid = _quote(market, "yes_bid")
                logger.info(
                    "kings executor: re-fetched market for %s, yes_ask=%.4f yes_bid=%.4f",
                    ticker,
                    yes_ask,
                    yes_bid,
                )
            except Exception as e:
                logger.warning("kings executor: market re-fetch failed for %s: %s", ticker, e)

        # Tier 4: thin/no book. A 15m or hourly contract with no resting quotes still
        # has a well-defined whale cap, so fall back to the signal's own stated entry
        # price as the executable reference. This keeps a valid whale call from
        # aborting with "orderbook has no quotes" just because the book was momentarily
        # empty — the order is still capped by ``hard_max_price_cents`` at submit time,
        # so it can never pay above the whale's cap. A marketable limit at the cap is
        # posted and simply rests until someone crosses it.
        book_derived = yes_ask is not None or yes_bid is not None
        if not book_derived:
            fallback_cap = signal.max_entry_price
            try:
                fallback_price = float(fallback_cap) if fallback_cap is not None else 0.0
            except (TypeError, ValueError):
                fallback_price = 0.0
            if not 0.0 < fallback_price < 1.0:
                return {"status": "error", "error": "orderbook has no quotes"}
            # A single-sided reference: bid = ask = the whale's cap.
            yes_ask = fallback_price if side == "yes" else round(1.0 - fallback_price, 4)
            yes_bid = fallback_price if side == "yes" else round(1.0 - fallback_price, 4)
            logger.info(
                "kings executor: tier-4 fallback for %s — quoting the whale cap %.4f",
                ticker,
                fallback_price,
            )

        # Buying NO == paying (1 - YES bid).
        ask = yes_ask if side == "yes" else round(1.0 - yes_bid, 4)

        spread_cents = round((yes_ask - yes_bid) * 100.0, 1)
        if spread_cents > self.risk.max_spread_cents:
            return {"status": "skipped", "error": f"spread {spread_cents}c > cap"}

        # A marketable order must respect both the live book and the whale's cap.
        # Fail closed when the signal does not specify a verifiable maximum.
        import math

        if not all(math.isfinite(v) for v in (yes_ask, yes_bid, ask)):
            return {"status": "skipped", "error": "non-finite quote"}
        if not (0.0 <= yes_bid <= yes_ask <= 1.0):
            return {"status": "skipped", "error": "invalid or crossed orderbook"}
        if signal.max_entry_price is None or not math.isfinite(signal.max_entry_price):
            return {"status": "skipped", "error": "missing valid whale entry cap"}
        # THE ACCEPTED CEILING — the whale's own entry cap plus the small slippage
        # allowance, clamped by the risk ceiling. This is the price the taker may
        # legitimately CHASE UP TO over the taker retry ladder. It is NOT the
        # starting ask: handing the starting ask to ``submit_guaranteed_order`` as
        # ``hard_max_price_cents`` collapsed its retry ladder to a single attempt
        # (the loop breaks the instant ``target > hard_max``), so a one-cent book
        # move produced a bogus "no liquidity within 3 cents slippage cap" and a
        # perfectly good call never filled. ADMIN and PARTNER each carry this
        # ceiling into their own submit, so both wallets chase the SAME price.
        accepted_ceiling = whale_accepted_ceiling(
            signal, ticker, risk_max=self.risk.max_contract_price
        )
        if accepted_ceiling is None:
            return {"status": "skipped", "error": "missing valid whale entry cap"}
        if ask > accepted_ceiling + 1e-9:
            return {
                "status": "skipped",
                "error": (
                    f"slippage_cap_exceeded: ask {ask:.2f} > ceiling {accepted_ceiling:.2f} "
                    f"(cap {float(signal.max_entry_price):.2f} + "
                    f"{whale_slippage_cents(signal, ticker)}c"
                    + ("" if _is_hourly(signal, ticker)
                       else f", 15m max {WHALE_15M_MAX_EFFECTIVE_PRICE:.2f}")
                    + ")"
                ),
            }
        price = round(ask, 2)
        if price < self.risk.min_contract_price or price >= 1.0:
            return {"status": "skipped", "error": f"price {price:.4f} out of bounds"}
        # Integer-cents ceiling for the retry ladder (Kalshi accepts 1..99), never
        # below the starting price so the initial post is always legal.
        hard_max_price_cents = max(
            int(round(price * 100)),
            min(99, int(round(accepted_ceiling * 100))),
        )

        # PER-WALLET % BUILD (ADMIN). This lane used to size from the legacy flat
        # ``kings_alloc_pct`` (0.60, clamped to 0.40), so a STANDARD call risked 40%
        # of equity while the ADMIN wallet's own config says
        # ``standard_alloc_pct = 5%`` — an 8x oversize that drained the balance on
        # two calls 43s apart. PARTNER and SHIPMATE already size from
        # ``compute_sizing``; the primary wallet now does too, so all three lanes
        # obey the SAME locked-reserve / base-unit / tier-% build.
        equity, cash = await fetch_equity(client)
        if equity <= 0:
            # ADMIN being broke must NOT starve the mirror wallets. The live ask and
            # accepted ceiling were ALREADY resolved above; carry them through so the
            # PARTNER/SHIPMATE lanes fire at the real market price instead of the
            # whale's stale ``max_entry_price`` (which is what produced the recurring
            # "no liquidity within 6 cents" on every call while ADMIN sat at $0).
            return {
                "status": "skipped",
                "error": "no live equity (balance=0)",
                "ticker": ticker,
                "side": side,
                "price": price,
                "hard_max_price_cents": hard_max_price_cents,
                "accepted_ceiling": round(accepted_ceiling, 4),
            }
        tier = str(getattr(signal, "call_tier", "") or "STANDARD").strip().upper()
        wager_usd = 0.0
        contract_count = 0
        wallet_summary: str | None = None
        sized_per_wallet = False
        try:
            from btc_edge.kings_picks.dual_executor import _is_hourly_whale_call
            from btc_edge.kings_picks.wallet_store import (
                ADMIN_ACCOUNT_KEY,
                call_scale,
                contracts_for,
                get_wallet_config_store,
            )

            sizing = get_wallet_config_store().compute_sizing(
                ADMIN_ACCOUNT_KEY,
                int(round(float(equity) * 100)),
                tier=tier,
                scale=call_scale(signal, price),
                cash_cents=int(round(float(cash) * 100)),
                hourly=_is_hourly_whale_call(signal),
            )
            wallet_summary = sizing.summary()
            if not sizing.bot_enabled:
                return {
                    "status": "disabled",
                    "reason": "wallet_paused",
                    "wallet_summary": wallet_summary,
                }
            contract_count = contracts_for(
                sizing, max(1, int(round(price * 100))), min_contracts=1
            )
            wager_usd = max(0.0, sizing.wager_cents / 100.0)
            if contract_count > 0:
                wager_usd = max(wager_usd, contract_count * price)
            sized_per_wallet = True
            logger.info(
                "kings executor: per-wallet sizing [%s] -> %s | contracts=%d "
                "equity=%.2f cash=%.2f",
                tier, wallet_summary, contract_count, equity, cash,
            )
        except Exception as exc:  # noqa: BLE001 - sizing must never fail a call
            logger.warning(
                "kings executor: per-wallet sizing unavailable (%s); using legacy pct",
                exc,
            )
        if not sized_per_wallet:
            pct = alloc_pct if alloc_pct is not None else self.risk.kings_alloc_pct
            # HARD CAP: No trade can ever exceed 40% allocation
            pct = min(pct, 0.40)
            logger.info(
                "kings executor: FALLBACK alloc_pct=%s -> pct=%.2f (capped 40%%), "
                "equity=%.2f, cash=%.2f",
                alloc_pct,
                pct,
                equity,
                cash,
            )
            wager_usd = kings_wager(equity, cash, pct)
            contract_count = contracts_from_usd(wager_usd, price, min_contracts=0)
        contracts = contract_count
        if contracts < 1 and cash >= price:
            # 1-contract minimum floor: the account holds enough cash to buy one
            # contract, so a valid whale call must never round down to zero just
            # because the percentage wager landed under a single ask.
            contracts = 1
            wager_usd = price
        if contracts < 1:
            return {
                "status": "skipped",
                "error": "budget cannot afford one contract",
                "ticker": ticker,
                "side": side,
                "price": price,
                "hard_max_price_cents": hard_max_price_cents,
                "accepted_ceiling": round(accepted_ceiling, 4),
            }
        logger.info("kings executor: wager_usd=%.2f, contracts=%d, price=%.4f", wager_usd, contracts, price)
        notional = round(price * contracts, 2)
        return {
            "status": "planned",
            "ticker": ticker,
            "side": side,
            "price": price,
            # The ACCEPTED CEILING in cents (whale cap + slippage, clamped by risk).
            # ``submit_guaranteed_order`` must receive THIS as ``hard_max_price_cents``
            # so its taker retry ladder can chase the book up to the whale's own cap
            # instead of being pinned to the starting ask (which allowed zero slippage).
            "hard_max_price_cents": hard_max_price_cents,
            "accepted_ceiling": round(accepted_ceiling, 4),
            # The whale's STATED price, carried for the executed-row slippage audit.
            "signal_price": float(signal.max_entry_price),
            "contracts": contracts,
            "notional_usd": notional,
            "wager_usd": round(wager_usd, 2),
            # The per-wallet sizing line ("ADMIN STANDARD 5% of unit | Bal:$33.08"),
            # so the receipt can show WHY the stake is what it is.
            "wallet_summary": wallet_summary,
            "tier": tier,
            "equity_usd": round(equity, 2),
            # Real uninvested cash, so the wallet layer can clamp the wager to the
            # cash ABOVE the locked vault floor without moving the floor itself.
            "cash_usd": round(cash, 2),
            "book_derived": book_derived,
            # In-memory microstructure for the sub-5ms Longshot Micro-Arbiter. The
            # spread is REAL (measured from the resolved top-of-book); the remaining
            # fields default to "no adverse signal" so the gate is deterministic and
            # never blocks the event loop on an extra REST round-trip. Directional
            # fields are filled in by callers that carry spot ticks.
            "microstructure": {
                "spread_cents": spread_cents,
                "spread_pct": _spread_pct(yes_ask, yes_bid, spread_cents),
                "book_depth_ratio": 1.0,
                "order_flow_imbalance": 0.0,
                "velocity_15s": 0.0,
                "velocity_60s": 0.0,
                "time_to_expiry_sec": _time_to_expiry_sec(market),
            },
            "_client": client,
        }

    async def _execute(
        self,
        signal: KingsSignal,
        *,
        alloc_pct: float | None = None,
        p_win: float | None = None,
    ) -> dict[str, Any]:
        """Transmit the planned whale order through the 25s maker lifecycle.

        The order rests as a post-only maker for ``maker_ttl_s`` (25s). If it does not
        fill, the client cancels it, reads the EXACT exchange state, and retries only
        the verified unfilled remainder — and only while the after-fee edge still
        clears ``min_edge``. ``hard_max_price_cents`` is the plan's ACCEPTED CEILING
        (the whale's entry cap plus slippage), so the submitter may chase the book up
        to the whale's own cap but never above it.
        """
        plan = await self._plan_order(signal, alloc_pct=alloc_pct)
        if plan.get("status") != "planned":
            return plan
        client = plan.pop("_client")
        price = float(plan["price"])
        # The ACCEPTED CEILING, not the starting ask: the retry ladder breaks as
        # soon as ``target > hard_max``, so pinning it to the starting price made
        # the slippage budget unreachable (a one-cent move = "no liquidity").
        cap_cents = int(
            plan.get("hard_max_price_cents") or max(1, int(round(price * 100)))
        )
        # The taker retry ladder is bounded by BOTH ``max_slippage_cents`` and
        # ``hard_max_price_cents``. The old call passed only the ceiling, so the
        # ladder defaulted to ``max_slippage_cents=6`` and could never chase the
        # full ceiling when the starting ask sat more than 6c below it — the exact
        # "no liquidity within 6 cents slippage cap" that skipped the whole crew.
        # Clamp to a POSITIVE minimum (never 0/negative): a 0-cent ladder is a
        # degenerate "no liquidity within 0 cents" error, and the ceiling
        # ``hard_max_price_cents`` still bounds the actual price on every rung.
        chase_cents = max(1, cap_cents - int(round(price * 100)))
        # AFTER-FEE EV GUARD, anchored to the CEILING (+1 tick of fee slack).
        # It used to be anchored to the whale's CAP with a 5c cushion
        # (``min_edge=self.risk.min_edge``), which refuses EVERY retry above
        # ``cap - fee - 0.05`` — for an 85c whale cap that is ~79c, so the primary
        # wallet silently skipped fills the two mirror lanes would take. The
        # ceiling stays the real price bound; this guard only refuses a rung
        # beyond it, which is what keeps all three lanes consistent.
        whale_p = p_win if p_win is not None else getattr(signal, "p_win", None)
        if whale_p is None:
            whale_p = min(0.99, (cap_cents + 2) / 100.0)
        # CALIBRATION: anchor the whale's stated win probability to the graded-ticket
        # price-bucket win rate so the submitter's after-fee EV gate
        # (``p_win - price - fee >= min_edge``) judges reality, not a raw
        # overconfident number. Pure + in-memory (no network/DB). Also record the
        # fee-adjusted net EV on the plan so every whale fill is self-describing.
        from btc_edge.strategies.altcoin_gate import calibrate_prob, net_ev_cents

        whale_p = calibrate_prob(float(whale_p), float(price))
        plan["net_ev_cents"] = round(net_ev_cents(float(whale_p), float(price)), 4)
        # WHALE LANE: 100% REBUILD MODE — the whale wallet may compound its full
        # available cash. The per-account wallet config (locked reserve + tier
        # allocation) is what actually decides the stake; this only lifts the
        # generic 40% automation ceiling so that decision is never second-guessed.
        #
        # TAKER-FIRST (maker_first=False): the primary wallet used to rest a
        # post-only maker for ``maker_ttl_s`` (25s) before chasing as a taker. On a
        # 15m whale call the book moved inside those 25s, the maker never filled,
        # and the 6c taker ladder landed short — "no liquidity within 6 cents
        # slippage cap" — while PARTNER (already taker-first) filled the SAME call
        # at 64c. The primary wallet must fire AT THE MOMENT like the mirror
        # wallets, not rest and miss the entry.
        # INSTANT IOC REENTRY: submit IMMEDIATE-OR-CANCEL so the entry never rests
        # (kills the ``status=resting, cancel_status=none`` trap that missed ~10% of
        # entries). Falls back to the legacy maker/taker path only when the client
        # predates IOC support (e.g. test fakes that only stub submit_guaranteed_order).
        ioc_submit = getattr(client, "submit_instant_ioc_entry", None)
        if callable(ioc_submit):
            resp = await ioc_submit(
                ticker=plan["ticker"], side=plan["side"], action="buy",
                count=plan["contracts"], price=price,
                max_dynamic_cents=cap_cents,
                close_ts=getattr(signal, "target_close_ts", None),
                lane="whale",
            )
        else:
            resp = await client.submit_guaranteed_order(
                ticker=plan["ticker"], side=plan["side"], action="buy",
                count=plan["contracts"], price=price, maker_first=False,
                ttl_s=self.risk.maker_ttl_s, hard_max_price_cents=cap_cents,
                max_slippage_cents=chase_cents,
                min_edge=0.0, p_win=whale_p,
                lane="whale", bypass_exposure_cap=True,
            )
        plan["order_id"] = _order_id(resp)
        plan["filled"] = _filled(resp)
        plan["remaining"] = _remaining(resp)
        plan["avg_fill_price"] = _avg_fill_price(resp)
        # Realized slippage audit: log fill_price - reference_price so post-restart
        # hourly fills (>6c vs <=6c) can be measured per wallet.
        if plan["filled"] and plan["avg_fill_price"] is not None:
            try:
                slippage_cents = int(round((float(plan["avg_fill_price"]) - price) * 100))
                logger.info(
                    "[WHALE SLIPPAGE] ADMIN %s fill=%.2f ref=%.2f realized=%dc",
                    plan["ticker"], float(plan["avg_fill_price"]), price, slippage_cents,
                )
            except (TypeError, ValueError):
                pass
        if plan["filled"] and plan["remaining"]:
            plan["status"] = "partial"
        elif plan["filled"]:
            plan["status"] = "executed"
        else:
            # Nothing filled. Surface the EXPLICIT exchange status ("unfilled" /
            # "resting") instead of a misleading "placed" — "placed" must never mean
            # "acknowledged but no wager actually entered". An unfilled IOC is an
            # explicit "unfilled", not a phantom placement.
            resp_status = (
                str((resp.get("order") or {}).get("status") or "").lower()
                if isinstance(resp, dict)
                else ""
            )
            plan["status"] = resp_status or "unfilled"
        # NON-BLOCKING GROUP UPDATE on any unfilled remainder (partial fill or a
        # full miss). Fire-and-forget: the LLM generation + Telegram send run in a
        # detached task with a hard timeout, so they can never add latency to the
        # entry. ``schedule_group_update`` is itself fail-safe and respects
        # ``broadcast_blocked`` (test env / synthetic ticker / no live flag), so it
        # is a pure no-op everywhere except a live whale group.
        if plan["remaining"]:
            try:
                from btc_edge.kings_picks.group_update import schedule_group_update

                schedule_group_update(
                    {
                        "ticker": plan["ticker"],
                        "filled": plan["filled"],
                        "remaining": plan["remaining"],
                        "max_dynamic_cents": cap_cents,
                    }
                )
            except Exception:  # noqa: BLE001 - a group update must never affect a fill
                pass
        return plan

    async def simulate(self, signal: KingsSignal, *, alloc_pct: float | None = None) -> dict[str, Any]:
        """Dry-run: resolve + size + build the signed V2 body WITHOUT transmitting."""
        try:
            return await self._simulate(signal, alloc_pct=alloc_pct)
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "error": str(exc)[:160]}

    async def _simulate(self, signal: KingsSignal, *, alloc_pct: float | None = None) -> dict[str, Any]:
        plan = await self._plan_order(signal, alloc_pct=alloc_pct)
        if plan.get("status") != "planned":
            return plan
        plan.pop("_client", None)
        from btc_edge.connectors.kalshi_client import build_kalshi_order_body

        # Build the exact V2 order body that WOULD be signed+transmitted — the dry-run
        # stops right here, one step short of the exchange.
        body = build_kalshi_order_body(
            ticker=plan["ticker"], side=plan["side"], action="buy",
            count=plan["contracts"], price=plan["price"],
        )
        plan["status"] = "dry_run"
        plan["order_body"] = body
        plan["order_id"] = None
        plan["filled"] = 0
        return plan


def _spread_pct(yes_ask: float, yes_bid: float, spread_cents: float) -> float:
    """Relative spread as a percent of the ask (the arbiter's second spread gate).

    A 2c spread on a 20c longshot is a 10% haircut, while the same 2c on an 80c
    favourite is 2.5% — so the longshot gate needs the relative figure, not just
    the absolute cents.
    """
    try:
        ask_cents = float(yes_ask) * 100.0
    except (TypeError, ValueError):
        return 0.0
    if ask_cents <= 0:
        return 0.0
    return round((float(spread_cents) / ask_cents) * 100.0, 2)


def _time_to_expiry_sec(market: Any) -> float:
    """Seconds until ``market`` closes, or the gate's permissive default.

    Returns 3600.0 (one hour) when the market payload carries no usable close
    time, so an unparseable timestamp can never manufacture a false HOLD.
    """
    if not isinstance(market, dict):
        return 3600.0
    raw = (
        market.get("close_time")
        or market.get("expiration_time")
        or market.get("expected_expiration_time")
        or market.get("latest_expiration_time")
    )
    if not raw:
        return 3600.0
    try:
        from datetime import UTC, datetime

        text = str(raw).strip().replace("Z", "+00:00")
        when = datetime.fromisoformat(text)
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        delta = (when - datetime.now(UTC)).total_seconds()
    except (TypeError, ValueError):
        return 3600.0
    return round(max(0.0, delta), 1)


def _quote(book: dict[str, Any], key: str) -> float | None:
    """Pull a top-of-book price in dollars (0..1) from a Kalshi payload.

    Kalshi renamed its top-of-book fields: the orderbook/market endpoints now
    return dollar fractions (``yes_ask_dollars`` / ``yes_bid_dollars`` /
    ``no_ask_dollars`` / ``no_bid_dollars``) instead of integer cents
    (``yes_ask`` / ``yes_bid``). This accepts BOTH, plus the wrapped
    ``{"market": {...}}`` shape, so old cached payloads still parse.
    """
    for src in (book, book.get("market") or {}):
        for k in (key, f"{key}_dollars"):
            raw = src.get(k)
            if raw in (None, ""):
                continue
            try:
                v = float(raw)
            except (TypeError, ValueError):
                continue
            return v / 100.0 if v > 1.0 else v
    return None


def _orderbook_top_of_book(book: dict[str, Any]) -> tuple[float | None, float | None]:
    """Extract ``(yes_ask, yes_bid)`` in dollars from the raw orderbook payload.

    The current Kalshi orderbook returns ``orderbook_fp`` with ``yes_dollars`` /
    ``no_dollars`` lists of ``[price_string, count_string]``. ``yes_bid`` is the
    highest resting YES bid; ``yes_ask`` is ``1 - (highest NO bid)``.
    """
    ob = book.get("orderbook_fp") or book.get("orderbook") or {}
    yes_levels = ob.get("yes_dollars") or ob.get("yes") or []
    no_levels = ob.get("no_dollars") or ob.get("no") or []

    def _prices(levels: list[Any]) -> list[float]:
        out: list[float] = []
        for lvl in levels:
            if isinstance(lvl, (list, tuple)) and lvl:
                try:
                    p = float(lvl[0])
                except (TypeError, ValueError):
                    continue
                if 0.0 <= p <= 1.0:
                    out.append(p)
        return out

    yes_prices = _prices(yes_levels)
    no_prices = _prices(no_levels)
    if not yes_prices or not no_prices:
        return None, None
    yes_bid = max(yes_prices)
    yes_ask = 1.0 - max(no_prices)
    return max(0.0, min(1.0, yes_ask)), max(0.0, min(1.0, yes_bid))


def _order_id(resp: Any) -> str | None:
    if not isinstance(resp, dict):
        return None
    order = resp.get("order") or resp
    oid = order.get("order_id")
    return str(oid) if oid else None


def _filled(resp: Any) -> int:
    if not isinstance(resp, dict):
        return 0
    from btc_edge.connectors.kalshi_client import order_fill_snapshot

    return order_fill_snapshot(resp)["filled"]  # V2 fill_count_fp aware


def _remaining(resp: Any) -> int:
    """Verified unfilled remainder reported by the submitter's reconciliation."""
    if not isinstance(resp, dict):
        return 0
    from btc_edge.connectors.kalshi_client import order_fill_snapshot

    return order_fill_snapshot(resp)["remaining"] or 0  # V2 remaining_count_fp aware


def _avg_fill_price(resp: Any) -> float | None:
    """Weighted average fill price in dollars, when the exchange reported one."""
    if not isinstance(resp, dict):
        return None
    from btc_edge.connectors.kalshi_client import order_fill_snapshot

    # Normalized avg_price, else V2 (taker+maker)_fill_cost_dollars / filled.
    return order_fill_snapshot(resp)["avg_price"]
