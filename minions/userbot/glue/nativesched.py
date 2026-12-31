# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Queue the site's planned posts in Telegram's own scheduled messages.

A collaborator of the poster (``glue/aggregator.py``): it is called with
each fresh feed and acts on what ``core/nativesched.py`` decides. It owns
two files -- the register of what it queued (state) and the report for
the site (outbox ``tg-scheduled.json``) -- and nothing else.

Texts are compared with their video links shortened (``relink.canonical``):
the link keeper (``glue/links.py``) shortens the visible ones in this very
queue, and that must read neither as the owner's hand nor as a text the
site wants put back.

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
from minions.userbot.core import relink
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
# The site keeps this many entries of a report.
REPORT_MAX = 100
# The site's body limit, in JSON characters as JavaScript counts them; the
# NAS sender checks the same number, and a longer report is not sent at all.
BODY_LIMIT = 16000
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
    domain: str = ''  # the short links' domain; '' compares texts as they are


@dataclass
class NativeSchedule:
    """Keep Telegram's scheduled queue equal to the site's plan."""

    deps: NativeDeps
    # key -> the media digest the last refused placement had
    _failed: dict[str, str] = field(default_factory=dict)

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
        messages = _messages(scheduled)
        run = _Run(
            targets[0],
            self._load(),
            messages,
            {p.key: p.publish_at for p in scheduled if p.publish_at},
            {k: self._canonical(m.text) for k, m in messages.items()},
        )
        decided = nativesched.plan(
            nativesched.Inputs(
                [p for p in scheduled if p.key in run.messages],
                due,
                run.held,
                self._standing(queue),
                run.texts,
                now,
            )
        )
        await self._apply(decided, run)
        self._save(run.held)
        await self._report(run, decided.drift, now)

    async def _apply(self, decided: nativesched.Plan, run: _Run) -> None:
        """Do what the plan says, forgetting and adopting first."""
        for gone in decided.forget:
            run.held.pop(gone.key, None)
        for ours in decided.adopt:
            run.held[ours.key] = ours
            log.info(
                'native schedule: %s already says what the site wants; '
                'the register caught up',
                ours.key,
            )
        wanted = [*decided.place, *await self._remove(decided, run)]
        await self._edits(decided, run)
        for post in wanted:
            placed = await self._place(post, run)
            if placed is not None:
                run.held[post.key] = placed

    async def _edits(self, decided: nativesched.Plan, run: _Run) -> None:
        """Edit the queued messages whose text or hour changed.

        The queue is the judge of an edit, not the request's answer: it is
        read again once and each edit counts when its message now says what
        was sent. Only when the queue cannot be read does the answer decide.
        """
        sent = [
            (await self._edit(post, old, run), old)
            for post, old in decided.edit
        ]
        if not sent:
            return
        queue = await self.deps.account.queued(run.target)
        now = None if queue is None else self._standing(queue)
        for (wanted, answer), old in sent:
            took = (
                answer
                if now is None
                else nativesched.stands(
                    now.get(old.ids[0]), wanted.text, wanted.at
                )
            )
            if took:
                run.held[wanted.key] = wanted
                log.info(
                    'native schedule: %s edited, now %s',
                    wanted.key,
                    datetime.fromtimestamp(wanted.at, UTC),
                )
            else:
                log.warning('native schedule: %s was not edited', wanted.key)

    async def _remove(
        self, decided: nativesched.Plan, run: _Run
    ) -> list[SitePost]:
        """Delete what left the plan; return the posts to queue anew."""
        for old in decided.delete:
            if await self._delete(old):
                run.held.pop(old.key, None)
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
            run.texts[post.key],
            digest,
            seen,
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
    ) -> tuple[Tracked, bool]:
        """Send one edit; return what the register would hold, and the answer.

        The answer only says Telegram raised nothing; ``_edits`` confirms
        the outcome against the queue.
        """
        when = datetime.fromtimestamp(post.publish_at or 0.0, UTC)
        message = run.messages[post.key]
        text = userchat.Text(message.text, message.spans, schedule=when)
        took = await self.deps.account.edit_scheduled(
            run.target, old.ids[0], text
        )
        wanted = replace(
            old, at=post.publish_at or 0.0, text=run.texts[post.key]
        )
        return wanted, took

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

    def _canonical(self, text: str) -> str:
        """Return a text as it is compared: its video links shortened."""
        return relink.canonical(text, self.deps.domain)

    def _standing(
        self, queue: list[userchat.Queued]
    ) -> dict[int, nativesched.Queued]:
        """Return the channel's queue by id as the decisions read it."""
        return {
            q.msg_id: nativesched.Queued(
                q.msg_id,
                q.at,
                self._canonical(q.text),
                q.media,
                q.grouped_id,
            )
            for q in queue
        }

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
                self._canonical(str(v['text'])),
                str(v['media']),
                str(v.get('seen', '')),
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
        standing = self._standing(queue)
        items = [
            _item(t, standing.get(t.ids[0]), run)
            for t in sorted(run.held.values(), key=lambda t: t.at)[:REPORT_MAX]
        ]
        body: dict[str, object] = {
            'v': REPORT_VERSION,
            'generated_at': datetime.fromtimestamp(now, UTC).isoformat(),
            'drift': [
                {
                    'key': d.key,
                    'kind': d.kind,
                    'detail': d.detail,
                    'label': d.label,
                    **({'withdrawn': True} if d.withdrawn else {}),
                }
                for d in drift[:REPORT_MAX]
            ],
            'foreign': sum(1 for q in queue if q.msg_id not in ours),
        }
        fitted = _fitted(body, items)
        atomic_write(
            self.deps.outbox / OUTBOX_FILE,
            json.dumps(fitted, ensure_ascii=False, sort_keys=True).encode(),
        )


