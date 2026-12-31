# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Publish the site's approved posts, each once, exactly as written.

A collaborator, not a mixin. It owns the posted log -- the state /status
reads off it -- and reaches everything else through ``PosterDeps``. It
has exactly one edge to the reaction side: ``on_posted``, called once per
delivered post.

The post itself is the site's (daetotyoma.com task 421): composed there,
approved there, listed in the public feed. Nothing here collects links,
picks a phrase or an emoji, or reports back to the site.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from typing import TYPE_CHECKING

from minion_core.adapters import feed as feeds
from minion_core.adapters import userchat
from minions.userbot.core import siteposts
from minions.userbot.core.models import Posted
from minions.userbot.core.poststate import posted_from_row
from minions.userbot.core.poststate import posted_row
from minions.userbot.core.siteposts import PosterParams

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable

    from minions.userbot.core import state
    from minions.userbot.core.siteposts import SitePoll
    from minions.userbot.core.siteposts import SitePost
    from minions.userbot.engines.premium_emoji import PremiumMessage
    from minions.userbot.glue.nativesched import NativeSchedule

log = logging.getLogger('userbot')

# Posted videos kept in the readable log.
POSTED_CAP = 300
# Dedup-mark prefix of the feed posts already handled: one mark per key,
# written BEFORE the send. The colon after the key keeps one key from
# being a prefix of another when a failed send takes its mark back.
DONE_MARKS = 'sitepost:'
# The discussion group gets its copy of a channel post a moment after the
# post: the first comment waits for it, this many tries, this far apart.
COMMENT_TRIES = 3
COMMENT_WAIT_SEC = 4.0


@dataclass(frozen=True)
class PosterDeps:
    """Everything the poster may reach; nothing else is in scope."""

    account: userchat.Account
    store: state.StateStore
    targets: Callable[[], tuple[int, ...]]  # the profile's post destinations
    on_posted: Callable[[int, int], Awaitable[None]]  # hand a post onward
    feed: Callable[[], Awaitable[str]]  # the site's /post-approvals.json
    params: PosterParams = field(default_factory=PosterParams)
    mode: str = 'live'  # for the restore log only


