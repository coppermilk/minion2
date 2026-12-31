# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Queue the site's planned posts in Telegram's own scheduled messages.

A collaborator of the poster (``glue/aggregator.py``): it is called with
each fresh feed and acts on what ``core/nativesched.py`` decides. It owns
two files -- the register of what it queued (state) and the report for
the site (outbox ``tg-scheduled.json``) -- and nothing else.

Off by default (``native_schedule`` in the aggregator settings): nothing
is read from or written to Telegram until the owner says yes.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING

from minion_core.adapters import userchat
from minion_core.kernel import atomic_write
from minions.userbot.core import nativesched
from minions.userbot.core import siteposts
from minions.userbot.core.nativesched import Tracked

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable
    from pathlib import Path

    from minions.userbot.core import state
    from minions.userbot.core.siteposts import SitePost
    from minions.userbot.engines.premium_emoji import PremiumMessage

log = logging.getLogger('userbot')

STATE_FILE = 'native-scheduled.json'
OUTBOX_FILE = 'tg-scheduled.json'
REPORT_VERSION = 1
HEAD_CHARS = 60
# The site keeps this many entries of a report (the common body limit).
REPORT_MAX = 100
# Dedup mark of a post the poster must not publish itself: the same mark
# the poster writes before a send, so a queued post is never sent twice.
MARK_PREFIX = 'sitepost:'


@dataclass(frozen=True)
class NativeDeps:
    """Everything the native scheduler may reach; nothing else is in scope."""

    account: userchat.Account
    store: state.StateStore  # the poster's: the dedup marks live there
    targets: Callable[[], tuple[int, ...]]
    send: Callable[[int, userchat.Text, SitePost], Awaitable[int]]
    state_file: Path
    enabled: bool = False
    outbox: Path | None = None  # outbox/ of the profile; None writes no file


