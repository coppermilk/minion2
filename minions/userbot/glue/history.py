# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Export a channel's past posts to the outbox, once per request.

The Telethon side of ``core/history`` (task 741). Nothing runs by itself:
a request file ``history-request.json`` (``{"from": "2025-11-01", "to":
"2026-01-31"}``) in the service's state dir starts one read of the
channel's history back to ``from``, the posts of the period are written to
``outbox/tg-history-<n>.json``, and the request is deleted. Inside the bot
on purpose: a second process on the same session would share its auth key
with the running one, which Telegram answers by ending the session.

A read that fails halfway still writes what it got, marked
``complete: false``, so a short file is never taken for a whole period.
Nothing is sent to Telegram; the pages are paced by the account's gate.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from minion_core.adapters import userchat
from minion_core.kernel import atomic_write
from minions.userbot.core import history

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime
    from pathlib import Path

log = logging.getLogger('userbot')

# How often the request file is looked for: one stat of a local file.
POLL_SEC = 60.0
# Telegram's page size for a history read.
PAGE = 100
# A guard, not a target: 100 pages are 10 000 posts.
MAX_PAGES = 100


@dataclass(frozen=True)
class ExportDeps:
    """Everything the exporter may reach; nothing else is in scope."""

    account: userchat.Account
    channel: Callable[[], int]
    request: Path  # the request file in the profile's state dir
    outbox: Path  # outbox/ of the profile's state dir


@dataclass
class HistoryExport:
    """Answer ``history-request.json`` with the files of the period."""

    deps: ExportDeps

    async def loop(self) -> None:
        """Look for a request forever; one failed export is logged."""
        while True:
            try:
                await self.serve()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception('history: export failed')
            await asyncio.sleep(POLL_SEC)

    async def serve(self) -> bool:
        """Run the pending request, if any; True when files were written.

        A bad request is logged and deleted, or it would be read again every
        minute; a request whose read failed outright is deleted too, since
        asking again is the operator's call.
        """
        path = self.deps.request
        if not path.exists():
            return False
        try:
            start, end = history.period(json.loads(path.read_text()))
        except (OSError, ValueError) as exc:
            log.warning('history: request refused (%s)', exc)
            path.unlink(missing_ok=True)
            return False
        try:
            return await self.export(start, end, time.time())
        finally:
            path.unlink(missing_ok=True)

    async def export(self, start: datetime, end: datetime, now: float) -> bool:
        """Read [start, end) and write the files; False when nothing read."""
        posts, complete = await self._read(start, end)
        rows = [history.row(p) for p in history.within(posts, start, end)]
        if not posts:
            log.warning('history: channel read returned nothing; no file')
            return False
        try:
            bodies = history.parts(rows, now, complete=complete)
        except history.TooLongError:
            log.exception('history: period does not fit; no file written')
            return False
        self._write(bodies)
        log.info(
            'history: %d post(s) in %d file(s), complete=%s',
            len(rows),
            len(bodies),
            complete,
        )
        return True

    async def _read(
        self, start: datetime, end: datetime
    ) -> tuple[list[userchat.Msg], bool]:
        """Page back from ``end`` until a post older than ``start``.

        The bool is whether that post was reached; False means the channel
        ran out, a read failed or the page guard hit -- the reader cannot
        tell these apart, and the file says so rather than guessing.
        """
        got: list[userchat.Msg] = []
        older = 0
        for _ in range(MAX_PAGES):
            page = await self.deps.account.history(
                self.deps.channel(),
                userchat.Slice(limit=PAGE, before=end, older_than=older),
            )
            if not page:
                return got, False
            got.extend(page)
            older = min(p.id for p in page)
            if any(p.date and p.date < start for p in page):
                return got, True
        return got, False

    def _write(self, bodies: list[dict[str, object]]) -> None:
        """Write the parts and remove the files of an earlier, longer run."""
        for number in range(1, history.PARTS + 1):
            path = self.deps.outbox / f'{history.kind_of(number)}.json'
            if number <= len(bodies):
                data = json.dumps(bodies[number - 1], ensure_ascii=False)
                atomic_write(path, data.encode())
            else:
                path.unlink(missing_ok=True)
