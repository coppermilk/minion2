# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Telegram's own scheduled messages for the site's planned posts.

Pure, no I/O: ``glue/nativesched.py`` reads and writes Telegram and acts
on what this module decides (daetotyoma.com task 784).

The site stays the source of truth. A post it approved for a later hour
(the feed's ``scheduled`` list) is queued in the channel with Telegram's
``schedule_date``, so the owner sees it in the channel's "Scheduled
messages". A text or time edited on the site changes the queued message,
a post withdrawn there deletes it, and a post whose hour has come is left
alone: it is out, or on its way, and is never touched.

What the owner did by hand in Telegram is never written over silently:
the difference is reported (``Drift``, labelled as edited in Telegram) and
that post gets no edit and no new placement from this bot (daetotyoma.com
task 844). The one exception is a withdrawal: a post the site took back is
deleted from the queue even when the owner touched it, so a revoked post
never goes out and never leaves a twin behind (site task 904).

A difference is the owner's hand only when Telegram holds a text that is
neither what we queued nor what the site wants now. Our own edit that did
not land, and a text that already equals the site's, are not drift (site
task 904: a site edit froze the post as "edited in Telegram").
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from minions.userbot.core.siteposts import SitePost

# Telegram queues up to 367 days ahead (site task 750); 365 leaves a margin.
HORIZON_SEC = 365 * 86400.0
# A message due within seconds is sent at once by Telegram, and an edit
# near its hour races the send: such a post stays with the site's clock.
LEAD_SEC = 300.0
# Seconds apart before a queued time counts as changed.
TIME_TOLERANCE_SEC = 1.0
# The mark a drifted post carries in the report for the site.
LABEL = 'edited_in_telegram'


@dataclass(frozen=True)
class Tracked:
    """A post this bot queued in Telegram: where, when and what it said."""

    key: str
    target: int
    ids: tuple[int, ...]  # an album's frames; the first carries the text
    at: float  # the queued hour (epoch)
    text: str  # the plain text as sent
    media: str  # digest of what the post carries besides text
    seen: str = ''  # the queue's own mark of that media when we queued it
    # What the site's text and styling were when we last put them in
    # Telegram ('' = queued before revisions were kept).
    rev: str = ''


@dataclass(frozen=True)
class Queued:
    """One message found in the channel's scheduled queue."""

    msg_id: int
    at: float
    text: str
    media: str = ''  # the queue's mark of the picture or file; '' = none
    group: int = 0  # an album's number; 0 = a single message


@dataclass(frozen=True)
class Drift:
    """A difference between what we queued and what Telegram holds."""

    key: str
    kind: str  # 'missing' | 'time' | 'text' | 'caption' | 'media' | 'album'
    detail: str = ''
    # What the site shows next to the post; the owner's hand won over ours.
    label: str = LABEL


@dataclass
class Plan:
    """What one pass must do, in the order it must do it."""

    place: list[SitePost] = field(default_factory=list)
    edit: list[tuple[SitePost, Tracked]] = field(default_factory=list)
    replace: list[tuple[SitePost, Tracked]] = field(default_factory=list)
    delete: list[Tracked] = field(default_factory=list)
    forget: list[Tracked] = field(default_factory=list)
    drift: list[Drift] = field(default_factory=list)
    # Queued posts whose text already equals the site's: the register
    # takes the site's text instead of calling it the owner's edit.
    adopt: list[Tracked] = field(default_factory=list)


def message_rev(text: str, spans: object) -> str:
    """Return a short revision of a message: its words and their styling."""
    raw = f'{text}|{spans!r}'
    return hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()[:12]


def same_text(left: str, right: str) -> bool:
    """Whether two texts agree; Telegram trims the ends of a message."""
    return left.strip() == right.strip()


def media_digest(post: SitePost) -> str:
    """Return what a queued message cannot change: its picture or album."""
    raw = f'{post.draft_msg}|{post.cover}'
    return hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()[:12]


def drift_of(tracked: Tracked, queue: dict[int, Queued]) -> Drift | None:
    """Compare a queued post with Telegram's queue; None when they agree."""
    first = queue.get(tracked.ids[0])
    if first is None:
        return Drift(tracked.key, 'missing')
    if abs(first.at - tracked.at) > TIME_TOLERANCE_SEC:
        return Drift(tracked.key, 'time', f'{first.at:.0f}')
    kind = _content_drift(tracked, first, queue)
    return Drift(tracked.key, kind) if kind else None


