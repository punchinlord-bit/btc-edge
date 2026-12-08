"""Tests for scripts/migrate_telegram_full.py — checkpoint idempotency + classifier."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

MIG = Path(__file__).resolve().parents[1] / "scripts" / "migrate_telegram_full.py"


def _load():
    spec = importlib.util.spec_from_file_location("migrate_telegram_full", MIG)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_classify_kinds():
    m = _load()
    assert m.classify("BARBOSSA CALL entry 47000") == "pick"
    assert m.classify("WAGER GRADED WIN +12.4") == "wager"
    assert m.classify("STORM WARNING - rules update") == "admin"
    assert m.classify("hello crew") == "other"
    assert m.classify("anything", is_service=True) == "service"


def test_checkpoint_prevents_duplicates(tmp_path):
    m = _load()
    store = m.MigrationStore(tmp_path / "m.db")
    assert store.seen(-100, 5) is False
    store.record_message(source_chat_id=-100, source_msg_id=5, dest_chat_id=-200,
                         dest_tg_msg_id=99, dest_discord_msg_id=None, source_thread_id=3,
                         dest_thread_id=7, kind="pick", ts=1.0, body="X")
    assert store.seen(-100, 5) is True
    row = store.message_rows(-100)[0]
    assert row["dest_tg_msg_id"] == 99 and row["body"] == "X"
    # re-recording is an upsert, never a duplicate row
    store.record_message(source_chat_id=-100, source_msg_id=5, dest_chat_id=-200,
                         dest_tg_msg_id=100, dest_discord_msg_id=None, source_thread_id=3,
                         dest_thread_id=7, kind="pick", ts=1.0, body="X")
    rows = store.message_rows(-100)
    assert len(rows) == 1 and rows[0]["dest_tg_msg_id"] == 100
    store.close()


def test_topic_map_write_and_pins(tmp_path, monkeypatch):
    m = _load()
    monkeypatch.setattr(m, "TOPIC_MAP_PATH", tmp_path / "topic_map.json")
    store = m.MigrationStore(tmp_path / "m2.db")
    store.upsert_topic(849, name="PRIMARY CALL CHANNEL", dest_thread_id=1002, discord_channel_id="live_calls")
    store.upsert_topic(2, name="CAPTAIN'S GUIDE", closed=1)
    mapping = m.write_topic_map(store)
    assert mapping["849"]["new_thread_id"] == 1002
    assert mapping["849"]["discord_channel_id"] == "live_calls"
    assert mapping["2"]["closed"] is True
    assert (tmp_path / "topic_map.json").exists()
    assert store.is_pinned(-200, 5) is False
    store.mark_pinned(-200, 7, 5)
    assert store.is_pinned(-200, 5) is True
    store.close()


def test_read_export_parses_desktop_json(tmp_path):
    m = _load()
    doc = {"messages": [
        {"id": 1, "type": "service", "action": "topic_created", "title": "PRIMARY CALL CHANNEL"},
        {"id": 2, "type": "message", "date_unixtime": "1000", "text": "BARBOSSA CALL entry"},
        {"id": 3, "type": "message", "date_unixtime": "1001",
         "text": [{"type": "bold", "text": "WAGER "}, {"type": "plain", "text": "GRADED WIN"}],
         "reply_to_message_id": 2},
    ]}
    f = tmp_path / "result.json"
    f.write_text(json.dumps(doc), encoding="utf-8")
    topics, msgs = m.read_export(f)
    assert len(topics) == 1 and topics[0]["name"] == "PRIMARY CALL CHANNEL"
    assert [x.id for x in msgs] == [2, 3]
    assert msgs[0].kind == "pick" and msgs[1].kind == "wager"
    assert msgs[1].reply_to == 2


def test_load_media_gated_and_size_capped(tmp_path, monkeypatch):
    m = _load()
    # OFF by default -> never uploads
    assert m._load_media("x [media: photos/a.jpg]") is None
    monkeypatch.setattr(m, "UPLOAD_MEDIA", True)
    monkeypatch.setattr(m, "_MEDIA_DIR", tmp_path)
    # missing file -> None (skipped with a log, never raises)
    assert m._load_media("body [media: photos/missing.jpg]") is None
    (tmp_path / "photos").mkdir()
    (tmp_path / "photos" / "a.jpg").write_bytes(b"JPEGDATA")
    got = m._load_media("body [media: photos/a.jpg]")
    assert got is not None and got[0] == b"JPEGDATA" and got[1] == "a.jpg"
    # oversized -> None (cap)
    monkeypatch.setattr(m, "MAX_MEDIA_BYTES", 3)
    assert m._load_media("body [media: photos/a.jpg]") is None


def test_discord_pin_disabled_is_noop(monkeypatch):
    m = _load()
    monkeypatch.setattr(m, "REAL_PINS", False)
    assert m.discord_pin("123", "456") is False


def test_encode_multipart_shape():
    m = _load()
    body, ctype = m._encode_multipart({"content": "hi"}, b"RAW", "x.jpg")
    assert ctype.startswith("multipart/form-data; boundary=")
    assert b'name="payload_json"' in body and b'name="files[0]"; filename="x.jpg"' in body
    assert body.endswith(b"--\r\n") and b"RAW" in body
