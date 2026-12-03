"""Lane-tagged notification bus (asyncio.Queue) for win/loss, micro-fills and errors.

Every message is tagged with its asset lane (``[BTC-15M]`` / ``[SOL-DEX]`` /
``[XRP-DEX]``) and a kind (win / loss / fill / error / info) so Telegram and the
log feed stay separated per lane without spam. A short dedupe window coalesces
repeat micro-fills/errors from the same lane.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Any

from btc_edge.lanes.lane import LaneTag

logger = logging.getLogger(__name__)

DEFAULT_DEDUPE_SECONDS = 5.0

# A sender may be async (TelegramAlerter.send) or a plain sync callback.
SendFn = Callable[[str], Awaitable[Any] | Any]


class AlertKind(StrEnum):
    WIN = "WIN"
    LOSS = "LOSS"
    FILL = "FILL"
    ERROR = "ERROR"
    INFO = "INFO"


async def _noop(_text: str) -> None:
    return None


class LaneNotifier:
    """Async, lane-tagged, deduped Telegram feed built on ``asyncio.Queue``."""

    def __init__(
        self,
        send: SendFn | None = None,
        *,
        dedupe_seconds: float = DEFAULT_DEDUPE_SECONDS,
    ) -> None:
        self.send: SendFn = send or _noop
        self.dedupe_seconds = dedupe_seconds
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self._seen: dict[tuple[str, str, str], float] = {}
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run(self) -> None:
        while True:
            text = await self.queue.get()
            try:
                result = self.send(text)
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # noqa: BLE001 - feed must never crash the loop
                logger.warning("lane notifier send failed: %s", exc)
            finally:
                self.queue.task_done()

    def emit(self, tag: LaneTag | str, kind: AlertKind | str, text: str) -> bool:
        """Queue a lane-tagged message; returns True if emitted, False if deduped."""
        key = (str(tag), str(kind), text)
        now = time.monotonic()
        last = self._seen.get(key)
        if last is not None and (now - last) < self.dedupe_seconds:
            return False  # suppress repeat micro-fill/error spam
        self._seen[key] = now
        self.queue.put_nowait(f"{tag} {kind}: {text}")
        return True


def format_fill(tag: LaneTag, asset: str, side: str, amount: float, price: float) -> str:
    """A micro-fill line, e.g. ``[SOL-DEX] FILL: SOL buy 0.25 @ 200.00 (dry-run)``."""
    return f"{tag} FILL: {asset} {side} {amount:.2f} @ {price:.2f}"


def format_win_loss(tag: LaneTag, asset: str, outcome: str, pnl: float) -> str:
    """A win/loss line, e.g. ``[XRP-DEX] WIN: XRP +0.12``."""
    kind = "WIN" if pnl >= 0 else "LOSS"
    return f"{tag} {kind}: {asset} {outcome} {pnl:+.2f}"