def _content_drift(
    tracked: Tracked, first: Queued, queue: dict[int, Queued]
) -> str:
    """Name what changed in the message itself; '' when nothing did."""
    if not same_text(first.text, tracked.text):
        return 'caption' if tracked.seen else 'text'
    if tracked.seen and first.media != tracked.seen:
        return 'media'
    frames = {
        i for i, q in queue.items() if first.group and q.group == first.group
    }
    if (frames or set(tracked.ids) - {tracked.ids[0]}) and frames != set(
        tracked.ids
    ):
        return 'album'
    return ''


@dataclass(frozen=True)
class Inputs:
    """What one decision reads.

    ``scheduled`` is the site's list of approved posts with an hour ahead,
    ``due`` the posts it hands out for publishing now, ``tracked`` what we
    queued, ``queue`` the channel's queue as Telegram holds it and
    ``texts`` the plain text each wanted post would be sent with and
    ``revs`` the revision (``message_rev``) of each wanted message.
    """

    scheduled: list[SitePost]
    due: list[SitePost]
    tracked: dict[str, Tracked]
    queue: dict[int, Queued]
    texts: dict[str, str]
    now: float
    revs: dict[str, str] = field(default_factory=dict)


def plan(inputs: Inputs) -> Plan:
    """Decide what to place, change, delete or forget."""
    return _Planner(inputs).run()


@dataclass
class _Planner:
    """One pass over the register and the feed."""

    inputs: Inputs
    out: Plan = field(default_factory=Plan)

    def run(self) -> Plan:
        """Walk what we queued, then what the site wants queued."""
        wanted = {p.key: p for p in self.inputs.scheduled if p.nativable}
        for held in self.inputs.tracked.values():
            self._walk(held, wanted.get(held.key))
        for key, post in wanted.items():
            if key not in self.inputs.tracked and self._placeable(post):
                self.out.place.append(post)
        return self.out

    def _walk(self, held: Tracked, post: SitePost | None) -> None:
        """Decide one queued post: leave, forget, delete, edit, replace."""
        until = held.at - self.inputs.now
        if until <= 0:
            self.out.forget.append(held)  # its hour came: out, or not ours
        elif until >= LEAD_SEC:  # nearer: an edit would race Telegram's send
            self._live(held, post)

    def _live(self, held: Tracked, post: SitePost | None) -> None:
        """Decide a queued post whose hour is still ahead."""
        seen = drift_of(held, self.inputs.queue)
        if post is None:
            self._withdrawn(held, seen)
            return
        if seen is not None and seen.kind in {'text', 'caption'}:
            judged = self._adopted(held, post, seen)
        elif seen is not None:
            self.out.drift.append(seen)  # the owner's hand: reported only
            return
        else:
            judged = held
        if judged is not None:
            self._change(post, judged)

    def _withdrawn(self, held: Tracked, seen: Drift | None) -> None:
        """Take a withdrawn post out of the queue, the owner's edit or not."""
        if held.key in {p.key for p in self.inputs.due}:
            if seen is not None:
                self.out.drift.append(seen)  # sent for publishing: not ours
        elif seen is not None and seen.kind == 'missing':
            self.out.forget.append(held)  # already gone: nothing to delete
        else:
            self.out.delete.append(held)

    def _adopted(
        self, held: Tracked, post: SitePost, seen: Drift
    ) -> Tracked | None:
        """Return the post to judge; None when the owner's hand changed it.

        A drifted text that equals the site's own is not the owner's.
        """
        first = self.inputs.queue[held.ids[0]]
        if not same_text(first.text, self.inputs.texts[post.key]):
            self.out.drift.append(seen)  # neither ours nor the site's
            return None
        adopted = replace(held, text=first.text)
        self.out.adopt.append(adopted)
        return adopted

    def _change(self, post: SitePost, held: Tracked) -> None:
        """Add the edit a queued post needs, or its replacement, or nothing."""
        moved = abs((post.publish_at or 0.0) - held.at) > TIME_TOLERANCE_SEC
        reworded = self.inputs.texts[post.key] != held.text or (
            self.inputs.revs.get(post.key, held.rev) != held.rev
        )
        if media_digest(post) != held.media or (
            (moved or reworded) and len(held.ids) > 1  # an album's caption
        ):
            self.out.replace.append((post, held))
        elif moved or reworded:
            self.out.edit.append((post, held))

    def _placeable(self, post: SitePost) -> bool:
        """Whether the post's hour is one Telegram's queue takes and keeps."""
        when, now = post.publish_at, self.inputs.now
        return when is not None and now + LEAD_SEC <= when <= now + HORIZON_SEC
