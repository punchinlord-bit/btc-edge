"""Tests for the deterministic event model + idempotency (``discord_events``)."""

from __future__ import annotations

import pytest

from btc_edge.discord_events import (
    DeskEvent,
    EventKind,
    LifecycleState,
    build_event,
    can_transition,
    content_digest,
    event_id,
    is_service_event,
    normalise_text,
    route_for_kind,
)


# --------------------------------------------------------------------------- #
# Deterministic idempotency
# --------------------------------------------------------------------------- #
def test_content_digest_is_stable_and_whitespace_insensitive():
    assert content_digest("a  b", "c") == content_digest(" a b ", " c ")
    assert content_digest("a", "b") != content_digest("a", "c")


def test_digest_length_is_bounded():
    assert len(content_digest("x" * 10_000)) == 32
    assert len(content_digest("x", length=8)) == 8


def test_event_id_is_deterministic():
    a = event_id(EventKind.SIGNAL, "engine", "BTC-15M", "deadbeef")
    b = event_id(EventKind.SIGNAL, "engine", "BTC-15M", "deadbeef")
    assert a == b
    assert a.startswith("signal:engine:BTC-15M:")


def test_same_event_yields_same_id_across_retries():
    """A retry/reconnect of identical content must be recognised as a duplicate."""
    e1 = build_event(EventKind.SIGNAL, text="LONG BTC 96,420", subject="BTC-15M")
    e2 = build_event(EventKind.SIGNAL, text="  LONG   BTC 96,420 ", subject="BTC-15M")
    assert e1 is not None and e2 is not None
    assert e1.event_id == e2.event_id


def test_edited_content_yields_new_id():
    """An edit must produce a new id so the caller can update the card in place."""
    e1 = build_event(EventKind.POSITION_UPDATED, text="bid 61c", subject="BTC-15M")
    e2 = build_event(EventKind.POSITION_UPDATED, text="bid 64c", subject="BTC-15M")
    assert e1 is not None and e2 is not None
    assert e1.event_id != e2.event_id
    assert e1.digest != e2.digest


def test_event_id_property_matches_helper():
    ev = DeskEvent(kind=EventKind.ALERT, source="sentinel", subject="BTC", description="storm")
    assert ev.event_id == event_id(EventKind.ALERT, "sentinel", "BTC", ev.digest)


# --------------------------------------------------------------------------- #
# Service-noise filtering
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "text",
    [
        "Alice joined the group",
        "Bob boosted the group",
        "Carol created topic 'Calls'",
        "Dave pinned a message",
        "December 8, 2026",
        "08.12.2026",
        "group photo changed",
    ],
)
def test_service_noise_is_filtered(text):
    assert is_service_event(text) is True
    assert build_event(EventKind.RAW_MESSAGE, text=text) is None


@pytest.mark.parametrize(
    "text",
    [
        "BARBOSSA CALL: YES on BTC 15M",
        "WAGER GRADED: WIN +$12.50",
        "STORM WARNING: venue degraded",
        "",
    ],
)
def test_real_content_is_kept(text):
    assert is_service_event(text) is False


def test_service_flag_is_authoritative():
    assert is_service_event("perfectly ordinary text", is_service_flag=True) is True


def test_service_kind_always_filtered():
    assert build_event(EventKind.SERVICE, text="anything") is None


def test_normalise_text_collapses_whitespace():
    assert normalise_text("  a\n\t b  ") == "a b"
    assert normalise_text(None) == ""


# --------------------------------------------------------------------------- #
# Routing + colour
# --------------------------------------------------------------------------- #
def test_routing_maps_kinds_to_webhook_keys():
    assert route_for_kind(EventKind.SIGNAL) == "live_calls"
    assert route_for_kind(EventKind.SETTLEMENT) == "pnl_scorecards"
    assert route_for_kind(EventKind.ALERT) == "alerts"
    assert route_for_kind(EventKind.SERVICE) == ""


def test_kraken_settlement_routes_to_kraken_channel():
    assert route_for_kind(EventKind.SETTLEMENT, "🐙 KRAKEN LEDGER") == "kraken_live"
    assert route_for_kind(EventKind.SETTLEMENT, "normal desk") == "pnl_scorecards"


def test_loss_settlement_colours_red():
    ev = build_event(EventKind.SETTLEMENT, text="WAGER GRADED: LOSS -$4.00", subject="X")
    assert ev is not None
    assert ev.resolved_color() == 0xDC2626


def test_kraken_colour_is_purple():
    ev = build_event(EventKind.SETTLEMENT, text="kraken settlement", subject="X")
    assert ev is not None
    assert ev.resolved_color() == 0x9B59B6


# --------------------------------------------------------------------------- #
# Lifecycle state machine
# --------------------------------------------------------------------------- #
def test_new_card_may_open_or_update():
    assert can_transition(None, LifecycleState.OPEN) is True
    assert can_transition(None, LifecycleState.UPDATED) is True
    assert can_transition(None, LifecycleState.SETTLED) is False


def test_open_card_can_update_then_settle():
    assert can_transition(LifecycleState.OPEN, LifecycleState.UPDATED) is True
    assert can_transition(LifecycleState.UPDATED, LifecycleState.SETTLED) is True


def test_terminal_card_refuses_further_updates():
    """An out-of-order update must not resurrect a settled/closed trade."""
    assert can_transition(LifecycleState.SETTLED, LifecycleState.UPDATED) is False
    assert can_transition(LifecycleState.CLOSED, LifecycleState.OPEN) is False
    assert can_transition(LifecycleState.ARCHIVED, LifecycleState.UPDATED) is False


def test_terminal_card_may_be_archived():
    assert can_transition(LifecycleState.SETTLED, LifecycleState.ARCHIVED) is True
    assert can_transition(LifecycleState.CLOSED, LifecycleState.ARCHIVED) is True


def test_transition_accepts_string_states():
    assert can_transition("open", "updated") is True
    assert can_transition("settled", "updated") is False
