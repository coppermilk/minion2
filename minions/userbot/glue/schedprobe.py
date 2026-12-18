# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""``/probe_schedule``: measure Telegram's scheduled-message limits once.

Operator command (the control chat only). Every probe is one message
scheduled in Saved Messages -- never in a channel -- and deleted at once;
whatever is left of ours is deleted at the end, and the queue is read back
so the report shows it is as it was. Queued messages that were there before
are never touched. Nothing is posted anywhere but the control chat.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING

from minion_core.adapters import userchat
from minions.userbot.core import schedprobe

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable

log = logging.getLogger('userbot')

COMMAND = '/probe_schedule'
PROBE_TEXT = 'schedule probe'


@dataclass(frozen=True)
class ProbeDeps:
    """Everything the probe may reach; nothing else is in scope."""

    account: userchat.Account
    say: Callable[[str], Awaitable[None]]


@dataclass
class ScheduleProbe:
    """Run the one-off measurement and report it to the control chat."""

    deps: ProbeDeps

    async def command(self, text: str) -> bool:
        """Run /probe_schedule, else False."""
        if text.split()[:1] != [COMMAND]:
            return False
        await self.deps.say(await self.run())
        return True

    async def run(self) -> str:
        """Measure, clean up, and return the report."""
        before = await self.deps.account.scheduled_ids()
        if before is None:
            return 'schedule probe: the queue cannot be read, nothing sent'
        placed: list[int] = []
        try:
            found = await schedprobe.find_horizon(
                lambda days: self._accepts(days, placed)
            )
        finally:
            await self._clean(placed)
        lines = [
            schedprobe.horizon_line(found),
            f'queue before: {len(before)}',
        ]
        lines += await self._hints()
        after = await self.deps.account.scheduled_ids()
        log.info('probe_schedule: %s', lines)
        return schedprobe.report(lines, None if after is None else len(after))

    async def _accepts(self, days: int, placed: list[int]) -> bool | None:
        """Schedule one probe ``days`` ahead and take it back at once."""
        when = datetime.now(UTC) + timedelta(days=days)
        got = await self.deps.account.place_scheduled(PROBE_TEXT, when)
        if got.msg_id:
            placed.append(got.msg_id)
            await self._clean(placed)
        if got.outcome == userchat.SCHEDULED:
            return True
        return False if got.outcome == userchat.TOO_LATE else None

    async def _clean(self, placed: list[int]) -> None:
        """Delete our probes still queued; keep the ones that failed to go."""
        if placed and await self.deps.account.delete_scheduled(placed):
            placed.clear()

    async def _hints(self) -> list[str]:
        """Word what Telegram's client configuration says about limits."""
        config = await self.deps.account.app_config()
        if config is None:
            return ['limit: client configuration unreadable']
        hints = schedprobe.limit_hints(config)
        if not hints:
            return ['limit: the client configuration names none']
        return [f'limit hint: {key} = {value}' for key, value in hints.items()]
