# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Group a Short's per-platform links and post the collected message.

A collaborator, not a mixin. It owns the in-flight groups, the posted log
and the reject set -- the state /status reads off it -- and reaches
everything else through ``AggregatorDeps``. It has exactly one edge to the
reaction side: ``on_posted``, called once per delivered post.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from typing import TYPE_CHECKING
from typing import Any
from typing import Protocol

from minion_core.adapters import userchat
from minions.userbot.core import review
from minions.userbot.core.humanize import PhraseBag
from minions.userbot.core.matching import action_ok
from minions.userbot.core.matching import duration_seconds
from minions.userbot.core.matching import extract_fields
from minions.userbot.core.matching import is_recent_repost
from minions.userbot.core.matching import norm
from minions.userbot.core.matching import parse_item
from minions.userbot.core.matching import similar
from minions.userbot.core.models import Draft
from minions.userbot.core.models import Group
from minions.userbot.core.models import Item
from minions.userbot.core.models import Posted
from minions.userbot.core.poststate import draft_from_record
from minions.userbot.core.poststate import draft_from_row
from minions.userbot.core.poststate import draft_row
from minions.userbot.core.poststate import pending_from_row
from minions.userbot.core.poststate import pending_row
from minions.userbot.core.poststate import posted_from_row
from minions.userbot.core.poststate import posted_row
from minions.userbot.core.render import compose
from minions.userbot.core.render import youtube_thumb
from minions.userbot.core.review import ReviewParams
from minions.userbot.core.runtime import cancel
from minions.userbot.engines.premium_emoji import PremiumMessage

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable
    from pathlib import Path

    from minions.userbot.core import state
    from minions.userbot.core.humanize import Variety
    from minions.userbot.core.models import Config
    from minions.userbot.core.models import Consts

log = logging.getLogger('userbot')

# Posted videos kept in the readable log; doubles as the restart-dedup window.
POSTED_CAP = 300
# Rejected titles kept, newest last. The memory only has to outlive a group's
# collection window (timeout_sec, three hours), because all it does is silence
# the OTHER platforms' messages about a video already judged too long -- some
# of which arrive without a duration of their own. Unbounded, it was the one
# part of this state that grew for as long as the bot ran; 300 is the same
# ceiling the posted log uses and is orders of magnitude more than the job.
REJECTED_CAP = 300
# Dedup-mark prefix of the announce phrases already used this round (the
# PhraseBag memory): one mark per used phrase, at most the pool's size.
ANNOUNCE_MARKS = 'announce:'


# PR #110 kept drafts here, next to the poster's state; read once at start.
LEGACY_DRAFTS_FILE = 'drafts.json'


class Reviewer(Protocol):
    """Where drafts wait for the approver: the team board (glue/board)."""

    async def post_draft(self, text: str, ref: str) -> int:
        """Post a draft note; its id, 0 when it did not go."""

    async def reply(self, note_id: int, text: str) -> None:
        """Answer in a draft's thread."""

    async def thread(self, note_id: int) -> dict[str, Any] | None:
        """Return the draft's thread; {} when gone, None when unreadable."""


@dataclass(frozen=True)
class AggregatorDeps:
    """Everything the poster may reach; nothing else is in scope."""

    account: userchat.Account
    config: Config
    consts: Consts
    store: state.StateStore
    targets: Callable[[], tuple[int, ...]]  # the profile's post destinations
    on_posted: Callable[[int, int], Awaitable[None]]  # hand a post onward
    field_keys: tuple[str, ...]  # incoming JSON field names to read
    variety: Variety  # non-repeating picker for the post decoration
    mode: str = 'live'  # for the restore log only
    # drafts.json of PR #110, read once into the table, then set aside.
    legacy_drafts: Path | None = None
    # The board the drafts wait on (approval on), and its knobs.
    reviewer: Reviewer | None = None
    board: ReviewParams = field(default_factory=ReviewParams)


