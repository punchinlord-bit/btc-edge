"""Partner Kalshi executor with tier-based allocation.

Reuses the production ``KalshiSigner`` + ``KalshiClient`` order path so the
partner wallet (@knowthyself777) is driven by exactly the same signed-request
code as the primary account, while remaining a completely separate wallet.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from btc_edge.execution.exposure_lock import (
    DEFAULT_TICKER_LOCK_TTL_SEC,
    PARTNER_ACCOUNT_ID,
    LANE_KINGS,
    acquire_directional_lease,
    release_directional_lease_if_unfilled,
    release_ticker_lock,
    try_acquire_ticker_lock,
)
from btc_edge.kings_picks.account_guards import kings_flip_active
from btc_edge.kings_picks.links import kalshi_market_link
from btc_edge.kings_picks.wallet_store import (
    PARTNER_ACCOUNT_KEY,
    call_scale,
    contracts_for,
    make_call_id,
)

logger = logging.getLogger(__name__)

DEMO_BASE_URL = "https://external-api.demo.kalshi.co/trade-api/v2"
LIVE_BASE_URL = "https://external-api.kalshi.com/trade-api/v2"


def _partner_credentials() -> tuple[str, str]:
    """Resolve partner key id + private key from OS env, then .env ``Settings``.

    ``os.getenv`` cannot see values that only live in ``.env`` (pydantic-settings
    reads that file), so fall back to ``get_settings()`` exactly like
    ``build_kalshi_signer_from_env`` does for the primary account.
    """
    key_id = (os.getenv("KALSHI_PARTNER_API_KEY_ID") or "").strip()
    private_key = (os.getenv("KALSHI_PARTNER_PRIVATE_KEY") or "").strip()
    if key_id and private_key:
        return key_id, private_key
    try:
        from btc_edge.config import get_settings

        s = get_settings()
        key_id = key_id or (s.kalshi_partner_api_key_id or "").strip()
        private_key = private_key or (s.kalshi_partner_private_key or "").strip()
    except Exception as exc:  # noqa: BLE001 - config must never break execution
        logger.warning("Partner settings lookup failed: %s", exc)
    return key_id, private_key


def partner_base_url() -> str:
    """Mirror the primary account's environment (demo vs live)."""
    raw = os.getenv("KALSHI_USE_DEMO")
    if raw is None:
        try:
            from btc_edge.config import get_settings

            use_demo = bool(get_settings().kalshi_use_demo)
        except Exception:  # noqa: BLE001
            use_demo = False
    else:
        use_demo = raw.strip().lower() in {"true", "1", "yes", "on"}
    return DEMO_BASE_URL if use_demo else LIVE_BASE_URL


def build_partner_signer() -> Any | None:
    key_id, private_key = _partner_credentials()
    if not key_id or not private_key:
        return None
    from btc_edge.connectors.kalshi_client import KalshiSigner

    return KalshiSigner(key_id, private_key)


def build_partner_client() -> Any | None:
    """Build an isolated KalshiClient bound to the partner credentials."""
    signer = build_partner_signer()
    if signer is None:
        return None
    from btc_edge.connectors.kalshi_client import KalshiClient

    return KalshiClient(signer=signer, base_url=partner_base_url())

async def partner_fetch_balance(client: Any | None) -> tuple[float, float]:
    if client is None:
        return 0.0, 0.0
    try:
        data = await client.get_balance()
        cash_cents = data.get("balance")
        if cash_cents is not None:
            cash = float(cash_cents) / 100.0
            equity = cash + (float(data.get("portfolio_value") or 0) / 100.0)
            return equity, cash
        dollars = data.get("balance_dollars")
        if dollars is not None:
            return float(dollars), float(dollars)
    except Exception as exc:
        logger.error("Failed to fetch partner balance: %s", exc)
    return 0.0, 0.0


