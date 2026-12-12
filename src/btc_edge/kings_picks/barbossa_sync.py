"""Barbossa wallet sync: friendly, DM-only Kalshi API-key onboarding.

Who it serves
-------------
Paid AUTOMATION members only (``tier_2_automation`` / ``tier_3_lifetime``) whose
tenant-tree node is ``active`` or ``pending_setup`` and whose Kalshi wallet is
not verified yet. Signals-only (``tier_1_signals``), revoked, expired and paused
members are told why, and nothing about their account changes. The tier ALWAYS
comes from the tenant tree (portal / admin); this flow never grants or chooses a
plan, so it can never upgrade a member or revive a revoked one.

How it works
------------
* Entry: ``/start sync``, ``/setup``, ``/sync``, ``/register`` or the inline
  "Sync My Kalshi Wallet" button, in a PRIVATE chat.
* Step 1: the API Key ID. Step 2: the private key, pasted PEM or an uploaded
  ``.pem``/``.txt`` file. Both Ed25519 (``BEGIN PRIVATE KEY``) and RSA
  (``BEGIN RSA PRIVATE KEY``) keys work: ``KalshiSigner`` detects the type.
* The key message is deleted the moment it is read. The PEM is never logged,
  echoed or kept in the conversation state (only the key id is).
* The key is verified LIVE (signed ``GET /portfolio/balance``) before anything
  is stored. Common failures come back as plain-English Barbossa guidance.
* On PASS the key goes to the canonical store (``USER_<id>`` -> encrypted tenant
  vault; a named static lane such as ``KAIDONNO`` -> the encrypted static slot),
  the tree records the passing healthcheck (``trading_enabled`` flips on for the
  next signal, no restart) and the Admin gets a zero-secret alert.
* In any group chat a key (or a sync command) is deleted where possible and the
  member gets a one-tap private DM button instead.

Proactive nudges are rate limited per tenant (one per :data:`NUDGE_COOLDOWN_SEC`,
"Remind Me Later" snoozes, a synced member is never nudged) and an unreachable DM
(``Forbidden`` / ``chat not found``) is recorded as ``dm_reachable = 0`` instead
of raising. ``/unsynced`` is the Admin radar.
"""

from __future__ import annotations

import html
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from btc_edge.accounts import access_control as ac
from btc_edge.accounts.tenant_tree import (
    CRED_ENV_STATIC,
    CRED_TENANT_VAULT,
    ROLE_PARTNER,
    STATUS_ACTIVE,
    STATUS_EXPIRED,
    STATUS_PAUSED,
    STATUS_PENDING_SETUP,
    STATUS_REVOKED,
    TIER_2_AUTOMATION,
    TIER_3_LIFETIME,
    TenantNode,
    TenantTreeStore,
    get_tenant_tree,
)

logger = logging.getLogger(__name__)
security_log = logging.getLogger("btc_edge.security")

#: Deep-link payload: ``https://t.me/<bot>?start=sync``.
SYNC_PAYLOAD = "sync"
#: Commands that open the flow in a private chat.
SYNC_COMMANDS: frozenset[str] = frozenset({"sync", "setup", "register"})
#: Inline-button namespace (``bsync:<action>[:<tenant>]``).
CALLBACK_PREFIX = "bsync:"

AUTOMATION_TIERS: frozenset[str] = frozenset({TIER_2_AUTOMATION, TIER_3_LIFETIME})
SYNC_ELIGIBLE_STATUSES: frozenset[str] = frozenset({STATUS_ACTIVE, STATUS_PENDING_SETUP})

BLOCKER_NO_KEY = "no_key"
BLOCKER_AUTH_FAILED = "auth_failed"
BLOCKER_DM_NOT_STARTED = "dm_not_started"

#: Static wallet lanes Barbossa may write a key for (only when ``.env`` is empty).
STATIC_SYNCABLE: frozenset[str] = frozenset({"KAIDONNO"})

FLOW_TTL_SEC = 15 * 60
NUDGE_COOLDOWN_SEC = 36 * 3600
SNOOZE_SEC = 72 * 3600
MAX_KEY_FILE_BYTES = 16_384

STEP_KEY_ID = "key_id"
STEP_PRIVATE_KEY = "private_key"

_KEY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{7,63}$")
_KEY_FILE_SUFFIXES = (".pem", ".txt", ".key", ".p8", ".pkcs8")

TIER_LABEL = {
    TIER_2_AUTOMATION: "Full Automation",
    TIER_3_LIFETIME: "Lifetime",
}

#: Kalshi production base URL: member wallets are always real-money accounts.
def _kalshi_base_url() -> str:
    from btc_edge.kings_picks.skubycx_wallet import _base_url

    return _base_url()


def _esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=False)


def _mask_tg(uid: Any) -> str:
    return f"…{str(uid)[-3:]}" if uid else "unbound"


# ---------------------------------------------------------------------------
# Persistent nudge / reachability state (stored beside the tenant tree)
# ---------------------------------------------------------------------------

_STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS barbossa_sync_state (
    tenant_id TEXT PRIMARY KEY,
    last_sync_prompt_at REAL,
    sync_prompt_count INTEGER NOT NULL DEFAULT 0,
    sync_prompt_snoozed_until REAL,
    dm_reachable INTEGER,
    last_auth_error TEXT NOT NULL DEFAULT '',
    last_auth_at REAL,
    updated_at REAL NOT NULL
)
"""


@dataclass(frozen=True, slots=True)
class SyncState:
    tenant_id: str
    last_sync_prompt_at: float | None = None
    sync_prompt_count: int = 0
    sync_prompt_snoozed_until: float | None = None
    dm_reachable: bool | None = None
    last_auth_error: str = ""
    last_auth_at: float | None = None


class SyncStateStore:
    """Per-tenant anti-spam + reachability ledger (no secrets, ever)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as conn:
            conn.execute(_STATE_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get(self, tenant_id: str) -> SyncState:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM barbossa_sync_state WHERE tenant_id = ?", (tenant_id,)
            ).fetchone()
        if row is None:
            return SyncState(tenant_id=tenant_id)
        reach = row["dm_reachable"]
        return SyncState(
            tenant_id=tenant_id,
            last_sync_prompt_at=row["last_sync_prompt_at"],
            sync_prompt_count=int(row["sync_prompt_count"] or 0),
            sync_prompt_snoozed_until=row["sync_prompt_snoozed_until"],
            dm_reachable=None if reach is None else bool(reach),
            last_auth_error=str(row["last_auth_error"] or ""),
            last_auth_at=row["last_auth_at"],
        )

    def _upsert(self, tenant_id: str, **fields: Any) -> None:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO barbossa_sync_state (tenant_id, updated_at) VALUES (?, ?)",
                (tenant_id, now),
            )
            if fields:
                sets = ", ".join(f"{k} = ?" for k in fields)
                conn.execute(
                    f"UPDATE barbossa_sync_state SET {sets}, updated_at = ? WHERE tenant_id = ?",
                    (*fields.values(), now, tenant_id),
                )

    def note_prompt(self, tenant_id: str, now: float) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO barbossa_sync_state (tenant_id, updated_at) VALUES (?, ?)",
                (tenant_id, now),
            )
            conn.execute(
                "UPDATE barbossa_sync_state SET last_sync_prompt_at = ?, "
                "sync_prompt_count = sync_prompt_count + 1, updated_at = ? WHERE tenant_id = ?",
                (now, now, tenant_id),
            )

    def snooze(self, tenant_id: str, until: float) -> None:
        self._upsert(tenant_id, sync_prompt_snoozed_until=float(until))

    def set_dm_reachable(self, tenant_id: str, reachable: bool) -> None:
        self._upsert(tenant_id, dm_reachable=int(bool(reachable)))

    def note_auth(self, tenant_id: str, error: str, now: float) -> None:
        self._upsert(tenant_id, last_auth_error=str(error or "")[:64], last_auth_at=now)


_state_stores: dict[str, SyncStateStore] = {}
_state_lock = threading.Lock()


def get_state_store(tree: TenantTreeStore | None = None) -> SyncStateStore:
    path = str((tree or get_tenant_tree()).path)
    with _state_lock:
        store = _state_stores.get(path)
        if store is None:
            store = _state_stores[path] = SyncStateStore(path)
        return store


def reset_state_stores() -> None:
    with _state_lock:
        _state_stores.clear()
    with _flows_lock:
        _flows.clear()


# ---------------------------------------------------------------------------
# Eligibility + the admin radar
# ---------------------------------------------------------------------------


def is_automation_member(node: TenantNode | None) -> bool:
    return node is not None and node.role == ROLE_PARTNER and node.tier in AUTOMATION_TIERS


def needs_sync(node: TenantNode | None, now: float | None = None) -> bool:
    """An automation member, active/pending, whose wallet is not verified."""
    if not is_automation_member(node):
        return False
    assert node is not None
    if node.effective_status(now) not in SYNC_ELIGIBLE_STATUSES:
        return False
    return not node.wallet_auth_ok


def blocker_for(node: TenantNode, state: SyncState) -> str:
    """The ONE thing stopping this member from trading right now."""
    if state.dm_reachable is False or node.telegram_user_id is None:
        return BLOCKER_DM_NOT_STARTED
    if state.last_auth_error or node.wallet_auth_checked_at is not None:
        return BLOCKER_AUTH_FAILED
    return BLOCKER_NO_KEY


@dataclass(frozen=True, slots=True)
class UnsyncedMember:
    tenant_id: str
    handle: str
    masked_telegram: str
    tier: str
    status: str
    blocker: str
    last_prompt_at: float | None
    prompt_count: int


def unsynced_members(
    *, tree: TenantTreeStore | None = None, now: float | None = None
) -> list[UnsyncedMember]:
    """Every automation-tier member still missing a verified Kalshi wallet."""
    tree = tree or get_tenant_tree()
    states = get_state_store(tree)
    out: list[UnsyncedMember] = []
    for node in tree.list_all():
        if not needs_sync(node, now):
            continue
        st = states.get(node.tenant_id)
        out.append(UnsyncedMember(
            tenant_id=node.tenant_id,
            handle=node.handle,
            masked_telegram=_mask_tg(node.telegram_user_id),
            tier=node.tier,
            status=node.effective_status(now),
            blocker=blocker_for(node, st),
            last_prompt_at=st.last_sync_prompt_at,
            prompt_count=st.sync_prompt_count,
        ))
    return out


def _fmt_when(ts: float | None) -> str:
    if not ts:
        return "never"
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts))


def sync_link(bot_username: str | None) -> str:
    from btc_edge.kings_picks.personal_dm_console import BOT_USERNAME_DEFAULT

    return f"https://t.me/{bot_username or BOT_USERNAME_DEFAULT}?start={SYNC_PAYLOAD}"


def unsynced_radar(
    *, tree: TenantTreeStore | None = None, now: float | None = None
) -> tuple[str, dict[str, Any] | None]:
    """The Admin ``/unsynced`` card + its per-member action buttons."""
    members = unsynced_members(tree=tree, now=now)
    auth_lines = _auth_failed_lines()
    if not members:
        return ("🧭 <b>UNSYNCED AUTOMATION MEMBERS</b>\n\n"
                "✅ Every paid automation member has a verified Kalshi wallet."
                + ("\n\n" + "\n".join(auth_lines) if auth_lines else "")), None
    lines = [f"🧭 <b>UNSYNCED AUTOMATION MEMBERS</b> ({len(members)})",
             "<i>Tier 2 / Tier 3 only. Signals-only, revoked and expired are excluded.</i>", ""]
    rows: list[list[dict[str, str]]] = []
    for m in members:
        handle = f"@{_esc(m.handle)}" if m.handle else "-"
        lines.append(
            f"• <code>{_esc(m.tenant_id)}</code> {handle} ({m.masked_telegram}) · "
            f"{_esc(m.tier)} · {_esc(m.status)}\n"
            f"   blocker: <b>{m.blocker}</b> · last prompt: {_fmt_when(m.last_prompt_at)} "
            f"({m.prompt_count} sent)"
        )
        short = m.handle or m.tenant_id
        rows.append([
            {"text": f"📨 Greet {short}"[:40], "callback_data": f"{CALLBACK_PREFIX}nudge:{m.tenant_id}"},
            {"text": f"🔗 Link {short}"[:40], "callback_data": f"{CALLBACK_PREFIX}link:{m.tenant_id}"},
        ])
    if auth_lines:
        lines += [""] + auth_lines
    return "\n".join(lines), {"inline_keyboard": rows}


