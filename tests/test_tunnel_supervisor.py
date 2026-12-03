"""Tests for the built-in reverse-SSH tunnel supervisor."""

from __future__ import annotations

import asyncio
from typing import Any

from btc_edge.execution.tunnel_supervisor import (
    DOWN_ALERT_MIN_INTERVAL_S,
    ReverseSshTunnelSupervisor,
    TunnelConfig,
)


def _make_sup(alerter: Any = None) -> tuple[ReverseSshTunnelSupervisor, list[str]]:
    """Build a supervisor whose ``_alert`` is captured synchronously."""
    sup = ReverseSshTunnelSupervisor(config=TunnelConfig(), alerter=alerter)
    captured: list[str] = []

    async def _capture(text: str) -> None:
        captured.append(text)

    sup._alert = _capture  # type: ignore[method-assign]
    return sup, captured


# --- pure helpers ----------------------------------------------------------


def test_classify_reason():
    assert ReverseSshTunnelSupervisor._classify_reason("client_loop: send disconnect: Connection reset") == "Connection reset"
    assert ReverseSshTunnelSupervisor._classify_reason("ssh: connect to host 216.128.145.39 port 22: Connection timed out") == "Connection timed out"
    assert ReverseSshTunnelSupervisor._classify_reason("connect to host port 22: Connection refused") == "Connection refused"
    assert ReverseSshTunnelSupervisor._classify_reason("Warning: remote port forwarding failed for listen port 4555") == "Remote port already in use"
    assert ReverseSshTunnelSupervisor._classify_reason("Permission denied (publickey).") == "Permission denied (auth)"


def test_ssh_argv_has_required_flags():
    sup = ReverseSshTunnelSupervisor(config=TunnelConfig())
    argv = sup._ssh_argv()
    joined = " ".join(argv)
    for flag in (
        "-N",
        "BatchMode=yes",
        "ExitOnForwardFailure=yes",
        "ServerAliveInterval=15",
        "ServerAliveCountMax=3",
        "ConnectTimeout=10",
        "StrictHostKeyChecking=accept-new",
        "-R",
        "127.0.0.1:4555:127.0.0.1:4555",
        "rdpuser@216.128.145.39",
    ):
        assert flag in joined, f"missing {flag} in {joined}"


def test_backoff_grows_exponentially_and_resets():
    sup = ReverseSshTunnelSupervisor(config=TunnelConfig())
    first = sup._next_backoff()
    second = sup._next_backoff()
    third = sup._next_backoff()
    assert second >= first
    assert third >= second
    sup._reset_backoff()
    assert sup._backoff_s == 2.0


def test_snapshot_keys():
    sup = ReverseSshTunnelSupervisor(config=TunnelConfig())
    snap = sup.snapshot()
    for key in ("up", "target", "local", "last_error", "last_transition_ts", "reconnect_attempts", "backoff_s"):
        assert key in snap, key
    assert snap["target"] == "rdpuser@216.128.145.39:4555"
    assert snap["local"] == "127.0.0.1:4555"


# --- state transitions + alerts --------------------------------------------


def test_mark_down_transitions_state_and_alerts():
    sup, captured = _make_sup()
    asyncio.run(sup._mark_down("Connection reset"))
    assert sup.up is False
    assert sup.last_error == "Connection reset"
    assert sup._dropped_before is True
    assert len(captured) == 1
    assert "TUNNEL DOWN" in captured[0]
    assert "Connection reset" in captured[0]
    assert "rdpuser@216.128.145.39:4555" in captured[0]


def test_down_alert_is_debounced():
    sup, captured = _make_sup()
    asyncio.run(sup._mark_down("Connection reset"))
    # Second drop within the debounce window -> no additional alert.
    asyncio.run(sup._mark_down("Connection reset"))
    assert len(captured) == 1


def test_mark_up_initial_no_recovery_alert():
    sup, captured = _make_sup()
    asyncio.run(sup._mark_up())
    assert sup.up is True
    assert captured == []  # first connect is not a "recovery"


def test_mark_up_after_drop_alerts_recovery():
    sup, captured = _make_sup()
    sup._dropped_before = True
    asyncio.run(sup._mark_up())
    assert sup.up is True
    assert len(captured) == 1
    assert "TUNNEL RECOVERED" in captured[0]


def test_alert_with_retry_delivers_to_alerter():
    class FakeAlerter:
        enabled = True

        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send_dm(self, text: str) -> bool:
            self.sent.append(text)
            return True

    alerter = FakeAlerter()
    sup = ReverseSshTunnelSupervisor(config=TunnelConfig(), alerter=alerter)
    asyncio.run(sup._alert_with_retry("🔴 test"))
    assert alerter.sent == ["🔴 test"]


def test_alert_with_retry_retries_then_drops():
    class FlakyAlerter:
        enabled = True

        def __init__(self) -> None:
            self.calls = 0

        async def send_dm(self, text: str) -> bool:
            self.calls += 1
            raise RuntimeError("network down")

    alerter = FlakyAlerter()
    sup = ReverseSshTunnelSupervisor(config=TunnelConfig(), alerter=alerter)
    asyncio.run(sup._alert_with_retry("x"))
    # 3 attempts, then drop without raising.
    assert alerter.calls == 3
