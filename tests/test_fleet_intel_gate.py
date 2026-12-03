"""Regression: Fleet Intelligence / Crow's Nest must be OFF by default and must
never spam (cooldown + content-change + no-empty gates)."""

from __future__ import annotations

from btc_edge.anchor15 import collector_daemon as cd
from btc_edge.anchor15.digests import Digest


def _reset_gate(monkeypatch) -> None:
    monkeypatch.setattr(cd, "_last_edition_ts", 0.0)
    monkeypatch.setattr(cd, "_last_edition_hash", "")


def test_fleet_intel_disabled_by_default(monkeypatch):
    monkeypatch.delenv("ENABLE_FLEET_INTEL_BROADCAST", raising=False)
    assert cd.fleet_intel_enabled() is False
    # With the default config, the edition gate is blocked.
    allowed, reason = cd._broadcast_edition_allowed([], 0.0)
    assert allowed is False
    assert reason == "fleet_intel_disabled"


def test_fleet_intel_no_new_digests_when_enabled(monkeypatch):
    monkeypatch.setenv("ENABLE_FLEET_INTEL_BROADCAST", "true")
    _reset_gate(monkeypatch)
    # Even when enabled, an empty digest batch must NOT post.
    allowed, reason = cd._broadcast_edition_allowed([], 1_000_000.0)
    assert allowed is False
    assert reason == "no_new_digests"


def _digests(*ids: str) -> list[Digest]:
    return [
        Digest(source_id=i, kind="news", title=i, source_ts=1_700_000_000.0)
        for i in ids
    ]


def test_fleet_intel_duplicate_digest_blocked(monkeypatch):
    monkeypatch.setenv("ENABLE_FLEET_INTEL_BROADCAST", "true")
    monkeypatch.setenv("FLEET_INTEL_MIN_INTERVAL_SEC", "1")
    _reset_gate(monkeypatch)

    batch = _digests("a", "b")
    now = 1_000_000.0
    allowed, reason = cd._broadcast_edition_allowed(batch, now)
    assert allowed is True and reason == "ok"

    # Same digest hash again (no new content) -> blocked.
    allowed2, reason2 = cd._broadcast_edition_allowed(batch, now + 100.0)
    assert allowed2 is False
    assert reason2 == "duplicate_digest"


def test_fleet_intel_min_interval_cooldown(monkeypatch):
    monkeypatch.setenv("ENABLE_FLEET_INTEL_BROADCAST", "true")
    monkeypatch.setenv("FLEET_INTEL_MIN_INTERVAL_SEC", "3600")
    _reset_gate(monkeypatch)

    batch = _digests("x")
    now = 1_000_000.0
    allowed, _ = cd._broadcast_edition_allowed(batch, now)
    assert allowed is True

    # A NEW digest arrives 30s later -> still blocked by the 1h cooldown.
    allowed2, reason2 = cd._broadcast_edition_allowed(_digests("x", "y"), now + 30.0)
    assert allowed2 is False
    assert reason2 == "min_interval_cooldown"
