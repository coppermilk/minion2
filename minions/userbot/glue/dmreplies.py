# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Write the addressees' chats to the outbox, on a timer.

The Telethon side of ``core/dmreplies``: every ``READ_SEC`` it reads the
chats of the @usernames the tg-edit journal shows a ``dm`` to -- both
sides of each -- and rewrites ``outbox/tg-dm-replies.json``. A chat that
cannot be read keeps its rows from the last file, so one bad chat neither
freezes the others nor tells the site a message was deleted. No other
private chat is ever read.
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
from minions.userbot.core import dmreplies

if TYPE_CHECKING:
    from pathlib import Path

log = logging.getLogger('userbot')

# A reply is read by people the next day at the soonest; ten minutes is
# fresh enough and costs one read per addressee.
READ_SEC = 10 * 60


@dataclass(frozen=True)
class ReplyDeps:
    """Everything the reader may reach; nothing else is in scope."""

    account: userchat.Account
    journal: Path  # the tg-edit journal: who we wrote to
    outbox: Path  # outbox/ of the profile's state dir


@dataclass
class DmReplies:
    """Keep ``outbox/tg-dm-replies.json`` in step with the chats."""

    deps: ReplyDeps

    async def loop(self) -> None:
        """Read forever; one failed pass is logged and retried later."""
        while True:
            try:
                await self.read(time.time())
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception('dmreplies: read failed; will retry')
            await asyncio.sleep(READ_SEC)

    async def read(self, now: float) -> bool:
        """Read the addressees' chats and rewrite the file.

        False when nobody was written to yet (no file is created) or the
        file would not change (the relay then sends nothing).
        """
        names = self._names()
        if not names:
            return False
        path = self.deps.outbox / dmreplies.OUTBOX_FILE
        last, was_cut = _last_file(path)
        rows: list[dict[str, object]] = []
        full: list[str] = []
        for name in names:
            read = await self._chat(name)
            if read is None:
                log.warning('dmreplies: chat of %s unreadable; kept', name)
                rows += [r for r in last if dmreplies.chat_of(r) == name]
                full += [name] if name in was_cut else []
            else:
                rows += read.rows
                full += [name] if read.full else []
        body = dmreplies.body(rows, now, full)
        if path.exists() and _same(path, body):
            return False
        atomic_write(path, json.dumps(body, indent=1).encode())
        log.info(
            'dmreplies: %d repl(ies) and %d of ours written',
            len(body['replies']),  # type: ignore[arg-type]
            len(body['sent']),  # type: ignore[arg-type]
        )
        return True

    def _names(self) -> list[str]:
        """Return the journal's addressees; [] when there is no journal."""
        try:
            lines = self.deps.journal.read_text(encoding='utf-8').splitlines()
        except FileNotFoundError:
            return []
        return dmreplies.addressees(lines)

    async def _chat(self, name: str) -> _Read | None:
        """One chat's messages, both sides, or None when it cannot be read."""
        got = await self.deps.account.history(
            name, userchat.Slice(limit=dmreplies.READ_PER_CHAT)
        )
        if not got:
            return None
        rows = [e for m in got if (e := dmreplies.entry(name, m))]
        return _Read(rows=rows, full=len(got) >= dmreplies.READ_PER_CHAT)


@dataclass(frozen=True)
class _Read:
    """What one read of a chat gave: its rows, and whether it was full."""

    rows: list[dict[str, object]]
    full: bool


def _last_file(path: Path) -> tuple[list[dict[str, object]], set[str]]:
    """Rows of the last file, both sides, and its cut chats.

    ([], set()) when the file cannot be read. A file written before the
    chats were read whole has no ``sent``: its replies are all there is.
    """
    try:
        old = json.loads(path.read_text(encoding='utf-8'))
        rows = [*old['replies'], *old.get('sent', [])]
        cut = old.get('cut', [])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return [], set()
    return (
        [r for r in rows if isinstance(r, dict)],
        {c for c in cut if isinstance(c, str)},
    )


def _same(path: Path, body: dict[str, object]) -> bool:
    """Tell whether the file already says what ``body`` says, time aside."""
    try:
        old = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    return isinstance(old, dict) and all(
        old.get(key) == body[key] for key in ('v', 'replies', 'sent', 'cut')
    )