def _auth_failed_lines() -> list[str]:
    """Keys whose Kalshi 401 breaker is open (label + anonymized key only)."""
    try:
        from btc_edge.connectors.kalshi_client import auth_failed_keys

        failed = auth_failed_keys()
    except Exception:  # noqa: BLE001 - the radar must render regardless
        return []
    if not failed:
        return []
    out = [f"🔐 <b>AUTH_FAILED KEYS</b> ({len(failed)}) — Kalshi 401, calls paused"]
    for f in failed:
        out.append(f"• {_esc(f.get('label') or 'unlabelled')} <code>{_esc(f['key'])}</code> "
                   f"· {int(f.get('failures') or 0)} consecutive 401s · since {_fmt_when(f.get('since'))}")
    return out


def tree_sync_footer(*, tree: TenantTreeStore | None = None, now: float | None = None) -> str:
    """One line appended to Admin ``/tree``: who still needs a wallet."""
    members = unsynced_members(tree=tree, now=now)
    if not members:
        return "🧭 Wallet sync: every automation member is verified."
    names = ", ".join(f"{m.tenant_id} ({m.blocker})" for m in members)
    return f"🧭 Wallet sync pending ({len(members)}): {_esc(names)} · /unsynced"


# ---------------------------------------------------------------------------
# Live Kalshi verification + friendly error mapping
# ---------------------------------------------------------------------------

RESULT_OK = "ok"
RESULT_MALFORMED_PEM = "malformed_pem"
RESULT_AUTH_NOT_FOUND = "auth_not_found"
RESULT_INSUFFICIENT_SCOPE = "insufficient_scope"
RESULT_UNREACHABLE = "kalshi_unreachable"


@dataclass(frozen=True, slots=True)
class VerifyResult:
    code: str
    balance_cents: int | None = None
    http_status: int | None = None
    key_type: str = ""

    @property
    def ok(self) -> bool:
        return self.code == RESULT_OK


def _status_and_body(exc: BaseException) -> tuple[int | None, str]:
    resp = getattr(exc, "response", None)
    status = getattr(exc, "status_code", None)
    if status is None and resp is not None:
        status = getattr(resp, "status_code", None)
    body = ""
    if resp is not None:
        try:
            body = str(resp.text or "")[:500]
        except Exception:  # noqa: BLE001 - a body is a hint only
            body = ""
    try:
        return (int(status) if status is not None else None), body
    except (TypeError, ValueError):
        return None, body


def classify_failure(status: int | None, body: str) -> str:
    """Map a Kalshi auth failure to a Barbossa guidance code."""
    text = (body or "").lower()
    if status == 403 or "insufficient_scope" in text or "scope" in text:
        return RESULT_INSUFFICIENT_SCOPE
    if status == 401 or "not_found" in text or "incorrect_api_key" in text:
        return RESULT_AUTH_NOT_FOUND
    return RESULT_UNREACHABLE


def _balance_cents(payload: Any) -> int | None:
    from btc_edge.execution.cashout_healthcheck import _balance_cents as parse

    return parse(payload)


ClientFactory = Callable[[Any], Any]


async def verify_credentials(
    key_id: str,
    pem: str,
    *,
    client_factory: ClientFactory | None = None,
    timeout_s: float = 15.0,
) -> VerifyResult:
    """Sign a LIVE ``GET /portfolio/balance`` with the submitted key. Never raises."""
    import asyncio

    try:
        from btc_edge.connectors.kalshi_client import KalshiClient, KalshiSigner

        signer = KalshiSigner(str(key_id).strip(), pem)
        key_type = signer.key_type
    except Exception as exc:  # noqa: BLE001 - malformed material
        logger.info("barbossa sync: submitted key failed to load (%s)", type(exc).__name__)
        return VerifyResult(RESULT_MALFORMED_PEM)
    if client_factory is not None:
        client = client_factory(signer)
    else:
        client = KalshiClient(signer=signer, base_url=_kalshi_base_url())
    try:
        payload = await asyncio.wait_for(client.get_balance(force=True), timeout=timeout_s)
    except TimeoutError:
        return VerifyResult(RESULT_UNREACHABLE, key_type=key_type)
    except Exception as exc:  # noqa: BLE001 - classify, never crash a DM
        status, body = _status_and_body(exc)
        code = classify_failure(status, body)
        logger.info("barbossa sync: Kalshi refused the key (status=%s code=%s)", status, code)
        return VerifyResult(code, http_status=status, key_type=key_type)
    finally:
        closer = getattr(client, "aclose", None)
        if closer is not None:
            try:
                await closer()
            except Exception:  # noqa: BLE001 - cleanup only
                pass
    cents = _balance_cents(payload)
    if cents is None:
        return VerifyResult(RESULT_UNREACHABLE, http_status=200, key_type=key_type)
    return VerifyResult(RESULT_OK, balance_cents=cents, http_status=200, key_type=key_type)


# ---------------------------------------------------------------------------
# Copy (plain-English, friendly Barbossa tone)
# ---------------------------------------------------------------------------


def greeting_text(node: TenantNode) -> str:
    name = _esc(node.handle) if node.handle else "matey"
    tier = TIER_LABEL.get(node.tier, node.tier.replace("_", " "))
    return (
        f"🏴‍☠️ <b>Ahoy, {name}! Captain Barbossa here.</b>\n\n"
        f"Yer <b>{_esc(tier)}</b> cabin is paid up and ready. The one thing left is "
        "connecting yer Kalshi wallet, so the crew can trade for ye automatically.\n\n"
        "It takes about two minutes, in two steps:\n"
        "1️⃣ Yer Kalshi <b>API Key ID</b>\n"
        "2️⃣ Yer <b>Private Key</b> (paste it, or send me the .pem file)\n\n"
        "🔐 I delete yer key message the moment I read it. It's stored encrypted and "
        "only ever used to place YER trades. Never paste keys in a group chat.\n\n"
        "Ready to set sail?"
    )


def greeting_keyboard() -> dict[str, Any]:
    return {"inline_keyboard": [
        [{"text": "⚓ Sync My Kalshi Wallet", "callback_data": f"{CALLBACK_PREFIX}start"}],
        [{"text": "⏰ Remind Me Later", "callback_data": f"{CALLBACK_PREFIX}later"}],
    ]}


