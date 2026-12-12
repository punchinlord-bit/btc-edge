"""Mr. Gibbs' Watch: shift triggers, timeline cap, PATCH payload, DeepSeek fallback."""

import json

import httpx
import pytest

from btc_edge import gibbs_watch as gw

CLOSE = 1797090300.0  # a 15m boundary
OPEN = CLOSE - 900


def snap(now=OPEN + 300, brti=48150.0, strike=48184.43, yes=(36, 37), sigma=5.0, coinbase=None):
    return gw.Snapshot(now=now, ticker="KXBTC15M-26DEC121045-45", open_ts=OPEN, close_ts=CLOSE,
                       strike=strike, brti=brti, yes_bid=yes[0], yes_ask=yes[1],
                       no_bid=100 - yes[1], no_ask=100 - yes[0], sigma=sigma, coinbase=coinbase)


def last_of(s):
    return s.core()


# --------------------------------------------------------------------------- triggers
def test_btc_move_of_35_triggers_but_34_does_not():
    base = snap(brti=48100)
    now = OPEN + 400
    assert gw.shift_reason(last_of(base), snap(now=now, brti=48134.9), now, OPEN, 0, False) is None
    assert gw.shift_reason(last_of(base), snap(now=now, brti=48135.0), now, OPEN, 0, False) == "move"


def test_kalshi_8c_shift_triggers():
    base = snap(yes=(36, 38))
    now = OPEN + 400
    assert gw.shift_reason(last_of(base), snap(now=now, yes=(43, 45)), now, OPEN, 0, False) is None
    assert gw.shift_reason(last_of(base), snap(now=now, yes=(44, 46)), now, OPEN, 0, False) == "kalshi"


def test_strike_cross_triggers():
    base = snap(brti=48180)
    now = OPEN + 400
    assert gw.shift_reason(last_of(base), snap(now=now, brti=48190), now, OPEN, 0, False) == "cross"


def test_final_three_minutes_triggers_once():
    base = snap()
    now = CLOSE - 170
    s = snap(now=now)
    assert gw.shift_reason(last_of(base), s, now, OPEN, 0, False) == "final3"
    assert gw.shift_reason(last_of(base), s, now, OPEN, 1, True) is None


def test_60s_cooldown_blocks_move():
    base = snap(brti=48000)
    now = OPEN + 400
    big = snap(now=now, brti=48100)
    assert gw.shift_reason(last_of(base), big, now, now - 59, 0, False) is None
    assert gw.shift_reason(last_of(base), big, now, now - 60, 0, False) == "move"


def test_cooldown_bypassed_only_for_cross_in_final_three_minutes():
    base = snap(brti=48180)
    early = OPEN + 400
    assert gw.shift_reason(last_of(base), snap(now=early, brti=48190), early, early - 10, 0, False) is None
    late = CLOSE - 60
    assert gw.shift_reason(last_of(base), snap(now=late, brti=48190), late, late - 10, 0, True) == "cross"


def test_max_six_updates_per_window():
    base = snap(brti=48100)
    now = OPEN + 400
    assert gw.shift_reason(last_of(base), snap(now=now, brti=48300), now, OPEN, 6, False) is None


# --------------------------------------------------------------------------- timeline
def test_timeline_appends_in_order_with_timestamps():
    init = {"ts": "10:31 AM", "text": "**Lean:** Down"}
    ups = [{"ts": "10:35 AM", "text": "BTC dipped."}, {"ts": "10:41 AM", "text": "Kalshi repriced."}]
    d = gw.render_description("Window **x**", init, ups, "**SETTLED: DOWN**")
    assert d.index("Initial Read") < d.index("10:35 AM ET — Shift:") < d.index("10:41 AM ET — Shift:")
    assert d.endswith("**SETTLED: DOWN**")


def test_timeline_cap_keeps_initial_and_last_four_shifts():
    init = {"ts": "10:31 AM", "text": "I" * 900}
    ups = [{"ts": f"10:3{i} AM", "text": f"shift-{i} " + "x" * 700} for i in range(6)]
    d = gw.render_description("Window", init, ups)
    assert len(d) < 3800
    assert "Initial Read" in d and "shift-0" not in d and "shift-1" not in d
    assert all(f"shift-{i}" in d for i in range(2, 6))
    assert "2 earlier shifts trimmed" in d


