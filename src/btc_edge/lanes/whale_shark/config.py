"""Isolated Whale Shark configuration.

Loads from the lane's OWN ``whale_shark_config.yaml`` — NEVER ``config/config.yaml``.
All risk/fee knobs live here so the lane can be tuned without touching any other
bot. ``wallet_risk_pct`` is always clamped to ``max_wallet_risk_pct`` on load.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from btc_edge.lanes.whale_shark.lane_status import LaneStatus

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "whale_shark_config.yaml"
LEDGER_DB_PATH = "data/whale_shark_ledger.db"

# Read-only research datasets (opened with mode=ro by research.dataset).
CLEAN_DATASET_DB = "data/whale_shark_clean_dataset.db"
KNIGHTS_SIGNALS_DB = "data/brain_dataset.db"


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "on"}
    return default


@dataclass(slots=True)
class WhaleSharkConfig:
    """Every Whale Shark knob, isolated from the rest of the platform."""

    lane_status: LaneStatus = LaneStatus.UNDER_DEVELOPMENT
    paper_mode: bool = True

    wallet_risk_pct: float = 2.0
    max_wallet_risk_pct: float = 5.0
    max_open_exposure_pct: float = 10.0
    daily_max_loss_pct: float = 0.15
    max_positions_per_window: int = 1

    taker_fee_rate: float = 0.07
    maker_fee_rate: float = 0.0

    edges: dict[str, bool] = field(default_factory=dict)
    max_spot_staleness_ms: int = 3000

    def __post_init__(self) -> None:
        # Fail-closed clamps: risk can never exceed the hard ceiling, and a
        # malformed lane_status degrades to UNDER_DEVELOPMENT.
        self.lane_status = LaneStatus.coerce(self.lane_status)
        self.max_wallet_risk_pct = max(0.0, float(self.max_wallet_risk_pct))
        self.wallet_risk_pct = max(
            0.0, min(float(self.wallet_risk_pct), self.max_wallet_risk_pct)
        )
        self.max_open_exposure_pct = max(0.0, float(self.max_open_exposure_pct))
        self.daily_max_loss_pct = max(0.0, float(self.daily_max_loss_pct))
        self.max_positions_per_window = max(1, int(self.max_positions_per_window))

    @property
    def live_execution_allowed(self) -> bool:
        """The ONLY place that may authorize a live order: LIVE and not paper."""
        return self.lane_status.is_live and not self.paper_mode

    @classmethod
    def from_dict(cls, data: Any) -> "WhaleSharkConfig":
        d = data if isinstance(data, dict) else {}
        edges_raw = d.get("edges") or {}
        edges = {
            str(k): _as_bool(v, False)
            for k, v in (edges_raw.items() if isinstance(edges_raw, dict) else [])
        }
        return cls(
            lane_status=LaneStatus.coerce(d.get("lane_status")),
            paper_mode=_as_bool(d.get("paper_mode"), True),
            wallet_risk_pct=float(d.get("wallet_risk_pct", 2.0)),
            max_wallet_risk_pct=float(d.get("max_wallet_risk_pct", 5.0)),
            max_open_exposure_pct=float(d.get("max_open_exposure_pct", 10.0)),
            daily_max_loss_pct=float(d.get("daily_max_loss_pct", 0.15)),
            max_positions_per_window=int(d.get("max_positions_per_window", 1)),
            taker_fee_rate=float(d.get("taker_fee_rate", 0.07)),
            maker_fee_rate=float(d.get("maker_fee_rate", 0.0)),
            edges=edges,
            max_spot_staleness_ms=int(d.get("max_spot_staleness_ms", 3000)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane_status": self.lane_status.value,
            "paper_mode": self.paper_mode,
            "wallet_risk_pct": self.wallet_risk_pct,
            "max_wallet_risk_pct": self.max_wallet_risk_pct,
            "max_open_exposure_pct": self.max_open_exposure_pct,
            "daily_max_loss_pct": self.daily_max_loss_pct,
            "max_positions_per_window": self.max_positions_per_window,
            "taker_fee_rate": self.taker_fee_rate,
            "maker_fee_rate": self.maker_fee_rate,
            "edges": dict(self.edges),
            "max_spot_staleness_ms": self.max_spot_staleness_ms,
            "live_execution_allowed": self.live_execution_allowed,
        }


def load_config(path: str | Path | None = None) -> WhaleSharkConfig:
    """Load the isolated Whale Shark config (defaults if the file is absent)."""
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not cfg_path.exists():
        return WhaleSharkConfig()
    with cfg_path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    return WhaleSharkConfig.from_dict(data)


__all__ = [
    "CLEAN_DATASET_DB",
    "DEFAULT_CONFIG_PATH",
    "KNIGHTS_SIGNALS_DB",
    "LEDGER_DB_PATH",
    "WhaleSharkConfig",
    "load_config",
]
