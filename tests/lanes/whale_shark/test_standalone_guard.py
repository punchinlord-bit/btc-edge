"""The standalone runner must never reach LIVE without every confirmation."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

import pytest  # noqa: E402
import run_whale_shark_standalone as standalone  # noqa: E402

from btc_edge.lanes.whale_shark.lane_status import LaneStatus  # noqa: E402


def _args(live: bool) -> argparse.Namespace:
    return argparse.Namespace(live=live)


@pytest.mark.parametrize("flag,env", [(False, ""), (False, "YES"), (True, ""), (True, "yes")])
def test_live_needs_flag_and_exact_env_confirmation(monkeypatch, flag, env):
    monkeypatch.setenv("WHALE_SHARK_CONFIRM_LIVE", env)
    monkeypatch.setattr(standalone, "load_config", lambda: _live_cfg())
    cfg = standalone.resolve_config(_args(flag))
    assert cfg.paper_mode is True and not cfg.live_execution_allowed


def test_full_confirmation_still_requires_lane_status_live(monkeypatch):
    monkeypatch.setenv("WHALE_SHARK_CONFIRM_LIVE", "YES")
    cfg_in = _live_cfg()
    cfg_in.lane_status = LaneStatus.PAPER_TESTING
    monkeypatch.setattr(standalone, "load_config", lambda: cfg_in)
    cfg = standalone.resolve_config(_args(True))
    assert not cfg.live_execution_allowed  # the config tripwire still says no


def _live_cfg():
    from btc_edge.lanes.whale_shark.config import WhaleSharkConfig

    return WhaleSharkConfig(lane_status=LaneStatus.LIVE, paper_mode=False)
