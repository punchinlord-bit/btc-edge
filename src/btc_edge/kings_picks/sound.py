"""Windows audio playback for the KingsPicks whale-call sound effect.

Plays a short clip (mp3/wav) when a whale call is intercepted — no new
dependencies: uses the Windows MCI API (``winmm.dll``) via ``ctypes``. Playback is
fire-and-forget (spawned on a daemon thread) and never raises, so a missing file
or a failed player can never block or crash the whale pipeline.
"""

from __future__ import annotations

import ctypes
import logging
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

# Default clip locations (local copy first, then the operator's OneDrive source).
DEFAULT_SOUND_PATHS: list[str] = [
    "data/im_rich_biatch00.mp3",
    "C:/Users/Admin/OneDrive/Desktop/BTC/im_rich_biatch00.mp3",
]

_ALIAS = "kings_whale_sfx"


def _mci(command: str) -> int:
    """Issue one MCI command string; returns the error code (0 == success)."""
    winmm = ctypes.windll.winmm  # type: ignore[attr-defined]
    return int(winmm.mciSendStringW(command, None, 0, None))


def _resolve(path: str) -> str:
    """Normalize a path; expand a bare filename/relative path against CWD."""
    p = Path(path)
    if p.is_file():
        return str(p.resolve())
    # Fall back to the default clip locations if the configured path is missing.
    for candidate in DEFAULT_SOUND_PATHS:
        cp = Path(candidate)
        if cp.is_file():
            return str(cp.resolve())
    return str(p.resolve())


def play_sound(path: str | None) -> bool:
    """Play ``path`` once, asynchronously. Returns True if playback started.

    Missing files and player errors only log a warning (never raise).
    """
    if not path:
        return False
    resolved = _resolve(path)
    if not Path(resolved).is_file():
        logger.warning("kings sound file not found: %s", path)
        return False

    def _play() -> None:
        try:
            _mci(f"close {_ALIAS}")  # clear any prior instance (ignore failure)
            if _mci(f'open "{resolved}" alias {_ALIAS}') != 0:
                logger.warning("kings sound open failed: %s", resolved)
                return
            _mci(f"play {_ALIAS} from 0")
        except Exception as exc:  # noqa: BLE001
            logger.warning("kings sound playback failed: %s", exc)

    threading.Thread(target=_play, daemon=True).start()
    return True


# --- call-tier audio routing (Part 3) -----------------------------------------
# A "dropped bomb" cue fires for every experimental / longshot / shark / bomb
# call; the classic "im_rich_biatch" clip stays on the regular whale/fill path.
# The wav is preferred over the mp3 because MCI opens it without a codec probe.
BOMB_SOUND_PATHS: list[str] = [
    "assets/dropped_bomb.wav",
    "assets/dropped_bomb.mp3",
]
BOMB_FAMILIES: frozenset[str] = frozenset(
    {"EXPERIMENTAL", "LONGSHOT", "SHARK", "SHARK_WHALE", "SPECIAL", "BOMB"}
)


def is_bomb_family(family: str | None) -> bool:
    """True when the call tier/family must fire the bomb-drop cue."""
    return str(family or "").strip().upper() in BOMB_FAMILIES


def resolve_sound_path(family: str | None, *, fallback: str | None = None) -> str:
    """Resolve the audio clip for one call family.

    Bomb families get ``assets/dropped_bomb`` (wav first, then mp3); every other
    family keeps the configured ``im_rich_biatch`` clip. A missing bomb asset
    degrades to the regular clip so a whale call is never silent.
    """
    if is_bomb_family(family):
        for candidate in BOMB_SOUND_PATHS:
            path = Path(candidate)
            if path.is_file():
                return str(path.resolve())
        logger.warning("kings bomb sound missing; falling back to the regular clip")
    return fallback or DEFAULT_SOUND_PATHS[0]


def play_call_sound(family: str | None, *, fallback: str | None = None) -> bool:
    """Play the tier-appropriate cue. Returns True when playback started."""
    return play_sound(resolve_sound_path(family, fallback=fallback))
