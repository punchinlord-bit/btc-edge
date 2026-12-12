"""KAIDONNO (Wallet 3) Kalshi executor — 1:1 parity with the PARTNER wallet.

The KAIDONNO wallet (``@kaidonno``) is a STATIC, ``.env``-configured third
execution lane. It reuses the production ``KalshiSigner`` + ``KalshiClient``
order path so its orders are driven by exactly the same signed-request code as
the primary account, while remaining a completely separate wallet.

Deliberately NOT the same thing as :mod:`btc_edge.shipmate_vault`
---------------------------------------------------------------
``shipmate_vault`` is the DYNAMIC Tier-3 multi-tenant pool where community
members self-onboard from Telegram. This module is the STATIC third wallet whose
credentials live in ``.env`` under ``KALSHI_KAIDONNO_*``. The two never share
state, keys or client instances.

Fault isolation
---------------
Every method here is wrapped so a dead key, an empty wallet or a hung HTTP call
can never raise into the whale pipeline or delay the ADMIN/PARTNER lanes.
"""

from __future__ import annotations

import logging
import math
import os
from typing import Any

from btc_edge.execution.exposure_lock import (
    DEFAULT_TICKER_LOCK_TTL_SEC,
    KAIDONNO_ACCOUNT_ID,
    LANE_KINGS,
    acquire_directional_lease,
    release_directional_lease_if_unfilled,
    release_ticker_lock,
    try_acquire_ticker_lock,
)
from btc_edge.kings_picks.account_guards import kings_flip_active
from btc_edge.kings_picks.links import kalshi_market_link
from btc_edge.kings_picks.wallet_store import (
    KAIDONNO_ACCOUNT_KEY,
    call_scale,
    contracts_for,
    make_call_id,
)

logger = logging.getLogger(__name__)

DEMO_BASE_URL = "https://external-api.demo.kalshi.co/trade-api/v2"
LIVE_BASE_URL = "https://external-api.kalshi.com/trade-api/v2"


def _kaidonno_credentials() -> tuple[str, str]:
    """Resolve KAIDONNO key id + private key from OS env, then ``.env`` Settings.

    ``os.getenv`` cannot see values that only live in ``.env`` (pydantic-settings
    reads that file), so fall back to ``get_settings()`` exactly like
    ``build_kalshi_signer_from_env`` does for the primary account.
    """
    key_id = (os.getenv("KALSHI_KAIDONNO_API_KEY_ID") or "").strip()
    private_key = (os.getenv("KALSHI_KAIDONNO_PRIVATE_KEY") or "").strip()
    if key_id and private_key:
        return key_id, private_key
    try:
        from btc_edge.config import get_settings

        s = get_settings()
        key_id = key_id or (getattr(s, "kalshi_kaidonno_api_key_id", "") or "").strip()
        private_key = (
            private_key or (getattr(s, "kalshi_kaidonno_private_key", "") or "").strip()
        )
    except Exception as exc:  # noqa: BLE001 - config must never break execution
        logger.warning("Kaidonno settings lookup failed: %s", exc)
    if key_id and private_key:
        return key_id, private_key
    # ``.env`` empty: fall back to the member's OWN Barbossa-verified key (the
    # encrypted static-wallet slot), so a Telegram sync needs no restart.
    try:
        from btc_edge.accounts.static_wallet_credentials import resolve

        slot = resolve(KAIDONNO_ACCOUNT_KEY)
    except Exception as exc:  # noqa: BLE001 - a broken slot fails closed
        logger.warning("Kaidonno static slot lookup failed: %s", type(exc).__name__)
        slot = None
    if slot is not None:
        return slot
    return key_id, private_key


def kaidonno_base_url() -> str:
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