def test_timeline_cap_truncates_huge_initial():
    d = gw.render_description("Window", {"ts": "t", "text": "I" * 5000}, [])
    assert len(d) < 3800


# --------------------------------------------------------------------------- PATCH payload
def test_patch_payload_replaces_chart_not_appends():
    payload = gw.card_payload({"title": "t", "description": "d", "image": {"url": "attachment://gibbs_watch.png"}})
    data, files = gw.multipart_request(payload, b"\x89PNG")
    body = json.loads(data["payload_json"])
    assert body["attachments"] == [{"id": 0, "filename": "gibbs_watch.png"}]
    assert list(files) == ["files[0]"] and files["files[0]"][0] == "gibbs_watch.png"
    assert body["allowed_mentions"] == {"parse": []}


def test_webhook_patch_sends_multipart_to_same_message():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, str(req.url), req.headers.get("content-type", "")))
        return httpx.Response(200, json={"id": "123"})

    hook = gw.DeckWebhook("https://discord.test/api/webhooks/1/tok", httpx.Client(transport=httpx.MockTransport(handler)))
    assert hook.patch("123", gw.card_payload({"title": "t"}), b"png") == 200
    method, url, ctype = seen[0]
    assert method == "PATCH" and url.endswith("/messages/123") and ctype.startswith("multipart/form-data")


# --------------------------------------------------------------------------- facts + DeepSeek
def test_facts_math_and_divergence():
    f = gw.build_facts(snap(brti=48100, yes=(60, 62), coinbase=48120))
    assert f["gap_vs_strike"] == "-$84.43" and f["btc_is"] == "below"
    assert f["lean_side"] == "DOWN"
    assert f["divergence_flag"] is True  # model Up% far below Kalshi's ~61%
    assert any("Coinbase" in w for w in f["why_kalshi_might_be_right"])
    assert "Down pays" in f["payout_text"]


def test_deepseek_timeout_falls_back_to_template():
    def handler(req):
        raise httpx.ReadTimeout("slow", request=req)

    w = gw.GibbsWriter("k", client=httpx.Client(transport=httpx.MockTransport(handler)))
    facts = gw.build_facts(snap())
    text, src = w.write("initial", facts)
    assert src == "fallback:ReadTimeout"
    assert text.startswith("**Lean:**") and "**Payout math:**" in text
    assert gw.numbers_grounded(text, facts)


def test_deepseek_ungrounded_number_is_rejected():
    def handler(req):
        body = json.loads(req.content)
        assert body["model"] == "deepseek-flash" and body["thinking"] == {"type": "disabled"}
        assert body["messages"][0]["role"] == "system"
        return httpx.Response(200, json={"choices": [{"message": {"content": "BTC will hit $99,999 soon."}}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 5}})

    w = gw.GibbsWriter("k", client=httpx.Client(transport=httpx.MockTransport(handler)))
    text, src = w.write("initial", gw.build_facts(snap()))
    assert src == "fallback:ungrounded_number" and "99,999" not in text


