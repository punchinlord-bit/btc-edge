"""Tests for room governance: structure guard, hygiene, tiers, destructive guard."""

from __future__ import annotations

import pytest

from btc_edge.discord_guard import (
    BULK_DELETE_BATCH,
    PERM_SEND_MESSAGES,
    PERM_VIEW_CHANNEL,
    SPEC_CHANNELS,
    SPEC_TOTAL_CHANNELS,
    SPEC_VOICE,
    ChannelBloatError,
    ChannelStructureGuard,
    DestructiveGuard,
    MessageHygiene,
    TierGovernor,
    TierRule,
    default_tier_rules,
    normalise_slug,
)

NOW = 1_800_000_000.0


def _lean_channels() -> list[dict]:
    """Build the exact lean structure the spec describes (29 channels incl. categories)."""
    out: list[dict] = []
    for i, (cat_slug, slugs) in enumerate(SPEC_CHANNELS.items()):
        cat_id = f"cat{i}"
        out.append({"id": cat_id, "name": f"\U0001f3f4\u200d\u2620\ufe0f\u30fb{cat_slug}", "type": 4,
                    "parent_id": None})
        for slug in slugs:
            out.append({"id": f"c_{slug}", "name": f"\u2694\ufe0f\u30fb{slug}", "type": 0,
                        "parent_id": cat_id, "permission_overwrites": []})
    out.append({"id": "cat-voice", "name": "Voice Channels", "type": 4, "parent_id": None})
    for slug in SPEC_VOICE:
        out.append({"id": f"v_{slug}", "name": slug.upper(), "type": 2,
                    "parent_id": "cat-voice"})
    return out


# --------------------------------------------------------------------------- #
# Slug normalisation
# --------------------------------------------------------------------------- #
def test_normalise_slug_strips_theme_and_separator():
    assert normalise_slug("\u2694\ufe0f\u30fbprimary-calls") == "primary-calls"
    assert normalise_slug("\U0001f3f4\u200d\u2620\ufe0f\u30fbTHE MAIN DECK") == "the-main-deck"
    assert normalise_slug("15 MIN BTC LIVE") == "15-min-btc-live"
    assert normalise_slug(None) == ""


def test_normalise_slug_keeps_leading_dash_so_drift_is_visible():
    assert normalise_slug("\U0001f3af-15m-btc-live-calls").startswith("-")


# --------------------------------------------------------------------------- #
# Zero-bloat structure guard
# --------------------------------------------------------------------------- #
def test_lean_structure_passes():
    report = ChannelStructureGuard().audit(_lean_channels())
    assert report.ok is True
    assert report.total == SPEC_TOTAL_CHANNELS
    assert report.orphans == [] and report.unknown == [] and report.missing == []


def test_orphan_channel_is_flagged():
    channels = _lean_channels()
    channels.append({"id": "x", "name": "\u2694\ufe0f\u30fborphan-room", "type": 0,
                     "parent_id": None})
    report = ChannelStructureGuard().audit(channels)
    assert report.ok is False
    assert any("orphan-room" in n for n in report.orphans)


def test_unknown_channel_is_flagged_as_bloat():
    channels = _lean_channels()
    channels.append({"id": "x", "name": "\U0001f4a5\u30fbrandom-dump", "type": 0,
                     "parent_id": "cat0"})
    report = ChannelStructureGuard().audit(channels)
    assert report.ok is False
    assert any("random-dump" in n for n in report.unknown)


def test_misnamed_dash_slug_is_flagged():
    channels = _lean_channels()
    channels.append({"id": "x", "name": "\U0001f3af-15m-btc", "type": 0, "parent_id": "cat0"})
    report = ChannelStructureGuard().audit(channels)
    assert report.ok is False
    assert report.misnamed


def test_missing_channel_is_reported():
    channels = [c for c in _lean_channels() if c["id"] != "c_primary-calls"]
    report = ChannelStructureGuard().audit(channels)
    assert report.ok is False
    assert "primary-calls" in report.missing


def test_over_budget_is_flagged():
    guard = ChannelStructureGuard(budget=5)
    report = guard.audit(_lean_channels())
    assert report.ok is False
    assert report.notes and "over budget" in report.notes[0]


def test_assert_lean_raises_on_drift():
    channels = _lean_channels()
    channels.append({"id": "x", "name": "\U0001f4a5\u30fbjunk", "type": 0, "parent_id": "cat0"})
    with pytest.raises(ChannelBloatError):
        ChannelStructureGuard().assert_lean(channels)