STEP1_TEXT = (
    "<b>Step 1 of 2: yer API Key ID</b>\n\n"
    "On Kalshi (the real <b>Production</b> site, kalshi.com, not Demo):\n"
    "1. Open <b>Account Settings → API Keys</b>\n"
    "2. Tap <b>Create New API Key</b> and give it <b>Read + Write</b> (trading) access\n"
    "3. Kalshi shows a <b>Key ID</b> and gives ye a <b>private key</b> file. Keep both.\n\n"
    "Now paste just the <b>Key ID</b> here. It looks like <code>a1b2c3d4-e5f6-…</code>\n"
    "Type /cancel any time to stop."
)


def step2_text(key_id: str) -> str:
    return (
        f"✅ Got yer Key ID (ending <code>{_esc(key_id[-4:])}</code>).\n\n"
        "<b>Step 2 of 2: yer Private Key</b>\n\n"
        "Paste the whole key, from <code>-----BEGIN … PRIVATE KEY-----</code> down to "
        "<code>-----END … PRIVATE KEY-----</code>, or just send me the <b>.pem</b> / .txt "
        "file Kalshi gave ye. I'll delete it from this chat straight away."
    )


CHECKING_TEXT = "🔎 Key received and wiped from the chat. Checking it with Kalshi…"

FAILURE_TEXT = {
    RESULT_MALFORMED_PEM: (
        "⚠️ That key didn't load, matey. Make sure ye sent the <b>whole</b> block, "
        "including the <code>-----BEGIN</code> and <code>-----END</code> lines, or just "
        "send the .pem file itself. Send it again when ready (we're still on step 2)."
    ),
    RESULT_AUTH_NOT_FOUND: (
        "⚠️ Kalshi didn't recognise that key (401). It's usually one of these:\n"
        "• a typo in the <b>Key ID</b>\n"
        "• the Key ID and private key come from <b>different</b> keys\n"
        "• it's a <b>Demo</b> key. I need a <b>Production</b> key from kalshi.com\n\n"
        "Nothing was saved. Let's start again: paste yer <b>Key ID</b>."
    ),
    RESULT_INSUFFICIENT_SCOPE: (
        "⚠️ Kalshi says this key doesn't have permission (403). Create a new key with "
        "<b>Read + Write</b> (trading) access, then paste the new <b>Key ID</b> here. "
        "Nothing was saved."
    ),
    RESULT_UNREACHABLE: (
        "⏳ I couldn't get an answer from Kalshi just now. Yer key was <b>not</b> saved. "
        "Send the private key again in a minute (we're still on step 2)."
    ),
}

NOT_A_MEMBER_TEXT = (
    "🏴‍☠️ Ahoy! I don't see a paid automation membership on this Telegram account yet. "
    "Pick a plan with /join. Once it's active I'll walk ye through connecting yer wallet."
)
REVOKED_TEXT = (
    "⛔ This membership isn't active, so I can't connect a wallet to it. "
    "If ye think that's wrong, reach the captain with /support."
)
PAUSED_TEXT = (
    "⏸ Yer account is paused right now, so wallet setup is on hold. "
    "Reach the captain with /support to get it moving again."
)
ENV_MANAGED_TEXT = (
    "⚓ Yer wallet is set up by the captain directly, so I can't swap its key from here. "
    "Ping /support if it needs changing."
)
ADMIN_TEXT = (
    "👑 Captain, yer own wallet lives in .env. Use /unsynced to see which members "
    "still need to connect theirs."
)
KEY_FIRST_TEXT = (
    "🧹 That looked like a <b>private key</b>, so I wiped it. I need the "
    "<b>Key ID</b> first (step 1). Paste the Key ID, then I'll ask for the key."
)
STRAY_KEY_TEXT = (
    "🧹 That looked like a private key, so I wiped it from the chat. To connect yer "
    "wallet, send /setup and I'll guide ye step by step."
)
BAD_KEY_ID_TEXT = (
    "⚠️ That doesn't look like a Key ID. It's one string of letters, numbers and dashes "
    "with no spaces (like <code>a1b2c3d4-e5f6-…</code>). Paste it again, or /cancel."
)
CANCELLED_TEXT = "🏴‍☠️ Wallet setup cancelled. Send /setup whenever ye're ready."
SNOOZED_TEXT = "⏰ Aye, I'll leave ye be for a few days. Send /setup whenever ye're ready."
FILE_TOO_BIG_TEXT = "⚠️ That file is too big to be a Kalshi key. Send the .pem file Kalshi gave ye."
FILE_UNREADABLE_TEXT = (
    "⚠️ I couldn't read that file. Try again, or paste the key text instead."
)


def group_warning_text(deleted: bool) -> str:
    wiped = "I've deleted that message. " if deleted else ""
    return (
        "⚠️ <b>Never share Kalshi keys in a group chat!</b> "
        f"{wiped}Tap below and we'll connect yer wallet in a private chat."
    )


def dm_button(bot_username: str | None) -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": "🔐 Set up privately with Barbossa",
                                  "url": sync_link(bot_username)}]]}


# ---------------------------------------------------------------------------
# Transport (injectable for tests)
# ---------------------------------------------------------------------------

_UNREACHABLE_MARKERS = (
    "bot can't initiate conversation",
    "bot was blocked by the user",
    "chat not found",
    "user is deactivated",
    "forbidden",
)


@dataclass(frozen=True, slots=True)
class SendResult:
    ok: bool
    unreachable: bool = False


@dataclass
class Transport:
    send: Callable[..., Awaitable[SendResult]]
    delete: Callable[[Any, Any], Awaitable[bool]]
    download: Callable[[str], Awaitable[str | None]]
    answer: Callable[[Any, str], Awaitable[bool]]
    bot_username: Callable[[], Awaitable[str | None]]


async def _tg_send(chat_id: Any, text: str, reply_markup: dict[str, Any] | None = None) -> SendResult:
    from btc_edge.kings_picks.personal_dm_console import _api, set_dm_reachable

    payload: dict[str, Any] = {"chat_id": str(chat_id), "text": text, "parse_mode": "HTML",
                               "disable_web_page_preview": True}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    body = await _api("sendMessage", payload)
    if body and body.get("ok"):
        return SendResult(True)
    desc = str((body or {}).get("description") or "").lower()
    code = (body or {}).get("error_code")
    unreachable = code in (400, 403) and any(m in desc for m in _UNREACHABLE_MARKERS)
    if unreachable:
        set_dm_reachable(chat_id, False)
    return SendResult(False, unreachable=unreachable)


