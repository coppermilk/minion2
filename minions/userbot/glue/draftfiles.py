# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Hand the pictures of @draft_tg to the site, one at a time.

The Telethon side of ``core/draftfiles`` (daetotyoma.com task 729). The
draft reader (``glue/drafts.py``) shows this sender every read of the
channel; every ``TICK_SEC`` the sender reads the site's feed for the
receipt of what it has, and when the outbox is free it downloads the next
unconfirmed picture, shrinks it (``files.shrink_jpeg``) and writes
``outbox/tg-draft-files.json``. nas-update relays the file; the site
stores the picture and lists the message id in its feed, which frees the
outbox for the next one.

What was offered and confirmed lives in ``draft-files.json`` next to the
outbox, so a restart sends nothing twice. Read-only towards Telegram: one
message read and one download per picture, paced by the account's gate.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from minion_core.adapters import feed as feeds
from minion_core.adapters import files
from minion_core.kernel import atomic_write
from minions.userbot.core import draftfiles
from minions.userbot.core import siteposts

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable
    from collections.abc import Sequence
    from pathlib import Path

    from minion_core.adapters import userchat

log = logging.getLogger('userbot')

# nas-update runs every five minutes and the feed is cached for one, so a
# shorter tick would only read the feed more often.
TICK_SEC = 120.0


@dataclass(frozen=True)
class FileDeps:
    """Everything the sender may reach; nothing else is in scope."""

    account: userchat.Account
    feed: Callable[[], Awaitable[str]]  # the site's /post-approvals.json
    outbox: Path  # outbox/ of the profile's state dir
    ledger: Path  # draft-files.json in the profile's state dir
    chat: str = siteposts.DRAFT_CHAT


@dataclass
class DraftFiles:
    """Keep ``outbox/tg-draft-files.json`` on the next unconfirmed picture."""

    deps: FileDeps
    messages: Sequence[userchat.Msg] = ()

    def see(self, messages: Sequence[userchat.Msg]) -> None:
        """Take the draft reader's last read of the channel."""
        self.messages = tuple(messages)

    async def loop(self) -> None:
        """Tick forever; one failed pass is logged and retried later."""
        while True:
            try:
                await self.step(time.time())
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception('draft files: pass failed; will retry')
            await asyncio.sleep(TICK_SEC)

    async def step(self, now: float) -> int:
        """Take the site's receipt, then offer the next picture if free.

        Returns the id of the message whose picture was written to the
        outbox in this pass, 0 when none was.
        """
        ledger = self._load()
        before = ledger.dump()
        draftfiles.settle(ledger, await self._receipt(), now)
        draftfiles.forget(ledger, self.messages)
        offered = 0 if ledger.current else await self._offer(ledger, now)
        if ledger.dump() != before:
            self._save(ledger)
        return offered

    async def _receipt(self) -> frozenset[int] | None:
        """Read which pictures the site has; None when it does not say."""
        try:
            return draftfiles.receipt(await self.deps.feed())
        except feeds.FeedUnreachableError as exc:
            log.warning('draft files: receipt not read (%s)', exc)
            return None

    async def _offer(self, ledger: draftfiles.Ledger, now: float) -> int:
        """Write the next picture that can be sent; 0 when there is none.

        A download that fails ends the pass -- the message rests and comes
        round again, since "gone" and "Telegram did not answer" look alike.
        Bytes that are no image, or stay too big, never will be: skipped.
        """
        while True:
            msg = draftfiles.next_up(self.messages, ledger, now)
            if msg is None:
                return 0
            preview = draftfiles.source(msg) == draftfiles.PREVIEW
            data = await self.deps.account.media_bytes(
                self.deps.chat, msg.id, preview=preview
            )
            if data is None:
                ledger.offered[msg.id] = now
                log.warning('draft files: %d did not download', msg.id)
                return 0
            picture = await asyncio.to_thread(
                files.shrink_jpeg,
                data,
                draftfiles.SIDE_PX,
                draftfiles.TARGET_BYTES,
            )
            if picture is None or len(picture) > draftfiles.MAX_BYTES:
                why = (
                    draftfiles.TOO_BIG if picture else draftfiles.NOT_AN_IMAGE
                )
                ledger.skipped[msg.id] = why
                log.warning('draft files: %d skipped (%s)', msg.id, why)
                continue
            body = draftfiles.body(msg, picture)
            path = self.deps.outbox / draftfiles.OUTBOX_FILE
            atomic_write(path, json.dumps(body, ensure_ascii=False).encode())
            ledger.current, ledger.since = msg.id, now
            log.info(
                'draft files: %d written (%d bytes)', msg.id, len(picture)
            )
            return msg.id

    def _load(self) -> draftfiles.Ledger:
        """Read the ledger; a missing or broken file is an empty one."""
        try:
            raw = json.loads(self.deps.ledger.read_text())
        except (OSError, ValueError):
            raw = None
        return draftfiles.Ledger.load(raw)

    def _save(self, ledger: draftfiles.Ledger) -> None:
        atomic_write(self.deps.ledger, json.dumps(ledger.dump()).encode())