def test_assert_lean_passes_on_clean_structure():
    assert ChannelStructureGuard().assert_lean(_lean_channels()).ok is True


# --------------------------------------------------------------------------- #
# New-channel proposal gate
# --------------------------------------------------------------------------- #
def test_propose_rejects_existing_channel():
    out = ChannelStructureGuard().propose("primary-calls", justification="x", event="y")
    assert out["accepted"] is False and out["reason"] == "already_exists"


def test_propose_requires_justification():
    out = ChannelStructureGuard().propose("new-room", justification="  ", event="signal")
    assert out["accepted"] is False and out["reason"] == "justification_required"


def test_propose_requires_operational_event():
    out = ChannelStructureGuard().propose("new-room", justification="nice to have")
    assert out["accepted"] is False and out["reason"] == "operational_event_required"


def test_propose_accepts_when_fully_justified():
    out = ChannelStructureGuard().propose(
        "new-room", justification="new venue feed", event="signal emitted")
    assert out["accepted"] is True and out["reason"] == "justified"


# --------------------------------------------------------------------------- #
# Destructive guard
# --------------------------------------------------------------------------- #
class _Clock:
    def __init__(self, t: float = 0.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_destructive_guard_requires_confirmation():
    g = DestructiveGuard(cooldown_sec=60)
    assert g.authorise("prune", confirm=False) == (False, "confirm_required")


def test_destructive_guard_enforces_cooldown():
    clock = _Clock()
    g = DestructiveGuard(cooldown_sec=300, now_fn=clock)
    assert g.authorise("prune", confirm=True) == (True, "authorised")
    assert g.authorise("prune", confirm=True) == (False, "cooldown")
    clock.t = 301.0
    assert g.authorise("prune", confirm=True) == (True, "authorised")


def test_destructive_guard_token_check():
    g = DestructiveGuard(cooldown_sec=0, expected_token="PURGE-NOW")
    assert g.authorise("purge", confirm=True, token="wrong") == (False, "bad_token")
    assert g.authorise("purge", confirm=True, token="PURGE-NOW") == (True, "authorised")


def test_destructive_guard_snapshot_counts_down():
    clock = _Clock()
    g = DestructiveGuard(cooldown_sec=100, now_fn=clock)
    g.authorise("prune", confirm=True)
    clock.t = 40.0
    assert g.snapshot()["actions"]["prune"] == 60.0


# --------------------------------------------------------------------------- #
# Message hygiene planning
# --------------------------------------------------------------------------- #
def _msgs() -> list[dict]:
    return [
        {"id": "1", "ts": NOW, "pinned": False},              # fresh
        {"id": "2", "ts": NOW - 7200, "pinned": False},       # 2h old
        {"id": "3", "ts": NOW - 7200, "pinned": True},        # 2h old, pinned
        {"id": "4", "ts": NOW - 30 * 24 * 3600, "pinned": False},  # 30d -> too old to bulk
    ]


def test_plan_selects_only_stale_messages():
    h = MessageHygiene(now_fn=lambda: NOW)
    plan = h.plan(_msgs(), ttl_sec=3600, channel_id="ch")
    ids = {c.message_id for c in plan}
    assert ids == {"2", "4"}
    assert all(c.channel_id == "ch" for c in plan)


def test_plan_keeps_pinned_by_default():
    h = MessageHygiene(now_fn=lambda: NOW)
    plan = h.plan(_msgs(), ttl_sec=3600)
    assert "3" not in {c.message_id for c in plan}


def test_plan_can_include_pinned_when_asked():
    h = MessageHygiene(now_fn=lambda: NOW)
    plan = h.plan(_msgs(), ttl_sec=3600, keep_pinned=False)
    assert "3" in {c.message_id for c in plan}


def test_plan_routes_old_messages_to_single_delete():
    h = MessageHygiene(now_fn=lambda: NOW)
    plan = {c.message_id: c for c in h.plan(_msgs(), ttl_sec=3600)}
    assert plan["2"].bulk_deletable is True
    assert plan["4"].bulk_deletable is False
    assert plan["4"].reason == "too_old_for_bulk"


def test_plan_ignores_messages_without_ids():
    h = MessageHygiene(now_fn=lambda: NOW)
    plan = h.plan([{"ts": 0}, {"id": "", "ts": 0}], ttl_sec=1)
    assert plan == []


def test_plan_parses_iso_timestamps():
    h = MessageHygiene(now_fn=lambda: NOW)
    plan = h.plan([{"id": "x", "timestamp": "2020-01-01T00:00:00Z"}], ttl_sec=3600)
    assert [c.message_id for c in plan] == ["x"]


def test_plan_treats_unknown_timestamp_as_fresh():
    h = MessageHygiene(now_fn=lambda: NOW)
    assert h.plan([{"id": "x"}], ttl_sec=3600) == []


# --------------------------------------------------------------------------- #
# Message hygiene execution
# --------------------------------------------------------------------------- #
def _hygiene(**kwargs) -> tuple[MessageHygiene, list, list]:
    bulk: list[tuple] = []
    single: list[tuple] = []

    async def bulk_delete(channel_id, ids):
        bulk.append((channel_id, list(ids)))
        return 204, {}, ""

    async def single_delete(channel_id, message_id):
        single.append((channel_id, message_id))
        return 204, {}, ""

    async def sleep(_sec):
        return None

    h = MessageHygiene(bulk_delete=bulk_delete, single_delete=single_delete, sleep=sleep,
                       now_fn=lambda: NOW, **kwargs)
    return h, bulk, single


@pytest.mark.asyncio
async def test_execute_dry_run_touches_nothing():
    h, bulk, single = _hygiene()
    plan = h.plan(_msgs(), ttl_sec=3600, channel_id="ch")
    out = await h.execute(plan, dry_run=True)
    assert out["dry_run"] is True and out["candidates"] == 2
    assert bulk == [] and single == []
    assert "plan" in out


@pytest.mark.asyncio
async def test_execute_without_confirm_is_refused():
    h, bulk, single = _hygiene()
    plan = h.plan(_msgs(), ttl_sec=3600, channel_id="ch")
    out = await h.execute(plan, dry_run=False, confirm=False)
    assert out["ok"] is False and out["reason"] == "confirm_required"
    assert bulk == [] and single == []


@pytest.mark.asyncio
async def test_execute_with_confirm_bulk_deletes_and_single_deletes():
    h, bulk, single = _hygiene()
    plan = h.plan(_msgs(), ttl_sec=3600, channel_id="ch")
    out = await h.execute(plan, dry_run=False, confirm=True)
    assert out["ok"] is True and out["deleted"] == 2
    assert bulk == [("ch", ["2"])]           # the one bulk-deletable message
    assert single == [("ch", "4")]           # the one past the 14-day cliff


@pytest.mark.asyncio
async def test_execute_batches_bulk_deletes_at_100():
    h, bulk, _single = _hygiene()
    msgs = [{"id": str(i), "ts": NOW - 7200} for i in range(150)]
    plan = h.plan(msgs, ttl_sec=3600, channel_id="ch")
    out = await h.execute(plan, dry_run=False, confirm=True)
    assert out["deleted"] == 150
    assert [len(b[1]) for b in bulk] == [BULK_DELETE_BATCH, 150 - BULK_DELETE_BATCH]


@pytest.mark.asyncio
async def test_execute_groups_by_channel():
    h, bulk, _single = _hygiene()
    msgs = [
        {"id": "1", "ts": NOW - 7200, "channel_id": "a"},
        {"id": "2", "ts": NOW - 7200, "channel_id": "b"},
    ]
    plan = h.plan(msgs, ttl_sec=3600)
    await h.execute(plan, dry_run=False, confirm=True)
    assert sorted(b[0] for b in bulk) == ["a", "b"]


@pytest.mark.asyncio
async def test_execute_counts_bulk_failures_without_aborting():
    bulk: list = []

    async def bulk_delete(channel_id, ids):
        bulk.append(ids)
        raise RuntimeError("discord 500")

    async def sleep(_sec):
        return None

    h = MessageHygiene(bulk_delete=bulk_delete, sleep=sleep, now_fn=lambda: NOW)
    plan = h.plan([{"id": str(i), "ts": NOW - 7200} for i in range(5)], ttl_sec=3600,
                  channel_id="ch")
    out = await h.execute(plan, dry_run=False, confirm=True)
    assert out["ok"] is False and out["failed"] == 5 and out["deleted"] == 0


@pytest.mark.asyncio
async def test_execute_empty_plan_is_a_noop():
    h, _bulk, _single = _hygiene()
    out = await h.execute([], dry_run=False, confirm=True)
    assert out["ok"] is True and out["deleted"] == 0


# --------------------------------------------------------------------------- #
# Tier governance
# --------------------------------------------------------------------------- #
def _tier_channels() -> list[dict]:
    return [
        {"id": "1", "name": "\u2694\ufe0f\u30fbprimary-calls", "type": 0,
         "permission_overwrites": []},
        {"id": "2", "name": "\U0001f48e\u30fbvip-lounge", "type": 0,
         "permission_overwrites": [{"id": "guild", "allow": "0", "deny": "0"}]},
    ]


def test_tier_diff_detects_drift():
    gov = TierGovernor(everyone_id="guild")
    diff = gov.diff(_tier_channels())
    assert {d["slug"] for d in diff} == {"primary-calls", "vip-lounge"}
    primary = next(d for d in diff if d["slug"] == "primary-calls")
    assert primary["desired"]["deny"] == PERM_SEND_MESSAGES


def test_tier_diff_empty_when_compliant():
    gov = TierGovernor(everyone_id="guild")
    # A compliant public feed: visible (allow VIEW_CHANNEL) and read-only (deny SEND).
    channels = [{
        "id": "1", "name": "\u2694\ufe0f\u30fbprimary-calls", "type": 0,
        "permission_overwrites": [{
            "id": "guild",
            "allow": str(PERM_VIEW_CHANNEL),
            "deny": str(PERM_SEND_MESSAGES),
        }],
    }]
    assert gov.diff(channels) == []


def test_tier_diff_ignores_unmanaged_channels():
    gov = TierGovernor(everyone_id="guild")
    channels = [{"id": "9", "name": "\U0001f4e1\u30fbfleet-wire-x", "type": 0,
                 "permission_overwrites": []}]
    assert gov.diff(channels) == []


@pytest.mark.asyncio
async def test_tier_apply_dry_run_writes_nothing():
    calls = []

    async def set_overwrites(channel_id, role_id, payload):
        calls.append((channel_id, role_id, payload))

    gov = TierGovernor(everyone_id="guild", set_overwrites=set_overwrites)
    diff = gov.diff(_tier_channels())
    out = await gov.apply(diff, dry_run=True)
    assert out["dry_run"] is True and out["changes"] == 2 and calls == []


@pytest.mark.asyncio
async def test_tier_apply_requires_confirm():
    async def set_overwrites(*_a):
        raise AssertionError("must not write without confirmation")

    gov = TierGovernor(everyone_id="guild", set_overwrites=set_overwrites)
    out = await gov.apply(gov.diff(_tier_channels()), dry_run=False, confirm=False)
    assert out["ok"] is False and out["reason"] == "confirm_required"


@pytest.mark.asyncio
async def test_tier_apply_with_confirm_writes_overwrites():
    calls = []

    async def set_overwrites(channel_id, role_id, payload):
        calls.append((channel_id, role_id, payload))

    gov = TierGovernor(everyone_id="guild", set_overwrites=set_overwrites)
    out = await gov.apply(gov.diff(_tier_channels()), dry_run=False, confirm=True)
    assert out["ok"] is True and out["applied"] == 2 and len(calls) == 2
    assert calls[0][1] == "guild"


@pytest.mark.asyncio
async def test_tier_apply_shares_the_destructive_guard():
    calls = []

    async def set_overwrites(channel_id, role_id, payload):
        calls.append(channel_id)

    clock = _Clock()
    guard = DestructiveGuard(cooldown_sec=300, now_fn=clock)
    gov = TierGovernor(everyone_id="guild", set_overwrites=set_overwrites)
    diff = gov.diff(_tier_channels())

    first = await gov.apply(diff, dry_run=False, confirm=True, guard=guard)
    assert first["ok"] is True and len(calls) == 2

    second = await gov.apply(diff, dry_run=False, confirm=True, guard=guard)
    assert second["ok"] is False and second["reason"] == "cooldown"
    assert len(calls) == 2  # the shared guard stopped the second sweep


def test_default_tier_rules_cover_live_and_vip():
    slugs = {r.slug for r in default_tier_rules()}
    assert {"primary-calls", "kraken-live-calls", "pnl-scorecards"} <= slugs
    vip = next(r for r in default_tier_rules() if r.slug == "vip-lounge")
    assert vip.deny_everyone & PERM_VIEW_CHANNEL


def test_tier_rule_desired_shape():
    rule = TierRule("x", deny_everyone=PERM_SEND_MESSAGES, allow_everyone=1)
    assert rule.desired() == {"allow": 1, "deny": PERM_SEND_MESSAGES}


# --------------------------------------------------------------------------- #
# Public-feed visibility (require_visible) — a public room must never be hidden
# --------------------------------------------------------------------------- #
def _hidden_kraken_channel() -> list[dict]:
    """Reproduces the live defect: a public feed created with a stray VIEW deny."""
    return [{
        "id": "1579834875865858188", "name": "\U0001f419\u30fbkraken-live-calls", "type": 0,
        "permission_overwrites": [{"id": "guild", "allow": "0",
                                   "deny": str(PERM_VIEW_CHANNEL)}],
    }]


def test_require_visible_clears_stray_view_deny():
    """A public feed hidden by an inherited VIEW deny is restored to visible."""
    gov = TierGovernor(everyone_id="guild")
    diff = gov.diff(_hidden_kraken_channel())
    assert len(diff) == 1
    entry = diff[0]
    assert entry["slug"] == "kraken-live-calls"
    assert entry["desired"]["allow"] & PERM_VIEW_CHANNEL
    assert not entry["desired"]["deny"] & PERM_VIEW_CHANNEL
    assert entry["restores_visibility"] is True
    assert entry["widens"] is True          # reported, never silent


def test_require_visible_never_grants_send():
    """Restoring visibility must not hand @everyone the ability to post."""
    gov = TierGovernor(everyone_id="guild")
    entry = gov.diff(_hidden_kraken_channel())[0]
    assert entry["desired"]["deny"] & PERM_SEND_MESSAGES
    assert not entry["desired"]["allow"] & PERM_SEND_MESSAGES


def test_require_visible_is_noop_when_already_visible():
    gov = TierGovernor(everyone_id="guild")
    channels = [{
        "id": "1", "name": "\U0001f419\u30fbkraken-live-calls", "type": 0,
        "permission_overwrites": [{
            "id": "guild",
            "allow": str(PERM_VIEW_CHANNEL),
            "deny": str(PERM_SEND_MESSAGES),
        }],
    }]
    assert gov.diff(channels) == []


def test_public_feeds_are_marked_require_visible():
    public = {r.slug for r in default_tier_rules() if r.require_visible}
    assert {"primary-calls", "kraken-live-calls", "15m-btc-calls", "charts-radar",
            "fleet-wire", "captains-dispatches"} <= public


def test_support_desk_is_unmanaged_so_members_can_post():
    """support-desk must stay two-way: no rule may revoke @everyone's SEND."""
    assert "support-desk" not in {r.slug for r in default_tier_rules()}
    gov = TierGovernor(everyone_id="guild")
    channels = [{
        "id": "9", "name": "\U0001f6df\u30fbsupport-desk", "type": 0,
        "permission_overwrites": [{
            "id": "guild", "allow": str(PERM_VIEW_CHANNEL | PERM_SEND_MESSAGES), "deny": "0",
        }],
    }]
    assert gov.diff(channels) == []


def test_voice_and_stage_channels_are_never_managed():
    """Voice/stream permissions must never be touched by the tier governor."""
    gov = TierGovernor(everyone_id="guild")
    channels = [{
        "id": "2", "name": "15 MIN BTC LIVE", "type": 2,
        "permission_overwrites": [{
            "id": "guild", "allow": "66560", "deny": str(PERM_VIEW_CHANNEL),
        }],
    }]
    assert gov.diff(channels) == []


def test_tier_widens_flag_false_for_plain_tightening():
    """A normal tighten-only change must not be flagged as widening."""
    gov = TierGovernor(everyone_id="guild")
    diff = gov.diff([
        {"id": "1", "name": "\u2694\ufe0f\u30fbprimary-calls", "type": 0,
         "permission_overwrites": [{"id": "guild",
                                    "allow": str(PERM_VIEW_CHANNEL), "deny": "0"}]},
    ])
    assert len(diff) == 1
    assert diff[0]["widens"] is False
    assert diff[0]["restores_visibility"] is False
    assert diff[0]["desired"]["deny"] & PERM_SEND_MESSAGES