@dataclass
class _Run:
    """One pass: the channel, what is queued, what the feed would send."""

    target: int
    held: dict[str, Tracked]
    messages: dict[str, PremiumMessage]
    # key -> the hour the site wants now, for the posts the feed plans
    hours: dict[str, float] = field(default_factory=dict)
    # key -> the text those messages are compared by (links shortened)
    texts: dict[str, str] = field(default_factory=dict)


def _item(
    held: Tracked, queued: nativesched.Queued | None, run: _Run
) -> dict[str, object]:
    """Return one post of the report: what we hold and what Telegram holds.

    ``head`` is the register's text and ``queue_head`` the queue's ('' when
    the message is not there). ``behind`` marks a post the site still plans
    whose queued message does not say the site's text and hour: an edit
    that has not landed, or the owner's hand. The first characters alone
    cannot tell that, since an edit may change the text further down.
    """
    wanted = run.texts.get(held.key)
    behind = (
        wanted is not None
        and held.key in run.hours
        and not nativesched.stands(queued, wanted, run.hours[held.key])
    )
    return {
        'key': held.key,
        'msg_id': held.ids[0],
        'at': datetime.fromtimestamp(held.at, UTC).isoformat(),
        'head': held.text[:HEAD_CHARS],
        'queue_head': queued.text[:HEAD_CHARS] if queued else '',
        **({'behind': True} if behind else {}),
    }


def _fitted(
    body: dict[str, object], items: list[dict[str, object]]
) -> dict[str, object]:
    """Return the report with as many ``items`` as the site's limit takes.

    A report over the limit is not delivered at all, which would hide the
    whole queue; the nearest hours matter first, so the farthest posts go.
    """
    kept = list(items)
    while kept and _js_length({**body, 'items': kept}) > BODY_LIMIT:
        kept.pop()
    return {**body, 'items': kept}


def _js_length(value: object) -> int:
    """Length of the compact JSON as JavaScript counts it (UTF-16 units)."""
    text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    return len(text.encode('utf-16-le')) // 2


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