async def _tg_delete(chat_id: Any, message_id: Any) -> bool:
    if message_id is None:
        return False
    from btc_edge.kings_picks.personal_dm_console import _api

    body = await _api("deleteMessage", {"chat_id": str(chat_id), "message_id": int(message_id)},
                      timeout=8.0)
    return bool(body and body.get("ok"))


async def _tg_download(file_id: str) -> str | None:
    from btc_edge.kings_picks.shipmate_commands import _download_document

    return await _download_document(file_id)


async def _tg_answer(callback_id: Any, text: str) -> bool:
    from btc_edge.kings_picks.personal_dm_console import answer_callback

    return await answer_callback(callback_id, text)


async def _tg_bot_username() -> str | None:
    from btc_edge.kings_picks.personal_dm_console import get_bot_username

    return await get_bot_username()


def default_transport() -> Transport:
    return Transport(send=_tg_send, delete=_tg_delete, download=_tg_download,
                     answer=_tg_answer, bot_username=_tg_bot_username)


# ---------------------------------------------------------------------------
# Conversation state (in memory: the key id only, never the PEM)
# ---------------------------------------------------------------------------


@dataclass
class _Flow:
    tenant_id: str
    step: str = STEP_KEY_ID
    key_id: str = ""
    started_at: float = field(default_factory=time.time)


_flows: dict[int, _Flow] = {}
_flows_lock = threading.RLock()


def _get_flow(uid: int, now: float) -> _Flow | None:
    with _flows_lock:
        flow = _flows.get(uid)
        if flow is not None and now - flow.started_at > FLOW_TTL_SEC:
            _flows.pop(uid, None)
            return None
        return flow


def _drop_flow(uid: int) -> None:
    with _flows_lock:
        _flows.pop(uid, None)


def in_flow(user_id: Any) -> bool:
    try:
        return _get_flow(int(user_id), time.time()) is not None
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# Authorization (tree is the only source of truth; re-checked at every step)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Gate:
    allowed: bool
    node: TenantNode | None = None
    message: str = ""


def authorize_sync(user_id: Any, *, tree: TenantTreeStore | None = None,
                   now: float | None = None) -> Gate:
    """May this AUTHENTICATED Telegram id bind a Kalshi key right now?"""
    tree = tree or get_tenant_tree()
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return Gate(False, message=NOT_A_MEMBER_TEXT)
    caller = ac.Caller(telegram_user_id=uid)
    if ac.is_admin(caller, store=tree):
        return Gate(False, message=ADMIN_TEXT)
    node = tree.get_by_telegram(uid)
    if node is None:
        return Gate(False, message=NOT_A_MEMBER_TEXT)
    status = node.effective_status(now)
    if status == STATUS_REVOKED:
        security_log.warning("SECURITY barbossa sync refused: revoked caller %s", _mask_tg(uid))
        return Gate(False, node, REVOKED_TEXT)
    if not is_automation_member(node):
        return Gate(False, node, ac.UPGRADE_PROMPT)
    if status == STATUS_EXPIRED:
        return Gate(False, node, ac.lifecycle_message(STATUS_EXPIRED))
    if status == STATUS_PAUSED:
        return Gate(False, node, PAUSED_TEXT)
    if status not in SYNC_ELIGIBLE_STATUSES:
        return Gate(False, node, REVOKED_TEXT)
    try:
        # Belt and braces: the shared zero-trust gate must agree.
        scoped = ac.authorize_wallet_action(caller, ac.ACTION_BIND_KEYS, store=tree, now=now)
    except ac.AccessDenied as exc:
        return Gate(False, node, exc.user_message)
    if scoped != node.tenant_id:
        return Gate(False, node, ac.GENERIC_DENIAL)
    if node.credential_source == CRED_ENV_STATIC or node.tenant_id in STATIC_SYNCABLE:
        if node.tenant_id not in STATIC_SYNCABLE or _static_env_present(node.tenant_id):
            return Gate(False, node, ENV_MANAGED_TEXT)
    elif not node.tenant_id.startswith("USER_"):
        return Gate(False, node, ENV_MANAGED_TEXT)
    return Gate(True, node)


def _static_env_present(tenant_id: str) -> bool:
    """True when the operator configured this static lane's key in ``.env``."""
    if tenant_id == "KAIDONNO":
        import os

        if (os.getenv("KALSHI_KAIDONNO_API_KEY_ID") or "").strip() and \
                (os.getenv("KALSHI_KAIDONNO_PRIVATE_KEY") or "").strip():
            return True
        try:
            from btc_edge.config import get_settings

            s = get_settings()
            return bool((s.kalshi_kaidonno_api_key_id or "").strip()
                        and (s.kalshi_kaidonno_private_key or "").strip())
        except Exception:  # noqa: BLE001 - unknown config: treat as not present
            return False
    return True


# ---------------------------------------------------------------------------
# Persisting a verified key
# ---------------------------------------------------------------------------


def persist_verified(node: TenantNode, key_id: str, pem: str, *,
                     tree: TenantTreeStore | None = None) -> TenantNode:
    """Write a LIVE-verified key to the canonical store and record the pass."""
    tree = tree or get_tenant_tree()
    if node.tenant_id.startswith("USER_"):
        from btc_edge.accounts.provisioning import _sync_vault
        from btc_edge.execution.tenant_fanout import invalidate_tenant_client
        from btc_edge.kings_picks.tenants import get_tenant_registry

        uid = int(node.telegram_user_id or node.tenant_id.split("_", 1)[1])
        registry = get_tenant_registry()
        profile = registry.get(uid)
        first_sync = profile is None or not bool(getattr(profile.kalshi, "verified", False))
        if profile is None:
            # Mirror the tree's PAID tier + expiry into the vault first, so the
            # vault never invents billing data of its own.
            _sync_vault(node, node.tier, node.expires_at)
        saved = registry.save_verified_credentials(uid, key_id, pem, environment="prod")
        if saved is None:
            raise RuntimeError("vault row missing after registration")
        if first_sync:
            # Arm the Kings auto-wager (vault ``auto_exec_armed`` is what the
            # tenant executors read). The Shark lane is the member's own choice
            # (``/shark on`` -> wallet_configs), so it is NOT flipped here.
            registry.set_flags(uid, armed=True)
        invalidate_tenant_client(uid)
        tree.update(node.tenant_id, event="barbossa_credential_source",
                    credential_source=CRED_TENANT_VAULT)
    else:
        from btc_edge.accounts import static_wallet_credentials

        static_wallet_credentials.save_verified(node.tenant_id, key_id, pem)
        tree.update(node.tenant_id, event="barbossa_credential_source",
                    credential_source=CRED_TENANT_VAULT)
    updated = tree.record_wallet_auth(node.tenant_id, True, detail="barbossa live healthcheck")
    return updated or node


