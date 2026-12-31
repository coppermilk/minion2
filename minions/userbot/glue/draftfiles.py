# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Hand the pictures of @draft_tg to the site, a few at a time.

The Telethon side of ``core/draftfiles`` (daetotyoma.com task 729). The
draft reader (``glue/drafts.py``) shows this sender every read of the
channel; every ``TICK_SEC`` the sender reads the site's feed for the
receipt of what it has, and when the outbox is free it downloads the next
unconfirmed pictures, shrinks them (``files.shrink_jpeg``) and writes
``outbox/tg-draft-files.json``: as many as the site takes in one body and
as fit its limit, one when the site does not say. nas-update relays the
file; the site stores the pictures and lists their message ids in its
feed, which frees the outbox for the next ones.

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
from dataclasses import field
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
class _Pass:
    """One offer: the ledger, the moment, and the body being gathered."""

    ledger: draftfiles.Ledger
    now: float
    most: int  # how many pictures the site takes in one body
    entries: list[dict[str, object]] = field(default_factory=list)


@dataclass
class DraftFiles:
    """Keep ``outbox/tg-draft-files.json`` on the next unconfirmed pictures."""

    deps: FileDeps
    messages: Sequence[userchat.Msg] = ()
    # A shrunk picture that did not fit the last body, kept for the next
    # one so that it is not downloaded twice: (message id, bytes).
    spare: tuple[int, bytes] | None = None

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

    async def step(self, now: float) -> list[int]:
        """Take the site's receipt, then offer the next pictures if free.

        Returns the ids of the messages whose pictures were written to the
        outbox in this pass, none when nothing was.
        """
        ledger = self._load()
        before = ledger.dump()
        feed = await self._feed()
        draftfiles.settle(
            ledger, None if feed is None else draftfiles.receipt(feed), now
        )
        draftfiles.forget(ledger, self.messages)
        offered: list[int] = []
        if not ledger.current:
            most = 1 if feed is None else draftfiles.batch_size(feed)
            offered = await self._offer(_Pass(ledger, now, most))
        if ledger.dump() != before:
            self._save(ledger)
        return offered

    async def _feed(self) -> str | None:
        """Read the site's feed; None when it cannot be reached."""
        try:
            return await self.deps.feed()
        except feeds.FeedUnreachableError as exc:
            log.warning('draft files: receipt not read (%s)', exc)
            return None

    async def _offer(self, run: _Pass) -> list[int]:
        """Write the next pictures that can be sent; [] when there is none.

        One body carries at most ``run.most`` pictures; a site that takes
        one at a time gets the body it always got, without ``files``.
        """
        for msg in draftfiles.queue(self.messages, run.ledger, run.now):
            if len(run.entries) >= run.most or not await self._add(msg, run):
                break
        if not run.entries:
            return []
        body = (
            draftfiles.batch_body(run.entries)
            if run.most > 1
            else {'v': draftfiles.BODY_VERSION, **run.entries[0]}
        )
        path = self.deps.outbox / draftfiles.OUTBOX_FILE
        atomic_write(path, json.dumps(body, ensure_ascii=False).encode())
        ids = [int(str(one['msg_id'])) for one in run.entries]
        run.ledger.current, run.ledger.since = set(ids), run.now
        log.info(
            'draft files: %s written (%d characters)',
            ', '.join(map(str, ids)),
            draftfiles.js_length(body),
        )
        return ids

    async def _add(self, msg: userchat.Msg, run: _Pass) -> bool:
        """Add the picture of ``msg`` to the body; False ends the gathering.

        A picture that would push the body over the limit of the kind
        waits for the next one, its bytes kept so that it is not
        downloaded again. A download that fails ends the gathering too --
        the message rests and comes round again, since "gone" and
        "Telegram did not answer" look alike. Bytes that are no image, or
        stay too big, never will be: skipped, and the next message is
        tried.
        """
        picture = await self._picture(msg, run)
        if picture is None:
            return msg.id in run.ledger.skipped
        one = draftfiles.entry(msg, picture)
        if run.entries and not draftfiles.fits([*run.entries, one]):
            self.spare = (msg.id, picture)
            return False
        run.entries.append(one)
        return True

    async def _picture(self, msg: userchat.Msg, run: _Pass) -> bytes | None:
        """Return the shrunk picture of ``msg``; None when it cannot go now.

        The ledger says why: ``skipped`` for bytes that will never be a
        picture small enough, ``offered`` for a download to try again.
        """
        if self.spare is not None and self.spare[0] == msg.id:
            kept, self.spare = self.spare[1], None
            return kept
        preview = draftfiles.source(msg) == draftfiles.PREVIEW
        data = await self.deps.account.media_bytes(
            self.deps.chat, msg.id, preview=preview
        )
        if data is None:
            run.ledger.offered[msg.id] = run.now
            log.warning('draft files: %d did not download', msg.id)
            return None
        picture = await asyncio.to_thread(
            files.shrink_jpeg,
            data,
            draftfiles.SIDE_PX,
            draftfiles.TARGET_BYTES,
        )
        if picture is not None and len(picture) <= draftfiles.MAX_BYTES:
            return picture
        why = draftfiles.TOO_BIG if picture else draftfiles.NOT_AN_IMAGE
        run.ledger.skipped[msg.id] = why
        log.warning('draft files: %d skipped (%s)', msg.id, why)
        return None

    def _load(self) -> draftfiles.Ledger:
        """Read the ledger; a missing or broken file is an empty one."""
        try:
            raw = json.loads(self.deps.ledger.read_text())
        except (OSError, ValueError):
            raw = None
        return draftfiles.Ledger.load(raw)

    def _save(self, ledger: draftfiles.Ledger) -> None:
        atomic_write(self.deps.ledger, json.dumps(ledger.dump()).encode())