@dataclass
class LinkAggregator:
    """Collect a video's platform links, then post them as one message."""

    deps: AggregatorDeps
    groups: list[Group] = field(default_factory=list)
    posted: list[Posted] = field(default_factory=list)
    # Normalized titles of videos dropped as too long, oldest first, capped.
    rejected: list[str] = field(default_factory=list)
    # source ids already posted or drafted (the backfill dedup)
    processed_ids: set[int] = field(default_factory=set)
    # Posts waiting for the approver's answer, by their board note id.
    drafts: dict[int, Draft] = field(default_factory=dict)
    # Draft notes a newer draft of the same video replaced, still to be
    # told so in their thread (this run only).
    stale: set[int] = field(default_factory=set)
    # When the board is read next (epoch); 0 = at the first poll.
    next_poll: float = 0.0
    # Videos (their first-note ref) re-posted on the board this run: one
    # redraft each, so a note the poster cannot recognise as its own does
    # not post a new note -- waking the approver -- on every poll.
    redrafted: set[str] = field(default_factory=set)

    def cancel(self) -> None:
        """Cancel every in-flight group timeout (before a mode switch)."""
        for group in self.groups:
            cancel(group.task)

    async def on_message(self, msg: userchat.Msg) -> None:
        """Route one incoming message into its video group."""
        log.info(
            'received msg %s: %.120s', msg.id, msg.text.replace('\n', ' ')
        )
        if msg.id in self.processed_ids:
            log.info('msg %s: already posted, skipping', msg.id)
            return
        item = self._accept(msg)
        if item is None:
            return
        group = self._group_for(item)
        if group is None:
            return
        group.items[item.key] = item
        group.msg_ids.add(item.msg_id)
        missing = [
            p for p in self.deps.config.platforms if p not in group.items
        ]
        log.info(
            'caught msg %s (%s) from %s for %r -- have %d/%d, waiting for: %s',
            item.msg_id,
            item.platform,
            item.username or '-',
            group.title,
            len(group.items),
            len(self.deps.config.platforms),
            ', '.join(missing) or 'nothing, complete',
        )
        self._save()
        if not missing:
            await self._flush(group)

    def _announce(self) -> str:
        """Draw the post's announce phrase; none repeats within a round."""
        bag = PhraseBag(self.deps.store, ANNOUNCE_MARKS)
        return bag.draw(self.deps.consts.announce)

    def _accept(self, msg: userchat.Msg) -> Item | None:
        """Parse a message into a Short's item, or None to ignore it."""
        msg_id = msg.id
        text = msg.text
        data = extract_fields(text, self.deps.field_keys)
        if not data:
            log.info('msg %s: no recognizable fields, ignoring', msg_id)
            return None
        if not action_ok(data, self.deps.consts):
            log.info(
                'msg %s: action is not %r, skipping',
                msg_id,
                self.deps.consts.action_value,
            )
            return None
        item = parse_item(data, msg_id, self.deps.consts.fields)
        if item is None or norm(item.title) in self.rejected:
            log.info('msg %s: no platform/caption or already rejected', msg_id)
            return None
        return self._short_or_reject(item, msg_id)

    def _short_or_reject(self, item: Item, msg_id: int) -> Item | None:
        """Return the item if it is a Short, else reject the video and log.

        An empty/absent duration means unknown -- treated as a Short (kept).
        """
        seconds = duration_seconds(item.duration)
        if seconds >= self.deps.config.max_duration:
            log.info(
                'msg %s: %s is %ss (>= %ss) -- not a Short, dropping %r',
                msg_id,
                item.platform,
                seconds,
                self.deps.config.max_duration,
                item.title,
            )
            self._reject(item.title, item.username)
            return None
        return item

    def drop_pending(self) -> list[str]:
        """Empty the queue of videos still collecting links; return which.

        Every waiting group holds an ARMED timer that posts what it has when
        the timeout runs out, so forgetting the list is not enough: a queue
        that looks empty and still publishes would be worse than no command
        at all. The timers go with it, and the registers are saved, so a
        restart does not restore what was just dropped.

        Only the in-flight queue. The dedup set is rebuilt from what was
        POSTED, so a video dropped here was never in it and nothing is
        blacklisted -- which is why the source message has to go too, or the
        startup backfill collects it again.
        """
        titles = [group.title for group in self.groups]
        for group in self.groups:
            cancel(group.task)
        self.groups.clear()
        self._save()
        return titles

    def _reject(self, title: str, username: str) -> None:
        """Remember a non-Short video and drop any group open for it.

        Newest last, capped: a title that rolled off is simply judged again
        from the message's own duration if it ever comes back. The rejected
        set stays global (a long video is not a Short for anyone); only the
        open group dropped is this sender's (``username``).
        """
        key = norm(title)
        if key not in self.rejected:
            self.rejected.append(key)
            del self.rejected[:-REJECTED_CAP]
        group = self._match(title, username)
        if group is not None and group in self.groups:
            self.groups.remove(group)
            if group.task is not None:
                group.task.cancel()
        self._save()

    def _match(self, title: str, username: str) -> Group | None:
        """Return THIS sender's group with a similar-enough title, or None.

        Scoped by ``username``: two submitters' similarly-titled but different
        videos never collapse into one group. An empty username is its own
        bucket -- the old single-sender behaviour.
        """
        norm_title = norm(title)
        for group in self.groups:
            if group.username == username and (
                similar(norm_title, norm(group.title))
                >= self.deps.config.threshold
            ):
                return group
        return None

    def _group_for(self, item: Item) -> Group | None:
        """Return the group this item joins, or None to skip it (dup).

        Joins an in-flight group whose title matches; otherwise starts a new
        one -- unless this video was already posted inside the re-post window,
        in which case it is skipped so the same video is not posted twice.
        """
        group = self._match(item.title, item.username)
        if group is not None:
            return group
        draft = self._draft_for(item.title, item.username)
        if draft is not None:
            return self._reopen(draft, item)
        if self._recently_posted(item.title):
            log.info(
                'msg %s: %r already posted recently, not re-posting',
                item.msg_id,
                item.title,
            )
            return None
        return self._start(item)

    def _draft_for(self, title: str, username: str) -> Draft | None:
        """Return THIS sender's draft with a similar-enough title, or None."""
        norm_title = norm(title)
        for draft in self.drafts.values():
            if draft.group.username == username and (
                similar(norm_title, norm(draft.group.title))
                >= self.deps.config.threshold
            ):
                return draft
        return None

    def _reopen(self, draft: Draft, item: Item) -> Group | None:
        """Take a draft back into the queue for a network that came late.

        The approver has not answered yet, so the post is not out and can
        still be whole: the old draft stops counting and the group, past its
        timeout, flushes again at once -- into a new draft. A platform the
        draft already has (a re-delivery) changes nothing.
        """
        if item.key in draft.group.items:
            log.info(
                'msg %s: %r is already in draft %s, skipping',
                item.msg_id,
                item.title,
                draft.draft_id,
            )
            return None
        del self.drafts[draft.draft_id]
        self.stale.add(draft.draft_id)
        group = draft.group
        self.groups.append(group)
        self._arm(group)  # the timeout is spent: it flushes right away
        log.info(
            'draft %s for %r reopened for %s',
            draft.draft_id,
            group.title,
            item.platform,
        )
        return group

    def _recently_posted(self, title: str) -> bool:
        """Whether this video was already posted inside the re-post window.

        The per-message-id guard cannot catch a video the source re-delivers
        under NEW ids (an upstream re-emit, common once the chat's auto-delete
        clears the old messages); this title guard does. It fires on a match
        in EITHER window: within ``repost_guard`` seconds, or among the last
        ``repost_guard_count`` posted videos. Only consulted when no in-flight
        group matches, so platforms of a video still being collected are never
        blocked.
        """
        return is_recent_repost(
            self.posted,
            title,
            time.time(),
            threshold=self.deps.config.threshold,
            window=self.deps.config.repost_guard,
            count=self.deps.config.repost_guard_count,
        )

    def _start(self, item: Item) -> Group:
        """Create a group for a new video and arm its flush timeout."""
        group = Group(title=item.title, username=item.username)
        self.groups.append(group)
        self._arm(group)
        return group

    def _arm(self, group: Group) -> None:
        """Schedule the group's timeout flush."""
        group.task = asyncio.create_task(self._expire(group))

    async def _expire(self, group: Group) -> None:
        """Flush a group once its timeout (from creation) elapses."""
        remaining = self.deps.config.timeout - (time.time() - group.created_at)
        if remaining > 0:
            await asyncio.sleep(remaining)
        log.info('timeout for %r -- posting what arrived', group.title)
        await self._flush(group)

    async def _flush(self, group: Group) -> None:
        """Post the collected links once, mark the sources, then forget it.

        Ordering is deliberate and durable: we RECORD the post and SAVE state
        the instant the message is delivered, BEFORE the ancillary react/watch
        steps. Those steps do slow, flood-prone Telegram calls; if one of them
        raises or the process is restarted mid-way (common), the message is
        already out. Recording after them -- the old order -- left the post
        unrecorded and the pending group still on disk, so the next restart
        re-flushed it and re-posted the same video again and again. If nothing
        is delivered (flood wait, network), the group is re-queued for a later
        retry instead of being dropped.
        """
        if group not in self.groups:
            return
        self.groups.remove(group)
        # Only when we are not it. On the timeout path this method IS the
        # task -- _expire called it -- and a task cancelling itself raises
        # CancelledError at its next await, which is the send below. The post
        # never went out, the "did not go out, re-queue" branch was never
        # reached, and _save() never ran: the row stayed in `pending`, a
        # restart re-armed it, and the video timed out into the same death
        # forever. From on_message it is a different task and the cancel is
        # exactly right -- the timeout is no longer needed.
        if group.task is not None and group.task is not asyncio.current_task():
            group.task.cancel()
        log.info(
            'posting %r from %s with %d platform(s): %s',
            group.title,
            group.username or '-',
            len(group.items),
            ', '.join(sorted(group.items)),
        )
        message = compose(
            group,
            self.deps.config.platforms,
            self.deps.consts,
            self.deps.variety,
            announce=self._announce(),
        )
        if self.deps.config.approval:
            await self._propose(group, message, youtube_thumb(group))
        else:
            await self._post_now(group, message, youtube_thumb(group))

    async def _post_now(
        self, group: Group, message: PremiumMessage, thumb: str
    ) -> None:
        """Publish at once; record before react/watch (see ``_flush``)."""
        posts = await self._deliver_post(message, thumb)
        if not posts:
            log.warning('post for %r did not go out; re-queueing', group.title)
            self._requeue(group)
            return
        self._record_posted(group)  # commit BEFORE react/watch (see docstring)
        log.info('posted %r', group.title)
        self._save()
        for target, post_id in posts:
            await self.deps.on_posted(target, post_id)

    def _requeue(self, group: Group) -> None:
        """Put a group that did not go out back, on a fresh timeout."""
        group.created_at = time.time()  # a fresh timeout, not a tight loop
        self.groups.append(group)
        self._arm(group)
        self._save()

    async def _propose(
        self, group: Group, message: PremiumMessage, thumb: str
    ) -> None:
        """Put the finished post on the board for the approver.

        The draft is the post itself -- same text, emoji, links and cover
        -- kept as shown, and posted as a note into the review thread.
        Its source messages join the dedup set now, so a restart's
        backfill does not collect the video again while it waits. No
        board (no token yet, or down): the group waits for a later try.
        """
        draft = Draft(0, group, message.text, tuple(message.spans), thumb)
        draft_id = await self._post_draft(draft)
        if not draft_id:
            log.warning(
                'draft for %r is not on the board; re-queueing', group.title
            )
            self._requeue(group)
            return
        self.drafts[draft_id] = replace(draft, draft_id=draft_id)
        self._rebuild_ids()
        self._save()
        log.info(
            'draft %s for %r -- waiting for %s',
            draft_id,
            group.title,
            self.deps.board.approver,
        )

    async def _post_draft(self, draft: Draft) -> int:
        """Post one draft's note; its id, 0 when no way or it failed."""
        reviewer = self.deps.reviewer
        if reviewer is None or not self.deps.board.ready:
            log.warning('review: no board (SITE_BOARD_TOKEN, review.*)')
            return 0
        board = self.deps.board
        text = review.note_text(draft, self.deps.consts.approval, board.thread)
        return await reviewer.post_draft(text, review.ref_of(draft))

    async def poll(self, now: float) -> None:
        """Read each draft's thread when due and act on the approver's word.

        Only the approver's reply in the draft's OWN thread counts (see
        ``core/review``). A note that is gone or not the poster's own -- a
        draft id from the old chat flow among them -- is drafted anew,
        and the answers under the old one count for nothing. A board that
        does not answer ends the poll: one timeout per tick, not one per
        draft.
        """
        reviewer = self.deps.reviewer
        if reviewer is None or now < self.next_poll:
            return
        self.next_poll = now + self.deps.board.poll_sec
        for note_id in sorted(self.stale):
            await reviewer.reply(note_id, self.deps.consts.approval.stale)
        self.stale.clear()
        for draft in list(self.drafts.values()):
            thread = await reviewer.thread(draft.draft_id)
            if thread is None:
                break  # the board is down: next tick
            await self._judge(draft, thread)

    async def _judge(self, draft: Draft, thread: dict[str, Any]) -> None:
        """Publish, decline or redraft one draft by its thread."""
        board = self.deps.board
        judge = review.Judge(
            board.approver, board.poster, self.deps.consts.approval
        )
        found = review.verdict(thread, judge)
        if found == review.YES:
            await self._publish(draft)
        elif found == review.NO:
            await self._decline(draft)
        elif found == review.REDRAFT:
            await self._redraft(draft)

    async def _redraft(self, draft: Draft) -> None:
        """Show the same post in a fresh note; the old id stops counting.

        Once per video per run: a second redraft would mean the poster
        does not recognise its own notes (a wrong ``review.poster``), and
        posting again on every poll would flood the approver.
        """
        video = review.ref_of(replace(draft, draft_id=0))
        if video in self.redrafted:
            log.warning(
                'draft %s for %r: note still not ours after a redraft; '
                'check review.poster',
                draft.draft_id,
                draft.group.title,
            )
            return
        draft_id = await self._post_draft(draft)
        if not draft_id or draft_id == draft.draft_id:
            return  # no board now, or the board gave the same note back
        self.redrafted.add(video)
        del self.drafts[draft.draft_id]
        self.drafts[draft_id] = replace(draft, draft_id=draft_id)
        self._rebuild_ids()
        self._save()
        log.info('draft %s re-posted as %s', draft.draft_id, draft_id)

    async def _publish(self, draft: Draft) -> None:
        """Post the draft exactly as it was shown, once.

        It leaves the waiting list -- in memory and on disk -- BEFORE the
        send, so a second poll while the first one is still sending finds
        nothing to post, and a kill mid-send cannot leave a draft that the
        old yes publishes again. After such a kill the video comes back
        through backfill as a NEW draft, for the approver to judge.
        Nothing delivered puts it back: the next poll tries again.
        """
        del self.drafts[draft.draft_id]
        self._save()
        self.deps.store.flush()  # on disk even when a Drive backup coalesces
        message = PremiumMessage(draft.text, draft.spans)
        posts = await self._deliver_post(message, draft.thumb)
        words = self.deps.consts.approval
        if not posts:
            log.warning('approved %r did not go out', draft.group.title)
            self.drafts[draft.draft_id] = draft
            self._save()
            await self._tell(draft.draft_id, words.failed)
            return
        self._record_posted(draft.group)
        self._save()
        log.info('posted %r on approval', draft.group.title)
        await self._tell(
            draft.draft_id,
            words.posted.replace('{title}', draft.group.title).replace(
                '{posts}', ', '.join(str(p) for _, p in posts)
            ),
        )
        for target, post_id in posts:
            await self.deps.on_posted(target, post_id)

    async def _decline(self, draft: Draft) -> None:
        """Drop the draft and reject the video: it is not collected again."""
        del self.drafts[draft.draft_id]
        self._reject(draft.group.title, draft.group.username)  # saves
        self._rebuild_ids()
        log.info('draft %s for %r declined', draft.draft_id, draft.group.title)
        await self._tell(
            draft.draft_id,
            self.deps.consts.approval.declined.replace(
                '{title}', draft.group.title
            ),
        )

    async def _tell(self, note_id: int, text: str) -> None:
        """Say what came of a draft in its thread; best effort."""
        if self.deps.reviewer is not None:
            await self.deps.reviewer.reply(note_id, text)

    def _rebuild_ids(self) -> None:
        """Rebuild the dedup set from the posted log and the open drafts."""
        self.processed_ids = {i for p in self.posted for i in p.msg_ids} | {
            i for d in self.drafts.values() for i in d.group.msg_ids
        }

    def _record_posted(self, group: Group) -> None:
        """Append a readable posted record; rebuild the dedup id set."""
        links = {
            key: item.url for key, item in group.items.items() if item.url
        }
        self.posted.append(
            Posted(
                title=group.title,
                at=time.time(),
                links=links,
                msg_ids=sorted(group.msg_ids),
            )
        )
        del self.posted[:-POSTED_CAP]  # keep only the most recent POSTED_CAP
        self._rebuild_ids()

    async def backfill(self) -> None:
        """Scan recent source history for messages not yet processed."""
        limit = self.deps.config.backfill
        if limit <= 0:
            return
        log.info(
            'backfill: scanning last %d messages of %s ...',
            limit,
            self.deps.config.source,
        )
        history = await self.deps.account.history(
            self.deps.config.source, userchat.Slice(limit=limit)
        )
        for message in reversed(history):  # oldest first
            await self.on_message(message)
        log.info('backfill: done (%d messages scanned)', len(history))

    async def _deliver_post(
        self, message: PremiumMessage, thumb: str
    ) -> list[tuple[int, int]]:
        """Send the post to every target; return (target, post_id) delivered.

        Only the SEND is here -- the caller records state from the returned
        list, then does the react/watch steps. A send that raises (flood wait,
        network) is logged and skipped so one bad target neither aborts the
        others nor blocks recording the ones that did go out. An empty result
        means nothing was delivered and the caller should re-queue.
        """
        posts: list[tuple[int, int]] = []
        for target in self.deps.targets():
            post_id = await self._send_post(target, message, thumb)
            if post_id:
                posts.append((target, post_id))
            else:
                log.warning('send to %s did not go out', target)
        return posts

    async def _send_post(
        self, target: int, message: PremiumMessage, thumb: str
    ) -> int:
        """Send one post as a photo (thumb) or text; 0 if neither landed."""
        text = userchat.Text(message.text, message.spans)
        if thumb:
            post_id = await self.deps.account.send_photo(target, thumb, text)
            if post_id:
                return post_id
            log.warning('thumbnail send failed; posting as text')
        return await self.deps.account.send(target, text)

    def _save(self) -> None:
        """Persist the four registers, each to its own table, in one commit.

        One commit, because a video moves between them: a kill between a
        ``posted`` write and a ``drafts`` write would leave a published post
        still waiting as a draft, and a second yes would publish it again.

        Insertion order, NOT sorted: each register is capped from the front,
        so the order is what makes "newest" mean anything after a restart --
        and ``id`` preserves it, which is why the reader asks for it.

        The poster's state block is now empty of collections entirely, so a
        rejected title no longer costs a rewrite of three hundred published
        posts sitting in the same JSON object.
        """
        self.deps.store.set_registers(
            {
                'posted': [posted_row(p) for p in self.posted],
                'pending': [pending_row(g) for g in self.groups],
                'rejected': [(t,) for t in self.rejected],
                'drafts': [draft_row(d) for d in self.drafts.values()],
            }
        )

    def restore(self) -> None:
        """Reload saved state and re-arm timers (call once at startup).

        Reads strictly, NOT via ``read``: a block that came back empty
        because it could not be parsed would read as "nothing was ever
        posted", disarm the re-post guard and re-post the backlog. A read
        error propagates instead.
        """
        store = self.deps.store
        self.rejected = [str(r['title']) for r in store.rows_of('rejected')]
        del self.rejected[:-REJECTED_CAP]
        self._restore_posted()
        self._restore_drafts()
        self._restore_pending()
        self._import_legacy_drafts()
        log.info(
            'restored %d pending, %d drafts, %d posted (%d dedup ids); '
            'mode=%s',
            len(self.groups),
            len(self.drafts),
            len(self.posted),
            len(self.processed_ids),
            self.deps.mode,
        )

    def _restore_posted(self) -> None:
        """Load the posted log and rebuild the dedup id set from it."""
        store = self.deps.store
        self.posted = [posted_from_row(r) for r in store.rows_of('posted')]
        self._rebuild_ids()

    def _restore_drafts(self) -> None:
        """Load the drafts still waiting for an answer; their ids dedup."""
        for row in self.deps.store.rows_of('drafts'):
            draft = draft_from_row(row)
            self.drafts[draft.draft_id] = draft
        self._rebuild_ids()

    def _import_legacy_drafts(self) -> None:
        """Carry the drafts PR #110 kept in ``drafts.json`` into the table.

        Their videos are already in the dedup set, so backfill would never
        draft them again: dropped here, they would be lost without a word.
        Runs after the whole restore, because ``_save`` rewrites all four
        registers. Saved and flushed BEFORE the file is renamed: a kill in
        between reads the file again next start, and the draft ids already in
        the table are skipped, so nothing doubles. A draft whose messages are
        already in the posted log went out before the switch and is skipped
        too. The file is renamed to ``.imported``, never deleted. A broken
        file is an error, as it was in #110: read as "no drafts", the drafts
        would be lost all the same.
        """
        path = self.deps.legacy_drafts
        if path is None or not path.exists():
            return
        raw = json.loads(path.read_text(encoding='utf-8'))
        records = raw if isinstance(raw, list) else []
        if not records:
            return
        added = self._adopt_legacy(records)
        if added:
            self._save()
            self.deps.store.flush()
            self._rebuild_ids()
        path.rename(path.with_name(path.name + '.imported'))
        log.info(
            'imported %d of %d drafts from %s', added, len(records), path.name
        )

    def _adopt_legacy(self, records: list[object]) -> int:
        """Take the old drafts not in the table nor posted; return how many."""
        posted_ids = {i for p in self.posted for i in p.msg_ids}
        added = 0
        for record in records:
            draft = (
                draft_from_record(record) if isinstance(record, dict) else None
            )
            if draft is None or draft.draft_id in self.drafts:
                continue
            if draft.group.msg_ids & posted_ids:
                continue
            self.drafts[draft.draft_id] = draft
            added += 1
        return added

    def _restore_pending(self) -> None:
        """Load the groups still collecting platforms, and re-arm each."""
        for row in self.deps.store.rows_of('pending'):
            group = pending_from_row(row)
            self.groups.append(group)
            self._arm(group)
