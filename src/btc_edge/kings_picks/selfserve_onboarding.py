"""Self-serve member registration (confidential, guided, mistake-proof).

A new member enlists THEMSELVES through the bot: they send ``/register`` and are
walked through three careful steps — (1) Kalshi Key ID, (2) the private key PEM,
(3) monthly vs lifetime plan — with a pirate-slang confidentiality oath up front
and strict validation at every step so a typo can't wreck their wallet. On
success the SAME ``register_new_member`` engine (from ``onboarding.py``) onboards
them and the welcome card is returned.

State is in-memory per Telegram id; an interrupted flow is simply re-entered with
``/register``.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from btc_edge.kings_picks.onboarding import register_new_member, format_welcome_message

logger = logging.getLogger(__name__)

# Flow steps.
STEP_KEY_ID = "key_id"
STEP_PRIVATE_KEY = "private_key"
STEP_PLAN = "plan"

# In-memory conversation state, keyed by numeric telegram id.
_state: dict[int, dict[str, Any]] = {}
_lock = threading.RLock()

CONFIDENTIALITY_OATH = (
    "🔐 <b>YER SECRETS STAY SEALED, MATEY</b> 🔐\n"
    "Yer Kalshi keys go straight into the ship's ENCRYPTED vault —\n"
    "locked tight, <b>never shared, never sold, never used for anything</b>\n"
    "but placing YOUR wagers. The captain's oath."
)

WELCOME = (
    "🏴‍☠️ <b>THE BLACK PEARL — SECURE ENLISTMENT</b> 🏴‍☠️\n"
    "━━━━━━━━━━━━━━━━━━━━━━\n"
    "⚓ Ahoy, matey! Yer enlisting in the fleet.\n\n"
    + CONFIDENTIALITY_OATH
    + "\n\n"
    "No mistakes, now — we go in three careful steps:\n"
    "1️⃣ Send yer <b>Kalshi Key ID</b> (a string of letters/numbers).\n"
    "2️⃣ Send yer <b>Private Key</b> (the -----BEGIN PRIVATE KEY----- block).\n"
    "3️⃣ Pick <b>MONTHLY</b> or <b>LIFETIME</b>.\n\n"
    "👉 Paste yer <b>Kalshi Key ID</b> now."
)

PROMPT_PRIVATE_KEY = (
    "✅ Key ID locked in.\n\n"
    "2️⃣ Now paste yer <b>Private Key</b> — the whole block starting with\n"
    "<code>-----BEGIN PRIVATE KEY-----</code> and ending with\n"
    "<code>-----END PRIVATE KEY-----</code>."
)

PROMPT_PLAN = (
    "✅ Private key locked in.\n\n"
    "3️⃣ Last step: reply <b>MONTHLY</b> (30 days) or <b>LIFETIME</b> (forever)."
)

CANCEL_HINT = "Changed yer mind? Just say /cancel."


def _start(user_id: int, username: Any) -> str:
    with _lock:
        _state[user_id] = {
            "step": STEP_KEY_ID,
            "username": str(username or "").strip(),
            "key_id": "",
            "pem": "",
        }
    return WELCOME


def _valid_key_id(text: str) -> bool:
    v = text.strip()
    return bool(v) and " " not in v and len(v) >= 8


def _valid_pem(text: str) -> bool:
    v = text.strip()
    return "-----BEGIN" in v and "PRIVATE KEY" in v and "-----END" in v


def _parse_plan(text: str) -> str | None:
    p = text.strip().lower()
    if p in ("monthly", "month", "30", "30d", "m"):
        return "monthly"
    if p in ("lifetime", "forever", "life", "perm", "permanent", "l"):
        return "lifetime"
    return None


def start_registration(user_id: Any, username: Any) -> str:
    """Begin (or restart) the flow and return the opening message."""
    return _start(int(user_id), username)


def is_registered_flow(user_id: Any) -> bool:
    """True when this user has an in-progress registration conversation."""
    with _lock:
        return int(user_id) in _state


def advance(user_id: Any, text: Any) -> tuple[str, dict[str, Any] | None]:
    """Process one message in the flow.

    Returns ``(reply_text, completed_result_or_None)``. ``completed_result`` is
    non-None only when the flow finished successfully (the member is registered).
    """
    uid = int(user_id)
    raw = str(text or "").strip()

    # Global cancel.
    if raw.lower() in ("/cancel", "cancel"):
        with _lock:
            _state.pop(uid, None)
        return "🏴‍☠️ Enlistment cancelled. Send /register anytime to try again.", None

    with _lock:
        st = _state.get(uid)
        if st is None:
            return "⚓ Send /register to start yer enlistment.", None
        step = st["step"]

    if step == STEP_KEY_ID:
        if not _valid_key_id(raw):
            return (
                "⚠️ That don't look like a Key ID, matey — it should be one long "
                "string of letters/numbers with no spaces (e.g. 01f04bef-…). "
                "Paste it again:",
                None,
            )
        with _lock:
            st["key_id"] = raw
            st["step"] = STEP_PRIVATE_KEY
        return PROMPT_PRIVATE_KEY, None

    if step == STEP_PRIVATE_KEY:
        if not _valid_pem(raw):
            return (
                "⚠️ That don't look like a private key — make sure it starts with\n"
                "-----BEGIN PRIVATE KEY----- and ends with -----END PRIVATE KEY-----.\n"
                "Paste the whole block again:",
                None,
            )
        with _lock:
            st["pem"] = raw
            st["step"] = STEP_PLAN
        return PROMPT_PLAN, None

    # STEP_PLAN
    plan = _parse_plan(raw)
    if plan is None:
        return "⚠️ Reply MONTHLY or LIFETIME, matey.", None
    with _lock:
        st.pop("step", None)
        username = st.get("username") or ""
        key_id = st.get("key_id") or ""
        pem = st.get("pem") or ""
        _state.pop(uid, None)
    try:
        result = register_new_member(
            uid, username, kalshi_key_id=key_id, kalshi_private_key=pem, tier=plan
        )
    except ValueError as exc:
        return f"⛔ Enlistment failed: {exc}\nSend /register to retry.", None
    return format_welcome_message(result), result


def cancel_registration(user_id: Any) -> None:
    with _lock:
        _state.pop(int(user_id), None)


__all__ = [
    "CANCEL_HINT",
    "advance",
    "cancel_registration",
    "is_registered_flow",
    "start_registration",
]