@dataclass
class NativeSchedule:
    """Keep Telegram's scheduled queue equal to the site's plan."""

    deps: NativeDeps
    # key -> the media digest the last refused placement had
    _failed: dict[str, str] = field(default_factory=dict)
    # key -> the revision of an edit Telegram took but did not apply
    _unlanded: dict[str, str] = field(default_factory=dict)

    async def sync(
        self, scheduled: list[SitePost], due: list[SitePost], now: float
    ) -> None:
        """Bring the channel's queue in line with the feed, once."""
        targets = self.deps.targets()
        if not self.deps.enabled or len(targets) != 1:
            return  # off, or more than one channel: ids would need a home
        queue = await self.deps.account.queued(targets[0])
        if queue is None:
            log.warning('native schedule: queue unreadable; nothing changed')
            return
        run = _Run(targets[0], self._load(), _messages(scheduled))
        decided = nativesched.plan(
            nativesched.Inputs(
                [p for p in scheduled if p.key in run.messages],
                due,
                run.held,
                {
                    q.msg_id: nativesched.Queued(
                        q.msg_id, q.at, q.text, q.media, q.grouped_id
                    )
                    for q in queue
                },
                {k: m.text for k, m in run.messages.items()},
                now,
                {k: _rev(m) for k, m in run.messages.items()},
            )
        )
        await self._apply(decided, run)
        self._save(run.held)
        await self._report(run, decided.drift, now)

    async def _apply(self, decided: nativesched.Plan, run: _Run) -> None:
        """Do what the plan says: forget, delete, replace, edit, place."""
        for gone in decided.forget:
            run.held.pop(gone.key, None)
        for same in decided.adopt:
            run.held[same.key] = same
        wanted = [*decided.place, *await self._remove(decided, run)]
        await self._edits(decided, run)
        for post in wanted:
            placed = await self._place(post, run)
            if placed is not None:
                run.held[post.key] = placed

    async def _edits(self, decided: nativesched.Plan, run: _Run) -> None:
        """Edit the queued messages whose text or hour changed."""
        for post, old in decided.edit:
            if self._unlanded.get(post.key) == _rev(run.messages[post.key]):
                continue  # Telegram did not take it before: not again
            changed = await self._edit(post, old, run)
            if changed is not None:
                run.held[post.key] = changed

    async def _remove(
        self, decided: nativesched.Plan, run: _Run
    ) -> list[SitePost]:
        """Delete what left the plan; return the posts to queue anew."""
        for old in decided.delete:
            if await self._delete(old):
                run.held.pop(old.key, None)
                run.removed.append(old.key)
        again = []
        for post, old in decided.replace:
            if await self._delete(old):
                run.held.pop(old.key, None)
                again.append(post)
        return again

    async def _place(self, post: SitePost, run: _Run) -> Tracked | None:
        """Queue one post; the mark is written first, as for a live send."""
        digest = nativesched.media_digest(post)
        if self._failed.get(post.key) == digest:
            return None  # refused before and nothing changed: not again
        mark = f'{MARK_PREFIX}{post.key}:'
        store = self.deps.store
        if store.marked(mark):
            return None  # the poster has already handled this post
        when = datetime.fromtimestamp(post.publish_at or 0.0, UTC)
        message = run.messages[post.key]
        text = userchat.Text(message.text, message.spans, schedule=when)
        store.mark(mark)
        store.flush()
        first = await self.deps.send(run.target, text, post)
        if not first:
            store.drop_marks(mark)
            self._failed[post.key] = digest
            log.warning('native schedule: %s was not queued', post.key)
            return None
        ids, seen = await self._frames(run.target, first)
        log.info('native schedule: %s queued for %s', post.key, when)
        return Tracked(
            post.key,
            run.target,
            ids,
            post.publish_at or 0.0,
            message.text,
            digest,
            seen,
            _rev(message),
        )

    async def _frames(
        self, target: int, first: int
    ) -> tuple[tuple[int, ...], str]:
        """Return what the send queued: all frame ids and the first's media."""
        queue = await self.deps.account.queued(target) or []
        head = next((q for q in queue if q.msg_id == first), None)
        seen = head.media if head else ''
        if head is None or not head.grouped_id:
            return (first,), seen
        group = head.grouped_id
        ids = tuple(sorted(q.msg_id for q in queue if q.grouped_id == group))
        return ids, seen

    async def _edit(
        self, post: SitePost, old: Tracked, run: _Run
    ) -> Tracked | None:
        """Change a queued message's text and hour; None when it failed.

        Telegram answering is not the edit landing: the queue is read back
        and the text compared, so a refused edit is never recorded as done
        (and never shows up later as the owner's change).
        """
        when = datetime.fromtimestamp(post.publish_at or 0.0, UTC)
        message = run.messages[post.key]
        text = userchat.Text(message.text, message.spans, schedule=when)
        if not await self.deps.account.edit_scheduled(
            run.target, old.ids[0], text
        ):
            log.warning('native schedule: %s was not edited', post.key)
            return None
        queue = await self.deps.account.queued(run.target) or []
        now = next((q for q in queue if q.msg_id == old.ids[0]), None)
        if now is None or not nativesched.same_text(now.text, message.text):
            self._unlanded[post.key] = _rev(message)
            log.warning('native schedule: %s edit did not land', post.key)
            return None
        log.info('native schedule: %s edited, now %s', post.key, when)
        return replace(
            old,
            at=post.publish_at or 0.0,
            text=message.text,
            rev=_rev(message),
        )

    async def _delete(self, old: Tracked) -> bool:
        """Take a queued post back out of Telegram, unsent; free its mark."""
        if not await self.deps.account.delete_scheduled(
            list(old.ids), old.target
        ):
            log.warning('native schedule: %s was not deleted', old.key)
            return False
        self.deps.store.drop_marks(f'{MARK_PREFIX}{old.key}:')
        log.info('native schedule: %s taken out of the queue', old.key)
        return True

    def _load(self) -> dict[str, Tracked]:
        """Read the register; an unreadable file is an empty one, logged."""
        try:
            raw = json.loads(self.deps.state_file.read_text('utf-8'))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            log.exception('native schedule: register unreadable')
            return {}
        return {
            k: Tracked(
                k,
                int(v['target']),
                tuple(int(i) for i in v['ids']),
                float(v['at']),
                str(v['text']),
                str(v['media']),
                str(v.get('seen', '')),
                str(v.get('rev', '')),
            )
            for k, v in raw.items()
        }

    def _save(self, held: dict[str, Tracked]) -> None:
        """Write the register whole."""
        body = {k: asdict(v) for k, v in held.items()}
        atomic_write(
            self.deps.state_file,
            json.dumps(body, ensure_ascii=False, sort_keys=True).encode(),
        )

    async def _report(
        self, run: _Run, drift: list[nativesched.Drift], now: float
    ) -> None:
        """Hand the site what stands in the queue and where it differs."""
        if self.deps.outbox is None:
            return
        queue = await self.deps.account.queued(run.target) or []
        ours = {i for t in run.held.values() for i in t.ids}
        standing = {q.msg_id: q.text for q in queue}
        body = {
            'v': REPORT_VERSION,
            'generated_at': datetime.fromtimestamp(now, UTC).isoformat(),
            'items': [
                {
                    'key': t.key,
                    'msg_id': t.ids[0],
                    'at': datetime.fromtimestamp(t.at, UTC).isoformat(),
                    'head': t.text[:HEAD_CHARS],
                    # What the site wanted when we last wrote it, and a
                    # hash of the words Telegram holds right now.
                    'rev': t.rev,
                    'text_hash': _hash(standing.get(t.ids[0], '')),
                }
                for t in sorted(run.held.values(), key=lambda t: t.at)[
                    :REPORT_MAX
                ]
            ],
            'drift': [
                {
                    'key': d.key,
                    'kind': d.kind,
                    'detail': d.detail,
                    'label': d.label,
                }
                for d in drift[:REPORT_MAX]
            ],
            'removed': run.removed,
            'foreign': sum(1 for q in queue if q.msg_id not in ours),
        }
        atomic_write(
            self.deps.outbox / OUTBOX_FILE,
            json.dumps(body, ensure_ascii=False, sort_keys=True).encode(),
        )


@dataclass
class _Run:
    """One pass: the channel, what is queued, what the feed would send."""

    target: int
    held: dict[str, Tracked]
    messages: dict[str, PremiumMessage]
    removed: list[str] = field(default_factory=list)  # taken out this pass


def _rev(message: PremiumMessage) -> str:
    """Return the revision of a message: its words and their styling."""
    return nativesched.message_rev(message.text, message.spans)


def _hash(text: str) -> str:
    """Return a short hash of the words Telegram holds; '' for none."""
    return nativesched.message_rev(text.strip(), ()) if text else ''


def _messages(posts: list[SitePost]) -> dict[str, PremiumMessage]:
    """Return the readable message of every native-able post by key."""
    out: dict[str, PremiumMessage] = {}
    for post in posts:
        if not post.nativable:
            continue
        try:
            out[post.key] = siteposts.message_of(post.markup)
        except ValueError as exc:
            log.warning(
                'native schedule: %s: %s; left to the site', post.key, exc
            )
    return out
