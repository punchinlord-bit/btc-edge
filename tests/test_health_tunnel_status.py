"""/api/health reports a degraded tunnel instead of hiding behind status="ok"."""

from __future__ import annotations

from btc_edge.web.app import overall_health_status

BOOT = 1_000_000.0


def test_tunnel_up_is_ok():
    assert overall_health_status({"up": True, "down_for_s": 0.0}, now=BOOT + 999, boot_ts=BOOT) == ("ok", [])


def test_not_configured_never_degrades():
    assert overall_health_status({"up": None, "enabled": False}, now=BOOT + 999, boot_ts=BOOT)[0] == "ok"
    assert overall_health_status(None, now=BOOT + 999, boot_ts=BOOT)[0] == "ok"


def test_boot_grace_then_degraded_when_never_up():
    t = {"up": False, "down_for_s": 0.0}
    assert overall_health_status(t, now=BOOT + 30, boot_ts=BOOT)[0] == "ok"
    status, reasons = overall_health_status(t, now=BOOT + 61, boot_ts=BOOT)
    assert status == "degraded" and reasons[0].startswith("tunnel_down_")


def test_reconnect_grace_from_down_for():
    assert overall_health_status({"up": False, "down_for_s": 45.0}, now=BOOT + 9999, boot_ts=BOOT)[0] == "ok"
    assert overall_health_status({"up": False, "down_for_s": 75.0}, now=BOOT + 9999, boot_ts=BOOT)[0] == "degraded"


def test_health_endpoint_shape():
    from fastapi.testclient import TestClient

    from btc_edge.web.app import app

    body = TestClient(app).get("/api/health").json()
    assert body["status"] in ("ok", "degraded")
    assert isinstance(body["degraded_reasons"], list)
    assert "tunnel" in body