def _lane_settings(node: TenantNode) -> tuple[str, str, bool]:
    """``(personality, allocation, shark_on)`` from the store execution READS.

    ``wallet_configs`` is canonical for the Shark lane toggle, personality and
    scale for EVERY account (``shark_fanout`` reads it); the vault's own shark
    fields are not consulted by any lane, so they are never shown here.
    """
    personality, scale, shark_on = "deckhand", 25, False
    try:
        from btc_edge.kings_picks.wallet_store import get_wallet_config_store

        cfg = get_wallet_config_store().get(node.tenant_id)
        if cfg is not None:
            personality = str(getattr(cfg, "shark_personality", "") or personality)
            scale = int(getattr(cfg, "shark_scale_pct", scale) or scale)
            shark_on = bool(getattr(cfg, "shark_bot_enabled", False))
    except Exception as exc:  # noqa: BLE001 - display only
        logger.debug("barbossa sync: settings lookup failed: %s", exc)
    return personality.title(), f"{scale}% Shark scale", shark_on


def success_text(node: TenantNode, balance_cents: int | None) -> str:
    personality, alloc, shark_on = _lane_settings(node)
    bal = f"${(balance_cents or 0) / 100:,.2f}"
    trading = ("🟢 Auto-trading is <b>ON</b>. Ye're in on the very next signal, no restart needed."
               if node.trading_enabled else
               "🟡 Wallet verified. Auto-trading switches on once yer membership is active.")
    shark = ("🦈 Shark bot: <b>ON</b>" if shark_on else
             "🦈 Shark bot: <b>OFF</b> (send /shark on whenever ye want it)")
    name = _esc(node.handle) if node.handle else "matey"
    return (
        f"✅ <b>Wallet synced, {name}!</b>\n\n"
        f"💰 Kalshi balance: <b>{bal}</b>\n"
        f"🎭 Personality: <b>{_esc(personality)}</b>\n"
        f"📊 Allocation: <b>{_esc(alloc)}</b>\n"
        f"{shark}\n\n"
        f"{trading}\n"
        "Use /wallet any time to adjust yer settings."
    )


def admin_alert_text(node: TenantNode, balance_cents: int | None, key_type: str) -> str:
    return (
        f"🔑 Barbossa sync: <code>{_esc(node.tenant_id)}</code> ({node.masked_id()}) "
        f"{_esc(node.tier)} verified · {_esc(key_type or 'key')} · balance "
        f"${(balance_cents or 0) / 100:,.2f} · trading {'ON' if node.trading_enabled else 'off'}"
    )


# ---------------------------------------------------------------------------
# Message handling
# ---------------------------------------------------------------------------


def _parse_command(text: str) -> tuple[str, list[str]]:
    raw = text.strip()
    if not raw.startswith("/"):
        return "", []
    parts = raw.split()
    head = parts[0][1:].split("@", 1)[0].lower()
    return head, parts[1:]


def looks_like_private_key(text: Any) -> bool:
    raw = str(text or "")
    return "-----BEGIN" in raw and "PRIVATE KEY" in raw.upper()


def _document(msg: dict[str, Any]) -> dict[str, Any] | None:
    doc = msg.get("document")
    return doc if isinstance(doc, dict) else None


def _is_key_file(doc: dict[str, Any] | None) -> bool:
    """A document whose name says it carries key material."""
    if doc is None:
        return False
    return str(doc.get("file_name") or "").lower().endswith(_KEY_FILE_SUFFIXES)


def _is_sync_request(cmd: str, args: list[str]) -> bool:
    if cmd in SYNC_COMMANDS:
        return True
    return cmd == "start" and bool(args) and args[0].strip().lower() == SYNC_PAYLOAD


def _is_shipmate_pool_member(uid: int) -> bool:
    """The legacy shipmate pool keeps its own ``/sync`` (only if they are in it)."""
    try:
        from btc_edge.shipmate_vault import get_shipmate_registry

        return get_shipmate_registry().get(uid) is not None
    except Exception:  # noqa: BLE001 - no pool: Barbossa owns /sync
        return False


async def _start(uid: int, chat_id: Any, t: Transport, *, tree: TenantTreeStore,
                 now: float) -> None:
    gate = authorize_sync(uid, tree=tree, now=now)
    if not gate.allowed or gate.node is None:
        _drop_flow(uid)
        await t.send(chat_id, gate.message)
        return
    with _flows_lock:
        _flows[uid] = _Flow(tenant_id=gate.node.tenant_id, started_at=now)
    get_state_store(tree).set_dm_reachable(gate.node.tenant_id, True)
    note = ""
    if gate.node.wallet_auth_ok:
        note = "🔁 Yer wallet is already connected. Sending a new key will replace it.\n\n"
    await t.send(chat_id, note + STEP1_TEXT)


