"""Room governance for the Black Pearl cockpit: lean-structure guard, hygiene, tiers.

Design rule: **depth over bloat**. Nothing here ever creates a decorative channel.
The guard *asserts* the lean ship structure and reports drift so a human can decide.

* :class:`DestructiveGuard` — cooldown + explicit-confirmation gate for any
  destructive Discord action (bulk delete, purge, overwrite rewrite).
* :class:`MessageHygiene` — TTL-based stale-message pruning: plan first (pure),
  execute second (dry-run by default, ``confirm=True`` required), batched <=100 and
  skipping messages older than Discord's 14-day bulk-delete cliff.
* :class:`ChannelStructureGuard` — the **zero-bloat** invariant: fixed channel
  budget, known slug set, no orphans, no leading-dash slugs.
* :class:`TierGovernor` — reconciles ``@everyone`` permission overwrites against a
  declared least-privilege spec, emitting a diff before touching anything.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

#: Discord bulk-delete refuses messages older than 14 days.
BULK_DELETE_MAX_AGE_SEC = 14 * 24 * 3600
#: Discord caps bulk-delete at 100 message ids per call.
BULK_DELETE_BATCH = 100

PERM_VIEW_CHANNEL = 1 << 10
PERM_SEND_MESSAGES = 1 << 11
PERM_READ_MESSAGE_HISTORY = 1 << 16
PERM_MANAGE_MESSAGES = 1 << 13

__all__ = [
    "BULK_DELETE_BATCH",
    "BULK_DELETE_MAX_AGE_SEC",
    "SPEC_CHANNELS",
    "SPEC_TOTAL_CHANNELS",
    "SPEC_VOICE",
    "SPEC_VOICE_CATEGORY",
    "ChannelBloatError",
    "ChannelStructureGuard",
    "DestructiveGuard",
    "MessageHygiene",
    "PruneCandidate",
    "StructureReport",
    "TierGovernor",
    "TierRule",
    "default_tier_rules",
    "normalise_slug",
]


class ChannelBloatError(RuntimeError):
    """Raised when the live server has drifted from the lean channel budget."""


# --------------------------------------------------------------------------- #
# Slug normalisation + the canonical lean structure spec
# --------------------------------------------------------------------------- #
_NON_SLUG = re.compile(r"[^a-z0-9-]+")


def normalise_slug(name: Any) -> str:
    """``"⚔️・primary-calls" -> "primary-calls"``; ``"🎯-15m-btc" -> "-15m-btc"``.

    Retains a leading dash so mis-named legacy channels are *detectable* rather
    than silently normalised away.
    """
    raw = str(name or "")
    if "\u30fb" in raw:  # the ・ separator used by every themed channel
        raw = raw.rsplit("\u30fb", 1)[-1]
    raw = raw.strip().lower().replace("_", "-").replace(" ", "-")
    return _NON_SLUG.sub("", raw)


#: category slug -> the exact channel slugs it may contain (the lean ship structure)
SPEC_CHANNELS: dict[str, frozenset[str]] = {
    "the-main-deck": frozenset(
        {"primary-calls", "15m-btc-calls", "charts-radar", "fleet-wire", "support-desk",
         "kraken-live-calls"}
    ),
    "the-gangplank": frozenset(
        {"welcome-aboard", "ship-manifest", "ship-rules", "verify-deckhand",
         "how-to-join-vip", "captains-dispatches"}
    ),
    "treasure-chest": frozenset({"pnl-scorecards", "daily-ledger"}),
    "captains-quarters": frozenset(
        {"vip-lounge", "wallet-control-desk", "vip-alerts-mirror", "support-tickets"}
    ),
    "engine-room": frozenset({"bot-telemetry", "invite-tracker", "admin-controls"}),
}

#: voice rooms are allowed but are not "content" channels
SPEC_VOICE: frozenset[str] = frozenset({"general", "15-min-btc-live"})

#: the plain "Voice Channels" category that parents the voice rooms
SPEC_VOICE_CATEGORY = "voice-channels"

#: total channel budget = text channels + voice rooms + themed categories + the voice category
SPEC_TOTAL_CHANNELS = (
    sum(len(v) for v in SPEC_CHANNELS.values())
    + len(SPEC_VOICE)
    + len(SPEC_CHANNELS)
    + 1
)


# --------------------------------------------------------------------------- #
# Destructive-action guard (cooldown + explicit confirmation)
# --------------------------------------------------------------------------- #
class DestructiveGuard:
    """Cooldown + explicit-confirmation gate for every destructive Discord action.

    Prevents two failure modes: a scheduled job purging a live feed on every tick,
    and a stray call purging without a human explicitly opting in.
    """

    def __init__(
        self,
        *,
        cooldown_sec: float = 300.0,
        now_fn: Callable[[], float] | None = None,
        expected_token: str = "",
    ) -> None:
        self.cooldown_sec = max(0.0, float(cooldown_sec))
        self._now = now_fn or time.time
        self._expected_token = str(expected_token or "")
        self._last: dict[str, float] = {}

    def ready(self, action: str) -> bool:
        last = self._last.get(action)
        return last is None or (self._now() - last) >= self.cooldown_sec

    def mark(self, action: str) -> None:
        self._last[action] = self._now()

    def authorise(self, action: str, *, confirm: bool = False, token: str = "") -> tuple[bool, str]:
        """``(allowed, reason)`` — the single gate every destructive op must pass."""
        if not confirm:
            return False, "confirm_required"
        if self._expected_token and str(token) != self._expected_token:
            return False, "bad_token"
        if not self.ready(action):
            return False, "cooldown"
        self.mark(action)
        return True, "authorised"

    def snapshot(self) -> dict[str, Any]:
        now = self._now()
        return {
            "cooldown_sec": self.cooldown_sec,
            "actions": {
                k: round(max(0.0, self.cooldown_sec - (now - v)), 1) for k, v in self._last.items()
            },
        }


# --------------------------------------------------------------------------- #
# Message hygiene — TTL-based stale pruning
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class PruneCandidate:
    """One message selected for removal by the hygiene plan."""

    message_id: str
    channel_id: str
    age_sec: float
    reason: str            # "stale" | "too_old_for_bulk"
    pinned: bool = False

    @property
    def bulk_deletable(self) -> bool:
        return self.reason == "stale"


def _epoch(msg: dict[str, Any], now: float) -> float:
    """Best-effort message timestamp (epoch seconds); unknown -> ``now`` (never stale)."""
    for key in ("ts", "timestamp", "created_at"):
        raw = msg.get(key)
        if raw is None:
            continue
        if isinstance(raw, (int, float)):
            return float(raw)
        text = str(raw).strip().replace("Z", "+00:00")
        try:
            from datetime import datetime

            return datetime.fromisoformat(text).timestamp()
        except ValueError:
            continue
    return now


class MessageHygiene:
    """TTL-based stale-message pruning with a dry-run-first execution model.

    :meth:`plan` is pure (no I/O) and returns the exact candidate set; :meth:`execute`
    refuses to act unless ``confirm=True`` **and** the shared
    :class:`DestructiveGuard` cooldown allows it. Messages past Discord's 14-day
    bulk-delete cliff are routed to single deletes instead of being lost.
    """

    def __init__(
        self,
        *,
        guard: DestructiveGuard | None = None,
        bulk_delete: Callable[[str, list[str]], Awaitable[Any]] | None = None,
        single_delete: Callable[[str, str], Awaitable[Any]] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        now_fn: Callable[[], float] | None = None,
        batch: int = BULK_DELETE_BATCH,
        max_age_sec: float = BULK_DELETE_MAX_AGE_SEC,
    ) -> None:
        self._guard = guard or DestructiveGuard()
        self._bulk_delete = bulk_delete
        self._single_delete = single_delete
        self._sleep = sleep
        self._now = now_fn or time.time
        self.batch = max(1, int(batch))
        self.max_age_sec = float(max_age_sec)

    @property
    def guard(self) -> DestructiveGuard:
        return self._guard

    def plan(
        self,
        messages: list[dict[str, Any]],
        *,
        ttl_sec: float,
        keep_pinned: bool = True,
        channel_id: str = "",
    ) -> list[PruneCandidate]:
        """Pure: select messages older than ``ttl_sec`` for removal."""
        now = self._now()
        out: list[PruneCandidate] = []
        for msg in messages:
            mid = str(msg.get("id") or "").strip()
            if not mid:
                continue
            pinned = bool(msg.get("pinned"))
            if pinned and keep_pinned:
                continue
            age = now - _epoch(msg, now)
            if age < float(ttl_sec):
                continue
            out.append(
                PruneCandidate(
                    message_id=mid,
                    channel_id=str(msg.get("channel_id") or channel_id),
                    age_sec=round(age, 1),
                    reason="stale" if age <= self.max_age_sec else "too_old_for_bulk",
                    pinned=pinned,
                )
            )
        return out

    async def execute(
        self,
        plan: list[PruneCandidate],
        *,
        dry_run: bool = True,
        confirm: bool = False,
        token: str = "",
        action: str = "prune",
        pacing_sec: float = 0.5,
    ) -> dict[str, Any]:
        """Execute a plan. Dry-run by default; ``confirm=True`` + guard required."""
        summary: dict[str, Any] = {
            "candidates": len(plan),
            "bulk": sum(1 for c in plan if c.bulk_deletable),
            "single": sum(1 for c in plan if not c.bulk_deletable),
        }
        if dry_run:
            return {"dry_run": True, **summary,
                    "plan": [c.__dict__ if hasattr(c, "__dict__") else {
                        "message_id": c.message_id, "channel_id": c.channel_id,
                        "age_sec": c.age_sec, "reason": c.reason,
                    } for c in plan]}
        if not plan:
            return {"dry_run": False, "ok": True, "deleted": 0, **summary}

        allowed, reason = self._guard.authorise(action, confirm=confirm, token=token)
        if not allowed:
            return {"dry_run": False, "ok": False, "reason": reason, **summary}

        deleted = failed = 0
        by_channel: dict[str, list[PruneCandidate]] = {}
        for cand in plan:
            by_channel.setdefault(cand.channel_id, []).append(cand)

        for ch_id, cands in by_channel.items():
            bulk_ids = [c.message_id for c in cands if c.bulk_deletable]
            for i in range(0, len(bulk_ids), self.batch):
                chunk = bulk_ids[i:i + self.batch]
                if self._bulk_delete is None:
                    failed += len(chunk)
                    continue
                try:
                    await self._bulk_delete(ch_id, chunk)
                    deleted += len(chunk)
                except Exception as exc:  # noqa: BLE001 - keep pruning the rest
                    failed += len(chunk)
                    logger.warning("hygiene: bulk delete failed on %s: %s", ch_id, exc)
                if self._sleep is not None and pacing_sec:
                    await self._sleep(pacing_sec)
            for cand in (c for c in cands if not c.bulk_deletable):
                if self._single_delete is None:
                    failed += 1
                    continue
                try:
                    await self._single_delete(ch_id, cand.message_id)
                    deleted += 1
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    logger.warning("hygiene: single delete failed on %s: %s", cand.message_id, exc)

        return {"dry_run": False, "ok": failed == 0, "deleted": deleted, "failed": failed,
                **summary}


# --------------------------------------------------------------------------- #
# Zero-bloat channel structure guard
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class StructureReport:
    """Outcome of a structure audit — drift is *reported*, never auto-created."""

    ok: bool
    total: int
    budget: int
    orphans: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    misnamed: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "total": self.total, "budget": self.budget,
            "orphans": self.orphans, "unknown": self.unknown,
            "misnamed": self.misnamed, "missing": self.missing, "notes": self.notes,
        }


class ChannelStructureGuard:
    """The **zero-bloat** invariant: a fixed budget of purpose-built channels.

    Audit only — this class never creates or deletes a channel. Use
    :meth:`propose` to justify a *new* room; without a concrete operational event
    and justification the proposal is rejected by design.
    """

    def __init__(
        self,
        *,
        spec: dict[str, frozenset[str]] | None = None,
        voice: frozenset[str] | None = None,
        budget: int | None = None,
    ) -> None:
        self.spec = spec if spec is not None else SPEC_CHANNELS
        self.voice = voice if voice is not None else SPEC_VOICE
        self.budget = int(budget if budget is not None else SPEC_TOTAL_CHANNELS)

    @property
    def allowed_text(self) -> set[str]:
        out: set[str] = set()
        for slugs in self.spec.values():
            out |= set(slugs)
        return out

    def audit(self, channels: list[dict[str, Any]]) -> StructureReport:
        """Compare live channels against the lean spec (pure, no I/O)."""
        orphans: list[str] = []
        unknown: list[str] = []
        misnamed: list[str] = []
        seen: set[str] = set()

        for ch in channels:
            ctype = int(ch.get("type", 0))
            if ctype == 4:
                continue
            slug = normalise_slug(ch.get("name"))
            seen.add(slug)
            if slug.startswith("-") or not slug:
                misnamed.append(str(ch.get("name")))
                continue
            if ctype == 2:
                if slug not in self.voice:
                    unknown.append(str(ch.get("name")))
                continue
            if ctype != 0:
                continue
            if not ch.get("parent_id"):
                orphans.append(str(ch.get("name")))
            if slug not in self.allowed_text:
                unknown.append(str(ch.get("name")))

        missing = sorted((self.allowed_text | set(self.voice)) - seen)
        total = len(channels)
        ok = not (orphans or unknown or misnamed or missing) and total <= self.budget
        notes: list[str] = []
        if total > self.budget:
            notes.append(f"over budget: {total} > {self.budget}")
        return StructureReport(ok=ok, total=total, budget=self.budget, orphans=orphans,
                               unknown=unknown, misnamed=misnamed, missing=missing, notes=notes)

    def assert_lean(self, channels: list[dict[str, Any]]) -> StructureReport:
        """Raise :class:`ChannelBloatError` when the structure has drifted."""
        report = self.audit(channels)
        if not report.ok:
            raise ChannelBloatError(f"channel structure drift: {report.as_dict()}")
        return report

    def propose(self, slug: str, *, justification: str = "", event: str = "") -> dict[str, Any]:
        """Gate for a *new* channel. Requires a real event + justification."""
        slug = normalise_slug(slug)
        if slug in self.allowed_text or slug in self.voice:
            return {"accepted": False, "reason": "already_exists", "slug": slug}
        if not justification.strip():
            return {"accepted": False, "reason": "justification_required", "slug": slug}
        if not event.strip():
            return {"accepted": False, "reason": "operational_event_required", "slug": slug}
        return {
            "accepted": True,
            "reason": "justified",
            "slug": slug,
            "justification": justification.strip(),
            "event": event.strip(),
            "note": "prefer embeds/edits/pins; a new room is a last resort",
        }


# --------------------------------------------------------------------------- #
# Tier / access governance
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class TierRule:
    """Declared least-privilege overwrite for one channel's ``@everyone`` role.

    ``require_visible`` is the one *deliberate* widening: it means "this room MUST be
    visible to members", so the governor clears a stray ``VIEW_CHANNEL`` deny and
    guarantees the allow. Use it only for public, member-facing feeds — the diff
    marks such a change with ``widens=True`` so it is never silent.
    """

    slug: str
    deny_everyone: int = 0
    allow_everyone: int = 0
    require_visible: bool = False

    def desired(self) -> dict[str, int]:
        view = PERM_VIEW_CHANNEL if self.require_visible else 0
        deny = int(self.deny_everyone) & ~view
        return {"allow": int(self.allow_everyone) | view, "deny": deny}


def default_tier_rules() -> list[TierRule]:
    """Least-privilege defaults for the live feeds and private rooms.

    * **Public member-facing feeds** — readable, ``@everyone`` cannot post, and
      ``require_visible`` guarantees the room is never hidden (a public call feed
      must always be reachable).
    * **Bot-authored ledgers** — read-only *and* manage-messages denied.
    * **VIP / admin rooms** — hidden entirely (``VIEW_CHANNEL`` denied).
    * ``support-desk`` is intentionally **unmanaged**: members must be able to post.
    """
    read_only = PERM_SEND_MESSAGES | PERM_MANAGE_MESSAGES
    hidden = PERM_VIEW_CHANNEL | PERM_SEND_MESSAGES

    def public(slug: str) -> TierRule:
        return TierRule(slug, deny_everyone=PERM_SEND_MESSAGES, require_visible=True)

    return [
        # public feeds — visible, read-only
        public("primary-calls"),
        public("15m-btc-calls"),
        public("kraken-live-calls"),
        public("charts-radar"),
        public("fleet-wire"),
        public("captains-dispatches"),
        # bot-authored ledgers — read-only, no manage
        TierRule("pnl-scorecards", deny_everyone=read_only),
        TierRule("daily-ledger", deny_everyone=read_only),
        # VIP / admin — hidden
        TierRule("vip-lounge", deny_everyone=hidden),
        TierRule("wallet-control-desk", deny_everyone=hidden),
        TierRule("vip-alerts-mirror", deny_everyone=hidden),
        TierRule("support-tickets", deny_everyone=PERM_SEND_MESSAGES),
        TierRule("bot-telemetry", deny_everyone=hidden),
        TierRule("invite-tracker", deny_everyone=hidden),
        TierRule("admin-controls", deny_everyone=hidden),
    ]


class TierGovernor:
    """Reconcile ``@everyone`` overwrites against the declared spec, diff-first.

    Drift is *computed* (pure) before anything is written; :meth:`apply` is dry-run
    by default and passes through the same :class:`DestructiveGuard` as pruning.
    """

    def __init__(
        self,
        *,
        rules: list[TierRule] | None = None,
        everyone_id: str,
        set_overwrites: Callable[..., Awaitable[Any]] | None = None,
    ) -> None:
        self.rules = {normalise_slug(r.slug): r for r in (rules or default_tier_rules())}
        self.everyone_id = str(everyone_id)
        self._set = set_overwrites

    def diff(self, channels: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Pure: channels whose ``@everyone`` overwrite disagrees with the spec."""
        out: list[dict[str, Any]] = []
        for ch in channels:
            if int(ch.get("type", 0)) != 0:
                continue
            slug = normalise_slug(ch.get("name"))
            rule = self.rules.get(slug)
            if rule is None:
                continue
            current = next(
                (o for o in ch.get("permission_overwrites", [])
                 if str(o.get("id")) == self.everyone_id),
                None,
            )
            cur_allow = int((current or {}).get("allow", 0) or 0)
            cur_deny = int((current or {}).get("deny", 0) or 0)
            deny_bits = int(rule.deny_everyone)
            # TIGHTEN ONLY by default: add the rule's bits to `deny` and remove them
            # from `allow`, so a reconcile never grants a permission the live overlay
            # did not already hold.
            want_deny = cur_deny | deny_bits
            want_allow = (cur_allow & ~deny_bits) | int(rule.allow_everyone)
            # The single declared widening: keep a public feed reachable for members.
            if rule.require_visible:
                want_deny &= ~PERM_VIEW_CHANNEL
                want_allow |= PERM_VIEW_CHANNEL
            if want_allow == cur_allow and want_deny == cur_deny:
                continue
            out.append({
                "channel_id": str(ch.get("id")),
                "slug": slug,
                "current": {"allow": cur_allow, "deny": cur_deny},
                "desired": {"allow": want_allow, "deny": want_deny},
                "widens": bool(want_allow & ~cur_allow),
                "restores_visibility": bool(
                    rule.require_visible and (cur_deny & PERM_VIEW_CHANNEL)
                ),
            })
        return out

    async def apply(
        self,
        diff: list[dict[str, Any]],
        *,
        dry_run: bool = True,
        confirm: bool = False,
        guard: DestructiveGuard | None = None,
        action: str = "tier_reconcile",
    ) -> dict[str, Any]:
        """Write the diffs. Dry-run by default; ``confirm`` (+guard) to execute."""
        if dry_run:
            return {"dry_run": True, "changes": len(diff), "plan": diff}
        if not diff:
            return {"dry_run": False, "ok": True, "applied": 0, "changes": 0}
        if guard is not None:
            allowed, reason = guard.authorise(action, confirm=confirm)
            if not allowed:
                return {"dry_run": False, "ok": False, "reason": reason, "changes": len(diff)}
        elif not confirm:
            return {"dry_run": False, "ok": False, "reason": "confirm_required",
                    "changes": len(diff)}
        if self._set is None:
            return {"dry_run": False, "ok": False, "reason": "no_setter", "changes": len(diff)}

        applied = failed = 0
        for change in diff:
            try:
                await self._set(change["channel_id"], self.everyone_id, change["desired"])
                applied += 1
            except Exception as exc:  # noqa: BLE001 - keep reconciling the rest
                failed += 1
                logger.warning("tier: overwrite set failed on %s: %s", change["slug"], exc)
        return {"dry_run": False, "ok": failed == 0, "applied": applied, "failed": failed}




