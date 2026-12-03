"""Signal-detection -> auto-execution pipeline (Discord / scraped calls).

Connects an incoming whale message directly to
``AutoExecutor.execute_signal``, removing the human manual-click bottleneck:

    incoming message / scraped call -> parse (Hourly/15m + YES/NO) ->
    resolve ticker -> risk/kill-switch -> execute Kalshi order ->
    broadcast Telegram receipt.

In ``ACTIVE`` mode a preempting signal routes a live order; in ``SHADOW`` mode
the same pipeline records a theoretical fill to ``shadow_settlements`` without
transmitting anything.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from btc_edge.kings_picks.signal_parser import KingsSignal, parse_kings_signal
from whale_watch.auto_executor import AutoExecutor, ExecutionReceipt

logger = logging.getLogger(__name__)

ParserFn = Callable[[str], KingsSignal | None]


class SignalListener:
    """Drops a parsed whale signal straight into the autonomous executor."""

    def __init__(self, executor: AutoExecutor, *, parser: ParserFn = parse_kings_signal) -> None:
        self.executor = executor
        self.parser = parser

    async def process_text(
        self,
        text: str,
        *,
        source: str = "discord",
        user_id: str | None = None,
        channel: str | None = None,
        whale_username: str | None = None,
        spot: float | None = None,
    ) -> ExecutionReceipt:
        signal = self.parser(text)
        if signal is None:
            return ExecutionReceipt(
                status="REJECTED",
                reason="unparseable",
                channel=channel or source,
            )
        return await self.process_signal(
            signal,
            source=source,
            user_id=user_id,
            channel=channel,
            whale_username=whale_username,
            spot=spot,
        )

    async def process_signal(
        self,
        signal: KingsSignal,
        *,
        source: str = "discord",
        user_id: str | None = None,
        channel: str | None = None,
        whale_username: str | None = None,
        spot: float | None = None,
    ) -> ExecutionReceipt:
        return await self.executor.execute_signal(
            signal,
            spot=spot,
            user_id=user_id,
            whale_username=whale_username,
            channel=channel or source,
        )