async def handle_message(
    msg: dict[str, Any],
    *,
    transport: Transport | None = None,
    tree: TenantTreeStore | None = None,
    now: float | None = None,
    client_factory: ClientFactory | None = None,
) -> bool:
    """Handle one Telegram ``message``. Returns ``True`` when consumed."""
    if not isinstance(msg, dict):
        return False
    t = transport or default_transport()
    tree = tree or get_tenant_tree()
    now = time.time() if now is None else now
    frm = msg.get("from") or {}
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    chat_type = str(chat.get("type") or "private").lower()
    text = str(msg.get("text") or msg.get("caption") or "")
    cmd, args = _parse_command(text)
    try:
        uid = int(frm.get("id"))
    except (TypeError, ValueError):
        return False

    # ---- group / channel: never accept a key, hand over a private button ----
    if chat_type != "private":
        has_key = looks_like_private_key(text) or _is_key_file(_document(msg))
        if not has_key and not _is_sync_request(cmd, args):
            return False
        deleted = await t.delete(chat_id, msg.get("message_id")) if has_key else False
        if has_key:
            security_log.warning("SECURITY key material posted in a group by %s (deleted=%s)",
                                 _mask_tg(uid), deleted)
        await t.send(chat_id, group_warning_text(deleted), dm_button(await t.bot_username()))
        return True

    # ---- private chat ----
    if cmd == "unsynced":
        await handle_unsynced_command(uid, chat_id, transport=t, tree=tree, now=now)
        return True
    if _is_sync_request(cmd, args):
        if cmd == "sync" and _is_shipmate_pool_member(uid):
            return False  # legacy shipmate pool keeps its own /sync
        await _start(uid, chat_id, t, tree=tree, now=now)
        return True

    flow = _get_flow(uid, now)
    is_key_text = looks_like_private_key(text)
    doc = _document(msg)
    if flow is None:
        if is_key_text or _is_key_file(doc):
            # A key outside the flow is still wiped, never left in the chat.
            await t.delete(chat_id, msg.get("message_id"))
            await t.send(chat_id, STRAY_KEY_TEXT)
            return True
        return False

    if cmd == "cancel":
        _drop_flow(uid)
        await t.send(chat_id, CANCELLED_TEXT)
        return True
    if cmd and not is_key_text:
        # Any other command leaves the flow so the member is never stuck.
        _drop_flow(uid)
        return False

    # Re-check the gate: a revoke/expiry mid-flow must stop the flow.
    gate = authorize_sync(uid, tree=tree, now=now)
    if not gate.allowed or gate.node is None or gate.node.tenant_id != flow.tenant_id:
        _drop_flow(uid)
        if is_key_text or doc is not None:
            await t.delete(chat_id, msg.get("message_id"))
        await t.send(chat_id, gate.message or ac.GENERIC_DENIAL)
        return True

    if flow.step == STEP_KEY_ID:
        if is_key_text or doc is not None:
            await t.delete(chat_id, msg.get("message_id"))
            await t.send(chat_id, KEY_FIRST_TEXT)
            return True
        candidate = text.strip()
        if not _KEY_ID_RE.match(candidate):
            await t.send(chat_id, BAD_KEY_ID_TEXT)
            return True
        with _flows_lock:
            flow.key_id = candidate
            flow.step = STEP_PRIVATE_KEY
        await t.send(chat_id, step2_text(candidate))
        return True

    # ---- STEP_PRIVATE_KEY: read, wipe from the chat, verify, persist ----
    pem = ""
    if doc is not None:
        size = int(doc.get("file_size") or 0)
        try:
            if size <= MAX_KEY_FILE_BYTES:
                pem = await t.download(str(doc.get("file_id") or "")) or ""
        finally:
            # Read into memory first (the file id must still resolve), then wipe.
            await t.delete(chat_id, msg.get("message_id"))
        if size > MAX_KEY_FILE_BYTES:
            await t.send(chat_id, FILE_TOO_BIG_TEXT)
            return True
        if not pem:
            await t.send(chat_id, FILE_UNREADABLE_TEXT)
            return True
    else:
        pem = text
        await t.delete(chat_id, msg.get("message_id"))
    if not looks_like_private_key(pem):
        await t.send(chat_id, FAILURE_TEXT[RESULT_MALFORMED_PEM])
        return True
    try:
        from btc_edge.shipmate_vault import normalize_kalshi_pem

        pem = normalize_kalshi_pem(pem)
    except Exception:  # noqa: BLE001 - the signer gives the final verdict
        pass
    await t.send(chat_id, CHECKING_TEXT)
    result = await verify_credentials(flow.key_id, pem, client_factory=client_factory)
    states = get_state_store(tree)
    if not result.ok:
        states.note_auth(flow.tenant_id, result.code, now)
        if result.code in (RESULT_AUTH_NOT_FOUND, RESULT_INSUFFICIENT_SCOPE):
            with _flows_lock:
                flow.step = STEP_KEY_ID
                flow.key_id = ""
        await t.send(chat_id, FAILURE_TEXT.get(result.code, FAILURE_TEXT[RESULT_UNREACHABLE]))
        return True
    try:
        node = persist_verified(gate.node, flow.key_id, pem, tree=tree)
    except Exception as exc:  # noqa: BLE001 - never leave a half-told member
        logger.error("barbossa sync: persisting verified key failed for %s: %s",
                     flow.tenant_id, type(exc).__name__)
        await t.send(chat_id, FAILURE_TEXT[RESULT_UNREACHABLE])
        return True
    finally:
        pem = ""
    _drop_flow(uid)
    states.note_auth(flow.tenant_id, "", now)
    await t.send(chat_id, success_text(node, result.balance_cents))
    try:
        from btc_edge.kings_picks.personal_dm_console import admin_chat_id

        await t.send(admin_chat_id(), admin_alert_text(node, result.balance_cents, result.key_type))
    except Exception as exc:  # noqa: BLE001 - the alert is best effort
        logger.warning("barbossa sync: admin alert failed: %s", type(exc).__name__)
    return True


# ---------------------------------------------------------------------------
# Proactive greeting + callbacks
# ---------------------------------------------------------------------------


