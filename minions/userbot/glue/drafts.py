# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Write the drafts of the closed channel @draft_tg to the outbox, on a timer.

The Telethon side of ``core/tgdrafts``: every ``READ_SEC`` it reads the
channel's last ``MESSAGES`` messages -- one history read -- and rewrites
``outbox/tg-drafts.json``. nas-update relays the file only when its meaning
changes. A failed or empty read is logged and leaves the last file in place:
an unreadable channel is not a channel without drafts. An account that
cannot see the channel reads nothing, so the file never appears and the log
says so (``drafts: ...``).

Every read is also shown to ``on_read`` -- the sender of the drafts'
pictures (``glue/draftfiles.py``), which needs the same messages and must
not read the channel a second time for them.

A voice note or a circle is also asked for its words: Telegram Premium's
own speech-to-text (``Account.transcribe``), a couple of messages per read,
each one only until Telegram gave its final text. What was heard lives in
``draft-transcripts.json`` next to the outbox (``core/drafttranscripts``)
and goes into the file as ``transcript``.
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
from minions.userbot.core import drafttranscripts
from minions.userbot.core import siteposts
from minions.userbot.core import tgdrafts

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Sequence
    from pathlib import Path

log = logging.getLogger('userbot')

READ_SEC = 10 * 60


@dataclass(frozen=True)
class DraftDeps:
    """Everything the reader may reach; nothing else is in scope."""

    account: userchat.Account
    outbox: Path  # outbox/ of the profile's state dir
    chat: str = siteposts.DRAFT_CHAT
    # Who else wants the messages of each read (the pictures' sender).
    on_read: Callable[[Sequence[userchat.Msg]], None] | None = None
    # draft-transcripts.json in the profile's state dir: what Telegram
    # heard in the voice notes. None -- the words are not asked for.
    transcripts: Path | None = None


@dataclass
class DraftReader:
    """Keep ``outbox/tg-drafts.json`` in step with the drafts channel."""

    deps: DraftDeps

    async def loop(self) -> None:
        """Read forever; one failed pass is logged and retried later."""
        while True:
            try:
                await self.read(time.time())
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception('drafts: read failed; will retry')
            await asyncio.sleep(READ_SEC)

    async def read(self, now: float) -> bool:
        """Rewrite the file from the channel's last messages.

        True when the file changed. False when the read returned nothing
        (the old file is kept) or only the time differs.
        """
        got = await self.deps.account.history(
            self.deps.chat, userchat.Slice(limit=tgdrafts.MESSAGES)
        )
        if not got:
            log.warning(
                'drafts: %s read returned nothing; file kept', self.deps.chat
            )
            return False
        if self.deps.on_read is not None:
            self.deps.on_read(got)
        body = tgdrafts.body(got, now, await self._hear(got))
        path = self.deps.outbox / tgdrafts.OUTBOX_FILE
        if path.exists() and _same(path, body):
            return False
        atomic_write(
            path, json.dumps(body, indent=1, ensure_ascii=False).encode()
        )
        log.info('drafts: %d message(s) written', len(body['messages']))  # type: ignore[arg-type]
        return True

    async def _hear(self, messages: Sequence[userchat.Msg]) -> dict[int, str]:
        """Ask Telegram for the words still missing; return all it heard.

        A failed request is one try of that message, never a failed read:
        the drafts go out without the words and the next read asks again.
        """
        path = self.deps.transcripts
        if path is None:
            return {}
        ledger = _ledger(path)
        before = ledger.dump()
        for msg in drafttranscripts.wanted(messages, ledger):
            await self._ask(ledger, msg.id)
        drafttranscripts.forget(ledger, messages)
        if ledger.dump() != before:
            atomic_write(path, json.dumps(ledger.dump()).encode())
        return ledger.heard

    async def _ask(self, ledger: drafttranscripts.Ledger, msg_id: int) -> None:
        """Ask Telegram about one message and note the answer."""
        got = await self.deps.account.transcribe(self.deps.chat, msg_id)
        if drafttranscripts.take(ledger, msg_id, got):
            log.info('drafts: %d transcribed', msg_id)
        elif got is None:
            log.warning('drafts: %d not transcribed', msg_id)


def _ledger(path: Path) -> drafttranscripts.Ledger:
    """Read the transcripts' ledger; a missing or broken file is empty."""
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        raw = None
    return drafttranscripts.Ledger.load(raw)


def _same(path: Path, body: dict[str, object]) -> bool:
    """Tell whether the file differs from ``body`` by time only."""
    try:
        old = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return {**old, 'generated_at': 0} == {**body, 'generated_at': 0}