def test_deepseek_grounded_text_is_used():
    facts = gw.build_facts(snap())
    reply = f"**Lean:** {facts['lean_text']}. Strike is {facts['strike']}."

    def handler(req):
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}], "usage": {}})

    w = gw.GibbsWriter("k", client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert w.write("initial", facts) == (reply, "deepseek")


def test_ticker_and_chart():
    assert gw.kxbtc15m_ticker(1797090300.0) == "KXBTC15M-26DEC121045-45"
    png = gw.render_chart([(OPEN + i * 5, 48150 + i) for i in range(60)], 48184.43, OPEN, CLOSE, [OPEN + 60])
    assert png[:4] == b"\x89PNG"


@pytest.mark.parametrize("p_gap", [0.0])
def test_flat_when_no_lean(p_gap):
    assert gw.build_facts(snap(brti=48184.43 + p_gap))["lean_side"] == "FLAT"


# --------------------------------------------------------------------------- 15m radar mirror
class _FakeHook:
    def __init__(self, fail: bool = False, patch_code: int = 200) -> None:
        self.calls: list[tuple[str, str | None, dict]] = []
        self.fail = fail
        self.patch_code = patch_code
        self.n = 0

    def post(self, payload: dict, png: bytes) -> str:
        if self.fail:
            raise RuntimeError("down")
        self.n += 1
        self.calls.append(("POST", None, payload))
        return f"m{self.n}"

    def patch(self, mid: str, payload: dict, png: bytes) -> int:
        if self.fail:
            raise RuntimeError("down")
        self.calls.append(("PATCH", mid, payload))
        return self.patch_code


def _watch(tmp_path, radar):
    w = gw.GibbsWatch.__new__(gw.GibbsWatch)
    w.hook, w.radar_hook, w.deck_channel_id = _FakeHook(), radar, "1579268138325774356"
    w._radar_payload, w._radar_closed, w.last_patch = None, False, 0.0
    win = {"ticker": "KXBTC15M-26DEC121045-45", "message_id": None, "initial": {"ts": "10:31 AM", "text": "x"},
           "updates": [], "markers": [], "series": []}
    return w, win


def test_radar_embed_is_compact_and_mention_free():
    s = snap()
    e = gw.build_radar_embed(s, gw.build_facts(s), deck_channel_id="1579268138325774356")
    assert e["title"] == gw.RADAR_TITLE and e["image"]["url"] == "attachment://gibbs_watch.png"
    assert [f["name"][0] for f in e["fields"]] == ["🎯", "₿", "⏳", "🏛", "🧮"]
    assert "<#1579268138325774356>" in e["description"] and "@" not in json.dumps(e)
    assert gw.card_payload(e)["allowed_mentions"] == {"parse": []}


def test_radar_posts_once_then_patches_same_message(tmp_path):
    radar = _FakeHook()
    w, win = _watch(tmp_path, radar)
    s = snap()
    for _ in range(3):
        payload, png = w._render(win, s, gw.build_facts(s))
        w._publish(win, payload, png)
    assert [c[0] for c in radar.calls] == ["POST", "PATCH", "PATCH"]
    assert win["radar_message_id"] == "m1" and all(c[1] in (None, "m1") for c in radar.calls)


def test_radar_never_posts_fresh_card_for_closed_window(tmp_path):
    radar = _FakeHook()
    w, win = _watch(tmp_path, radar)
    s = snap()
    payload, png = w._render(win, s, gw.build_facts(s), closed=True, settled_line="**SETTLED: UP**")
    w._publish(win, payload, png)
    assert radar.calls == [] and "radar_message_id" not in win


def test_radar_settle_stamps_existing_card(tmp_path):
    radar = _FakeHook()
    w, win = _watch(tmp_path, radar)
    s = snap()
    w._publish(win, *w._render(win, s, gw.build_facts(s)))
    w._publish(win, *w._render(win, s, gw.build_facts(s), closed=True, settled_line="**SETTLED: DOWN**"))
    last = radar.calls[-1]
    assert last[0] == "PATCH" and "SETTLED: DOWN" in last[2]["embeds"][0]["description"]


def test_radar_failure_does_not_break_main_card(tmp_path):
    w, win = _watch(tmp_path, _FakeHook(fail=True))
    s = snap()
    w._publish(win, *w._render(win, s, gw.build_facts(s)))
    assert win["message_id"] == "m1"  # main card still posted


def test_radar_deleted_card_is_reposted(tmp_path):
    radar = _FakeHook(patch_code=404)
    w, win = _watch(tmp_path, radar)
    s = snap()
    w._publish(win, *w._render(win, s, gw.build_facts(s)))
    w._publish(win, *w._render(win, s, gw.build_facts(s)))
    assert [c[0] for c in radar.calls] == ["POST", "PATCH", "POST"] and win["radar_message_id"] == "m2"