async def send_greeting(node: TenantNode, *, transport: Transport | None = None,
                        tree: TenantTreeStore | None = None, now: float | None = None,
                        force: bool = False) -> str:
    """DM the friendly greeting to ONE eligible member. Returns an outcome code.

    ``force`` (an explicit Admin tap) skips the cooldown + snooze, never the
    eligibility check. Outcomes: ``sent`` / ``dm_not_started`` / ``cooldown`` /
    ``snoozed`` / ``not_eligible`` / ``send_failed``.
    """
    t = transport or default_transport()
    tree = tree or get_tenant_tree()
    now = time.time() if now is None else now
    if not needs_sync(node, now) or node.telegram_user_id is None:
        return "not_eligible" if node.telegram_user_id is not None else "dm_not_started"
    states = get_state_store(tree)
    st = states.get(node.tenant_id)
    if not force:
        if st.sync_prompt_snoozed_until and st.sync_prompt_snoozed_until > now:
            return "snoozed"
        if st.last_sync_prompt_at and now - st.last_sync_prompt_at < NUDGE_COOLDOWN_SEC:
            return "cooldown"
    try:
        res = await t.send(node.telegram_user_id, greeting_text(node), greeting_keyboard())
    except Exception as exc:  # noqa: BLE001 - a nudge must never raise
        logger.warning("barbossa greeting send raised for %s: %s", node.tenant_id,
                       type(exc).__name__)
        res = SendResult(False)
    # Count the attempt either way so an unreachable DM is retried at most once
    # per cooldown window.
    states.note_prompt(node.tenant_id, now)
    if res.ok:
        states.set_dm_reachable(node.tenant_id, True)
        return "sent"
    if res.unreachable:
        states.set_dm_reachable(node.tenant_id, False)
        return "dm_not_started"
    return "send_failed"


async def run_nudge_cycle(*, transport: Transport | None = None,
                          tree: TenantTreeStore | None = None,
                          now: float | None = None) -> dict[str, str]:
    """One proactive pass over every unsynced automation member (rate limited)."""
    tree = tree or get_tenant_tree()
    out: dict[str, str] = {}
    try:
        nodes = tree.list_all()
    except Exception as exc:  # noqa: BLE001 - fail quiet: nobody is nudged
        logger.warning("barbossa nudge: tree unreadable: %s", exc)
        return out
    for node in nodes:
        if not needs_sync(node, now):
            continue
        out[node.tenant_id] = await send_greeting(node, transport=transport, tree=tree, now=now)
    return out


async def handle_callback(
    cbq: dict[str, Any],
    *,
    transport: Transport | None = None,
    tree: TenantTreeStore | None = None,
    now: float | None = None,
) -> bool:
    """Handle a ``bsync:`` button. ALWAYS answers the callback. True if owned."""
    data = str((cbq or {}).get("data") or "")
    if not data.startswith(CALLBACK_PREFIX):
        return False
    t = transport or default_transport()
    tree = tree or get_tenant_tree()
    now = time.time() if now is None else now
    cb_id = cbq.get("id")
    frm = cbq.get("from") or {}
    caller = ac.Caller.from_telegram_update(cbq)
    chat_id = ((cbq.get("message") or {}).get("chat") or {}).get("id") or frm.get("id")
    parts = data[len(CALLBACK_PREFIX):].split(":", 1)
    action = parts[0]
    target = parts[1] if len(parts) > 1 else ""
    try:
        if action in ("nudge", "link"):
            try:
                ac.require_admin(caller, store=tree)
            except ac.AccessDenied:
                await t.answer(cb_id, ac.GENERIC_DENIAL)
                return True
            node = tree.get(target)
            if node is None or not needs_sync(node, now):
                await t.answer(cb_id, "Already synced or not eligible.")
                return True
            if action == "link":
                await t.answer(cb_id, "Link ready")
                handle = f"@{_esc(node.handle)}" if node.handle else _esc(node.tenant_id)
                await t.send(chat_id, f"🔗 Send this to {handle}:\n{sync_link(await t.bot_username())}")
                return True
            outcome = await send_greeting(node, transport=t, tree=tree, now=now, force=True)
            await t.answer(cb_id, {"sent": "📨 Greeting sent",
                                   "dm_not_started": "⚠️ They haven't started the bot yet"}
                           .get(outcome, f"Not sent ({outcome})"))
            if outcome == "dm_not_started":
                await t.send(chat_id, (
                    f"⚠️ <code>{_esc(node.tenant_id)}</code> hasn't opened a chat with the bot, "
                    "so Telegram blocks the DM. Paste them this link instead:\n"
                    f"{sync_link(await t.bot_username())}"))
            return True
        if action == "start":
            await t.answer(cb_id, "⚓ Let's go")
            if caller.telegram_user_id is None:
                return True
            await _start(int(caller.telegram_user_id), frm.get("id"), t, tree=tree, now=now)
            return True
        if action == "later":
            node = tree.get_by_telegram(caller.telegram_user_id) if caller.telegram_user_id else None
            if node is not None and not node.is_admin:
                get_state_store(tree).snooze(node.tenant_id, now + SNOOZE_SEC)
            await t.answer(cb_id, "⏰ Snoozed")
            await t.send(frm.get("id"), SNOOZED_TEXT)
            return True
        await t.answer(cb_id, ac.GENERIC_DENIAL)
        return True
    except Exception as exc:  # noqa: BLE001 - never break the poll loop
        logger.warning("barbossa callback %r failed: %s", action, type(exc).__name__)
        try:
            await t.answer(cb_id, "❌ Something went wrong")
        except Exception:  # noqa: BLE001
            pass
        return True


async def handle_unsynced_command(user_id: Any, chat_id: Any, *,
                                  transport: Transport | None = None,
                                  tree: TenantTreeStore | None = None,
                                  now: float | None = None) -> bool:
    """Admin ``/unsynced``. Anyone else gets the generic denial."""
    t = transport or default_transport()
    tree = tree or get_tenant_tree()
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        uid = None
    try:
        ac.require_admin(ac.Caller(telegram_user_id=uid), store=tree)
    except ac.AccessDenied:
        await t.send(chat_id or user_id, ac.GENERIC_DENIAL)
        return True
    text, keyboard = unsynced_radar(tree=tree, now=now)
    await t.send(chat_id or user_id, text, keyboard)
    return True


__all__ = [
    "AUTOMATION_TIERS", "BLOCKER_AUTH_FAILED", "BLOCKER_DM_NOT_STARTED", "BLOCKER_NO_KEY",
    "CALLBACK_PREFIX", "NUDGE_COOLDOWN_SEC", "SYNC_PAYLOAD", "SendResult", "SyncStateStore",
    "Transport", "UnsyncedMember", "VerifyResult", "authorize_sync", "blocker_for",
    "classify_failure", "get_state_store", "handle_callback", "handle_message",
    "handle_unsynced_command", "in_flow", "looks_like_private_key", "needs_sync",
    "persist_verified", "reset_state_stores", "run_nudge_cycle", "send_greeting",
    "sync_link", "tree_sync_footer", "unsynced_members", "unsynced_radar",
    "verify_credentials",
]
