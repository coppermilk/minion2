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
that post is never touched again by this bot: no edit, no delete, no new
placement, not even when the site withdraws it (daetotyoma.com task 844).
Such a withdrawn post is reported as ``withdrawn``: its message is still
queued, and only the owner can take it out.

A difference is the owner's only while the queue also differs from what
the site wants now. A queued message that says the site's text at the
site's hour is ours, whatever the register remembers: the register adopts
it (``Plan.adopt``) and nothing is reported. That is how an edit of ours
whose outcome we never learned stops looking like the owner's hand.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from minion_core.richtext import Span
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
    # Digest of the bold, links and emoji we sent; '' = queued before it was
    # kept, so its look is unknown and never edited on a guess.
    form: str = ''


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
    # The site no longer plans the post, yet its message is still queued.
    withdrawn: bool = False


@dataclass
class Plan:
    """What one pass must do, in the order it must do it."""

    place: list[SitePost] = field(default_factory=list)
    edit: list[tuple[SitePost, Tracked]] = field(default_factory=list)
    replace: list[tuple[SitePost, Tracked]] = field(default_factory=list)
    delete: list[Tracked] = field(default_factory=list)
    forget: list[Tracked] = field(default_factory=list)
    # The register's new word for a post whose queue already agrees with
    # the site: no request to Telegram, only the register catches up.
    adopt: list[Tracked] = field(default_factory=list)
    drift: list[Drift] = field(default_factory=list)


def media_digest(post: SitePost) -> str:
    """Return what a queued message cannot change: its picture or album.

    Whether the draft goes out as its whole album or as the one named
    frame is part of it: a queued album cannot be edited into a photo, so
    that change is a replacement. The mark is added only for a single
    frame, which keeps the digest of every post queued before the flag.
    """
    raw = f'{post.draft_msg}|{post.cover}'
    if post.draft_single:
        raw += '|single'
    return hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()[:12]


def form_of(spans: Sequence[Span]) -> str:
    """Return a digest of the formatting a message is sent with.

    The plain text cannot tell a post whose bold or hidden link changed on
    the site from one that did not; the digest can. It is kept in the
    register and compared there, never with Telegram's own entities, which
    Telegram may normalise.
    """
    raw = repr(sorted((s.kind, s.at, s.length, s.ref) for s in spans))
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


def stands(queued: Queued | None, text: str, at: float) -> bool:
    """Whether a queued message says ``text`` and goes out at ``at``."""
    return (
        queued is not None
        and queued.text == text
        and abs(queued.at - at) <= TIME_TOLERANCE_SEC
    )


def _content_drift(
    tracked: Tracked, first: Queued, queue: dict[int, Queued]
) -> str:
    """Name what changed in the message itself; '' when nothing did."""
    if first.text != tracked.text:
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
    ``forms`` the digest of its formatting (``form_of``).
    """

    scheduled: list[SitePost]
    due: list[SitePost]
    tracked: dict[str, Tracked]
    queue: dict[int, Queued]
    texts: dict[str, str]
    now: float
    forms: dict[str, str] = field(default_factory=dict)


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
        held = self._caught_up(held, post)
        if (seen := drift_of(held, self.inputs.queue)) is not None:
            # the owner's hand: reported only
            self.out.drift.append(self._reported(seen, post))
        elif post is None:
            if not self._due(held.key):
                self.out.delete.append(held)  # withdrawn or sent for edit
        else:
            self._change(post, held)

    def _caught_up(self, held: Tracked, post: SitePost | None) -> Tracked:
        """Return the register's entry, adopting a queue the site agrees with.

        The queue differs from the register but says what the site wants
        now: that difference is our own edit, not the owner's hand.
        """
        if post is None or drift_of(held, self.inputs.queue) is None:
            return held
        wanted = replace(
            held, at=post.publish_at or 0.0, text=self.inputs.texts[post.key]
        )
        if wanted == held or drift_of(wanted, self.inputs.queue) is not None:
            return held
        self.out.adopt.append(wanted)
        return wanted

    def _reported(self, seen: Drift, post: SitePost | None) -> Drift:
        """Mark a drift whose post the site withdrew while it stays queued."""
        left = (
            post is None and seen.kind != 'missing' and not self._due(seen.key)
        )
        return replace(seen, withdrawn=True) if left else seen

    def _due(self, key: str) -> bool:
        """Whether the site hands the post out for publishing now."""
        return key in {p.key for p in self.inputs.due}

    def _change(self, post: SitePost, held: Tracked) -> None:
        """Add the edit a queued post needs, or its replacement, or nothing."""
        moved = abs((post.publish_at or 0.0) - held.at) > TIME_TOLERANCE_SEC
        reworded = self.inputs.texts[post.key] != held.text
        form = self.inputs.forms.get(post.key, '')
        reworded = reworded or bool(held.form and form != held.form)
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