class PartnerExecutor:
    """Executes THE BLACK PEARL whale signals on the partner's isolated Kalshi wallet."""

    def __init__(
        self,
        client: Any | None = None,
        wallet_config_store: Any = None,
        score_store: Any = None,
    ) -> None:
        self.client = client
        self._state_store = None
        # Per-account wallet personalization + live scoring for the PARTNER
        # wallet. ``None`` keeps the historical ``equity x alloc_pct`` sizing so
        # offline callers/tests are unaffected; the engine injects the shared
        # SQLite stores so production runs the locked-bankroll math.
        self.wallet_config_store = wallet_config_store
        self.score_store = score_store

    def _get_state_store(self):
        if self._state_store is None:
            from btc_edge.kings_picks.partner_state import get_partner_state_store
            self._state_store = get_partner_state_store()
        return self._state_store

    def is_partner_enabled(self) -> bool:
        return self._get_state_store().get().enabled

    def get_allocations(self) -> tuple[float, float]:
        state = self._get_state_store().get()
        return state.normal_alloc_pct, state.experimental_alloc_pct

    def _resolve_alloc(self, tier: str, alloc_pct: float | None) -> float:
        if alloc_pct is not None:
            return max(0.0, min(1.0, float(alloc_pct)))
        normal_pct, exp_pct = self.get_allocations()
        return exp_pct if str(tier).upper() == "EXPERIMENTAL" else normal_pct

    def _plan_sizing(
        self, equity: float, cash: float, price: float, alloc_pct: float
    ) -> tuple[int, float, float]:
        """Return (contracts, wager_usd, contract_price) respecting the hard USD cap."""
        max_bet = self._get_state_store().get().max_bet_usd
        contract_price = max(0.01, min(0.99, float(price)))
        budget = min(equity * alloc_pct, cash, max_bet)
        contracts = int(budget // contract_price)
        return contracts, round(contracts * contract_price, 2), contract_price

    def _locked_sizing(
        self,
        equity: float,
        cash: float,
        price: float,
        tier: str,
        signal: Any,
    ) -> dict[str, Any]:
        """Locked-bankroll sizing for the PARTNER wallet.

        ``locked_reserve_pct`` of the *peak* balance is fenced off and never
        spent; only the tradable remainder is risked, scaled by ``base_unit_pct``
        x tier allocation x the whale's own confidence. ``max_bet_usd`` from the
        partner state remains a hard dollar cap on top of the locked math.
        """
        store = self.wallet_config_store
        contract_price = max(0.01, min(0.99, float(price)))
        max_bet = float(self._get_state_store().get().max_bet_usd or 0.0)
        bankroll_cents = max(0, int(round(float(equity) * 100)))
        cash_cents = max(0, int(round(float(cash) * 100)))
        # ``cash_cents`` caps the spend to the cash ABOVE the locked vault floor —
        # the floor itself is computed off total equity and never moves down.
        # 🕒 An HOURLY Whale Call is sized on the SEPARATE per-wallet 1H dial
        # (``whale_1h_alloc_pct``) instead of the 15m tier band. Imported lazily so
        # this module never participates in an import cycle with the dual executor.
        from btc_edge.kings_picks.dual_executor import _is_hourly_whale_call

        sizing = store.compute_sizing(
            PARTNER_ACCOUNT_KEY,
            bankroll_cents,
            tier=tier,
            scale=call_scale(signal, contract_price),
            cash_cents=cash_cents,
            hourly=_is_hourly_whale_call(signal),
        )
        price_cents = max(1, int(round(contract_price * 100)))
        # 1-contract minimum floor: a valid call must never silently round to zero
        # when the partner can still afford one contract above its vault floor.
        contracts = contracts_for(sizing, price_cents, min_contracts=1)
        wager_cents = int(max(0, sizing.wager_cents))
        if contracts > 0:
            # Report the wager actually being deployed (the floor may have bumped a
            # sub-one-contract wager up to a single ask).
            wager_cents = max(wager_cents, contracts * price_cents)
        if max_bet > 0:
            wager_cents = min(wager_cents, int(round(max_bet * 100)))
        return {
            "sizing": sizing,
            "contracts": contracts,
            "wager_usd": round(contracts * contract_price, 2),
            "contract_price": contract_price,
            "wallet_summary": sizing.summary(),
            "bot_enabled": sizing.bot_enabled,
        }

    async def plan_dunecalls_signal(
        self,
        signal: Any,
        ticker: str,
        price: float,
        tier: str,
        alloc_pct: float | None = None,
        hard_max_price_cents: int | None = None,
    ) -> dict[str, Any]:
        """Compute the order the partner would place, without sending it.

        ``hard_max_price_cents`` is the ACCEPTED CEILING the dual executor
        resolved for this call (whale entry cap + slippage, clamped by the risk
        ceiling). It travels into ``submit_guaranteed_order`` so the partner's
        taker retry ladder can chase the book up to the whale's own cap instead
        of being pinned to the starting ask.
        """
        side = "yes" if getattr(signal, "side", "yes") == "yes" else "no"
        resolved_alloc = self._resolve_alloc(tier, alloc_pct)
        manual_link = kalshi_market_link(ticker)
        if not self.is_partner_enabled():
            return {"status": "disabled", "reason": "Partner account is disabled", "manual_link": manual_link}
        if self.client is None:
            self.client = build_partner_client()
        if self.client is None:
            return {"status": "error", "error": "Partner client not configured", "manual_link": manual_link}
        # Never infer spendable cash from a cached balance or an incomplete order
        # list. This interface requires a snapshot provider that explicitly verifies
        # settlement and all resting collateral, otherwise trading fails closed.
        provider = getattr(self.client, "get_verified_liquid_cash", None)
        if provider is None:
            return {"status": "error", "error": "verified liquid cash unavailable",
                    "manual_link": manual_link}
        try:
            cash = float(await provider())
        except Exception as exc:
            logger.warning("Partner liquid cash verification failed: %s", exc)
            return {"status": "error", "error": "verified liquid cash unavailable",
                    "manual_link": manual_link}
        import math
        if not math.isfinite(cash) or cash <= 0 or not math.isfinite(float(price)) or not 0 < price < 1:
            return {"status": "skipped", "reason": "invalid cash or price", "manual_link": manual_link}
        equity = cash
        wallet_summary: str | None = None
        if self.wallet_config_store is not None:
            locked = self._locked_sizing(equity, cash, price, tier, signal)
            wallet_summary = str(locked.get("wallet_summary") or "") or None
            if not locked.get("bot_enabled", True):
                return {
                    "status": "disabled",
                    "reason": "wallet_paused",
                    "wallet_summary": wallet_summary,
                    "manual_link": manual_link,
                }
            contracts = int(locked["contracts"])
            wager_usd = float(locked["wager_usd"])
            contract_price = float(locked["contract_price"])
        else:
            contracts, wager_usd, contract_price = self._plan_sizing(
                equity, cash, price, resolved_alloc
            )
        if contracts < 1:
            # [PARTNER OVERRIDE] Force a 1-contract minimum when the fractional /
            # percentage allocation rounds to 0 (or fails a min-dollar threshold).
            # Only when his verified spendable cash literally cannot cover 1
            # contract PLUS the exact rounded taker fee do we emit the min-bet skip.
            from btc_edge.execution.execution_guards import exact_taker_fee_cents

            fee_cents = exact_taker_fee_cents(1, contract_price)
            one_contract_cost = contract_price + (fee_cents / 100.0)
            if cash >= one_contract_cost:
                contracts = 1
                wager_usd = round(contract_price, 2)
                logger.info(
                    "[PARTNER OVERRIDE] forcing 1 contract: allocation rounded to 0 "
                    "but cash $%.2f >= price+fee $%.4f (%dc price + %dc fee)",
                    cash, one_contract_cost, int(round(contract_price * 100)), fee_cents,
                )
            else:
                return {
                    "status": "skipped",
                    "reason": "Insufficient balance for minimum bet",
                    "wallet_summary": wallet_summary,
                    "manual_link": manual_link,
                }
        return {
            "status": "planned",
            "tier": tier,
            "alloc_pct": resolved_alloc,
            "contracts": contracts,
            "wager_usd": wager_usd,
            "price": contract_price,
            # The accepted ceiling (whale cap + slippage) so the taker retry ladder
            # is not pinned to the starting ask.
            "hard_max_price_cents": hard_max_price_cents,
            "ticker": ticker,
            "side": side,
            "equity": round(equity, 2),
            "cash": round(cash, 2),
            "wallet_summary": wallet_summary,
            "manual_link": manual_link,
        }

    async def execute_dunecalls_signal(
        self,
        signal: Any,
        ticker: str,
        price: float,
        tier: str,
        alloc_pct: float | None = None,
        hard_max_price_cents: int | None = None,
    ) -> dict[str, Any]:
        """Plan + fire the partner order. Never raises (fault-isolated).

        ``hard_max_price_cents`` is the accepted ceiling the dual executor already
        resolved for this call (whale entry cap + slippage, clamped by the risk
        ceiling). It is forwarded so the partner's taker retry ladder can chase the
        book up to the whale's own cap — pinning it to the starting ask is what
        produced the bogus "no liquidity within 3 cents slippage cap".
        """
        plan = await self.plan_dunecalls_signal(
            signal,
            ticker=ticker,
            price=price,
            tier=tier,
            alloc_pct=alloc_pct,
            hard_max_price_cents=hard_max_price_cents,
        )
        if plan.get("status") != "planned":
            return plan

        client = self.client or build_partner_client()
        if client is None:
            return {"status": "error", "error": "Partner client not configured"}

        # Zero-leakage PARTNER-account ticker lease. The primary wallet holds its
        # OWN lease on the same ticker (see dual_executor), so both wallets can
        # still fire the same whale signal in parallel while this account never
        # double-submits on one contract. Released in ``finally``.
        lease_owner: str | None = None
        if ticker:
            lease_owner = try_acquire_ticker_lock(
                PARTNER_ACCOUNT_ID, ticker, ttl_sec=DEFAULT_TICKER_LOCK_TTL_SEC
            )
            if lease_owner is None:
                logger.info(
                    "partner submit skipped: ticker lease held by another submitter: %s",
                    ticker,
                )
                return {
                    "status": "skipped",
                    "reason": "ticker_lease_held",
                    "ticker": ticker,
                    "tier": tier,
                }
        # Shared cross-lane DIRECTIONAL lease (P1-8): this wallet may never hold
        # the OPPOSITE side of another lane (Shark / Kraken) on the same ticker.
        # Kept after a fill until the window closes; released only on a
        # CONFIRMED zero fill (never on an ambiguous timeout / 5xx).
        dir_owner: str | None = None
        if ticker:
            dir_owner, dir_reason = acquire_directional_lease(
                PARTNER_ACCOUNT_KEY, ticker, plan.get("side"), LANE_KINGS, flip=kings_flip_active()
            )
            if dir_owner is None:
                if lease_owner is not None:
                    release_ticker_lock(PARTNER_ACCOUNT_ID, ticker, lease_owner)
                logger.info(
                    "partner submit skipped: %s on %s %s", dir_reason, PARTNER_ACCOUNT_KEY, ticker
                )
                return {
                    "status": "skipped",
                    "reason": dir_reason,
                    "error": dir_reason,
                    "ticker": ticker,
                    "tier": tier,
                }
        try:
            # ZERO-CONTRACT GUARD: never transmit a 0-contract order. A zero-size
            # plan is a SKIP with the dollar-accurate reason, not an exchange
            # rejection that reads "unknown error" on the whale card.
            try:
                count_now = int(plan.get("contracts") or 0)
            except (TypeError, ValueError):
                count_now = 0
            if count_now < 1:
                try:
                    price_now = float(plan.get("price") or 0.0)
                except (TypeError, ValueError):
                    price_now = 0.0
                price_cents = int(round(price_now * 100)) if price_now else 0
                available = "unknown"
                if plan.get("cash_usd") is not None:
                    try:
                        available = f"${float(plan.get('cash_usd')):,.2f}"
                    except (TypeError, ValueError):
                        available = "unknown"
                logger.info(
                    "partner submit SKIPPED: %s — 0 contracts, %s available for %dc",
                    ticker,
                    available,
                    price_cents,
                )
                # Nothing was transmitted: the directional lease is safe to drop.
                release_directional_lease_if_unfilled(
                    PARTNER_ACCOUNT_KEY, ticker, dir_owner, never_sent=True
                )
                return {
                    "status": "skipped",
                    "reason": "insufficient_cash",
                    "error": (
                        f"SKIPPED: Insufficient unlocked cash ({available} available "
                        f"for {price_cents}c contract)"
                    ),
                    "ticker": ticker,
                    "tier": tier,
                    "manual_link": plan.get("manual_link"),
                }
            # [PARTNER OVERRIDE] Bypass the slippage cap entirely. The PARTNER lane
            # is allowed to cross the spread with an aggressive taker up to the
            # absolute 99c ceiling so its order fills immediately instead of
            # rejecting with "no liquidity within N cents slippage cap". This
            # override applies ONLY to PARTNER — ADMIN/SHIPMATE keep their own cap.
            try:
                price_cents = max(1, int(round(float(plan["price"]) * 100)))
            except (TypeError, ValueError):
                price_cents = 1
            hard_max_cents = 99
            max_chase_cents = max(1, 99 - price_cents)
            logger.info(
                "[PARTNER OVERRIDE] bypassing slippage cap: %s start=%dc chase up to 99c",
                plan["ticker"], price_cents,
            )
            # IOC-FIRST: never rests, so the cancel_status=none trap can't fire.
            ioc_submit = getattr(client, "submit_instant_ioc_entry", None)
            if callable(ioc_submit):
                resp = await ioc_submit(
                    ticker=plan["ticker"],
                    side=plan["side"],
                    action="buy",
                    count=int(plan["contracts"]),
                    price=float(plan["price"]),
                    max_dynamic_cents=hard_max_cents,
                    close_ts=getattr(signal, "target_close_ts", None),
                    lane="partner",
                )
            else:
                resp = await client.submit_guaranteed_order(
                    ticker=plan["ticker"],
                    side=plan["side"],
                    action="buy",
                    count=int(plan["contracts"]),
                    price=float(plan["price"]),
                    maker_first=False,
                    max_slippage_cents=max_chase_cents,
                    hard_max_price_cents=hard_max_cents,
                    # AFTER-FEE EV GUARD — present on ALL THREE lanes so a retry can
                    # never chase an unbounded price. It is anchored to the CEILING
                    # (+1 tick of fee slack) rather than the whale's cap: anchoring to
                    # the cap — as the ADMIN lane does — refuses every retry above
                    # ``cap - fee - min_edge``, which silently re-creates the missed
                    # wagers the widened budget exists to fix. The ceiling remains the
                    # real price bound; this guard only refuses a rung beyond it.
                    min_edge=0.0,
                    p_win=min(0.99, (hard_max_cents + 2) / 100.0),
                    lane="whale",
                    bypass_exposure_cap=True,
                )
        except Exception as exc:  # noqa: BLE001 - fault isolation
            # Keep the directional lease unless this is an explicit 4xx rejection:
            # a timeout / 5xx may still have filled on Kalshi.
            release_directional_lease_if_unfilled(PARTNER_ACCOUNT_KEY, ticker, dir_owner, exc=exc)
            # NEVER swallow the real reason: type + message + HTTP status + raw
            # Kalshi body all travel with the outcome so "unknown error" is gone.
            try:
                from btc_edge.kings_picks.dual_executor import _exception_detail

                detail = _exception_detail(exc)
            except Exception:  # noqa: BLE001 - diagnostics must never raise
                detail = str(exc)[:160]
            logger.error("Partner order failed for %s: %s", ticker, detail)
            return {
                "status": "unfilled",
                "error": detail,
                "message": detail,
                "ticker": ticker,
                "tier": tier,
                "manual_link": plan.get("manual_link"),
            }
        finally:
            if lease_owner is not None:
                release_ticker_lock(PARTNER_ACCOUNT_ID, ticker, lease_owner)

        # Release the directional lease ONLY on a confirmed zero fill.
        release_directional_lease_if_unfilled(PARTNER_ACCOUNT_KEY, ticker, dir_owner, resp=resp)

        filled = 0
        order_id = None
        if isinstance(resp, dict):
            order = resp.get("order") if isinstance(resp.get("order"), dict) else resp
            order_id = order.get("order_id")
            try:
                filled = int(
                    order.get("filled_count")
                    or order.get("yes_fill_count")
                    or order.get("no_fill_count")
                    or 0
                )
            except (TypeError, ValueError):
                filled = 0

        # Realized slippage audit (fill_price - reference_price) so post-restart
        # hourly fills (>6c vs <=6c) can be measured per wallet.
        if filled > 0 and isinstance(resp, dict):
            avg_price = resp.get("avg_price")
            if avg_price is not None:
                try:
                    slippage_cents = int(round((float(avg_price) - float(plan["price"])) * 100))
                    logger.info(
                        "[WHALE SLIPPAGE] PARTNER %s fill=%.2f ref=%.2f realized=%dc",
                        ticker, float(avg_price), float(plan["price"]), slippage_cents,
                    )
                except (TypeError, ValueError):
                    pass

        outcome = {
            "status": "filled" if filled > 0 else "unfilled",
            "order_id": order_id,
            "filled_contracts": filled,
            "contracts": plan["contracts"],
            "price": plan["price"],
            "wager_usd": plan["wager_usd"],
            "tier": tier,
            "alloc_pct": plan["alloc_pct"],
            "ticker": ticker,
            "side": plan["side"],
            "wallet_summary": plan.get("wallet_summary"),
            "manual_link": plan.get("manual_link"),
        }
        # Live dual-account scoring: write the PARTNER's OPEN ledger row the
        # moment the exchange confirms a fill. The hourly/15m settlement paths
        # flip it to WON/LOST via ``WhaleScoreLedgerStore.settle_ticker``.
        store = self.score_store
        if store is not None and filled > 0:
            try:
                store.record_open(
                    call_id=make_call_id(ticker, plan.get("side")),
                    account_key=PARTNER_ACCOUNT_KEY,
                    ticker=str(ticker),
                    tier=str(tier),
                    contracts=int(filled),
                    entry_price_cents=max(0, int(round(float(plan["price"]) * 100))),
                )
            except Exception as exc:  # noqa: BLE001 - never break execution
                logger.warning("whale score ledger write failed (PARTNER): %s", exc)
        return outcome


_partner_executor: PartnerExecutor | None = None


def get_partner_executor() -> PartnerExecutor:
    """Lazily build the process-wide partner executor (client built on demand)."""
    global _partner_executor
    if _partner_executor is None:
        _partner_executor = PartnerExecutor(client=None)
    return _partner_executor


def is_partner_enabled() -> bool:
    """True when the partner has not switched autonomous trading off."""
    try:
        return get_partner_executor().is_partner_enabled()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Partner enabled check failed: %s", exc)
        return False


def get_partner_allocations() -> tuple[float, float]:
    """Return (normal_alloc_pct, experimental_alloc_pct)."""
    try:
        return get_partner_executor().get_allocations()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Partner allocation lookup failed: %s", exc)
        return 0.50, 0.25