def build_kaidonno_signer() -> Any | None:
    """Build a KalshiSigner for the KAIDONNO wallet (Ed25519 or RSA-PSS).

    ``KalshiSigner`` auto-detects the key type from the loaded PEM, so the
    PKCS#8 Ed25519 key issued for this wallet signs with the raw
    ``timestamp+method+path`` message while a legacy RSA key keeps PSS.
    """
    key_id, private_key = _kaidonno_credentials()
    if not key_id or not private_key:
        return None
    from btc_edge.connectors.kalshi_client import KalshiSigner

    return KalshiSigner(key_id, private_key)


def build_kaidonno_client() -> Any | None:
    """Build an isolated KalshiClient bound to the KAIDONNO credentials."""
    signer = build_kaidonno_signer()
    if signer is None:
        return None
    from btc_edge.connectors.kalshi_client import KalshiClient

    return KalshiClient(signer=signer, base_url=kaidonno_base_url(), account_label="KAIDONNO")


async def kaidonno_fetch_balance(client: Any | None) -> tuple[float, float]:
    """Return ``(equity, cash)`` for the KAIDONNO wallet (0.0, 0.0 on failure)."""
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
    except Exception as exc:  # noqa: BLE001 - a balance read must never raise
        logger.error("Failed to fetch kaidonno balance: %s", exc)
    return 0.0, 0.0


