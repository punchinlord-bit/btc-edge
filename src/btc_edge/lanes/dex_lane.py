"""SOL / XRP DEX learning lanes (Phantom / Ripple) — fully sandboxed from the BTC core.

Each lane has a hardcoded $0.10-$0.40 per-trade cap, a max-slippage gate, and an
RPC-timeout watchdog so volatile alt/meme liquidity can never trap a test order or
bleed capital/threads into the primary BTC lane. Execution is DRY-RUN by default
(it builds + validates the swap intent without broadcasting a real on-chain tx);
pass ``live=True`` + a wallet key to enable real routing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from btc_edge.lanes.lane import Lane, LaneBrain, LaneResult, LaneSizing, LaneTag

logger = logging.getLogger(__name__)

LEARNING_MIN_STAKE = 0.10
LEARNING_MAX_STAKE = 0.40


@dataclass(slots=True, frozen=True)
class DexLaneConfig:
    asset: str  # "SOL" | "XRP"
    tag: LaneTag
    rpc_url: str
    max_slippage_bps: int = 50  # 0.5%
    rpc_timeout: float = 5.0
    sizing: LaneSizing = LaneSizing(LEARNING_MIN_STAKE, LEARNING_MAX_STAKE)


class DexLane(Lane):
    """A Phantom/DEX learning lane with slippage + RPC-timeout safety rails."""

    def __init__(
        self,
        *,
        cfg: DexLaneConfig,
        brain: LaneBrain | None = None,
        wallet_key: str | None = None,
        live: bool = False,
    ) -> None:
        super().__init__(cfg.asset.lower() + "-dex", cfg.tag, cfg.asset, cfg.sizing, brain)
        self.cfg = cfg
        self.wallet_key = wallet_key
        self.live = live
        self._last_quote: dict[str, Any] = {}

    def register_into_state(self, state: Any) -> None:
        """Register this lane's active liquidity pair into the central desk state.

        Writes ``{asset, tag, rpc_url, min/max stake, enabled}`` under
        ``state.dex_lanes[lane_id]`` so the Telegram dispatcher and dashboard can
        format this lane without a 15m-schema filter dropping it.
        """
        if state is None:
            return
        if not hasattr(state, "dex_lanes"):
            state.dex_lanes = {}
        state.dex_lanes[self.lane_id] = {
            "asset": self.asset,
            "tag": str(self.tag),
            "rpc_url": self.cfg.rpc_url,
            "min_stake": self.sizing.min_stake,
            "max_stake": self.sizing.max_stake,
            "enabled": self.enabled,
        }

    async def check_rpc(self) -> bool:
        """Ping the lane's RPC endpoint; disable the lane (sandbox) on timeout."""
        import httpx

        try:
            async with httpx.AsyncClient(timeout=self.cfg.rpc_timeout) as client:
                resp = await client.get(self.cfg.rpc_url)
                ok = resp.status_code < 500
        except Exception as exc:  # noqa: BLE001 - RPC timeout/conn error
            ok = False
            self.disable(f"RPC unreachable: {exc}")
            logger.warning("%s RPC check failed: %s", self.tag, exc)
        if ok and not self.enabled:
            self.enable()
        return ok

    def estimate_slippage_bps(self, amount: float, quote: dict[str, Any] | None = None) -> int:
        """Estimate slippage in basis points from the last quote (conservative)."""
        q = quote or self._last_quote
        if not q:
            return self.cfg.max_slippage_bps
        base = float(q.get("bid") or q.get("price") or 0.0)
        depth = float(q.get("depth") or 0.0)
        if base <= 0 or depth <= 0:
            return self.cfg.max_slippage_bps
        impact = (amount / (base * depth)) * 10000.0
        return int(min(self.cfg.max_slippage_bps * 2, impact + 5.0))

    async def execute(
        self,
        side: str,
        amount: float,
        *,
        quote: dict[str, Any] | None = None,
    ) -> LaneResult:
        """Route a $0.10-$0.40 learning order through this lane (sandboxed)."""
        if not self.enabled:
            return LaneResult(
                self.lane_id, self.tag, self.asset, side, amount, "REJECTED",
                detail=self._last_error or "lane disabled",
            )
        if not self.sizing.in_bounds(amount):
            self.disable(f"stake ${amount:.2f} outside band")
            return LaneResult(
                self.lane_id, self.tag, self.asset, side, amount, "REJECTED",
                detail="stake out of band",
            )

        if quote:
            self._last_quote = quote
        slippage_bps = self.estimate_slippage_bps(amount, quote)
        if slippage_bps > self.cfg.max_slippage_bps:
            return LaneResult(
                self.lane_id, self.tag, self.asset, side, amount, "REJECTED",
                slippage=slippage_bps / 10000.0,
                detail=f"slippage {slippage_bps}bps > {self.cfg.max_slippage_bps}bps",
            )

        score = self.brain.score(self._features(side, amount))
        if not self.live:
            return LaneResult(
                self.lane_id, self.tag, self.asset, side, amount, "DRY_RUN",
                score=score, slippage=slippage_bps / 10000.0,
                detail=f"swap {amount:.2f} {self.asset} {side} @ {slippage_bps}bps (dry-run)",
            )

        try:
            result = await self._broadcast(side, amount, slippage_bps)
        except Exception as exc:  # noqa: BLE001 - lane failure is sandboxed
            self.disable(f"broadcast failed: {exc}")
            return LaneResult(
                self.lane_id, self.tag, self.asset, side, amount, "ERROR",
                detail=str(exc)[:160],
            )
        return LaneResult(
            self.lane_id, self.tag, self.asset, side, amount, "EXECUTED",
            score=score, slippage=slippage_bps / 10000.0, detail=result or "broadcast ok",
        )

    def _features(self, side: str, amount: float) -> dict[str, float]:
        """This lane's own feature snapshot (no BTC sentiment leaks in)."""
        q = self._last_quote
        return {
            "orderflow": float(q.get("orderflow", 0.5)) if q else 0.5,
            "book_depth": float(q.get("depth", 0.0)) if q else 0.0,
            "momentum": float(q.get("momentum", 0.0)) if q else 0.0,
            "notional": amount / self.sizing.max_stake,
        }

    async def _broadcast(self, side: str, amount: float, slippage_bps: int) -> str:
        """Broadcast a real on-chain route (Phantom/Solana or Ripple).

        This is the single point where a real DEX SDK would be invoked. It fails
        cleanly (raising) if the wallet key or SDK is missing, so a misconfigured
        learning lane can never take down the process.
        """
        del slippage_bps
        if not self.wallet_key:
            raise RuntimeError(
                f"{self.tag} no wallet key (set {self.asset.upper()}_PRIVATE_KEY)"
            )
        raise RuntimeError(
            f"{self.tag} live DEX routing requires the {self.asset} SDK (not configured)"
        )