@dataclass
class SitePoster:
    """Read the approved posts and publish each one once."""

    deps: PosterDeps
    posted: list[Posted] = field(default_factory=list)
    # When the feed is read next (epoch); 0 = at the first poll.
    next_poll: float = 0.0
    # Telegram's own scheduler for the posts planned ahead; None = off.
    native: NativeSchedule | None = None

    async def poll(self, now: float) -> None:
        """Read the feed when due and publish what is new in it.

        A feed that cannot be read publishes nothing and forgets nothing:
        the next tick reads it again.
        """
        if not self.deps.params.feed_url or now < self.next_poll:
            return
        self.next_poll = now + self.deps.params.poll_sec
        read = await self._read()
        if read is None:
            return
        posts, planned = read
        if self.native is not None:
            await self.native.sync(planned, posts, now)
        await self._publish_due(posts, now)

    async def _publish_due(self, posts: list[SitePost], now: float) -> None:
        """Publish each post not marked and not waiting for its hour."""
        for post in posts:
            if self.deps.store.marked(_mark(post)) or self._held(post, now):
                continue
            await self._publish(post, now)

    async def _read(self) -> tuple[list[SitePost], list[SitePost]] | None:
        """Read the feed: the posts due now and those planned ahead."""
        try:
            raw = await self.deps.feed()
            return siteposts.parse_feed(raw), siteposts.parse_scheduled(raw)
        except (feeds.FeedUnreachableError, ValueError) as exc:
            log.warning('poster: feed skipped this tick: %s', exc)
            return None

    @staticmethod
    def _held(post: SitePost, now: float) -> bool:
        """Whether the post waits for its hour; it gets no mark meanwhile.

        The site already withholds a scheduled post until its time; this
        is the second lock. An unreadable date is logged every poll: the
        post stays unpublished until the site sends a date that reads.
        """
        if post.publish_at_unreadable:
            log.warning(
                'poster: %s %r has an unreadable publish_at; not posting',
                post.key,
                post.title,
            )
            return True
        return post.publish_at is not None and now < post.publish_at

    async def _publish(self, post: SitePost, now: float) -> None:
        """Send one approved post exactly as the site wrote it, once.

        The mark is written -- and flushed -- BEFORE the send, so a second
        poll while the first is still sending, or a kill mid-send, cannot
        publish the post again: at most once, by construction. Only a send
        that delivered nothing at all takes the mark back, so the next
        poll tries again. A post too old, or with a text this bot cannot
        read, keeps its mark and stays unpublished; the site shows it as
        approved but not in the channel.
        """
        store = self.deps.store
        store.mark(_mark(post))
        store.flush()  # on disk even when a Drive backup coalesces
        # A planned post is as old as its hour, not as its approval.
        since = max(post.approved_at, post.publish_at or 0.0)
        if now - since > self.deps.params.max_age_sec:
            log.warning(
                'poster: %s %r was approved too long ago; not posting',
                post.key,
                post.title,
            )
            return
        posts = await self._deliver(post)
        if posts is None:
            return
        if not posts:
            log.warning('poster: %s %r did not go out', post.key, post.title)
            store.drop_marks(_mark(post))
            return
        self.posted.append(
            Posted(
                title=post.title, at=now, links=dict(post.links), msg_ids=[]
            )
        )
        del self.posted[:-POSTED_CAP]  # keep only the most recent POSTED_CAP
        self._save()
        log.info('poster: posted %s %r', post.key, post.title)
        for target, post_id in posts:
            await self.deps.on_posted(target, post_id)
            await self._comment(target, post_id, post)

    async def _comment(
        self, target: int, post_id: int, post: SitePost
    ) -> None:
        """Put the post's first comment under it; never fails the post.

        The post is already out and marked, so whatever goes wrong here --
        unreadable markup, comments off, the discussion copy not there yet,
        a refused send -- is a log line and nothing more.
        """
        if not (post.comment or post.comment_draft_msg):
            return
        caption = self._caption(post)
        if caption is None:
            return
        thread = await self._comment_thread(target, post_id)
        if thread is None:
            log.warning(
                'poster: %s has no discussion thread; comment not sent',
                post.key,
            )
            return
        chat, root = thread
        comment = replace(caption, reply_to=root, thread=root)
        if await self._send_comment(chat, post, comment):
            log.info('poster: %s first comment sent', post.key)
        else:
            log.warning('poster: %s first comment did not go out', post.key)

    async def _send_comment(
        self, chat: int, post: SitePost, comment: userchat.Text
    ) -> int:
        """Send the comment: the draft's picture (text = caption) or text."""
        if post.comment_draft_msg:
            draft = (siteposts.DRAFT_CHAT, post.comment_draft_msg)
            return await self.deps.account.send_copy(chat, draft, comment)
        return await self.deps.account.send(chat, comment)

    @staticmethod
    def _caption(post: SitePost) -> userchat.Text | None:
        """Return the comment text (empty: a picture); None if unreadable."""
        if not post.comment:
            return userchat.Text('')
        try:
            message = siteposts.message_of(post.comment)
        except ValueError as exc:
            log.warning('poster: %s comment: %s; not sent', post.key, exc)
            return None
        return userchat.Text(message.text, message.spans)

    async def _comment_thread(
        self, target: int, post_id: int
    ) -> tuple[int, int] | None:
        """Find the post's discussion thread, waiting for its copy."""
        for attempt in range(COMMENT_TRIES):
            if attempt:
                await asyncio.sleep(COMMENT_WAIT_SEC)
            thread = await self.deps.account.discussion_thread(target, post_id)
            if thread is not None:
                return thread
        return None

    async def _deliver_post(
        self, message: PremiumMessage, post: SitePost
    ) -> list[tuple[int, int]]:
        """Send the post to every target; return (target, post_id) delivered.

        Only the SEND is here -- the caller records state from the returned
        list, then does the react/watch steps. A target whose send did not
        land is logged and skipped, so one bad target neither aborts the
        others nor blocks recording the ones that did go out.
        """
        posts: list[tuple[int, int]] = []
        for target in self.deps.targets():
            post_id = await self.send_post(
                target, userchat.Text(message.text, message.spans), post
            )
            if post_id:
                posts.append((target, post_id))
            else:
                log.warning('send to %s did not go out', target)
        return posts

    async def _deliver(self, post: SitePost) -> list[tuple[int, int]] | None:
        """Send a poll or a post; None when its text is unreadable."""
        if post.poll is not None:
            return await self._deliver_poll(post.poll)
        try:
            message = siteposts.message_of(post.markup)
        except ValueError as exc:
            log.warning(
                'poster: %s %r: %s; not posting', post.key, post.title, exc
            )
            return None
        return await self._deliver_post(message, post)

    async def _deliver_poll(self, poll: SitePoll) -> list[tuple[int, int]]:
        """Send the poll to every target; return (target, id) delivered."""
        posts: list[tuple[int, int]] = []
        for target in self.deps.targets():
            post_id = await self.deps.account.send_poll(
                target, poll.question, poll.options
            )
            if post_id:
                posts.append((target, post_id))
            else:
                log.warning('poll to %s did not go out', target)
        return posts

    async def send_post(
        self, target: int, text: userchat.Text, post: SitePost
    ) -> int:
        """Send one post as its draft's media, cover or text; 0 if none landed.

        The draft's media is sent first when the post names one (the whole
        album when the draft is part of one, the named frame alone when
        the post says ``draft_single``, the named frames as one album when
        it lists ``draft_more``); a draft
        that cannot be sent falls back to the cover, then to text, so an
        approved post is never lost over its picture. A post with no words
        is its picture alone: it has no text to fall back to, so it did not
        go out. A ``text`` that carries ``schedule`` queues the post in
        Telegram for that hour.
        """
        post_id = await self._send_media(target, text, post)
        if post_id:
            return post_id
        if not text.body:
            log.warning('%s has no words to post without media', post.key)
            return 0
        return await self.deps.account.send(target, text)

    async def _send_media(
        self, target: int, text: userchat.Text, post: SitePost
    ) -> int:
        """Send the post as its draft's media, else its cover; 0 if neither."""
        if post.draft_msg:
            post_id = await self.deps.account.send_draft(
                target,
                (siteposts.DRAFT_CHAT, post.draft_msg),
                text,
                single=post.draft_single,
                more=post.draft_more,
            )
            if post_id:
                return post_id
            log.warning(
                'draft %d send failed; trying the cover', post.draft_msg
            )
        if not post.cover:
            return 0
        post_id = await self.deps.account.send_photo(target, post.cover, text)
        if not post_id:
            log.warning('cover send failed; posting as text')
        return post_id

    def _save(self) -> None:
        """Persist the posted log (insertion order: it is capped in front)."""
        self.deps.store.set_rows(
            'posted', [posted_row(p) for p in self.posted]
        )

    def restore(self) -> None:
        """Reload the posted log (call once at startup).

        Reads strictly: a read error propagates instead of coming back as
        "nothing was ever posted".
        """
        rows = self.deps.store.rows_of('posted')
        self.posted = [posted_from_row(r) for r in rows]
        log.info(
            'restored %d posted; mode=%s', len(self.posted), self.deps.mode
        )


def _mark(post: SitePost) -> str:
    """Return the dedup mark of one feed post."""
    return f'{DONE_MARKS}{post.key}:'
