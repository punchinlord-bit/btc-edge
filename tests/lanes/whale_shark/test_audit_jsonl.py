"""JSONL audit receipts."""
from __future__ import annotations

import json

from btc_edge.lanes.whale_shark.audit_jsonl import AuditLog, raw_input_hash
from btc_edge.lanes.whale_shark.state_machine import OrderState


def test_raw_input_hash_is_stable_and_order_independent():
    assert raw_input_hash({"a": 1, "b": 2}) == raw_input_hash({"b": 2, "a": 1})
    assert raw_input_hash({"a": 1}) != raw_input_hash({"a": 2})


def test_records_are_one_json_object_per_line(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    log.record("filled", idempotency_key="k1", fill_price_cents=51, state=OrderState.FILLED)
    log.record("blocked", idempotency_key="k2", gate_reasons=["stale_feed_timeout"])
    lines = log.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["event"] == "filled" and first["state"] == "FILLED" and "ts" in first
    assert [r["event"] for r in log.for_key("k2")] == ["blocked"]


def test_torn_trailing_line_is_skipped(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    log.record("a")
    with log.path.open("a", encoding="utf-8") as fh:
        fh.write('{"event": "tor')  # crash mid-write
    assert [r["event"] for r in log.read_all()] == ["a"]


def test_write_failure_never_raises(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    log = AuditLog(tmp_path / "audit.jsonl")
    log._path = blocker / "nested.jsonl"  # parent is a file -> open() fails
    log.record("x")
    assert log.write_failures == 1