class KaidonnoWalletExecutor:
    """Executes THE BLACK PEARL whale signals on the KAIDONNO's isolated Kalshi wallet.

    The same planning / sizing / submission contract as every member executor,
    so each wallet gets identical behaviour without forking the order path.

    Subclassing contract
    --------------------
    ``ACCOUNT_KEY``, ``ACCOUNT_ID``, :meth:`_build_client`,
    :meth:`_get_state_store`, :meth:`is_enabled` and :meth:`get_allocations` are
    the ONLY account-specific seams. A per-user tenant executor (e.g.
    ``SkubycxWalletExecutor``) overrides exactly those and inherits the entire
    fault-isolated planning / sizing / submission path unchanged.
    """

    ACCOUNT_KEY: str = KAIDONNO_ACCOUNT_KEY
    ACCOUNT_ID: str = KAIDONNO_ACCOUNT_ID

    def __init__(
        self,
        client: Any | None = None,
        wallet_config_store: Any = None,
        score_store: Any = None,
    ) -> None:
        self.client = client
        self._state_store = None
        # Per-account wallet personalization + live scoring for the KAIDONNO
        # wallet. ``None`` keeps the legacy ``equity x alloc_pct`` sizing so
        # offline callers/tests are unaffected; the engine injects the shared
        # SQLite stores so production runs the locked-bankroll math.
        self.wallet_config_store = wallet_config_store
        self.score_store = score_store

    def _build_client(self) -> Any | None:
        """Build this account's isolated KalshiClient (overridden by subclasses)."""
        return build_kaidonno_client()

    def _get_state_store(self):
        if self._state_store is None:
            from btc_edge.kings_picks.kaidonno_state import get_kaidonno_state_store

            self._state_store = get_kaidonno_state_store()
        return self._state_store

    def is_enabled(self) -> bool:
        """True when this account has not switched autonomous trading off."""
        return self._get_state_store().get().enabled

    def is_kaidonno_enabled(self) -> bool:
        """Backward-compatible alias for :meth:`is_enabled`."""
        return self.is_enabled()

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
        """Locked-bankroll sizing for the KAIDONNO wallet.

        ``locked_reserve_pct`` of the *peak* balance is fenced off and never
        spent; only the tradable remainder is risked, scaled by ``base_unit_pct``
        x tier allocation x the whale's own confidence. ``max_bet_usd`` from the
        KAIDONNO state remains a hard dollar cap on top of the locked math.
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
            self.ACCOUNT_KEY,
            bankroll_cents,
            tier=tier,
            scale=call_scale(signal, contract_price),
            cash_cents=cash_cents,
            hourly=_is_hourly_whale_call(signal),
        )
        price_cents = max(1, int(round(contract_price * 100)))
        # 1-contract minimum floor: a valid call must never silently round to zero
        # when the KAIDONNO can still afford one contract above its vault floor.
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
        """Compute the order the KAIDONNO would place, without sending it.

        ``hard_max_price_cents`` is the ACCEPTED CEILING the dual executor
        resolved for this call (whale entry cap + slippage, clamped by the risk
        ceiling). It travels into ``submit_guaranteed_order`` so the KAIDONNO's
        taker retry ladder can chase the book up to the whale's own cap instead
        of being pinned to the starting ask.
        """
        side = "yes" if getattr(signal, "side", "yes") == "yes" else "no"
        resolved_alloc = self._resolve_alloc(tier, alloc_pct)
        manual_link = kalshi_market_link(ticker)
        if not self.is_enabled():
            return {
                "status": "disabled",
                "reason": "Kaidonno account is disabled",
                "manual_link": manual_link,
                "account": self.ACCOUNT_KEY,
            }
        if self.client is None:
            self.client = self._build_client()
        if self.client is None:
            return {
                "status": "error",
                "error": "Kaidonno client not configured",
                "manual_link": manual_link,
                "account": self.ACCOUNT_KEY,
            }
        # Never infer spendable cash from a cached balance or an incomplete order
        # list. This interface requires a snapshot provider that explicitly verifies
        # settlement and all resting collateral, otherwise trading fails closed.
        provider = getattr(self.client, "get_verified_liquid_cash", None)
        if provider is None:
            return {
                "status": "error",
                "error": "verified liquid cash unavailable",
                "manual_link": manual_link,
                "account": self.ACCOUNT_KEY,
            }
        try:
            cash = float(await provider())
        except Exception as exc:  # noqa: BLE001 - fault isolation
            logger.warning("Kaidonno liquid cash verification failed: %s", exc)
            return {
                "status": "error",
                "error": "verified liquid cash unavailable",
                "manual_link": manual_link,
                "account": self.ACCOUNT_KEY,
            }
        if (
            not math.isfinite(cash)
            or cash <= 0
            or not math.isfinite(float(price))
            or not 0 < price < 1
        ):
            return {
                "status": "skipped",
                "reason": "invalid cash or price",
                "manual_link": manual_link,
                "account": self.ACCOUNT_KEY,
            }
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
                    "account": self.ACCOUNT_KEY,
                }
            contracts = int(locked["contracts"])
            wager_usd = float(locked["wager_usd"])
            contract_price = float(locked["contract_price"])
        else:
            contracts, wager_usd, contract_price = self._plan_sizing(
                equity, cash, price, resolved_alloc
            )
        if contracts < 1:
            return {
                "status": "skipped",
                "reason": "Insufficient balance for minimum bet",
                "wallet_summary": wallet_summary,
                "manual_link": manual_link,
                "account": self.ACCOUNT_KEY,
            }
        return {
            "status": "planned",
            "account": self.ACCOUNT_KEY,
            "tier": tier,
            "alloc_pct": resolved_alloc,
            "contracts": contracts,
            "wager_usd": wager_usd,
            "price": contract_price,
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
        """Plan + fire the KAIDONNO order. Never raises (fault-isolated)."""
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

        client = self.client or self._build_client()
        if client is None:
            return {
                "status": "error",
                "error": "Kaidonno client not configured",
                "account": self.ACCOUNT_KEY,
            }

        # Zero-leakage KAIDONNO-account ticker lease. Every wallet holds its OWN
        # lease on the same ticker (see dual_executor), so all
        # three wallets can fire the same whale signal in parallel while this
        # account never double-submits on one contract. Released in ``finally``.
        lease_owner: str | None = None
        if ticker:
            lease_owner = try_acquire_ticker_lock(
                self.ACCOUNT_ID, ticker, ttl_sec=DEFAULT_TICKER_LOCK_TTL_SEC
            )
            if lease_owner is None:
                logger.info(
                    "kaidonno submit skipped: ticker lease held by another submitter: %s",
                    ticker,
                )
                return {
                    "status": "skipped",
                    "reason": "ticker_lease_held",
                    "ticker": ticker,
                    "tier": tier,
                    "account": self.ACCOUNT_KEY,
                }
        # Shared cross-lane DIRECTIONAL lease (P1-8): this wallet may never hold
        # the OPPOSITE side of another lane (Shark / Kraken) on the same ticker.
        # Kept after a fill until the window closes; released only on a
        # CONFIRMED zero fill (never on an ambiguous timeout / 5xx).
        dir_owner: str | None = None
        if ticker:
            dir_owner, dir_reason = acquire_directional_lease(
                self.ACCOUNT_KEY, ticker, plan.get("side"), LANE_KINGS, flip=kings_flip_active()
            )
            if dir_owner is None:
                if lease_owner is not None:
                    release_ticker_lock(self.ACCOUNT_ID, ticker, lease_owner)
                logger.info(
                    "kaidonno submit skipped: %s on %s %s", dir_reason, self.ACCOUNT_KEY, ticker
                )
                return {
                    "status": "skipped",
                    "reason": dir_reason,
                    "error": dir_reason,
                    "ticker": ticker,
                    "tier": tier,
                    "account": self.ACCOUNT_KEY,
                }
        try:
            # ZERO-CONTRACT GUARD: never transmit a 0-contract order.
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
                if plan.get("cash") is not None:
                    try:
                        available = f"${float(plan.get('cash')):,.2f}"
                    except (TypeError, ValueError):
                        available = "unknown"
                logger.info(
                    "kaidonno submit SKIPPED: %s — 0 contracts, %s available for %dc",
                    ticker,
                    available,
                    price_cents,
                )
                # Nothing was transmitted: the directional lease is safe to drop.
                release_directional_lease_if_unfilled(
                    self.ACCOUNT_KEY, ticker, dir_owner, never_sent=True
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
                    "account": self.ACCOUNT_KEY,
                    "manual_link": plan.get("manual_link"),
                }
            # The ACCEPTED CEILING (whale cap + slippage), never the bare starting
            # ask. Pinning the hard max to the starting price breaks the taker
            # retry ladder at offset 1.
            try:
                from btc_edge.kings_picks.dual_executor import _hard_max_cents_for
            except Exception:  # noqa: BLE001 - an import must never block a submit
                _hard_max_cents_for = None  # type: ignore[assignment]
            if _hard_max_cents_for is not None:
                hard_max_cents = _hard_max_cents_for(plan)
            else:
                try:
                    hard_max_cents = max(
                        1, min(99, int(round(float(plan["price"]) * 100)))
                    )
                except (TypeError, ValueError):
                    hard_max_cents = 1
            # WIDENED LADDER: chase the full distance up to the accepted ceiling
            # (whale cap + slippage), not the default 6-cent cap. When the live ask
            # has moved between resolve and submit, a 6-cent ladder can land short of
            # a fill and read "no liquidity" on a call that should have executed.
            try:
                price_cents = max(1, int(round(float(plan["price"]) * 100)))
            except (TypeError, ValueError):
                price_cents = 1
            max_chase_cents = max(1, min(99, hard_max_cents - price_cents))
            # IOC-FIRST: submit_instant_ioc_entry never rests, so the
            # ``status=resting, cancel_status=none`` trap can never fire (it killed
            # hourly KXBTCD whale entries). Fall back to the legacy maker/taker
            # ladder only when the client predates IOC support.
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
                    lane="kaidonno",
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
            release_directional_lease_if_unfilled(self.ACCOUNT_KEY, ticker, dir_owner, exc=exc)
            # NEVER swallow the real reason: type + message + HTTP status + raw
            # Kalshi body all travel with the outcome so "unknown error" is gone.
            try:
                from btc_edge.kings_picks.dual_executor import _exception_detail

                detail = _exception_detail(exc)
            except Exception:  # noqa: BLE001 - diagnostics must never raise
                detail = str(exc)[:160]
            logger.error("Kaidonno order failed for %s: %s", ticker, detail)
            return {
                "status": "unfilled",
                "error": detail,
                "message": detail,
                "ticker": ticker,
                "tier": tier,
                "account": self.ACCOUNT_KEY,
                "manual_link": plan.get("manual_link"),
            }
        finally:
            if lease_owner is not None:
                release_ticker_lock(self.ACCOUNT_ID, ticker, lease_owner)

        # Release the directional lease ONLY on a confirmed zero fill.
        release_directional_lease_if_unfilled(self.ACCOUNT_KEY, ticker, dir_owner, resp=resp)

        filled = 0
        order_id = None
        if isinstance(resp, dict):
            order = resp.get("order") if isinstance(resp.get("order"), dict) else resp
            order_id = order.get("order_id")
            from btc_edge.connectors.kalshi_client import order_fill_snapshot

            filled = order_fill_snapshot(resp)["filled"]  # V2 fill_count_fp aware

        # Realized slippage audit (fill_price - reference_price) per wallet.
        if filled > 0 and isinstance(resp, dict):
            avg_price = resp.get("avg_price")
            if avg_price is not None:
                try:
                    slippage_cents = int(round((float(avg_price) - float(plan["price"])) * 100))
                    logger.info(
                        "[WHALE SLIPPAGE] %s %s fill=%.2f ref=%.2f realized=%dc",
                        self.ACCOUNT_KEY, ticker, float(avg_price),
                        float(plan["price"]), slippage_cents,
                    )
                except (TypeError, ValueError):
                    pass

        outcome = {
            "status": "filled" if filled > 0 else "unfilled",
            "account": self.ACCOUNT_KEY,
            "order_id": order_id,
            "filled_contracts": filled,
            "filled": filled,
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
        # Live third-account scoring: write the KAIDONNO's OPEN ledger row the
        # moment the exchange confirms a fill. The settlement paths flip it to
        # WON/LOST via ``WhaleScoreLedgerStore.settle_ticker``.
        store = self.score_store
        if store is not None and filled > 0:
            try:
                store.record_open(
                    call_id=make_call_id(ticker, plan.get("side")),
                    account_key=self.ACCOUNT_KEY,
                    ticker=str(ticker),
                    tier=str(tier),
                    contracts=int(filled),
                    entry_price_cents=max(0, int(round(float(plan["price"]) * 100))),
                )
            except Exception as exc:  # noqa: BLE001 - never break execution
                logger.warning("whale score ledger write failed (KAIDONNO): %s", exc)
        return outcome


_kaidonno_executor: KaidonnoWalletExecutor | None = None


def get_kaidonno_executor() -> KaidonnoWalletExecutor:
    """Lazily build the process-wide KAIDONNO executor (client built on demand)."""
    global _kaidonno_executor
    if _kaidonno_executor is None:
        _kaidonno_executor = KaidonnoWalletExecutor(client=None)
    return _kaidonno_executor


def is_kaidonno_enabled() -> bool:
    """True when the KAIDONNO has not switched autonomous trading off."""
    try:
        return get_kaidonno_executor().is_kaidonno_enabled()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Kaidonno enabled check failed: %s", exc)
        return False


def get_kaidonno_allocations() -> tuple[float, float]:
    """Return (normal_alloc_pct, experimental_alloc_pct)."""
    try:
        return get_kaidonno_executor().get_allocations()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Kaidonno allocation lookup failed: %s", exc)
        return 0.50, 0.25


__all__ = [
    "DEMO_BASE_URL",
    "LIVE_BASE_URL",
    "KaidonnoWalletExecutor",
    "build_kaidonno_client",
    "build_kaidonno_signer",
    "get_kaidonno_allocations",
    "get_kaidonno_executor",
    "is_kaidonno_enabled",
    "kaidonno_base_url",
    "kaidonno_fetch_balance",
]
