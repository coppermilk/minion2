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
the difference is reported (``Drift``) and that post waits for a decision.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from dataclasses import field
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


@dataclass(frozen=True)
class Tracked:
    """A post this bot queued in Telegram: where, when and what it said."""

    key: str
    target: int
    ids: tuple[int, ...]  # an album's frames; the first carries the text
    at: float  # the queued hour (epoch)
    text: str  # the plain text as sent
    media: str  # digest of what the post carries besides text


@dataclass(frozen=True)
class Queued:
    """One message found in the channel's scheduled queue."""

    msg_id: int
    at: float
    text: str


@dataclass(frozen=True)
class Drift:
    """A difference between what we queued and what Telegram holds."""

    key: str
    kind: str  # 'missing' | 'time' | 'text'
    detail: str = ''


@dataclass
class Plan:
    """What one pass must do, in the order it must do it."""

    place: list[SitePost] = field(default_factory=list)
    edit: list[tuple[SitePost, Tracked]] = field(default_factory=list)
    replace: list[tuple[SitePost, Tracked]] = field(default_factory=list)
    delete: list[Tracked] = field(default_factory=list)
    forget: list[Tracked] = field(default_factory=list)
    drift: list[Drift] = field(default_factory=list)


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
    if first.text != tracked.text:
        return Drift(tracked.key, 'text')
    return None


@dataclass(frozen=True)
class Inputs:
    """What one decision reads.

    ``scheduled`` is the site's list of approved posts with an hour ahead,
    ``due`` the posts it hands out for publishing now, ``tracked`` what we
    queued, ``queue`` the channel's queue as Telegram holds it and
    ``texts`` the plain text each wanted post would be sent with.
    """

    scheduled: list[SitePost]
    due: list[SitePost]
    tracked: dict[str, Tracked]
    queue: dict[int, Queued]
    texts: dict[str, str]
    now: float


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
        if post is None:
            if held.key not in {p.key for p in self.inputs.due}:
                self.out.delete.append(held)  # withdrawn or sent for edit
        elif (seen := drift_of(held, self.inputs.queue)) is not None:
            self.out.drift.append(seen)  # the owner's hand: reported only
        else:
            self._change(post, held)

    def _change(self, post: SitePost, held: Tracked) -> None:
        """Add the edit a queued post needs, or its replacement, or nothing."""
        moved = abs((post.publish_at or 0.0) - held.at) > TIME_TOLERANCE_SEC
        reworded = self.inputs.texts[post.key] != held.text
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
