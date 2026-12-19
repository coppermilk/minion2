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

import json
import logging
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING

from minion_core.adapters import userchat
from minion_core.kernel import atomic_write
from minions.userbot.core import schedprobe

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable
    from pathlib import Path

log = logging.getLogger('userbot')

COMMAND = '/probe_schedule'
PROBE_TEXT = 'schedule probe'
OUTBOX_FILE = 'schedule-probe.json'
MARKER_FILE = 'schedule-probe.done'
PROBE_VERSION = '2'
"""Bump to run the automatic probe once more after the next deploy."""


@dataclass(frozen=True)
class ProbeDeps:
    """Everything the probe may reach; nothing else is in scope."""

    account: userchat.Account
    say: Callable[[str], Awaitable[None]]
    outbox: Path | None = None  # outbox/ of the profile; None writes no file
    marker: Path | None = None  # state file: the version already run


@dataclass
class ScheduleProbe:
    """Run the one-off measurement and report it to the control chat."""

    deps: ProbeDeps
    _made: int = 0  # probes scheduled by the current run

    async def command(self, text: str) -> bool:
        """Run /probe_schedule, else False."""
        if text.split()[:1] != [COMMAND]:
            return False
        await self.deps.say(await self.run())
        return True

    async def run(self) -> str:
        """Measure, clean up, write the outbox record, return the report."""
        before = await self.deps.account.scheduled_ids()
        if before is None:
            return 'schedule probe: the queue cannot be read, nothing sent'
        placed: list[int] = []
        self._made = 0
        try:
            found = await schedprobe.find_horizon(
                lambda days: self._accepts(days, placed)
            )
            limit = await self._measure_limit(found, len(before), placed)
        finally:
            await self._clean(placed)
        lines = [
            schedprobe.horizon_line(found),
            schedprobe.queue_limit_line(limit),
            f'queue before: {len(before)}',
        ]
        hints = await self._hints()
        lines += hints.lines
        after = await self.deps.account.scheduled_ids()
        queue_after = None if after is None else len(after)
        self._write_record(
            schedprobe.record(
                schedprobe.Measured(
                    found,
                    len(before),
                    hints.config,
                    self._made - len(placed),
                    queue_after,
                    limit,
                )
            )
        )
        log.info('probe_schedule: %s', lines)
        return schedprobe.report(lines, queue_after)

    async def autorun(self) -> None:
        """Measure once per PROBE_VERSION (after a deploy); tell control."""
        marker = self.deps.marker
        if marker is None or _read(marker) == PROBE_VERSION:
            return
        try:
            text = await self.run()
        except Exception:
            log.exception('probe_schedule: automatic run failed; will retry')
            return
        await self.deps.say(text)
        atomic_write(marker, PROBE_VERSION.encode())

    def _write_record(self, data: dict[str, object]) -> None:
        """Hand the measurement to the site through the outbox."""
        if self.deps.outbox is None:
            return
        body = json.dumps(data, ensure_ascii=False, sort_keys=True)
        atomic_write(self.deps.outbox / OUTBOX_FILE, body.encode())

    async def _accepts(self, days: int, placed: list[int]) -> bool | None:
        """Schedule one probe ``days`` ahead and take it back at once."""
        when = datetime.now(UTC) + timedelta(days=days)
        got = await self.deps.account.place_scheduled(PROBE_TEXT, when)
        if got.msg_id:
            placed.append(got.msg_id)
            self._made += 1
            await self._clean(placed)
        if got.outcome == userchat.SCHEDULED:
            return True
        return False if got.outcome == userchat.TOO_LATE else None

    async def _measure_limit(
        self, found: schedprobe.Horizon | None, queued: int, placed: list[int]
    ) -> schedprobe.QueueLimit | None:
        """Stack probes in Saved Messages until the queue is refused.

        Skipped without a measured horizon (no known-safe date). Probes are
        kept queued until the end -- the queue is what is being measured --
        and ``run`` deletes them in its ``finally``. Pacing and FloodWait
        are the account's write lane; a flood it will not wait out comes
        back as a refusal other than too_much and ends the fill as a floor.
        """
        if found is None or found.accepted < 2:  # noqa: PLR2004 -- no safe date
            return None
        days = min(found.accepted, schedprobe.SAFE_DAYS)
        start = datetime.now(UTC) + timedelta(days=days)

        async def place(number: int) -> str:
            when = start + timedelta(minutes=number)
            got = await self.deps.account.place_scheduled(PROBE_TEXT, when)
            if got.msg_id:
                placed.append(got.msg_id)
                self._made += 1
            return got.outcome

        return await schedprobe.find_queue_limit(place, queued)

    async def _clean(self, placed: list[int]) -> None:
        """Delete our probes still queued; keep the ones that failed to go."""
        if placed and await self.deps.account.delete_scheduled(placed):
            placed.clear()

    async def _hints(self) -> _Hints:
        """Word what Telegram's client configuration says about limits."""
        config = await self.deps.account.app_config()
        if config is None:
            return _Hints(['limit: client configuration unreadable'], None)
        hints = schedprobe.limit_hints(config)
        if not hints:
            return _Hints(['limit: the client configuration names none'], {})
        lines = [
            f'limit hint: {key} = {value}' for key, value in hints.items()
        ]
        return _Hints(lines, hints)


@dataclass(frozen=True)
class _Hints:
    lines: list[str]
    config: dict[str, object] | None  # None: the configuration was unreadable


def _read(path: Path) -> str:
    """Return the marker's text, '' when there is none yet."""
    try:
        return path.read_text(encoding='ascii').strip()
    except OSError:
        return ''
