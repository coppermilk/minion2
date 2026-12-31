# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Telegram boundary: a real USER account over MTProto (telethon).

Sole importer of ``telethon`` (REQ-ARC-002). Everything above this file
deals in the value types below -- ``Msg``, ``Peer``, ``Story`` -- instead of
duck-typing Telethon objects with ``getattr``, where a mistyped field name
silently yields ``None`` and the bot quietly misbehaves.

Two things follow from being the only door:

* **Pacing cannot be bypassed.** Every method waits on one ``Gate`` first,
  so the account has a single, enforceable request rate rather than four
  per-feature throttles and open season everywhere else.
* **The failure mode lives here.** A method returns ``None`` / ``[]`` /
  ``False`` when Telegram is unreachable and says so in the log. Callers
  keep only the failures that are POLICY -- "the operator already replied
  by hand", "the post did not go out, re-queue it" -- which belong in
  sight, not buried in a transport wrapper.

The vendor is imported inside the functions that use it: ``telethon`` is
the optional ``tg`` extra, and this module must import without it so the
rest of the tree (and the test suite) does not depend on it.

**Porting to another platform.** The behaviour above this file is already
platform-free: ``core/attachment``, ``core/relationship``, ``core/humanize``,
``core/state`` and ``engines/reactions`` mention Telegram nowhere in their
code. They answer "engage this person now, with this glyph, as a like or as
the stronger act", which is a statement about a relationship, not about a
protocol. A second platform reuses them untouched, gets its own rows in the
store for free (the peer table is keyed by engine name), and needs two
things of its own: a module like this one, and the glue that knows WHERE a
comment lives -- a discussion thread here, media comments elsewhere. No
Protocol is declared yet, on purpose (Power of 10, rule 9: the port ships
the day the second provider does); the surface below is kept neutral so
that day is an extraction, not a rewrite.
"""

from __future__ import annotations

import copy
import io
import json
import logging
import time
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING
from typing import Any

from minion_core.pace import Gate
from minion_core.pace import Lane
from minion_core.pace import Pace
from minion_core.richtext import BLOCKQUOTE
from minion_core.richtext import BOLD
from minion_core.richtext import EMOJI
from minion_core.richtext import ITALIC
from minion_core.richtext import LINK
from minion_core.richtext import UNDERLINE
from minion_core.richtext import Span

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable
    from collections.abc import Sequence
    from pathlib import Path

    from telethon import TelegramClient


_LOG = logging.getLogger('userchat')

READ = 'read'
THREAD = 'thread'
WRITE = 'write'
REACT = 'react'
STORY = 'story'
DM = 'dm'
PROBE = 'probe'
"""The request kinds the gate paces separately."""

ALBUM_MAX = 10
"""Telegram's most frames in one album."""

SLOW_CALL_SEC = 5.0
"""A call slower than this is read as a flood Telethon absorbed for us.

Telethon sleeps off a FloodWait under its ``flood_sleep_threshold`` and
returns normally, so the adapter never sees the error for the common case.
It does see the latency: an MTProto round trip is well under a second, so
seconds of it means something upstream throttled us, and the gate should
widen even though nothing raised.
"""

DEFAULT_FLOOD_SLEEP = 3600.0
"""Sleep off a FloodWait up to this long rather than raising.

The single most account-friendly behaviour under sustained automation: on a
FloodWait the client waits it out and retries instead of erroring. A flood
is per request and each engine is its own task, so one sleeping call never
blocks the others or the liveness probe.
"""


@dataclass(frozen=True)
class Peer:
    """A chat or user, reduced to what this project ever reads off one."""

    id: int
    username: str = ''
    first_name: str = ''
    last_name: str = ''
    phone: str = ''
    title: str = ''


@dataclass(frozen=True)
class Tally:
    """One reaction's count under a post.

    ``emoji`` is the glyph of a standard reaction; a custom (premium) one
    has none and carries its ``custom`` document id instead; ``paid`` is the
    star reaction, which has neither.
    """

    count: int
    emoji: str = ''
    custom: str = ''
    paid: bool = False


@dataclass(frozen=True)
class Msg:
    """One message, reduced to what this project ever reads off one.

    ``root`` is the post a comment hangs under, and the reason the field
    exists: a comment on a channel post is a reply in the discussion group,
    where a NESTED comment carries ``reply_to_top_id`` but a FIRST-LEVEL
    one carries only ``reply_to_msg_id`` -- the same root, under another
    name. Reading just the first would leave every top-level comment
    rooted at 0, which is to say invisible to the engine that answers
    them. ``reply_to`` is the message it answers directly; ``root`` is 0
    when the message is not a reply at all.

    ``comments`` is how many comments a channel post has in the
    discussion group, and None when the post takes none (no linked group,
    or comments off) -- so "nobody wrote" and "nobody could" stay apart.
    """

    id: int
    chat_id: int = 0
    text: str = ''
    out: bool = False
    sender_id: int = 0
    reply_to: int = 0
    root: int = 0
    date: datetime | None = None
    mine_reacted: bool = False
    spans: tuple[Span, ...] = ()
    comments: int | None = None
    # A photo or file is attached; ``grouped_id`` is the album's number
    # (0 = the message is not part of one).
    media: bool = False
    grouped_id: int = 0
    # What the message says besides text, for the site's draft reader: the
    # quoted part of the message it answers, the kind of its attachment and
    # the facts of the file (see ``_media_facts``), and ``raw`` -- the
    # compact element of the message without files. ``raw`` stays out of
    # comparison and repr: it is evidence, not identity.
    quote: str = ''
    kind: str = ''
    duration: int = 0
    mime: str = ''
    file_name: str = ''
    size: int = 0
    raw: dict[str, object] = field(
        default_factory=dict, compare=False, repr=False
    )
    # Channel-post numbers: None when Telegram does not report them.
    views: int | None = None
    forwards: int | None = None
    tallies: tuple[Tally, ...] = ()


@dataclass(frozen=True)
class Heard:
    """What Telegram heard in a voice note or a circle.

    ``pending`` means Telegram is still listening: ``text`` is what it has
    so far and may grow.
    """

    text: str = ''
    pending: bool = False


@dataclass(frozen=True)
class Story:
    """One active story of a peer."""

    id: int
    date: float = 0.0


@dataclass(frozen=True)
class PeerStories:
    """One peer's active stories, as the feed reports them."""

    peer_id: int
    stories: tuple[Story, ...] = ()


@dataclass(frozen=True)
class MemberEvent:
    """One join/leave from a channel's admin log."""

    id: int
    user_id: int
    joined: bool = False
    left: bool = False


@dataclass(frozen=True)
class Slice:
    """Which slice of a chat's history to read.

    ``mine`` restricts to our own messages (finding our posts in a channel);
    ``under`` reads a discussion thread; ``ids`` fetches exact messages;
    ``before`` starts at messages older than that moment and ``older_than``
    at messages with a lower id (paging back through a long history).
    """

    limit: int = 1
    under: int = 0
    ids: int = 0
    mine: bool = False
    before: datetime | None = None
    older_than: int = 0


@dataclass(frozen=True)
class Text:
    """A message to send, with however it wants to be formatted.

    ``spans`` carries premium-emoji formatting built upstream; ``html``
    is the alternative for templates that ship markup. ``thread`` makes the
    reply land inside a discussion thread rather than flat.
    """

    body: str
    spans: Sequence[Span] = ()
    reply_to: int = 0
    thread: int = 0
    html: bool = False
    preview: bool = False
    # Queue the message in Telegram for this hour instead of sending it now.
    schedule: datetime | None = None


def _media_sign(media: object) -> str:
    """Return a stable mark of a message's picture or file; '' for none."""
    if media is None:
        return ''
    inner = getattr(media, 'photo', None) or getattr(media, 'document', None)
    return f'{type(media).__name__}:{getattr(inner, "id", "")}'


@dataclass(frozen=True)
class Queued:
    """One message of a chat's scheduled queue."""

    msg_id: int
    at: float  # the hour it goes out (epoch)
    text: str
    grouped_id: int = 0  # an album's number; 0 = a single message
    media: str = ''  # what the message carries (kind and id); '' = text only


@dataclass(frozen=True)
class LinkSpan:
    """One link entity of a post: which entity, what kind, where it points.

    ``kind`` is ``'text'`` for an address hidden behind words (text_url)
    and ``'url'`` for an address that IS the text; ``index`` is the
    entity's place in ``Linked.spans``. Offsets are UTF-16 units.
    """

    index: int
    kind: str
    offset: int
    length: int
    url: str


@dataclass(frozen=True)
class Linked:
    """A post read for its links: text, every entity's span, the links.

    ``spans`` covers EVERY entity -- bold, custom emoji, links alike -- so
    an edit can hand all of them back shifted and lose none. ``raw`` is the
    vendor's own entity list, kept opaque so an edit copies each entity
    rather than rebuilding it from a smaller vocabulary.
    """

    id: int
    text: str
    date: float
    spans: tuple[tuple[int, int], ...]
    links: tuple[LinkSpan, ...]
    preview: bool = False
    raw: tuple[object, ...] = field(default=(), compare=False, repr=False)
    kinds: tuple[str, ...] = ()
    """Parallel to ``spans``: ``emoji``, ``text``, ``url`` or ``other``."""
    media: bool = False
    """Whether the post carries media (a photo, a video) beyond a preview."""
    refs: tuple[str, ...] = ()
    """Parallel to ``spans``: a custom emoji's document id, else ''."""


@dataclass(frozen=True)
class Relinked:
    """What an edit should look like: new text, spans, and link addresses.

    ``spans`` is parallel to ``Linked.spans``; ``urls`` maps an entity index
    to its new address (hidden links only change there). ``emoji`` are
    premium emoji the edit adds: ``(offset, length, document id)`` in
    UTF-16 units of ``text``. ``clones`` are new entities copied from one
    of the post's: ``(source index, offset, length, address)``, the address
    '' keeping the source's -- how a new link cell gets the very formatting
    of its neighbours.
    """

    text: str
    spans: tuple[tuple[int, int], ...]
    urls: dict[int, str] = field(default_factory=dict)
    emoji: tuple[tuple[int, int, str], ...] = ()
    clones: tuple[tuple[int, int, int, str], ...] = ()
    links: tuple[tuple[int, int, str], ...] = ()
    """Links the edit puts on words: ``(offset, length, address)``, UTF-16
    units of ``text``; each becomes a text-url entity."""
    drop: frozenset[int] = frozenset()
    """Indexes of the post's own entities left out of the edited post."""
    italic: tuple[tuple[int, int], ...] = ()
    """Italic the edit puts on words: ``(offset, length)``, UTF-16 units of
    ``text``; each becomes an italic entity."""


@dataclass(frozen=True)
class EmojiSet:
    """One custom-emoji set the account has installed.

    ``emoji`` pairs each document id (a decimal string, the ``emoji-id`` of
    a ``<tg-emoji>`` tag) with the glyph a client without it shows.
    """

    short_name: str
    title: str
    emoji: tuple[tuple[str, str], ...]


def paces(runtime: dict[str, object]) -> Gate:
    """Build the request gate from the constants JSON ``runtime`` block.

    The defaults are deliberately looser than the engines' own cadences --
    the gate exists to cut BURSTS (a backfill, a rescan, a status render
    resolving every peer at once), not to slow the human-paced work down.
    """

    def num(key: str, fallback: float) -> float:
        raw = runtime.get(key, fallback)
        return float(raw) if isinstance(raw, (int, float)) else fallback

    return Gate(
        {
            READ: Pace(num('read_gap_sec', 1.0), int(num('read_per_min', 30))),
            # Resolving a post's comment thread is the call that actually
            # trips Telegram: it fires in bursts (every watched post, on
            # every startup and rescan), so it gets its own slower lane.
            THREAD: Pace(
                num('thread_gap_sec', 2.0), int(num('thread_per_min', 20))
            ),
            WRITE: Pace(
                num('write_gap_sec', 3.0), int(num('write_per_min', 15))
            ),
            REACT: Pace(
                num('react_gap_sec', 2.0), int(num('react_per_min', 20))
            ),
            STORY: Pace(
                num('story_gap_sec', 1.0), int(num('story_per_min', 30))
            ),
            DM: Pace(num('dm_gap_sec', 45.0), int(num('dm_per_min', 2))),
            PROBE: Pace(num('probe_gap_sec', 60.0)),
        },
        overall=Pace(
            num('overall_gap_sec', 0.5), int(num('overall_per_min', 60))
        ),
    )


SCHEDULED = 'scheduled'
TOO_LATE = 'too_late'
TOO_MUCH = 'too_much'
REFUSED = 'refused'
"""How Telegram answered a scheduled send (``Placed.outcome``)."""


@dataclass(frozen=True)
class Placed:
    """The answer to one scheduled send: what happened, and the new id."""

    outcome: str
    msg_id: int = 0


@dataclass
class Account:
    """One Telegram user account, paced and typed.

    ``client`` is a Telethon ``TelegramClient``; nothing above this module
    touches it. Every method takes and returns the value types above, so
    the surface says nothing about MTProto that a second platform could not
    also say.
    """

    client: TelegramClient
    gate: Gate = field(default_factory=lambda: paces({}))

    # --- incoming --------------------------------------------------------

    def on_message(self, handler: Callable[[Msg], Awaitable[None]]) -> None:
        """Deliver every incoming message to ``handler`` as a typed ``Msg``.

        The other half of the door, and the leakier one: an incoming
        Telethon event used to travel three layers deep -- the host read
        ``raw_text`` off it, then handed the same object to the comment
        watcher and the audience log, each of which duck-typed its own
        fields again. Converting once, here, is what makes the layers
        above able to state what they receive.
        """
        from telethon import events

        async def deliver(event: object) -> None:
            await handler(_msg(getattr(event, 'message', event)))

        self.client.add_event_handler(deliver, events.NewMessage())

    # --- reads -----------------------------------------------------------

    async def me(self) -> Peer | None:
        """Return our own account, or None when the link is wedged."""
        got = await self._call(PROBE, self.client.get_me())
        return _peer(got) if got is not None else None

    async def peer(self, chat: int) -> Peer | None:
        """Resolve a chat or user, or None when it cannot be reached."""
        got = await self._call(READ, self.client.get_entity(chat))
        return _peer(got) if got is not None else None

    async def history(self, chat: int | str, span: Slice) -> list[Msg]:
        """Read a slice of a chat's history, newest first ([] on failure)."""
        kwargs = _history_args(span)
        got = await self._call(READ, self.client.get_messages(chat, **kwargs))
        if got is None:
            return []
        rows = got if isinstance(got, list) else [got]
        return [_msg(row) for row in rows if row is not None]

    async def message(self, chat: int | str, msg_id: int) -> Msg | None:
        """Read one message by id, or None when it is gone."""
        rows = await self.history(chat, Slice(ids=msg_id))
        return rows[0] if rows else None

    async def media_bytes(
        self, chat: int | str, msg_id: int, *, preview: bool = False
    ) -> bytes | None:
        """Download a message's attachment into memory; None when it failed.

        ``preview`` asks for the largest thumbnail instead of the file: one
        frame of a video, without fetching the video. None too when the
        message is gone, carries no media, or has no thumbnail -- the
        caller cannot tell these apart and need not: nothing can be sent.
        """
        raw = await self._call(
            READ, self.client.get_messages(chat, ids=msg_id)
        )
        if getattr(raw, 'media', None) is None:
            return None
        kwargs: dict[str, int] = {'thumb': -1} if preview else {}
        data = await self._call(
            READ, self.client.download_media(raw, file=bytes, **kwargs)
        )
        return data if isinstance(data, bytes) and data else None

    async def transcribe(self, chat: int | str, msg_id: int) -> Heard | None:
        """Ask Telegram for the words of a voice note or a circle.

        Telegram's own speech-to-text, a Premium feature: nothing is
        downloaded and nothing leaves Telegram. None when the request
        failed -- an account without Premium, a message that is gone or
        carries no voice, Telegram being busy -- which the caller cannot
        tell apart and need not: it asks again later, a few times.
        """
        from telethon.tl.functions.messages import TranscribeAudioRequest

        got = await self._call(
            READ,
            self.client(TranscribeAudioRequest(peer=chat, msg_id=msg_id)),
        )
        if got is None:
            return None
        return Heard(
            text=str(getattr(got, 'text', '') or ''),
            pending=bool(getattr(got, 'pending', False)),
        )

    async def discussion_thread(
        self, channel: int, post_id: int
    ) -> tuple[int, int] | None:
        """(discussion chat, thread root) for a channel post, or None.

        None when the post has comments turned off, or the channel has no
        linked group -- in which case there is nothing to watch.

        An album comes back as every one of its copies, newest first, and
        the thread hangs off the OLDEST: asking for the replies to any other
        is refused with MsgIdInvalid. So the root is the smallest id.
        """
        from telethon.tl.functions.messages import GetDiscussionMessageRequest

        got = await self._call(
            THREAD, self.client(GetDiscussionMessageRequest(channel, post_id))
        )
        rows = getattr(got, 'messages', None) or []
        if not rows:
            return None
        root = min(rows, key=lambda row: int(getattr(row, 'id', 0) or 0))
        chat_id = int(getattr(root, 'chat_id', 0) or 0)
        root_id = int(getattr(root, 'id', 0) or 0)
        return (chat_id, root_id) if chat_id and root_id else None

    async def admin_log(
        self, channel: int, after: int
    ) -> list[MemberEvent] | None:
        """Join/leave events newer than ``after``; None when unreadable.

        The one read where empty and unreadable must not look alike: the
        greeter takes its FIRST successful read as the baseline it will
        never greet, so an unreadable log answering [] would silently
        baseline the account past everyone who joined before it.
        """
        await self.gate.wait(READ)
        try:
            return [
                _event(row)
                async for row in self.client.iter_admin_log(
                    channel, min_id=after, join=True, leave=True
                )
            ]
        except Exception:  # noqa: BLE001 -- not admin / unreachable: skip
            _LOG.warning('admin log of %s unreadable (admin?)', channel)
            return None

    # --- writes ----------------------------------------------------------

    async def send(self, chat: int, text: Text) -> int:
        """Send a message; return its id, or 0 when it did not go out."""
        if text.thread:
            return await self._send_threaded(chat, text)
        sent = await self._call(
            WRITE,
            self.client.send_message(chat, text.body, **_send_kwargs(text)),
        )
        return _sent_id(sent)

    async def send_dm(self, username: str, text: Text) -> int:
        """Send a private message to ``@username``; 0 if it did not go."""
        sent = await self._call(
            WRITE,
            self.client.send_message(username, text.body, link_preview=False),
        )
        return _sent_id(sent)

    async def send_photo(
        self, chat: int, photo: str | Path, text: Text
    ) -> int:
        """Send a photo with a caption; 0 when it did not go out.

        ``photo`` is a local file or a URL Telegram fetches itself -- the
        aggregator posts a YouTube thumbnail by url. It stays a str here
        rather than a Path because Path() collapses the // in a url.
        """
        sent = await self._call(
            WRITE,
            self.client.send_file(
                chat,
                str(photo),
                caption=text.body,
                **_caption_kwargs(text),
            ),
        )
        return _sent_id(sent)

    async def send_copy(
        self, chat: int, draft: tuple[str, int], text: Text
    ) -> int:
        """Send the media of ``draft`` (chat, message id) with a caption.

        Telegram keeps the file: the same media object is sent again, so
        nothing is downloaded or stored here. 0 when the message is gone,
        has no media, or the send did not go out. ``text.reply_to`` makes
        it a reply (a comment under a post, with the discussion root).

        An image sent to Telegram as a file stays a file when the media
        object is reused, and a comment must show the picture itself: such
        a document is downloaded once into memory and sent as a photo.
        """
        source, msg_id = draft
        raw = await self._call(
            READ, self.client.get_messages(source, ids=msg_id)
        )
        media = getattr(raw, 'media', None)
        if media is None:
            _LOG.warning('draft %s/%s has no media to send', source, msg_id)
            return 0
        file: object = media
        if text.reply_to and _is_image_file(media):
            data = await self._call(
                READ, self.client.download_media(raw, file=bytes)
            )
            if not isinstance(data, bytes) or not data:
                _LOG.warning('draft %s/%s did not download', source, msg_id)
                return 0
            file = _named_bytes(data)
        kwargs = _caption_kwargs(text)
        if text.reply_to:
            kwargs['reply_to'] = text.reply_to
        sent = await self._call(
            WRITE,
            self.client.send_file(chat, file, caption=text.body, **kwargs),
        )
        return _sent_id(sent)

    async def send_draft(  # noqa: PLR0913 -- chat + draft + text + its frames
        self,
        chat: int,
        draft: tuple[str, int],
        text: Text,
        *,
        single: bool = False,
        more: Sequence[int] = (),
    ) -> int:
        """Send ``draft`` as it was dropped: a whole album, or one message.

        A draft that belongs to an album (a shared ``grouped_id``) goes out
        as ONE album with every frame, ``text`` as the caption of the first;
        copying only the named message would post one frame of the three
        Tema sent. A message with no album, or an album whose other frames
        are gone, is ``send_copy`` as before. Returns the id of the first
        message sent; 0 when nothing went out.

        ``single`` is the site's word that the post takes this frame alone
        (Telegram glues photos dropped together into an album, and each of
        them may be meant for its own post): the named message is
        ``send_copy`` whatever album it sits in, and the album is not read.

        ``more`` names further messages of the same chat that the post
        takes with the draft: they go out as ONE album in the order given,
        the draft first, wherever each of them sits (two photos of one
        subject out of nine dropped together, or two loose messages). A
        named frame that is gone is left out; with fewer than two left the
        draft goes alone.
        """
        frames = await self._frames(draft, single=single, more=more)
        if len(frames) < 2:  # noqa: PLR2004 -- one frame is no album
            return await self.send_copy(chat, draft, text)
        sent = await self._call(
            WRITE,
            self.client.send_file(
                chat,
                [_album_media(frame) for frame in frames],
                caption=text.body,
                **_album_kwargs(text),
            ),
        )
        # An album answers with a list of messages: the first one is the post.
        if isinstance(sent, list):
            sent = sent[0] if sent else None
        return _sent_id(sent)

    async def _frames(
        self, draft: tuple[str, int], *, single: bool, more: Sequence[int]
    ) -> list[object]:
        """Return the messages that go out as one album; under two = none.

        The named frames when the post lists them, nothing for a single
        frame (the album around it is not read), else the draft's own
        album.
        """
        source, msg_id = draft
        if more:
            return await self._named(source, (msg_id, *more))
        if single:
            return []
        raw = await self._call(
            READ, self.client.get_messages(source, ids=msg_id)
        )
        group = int(getattr(raw, 'grouped_id', 0) or 0)
        if not group:
            return []
        return await self._album(source, msg_id, group)

    async def _named(self, source: str, ids: Sequence[int]) -> list[object]:
        """Return the named messages that carry media, in the order given.

        One read for all of them; an id named twice counts once, a message
        that is gone or has no media is skipped, and the list is cut to
        ``ALBUM_MAX``.
        """
        wanted = list(dict.fromkeys(ids))[:ALBUM_MAX]
        got = await self._call(
            READ, self.client.get_messages(source, ids=wanted)
        )
        by_id = {
            int(getattr(m, 'id', 0) or 0): m
            for m in (got if isinstance(got, list) else [])
            if m is not None and getattr(m, 'media', None) is not None
        }
        return [by_id[i] for i in wanted if i in by_id]

    async def _album(
        self, source: str, msg_id: int, group: int
    ) -> list[object]:
        """Return the album's messages with media, oldest first.

        An album's frames have neighbouring ids and at most ``ALBUM_MAX``
        of them, so one read around ``msg_id`` finds them all; a frame that
        was deleted comes back as None and is skipped.
        """
        ids = range(max(msg_id - ALBUM_MAX + 1, 1), msg_id + ALBUM_MAX)
        got = await self._call(
            READ, self.client.get_messages(source, ids=list(ids))
        )
        frames = [
            m
            for m in (got if isinstance(got, list) else [])
            if m is not None
            and int(getattr(m, 'grouped_id', 0) or 0) == group
            and getattr(m, 'media', None) is not None
        ]
        frames.sort(key=lambda m: int(getattr(m, 'id', 0) or 0))
        return frames[:ALBUM_MAX]

    async def send_poll(
        self, chat: int, question: str, options: Sequence[str]
    ) -> int:
        """Send an anonymous, single-answer poll; 0 when it did not go out.

        Never a quiz, never multiple choice, never public voters: a
        channel shows no open votes anyway. ``hash=0`` is the field
        Telethon's Poll requires and the server fills in.
        """
        from telethon.tl.types import InputMediaPoll
        from telethon.tl.types import Poll
        from telethon.tl.types import PollAnswer
        from telethon.tl.types import TextWithEntities

        poll = Poll(
            id=0,
            question=TextWithEntities(question, []),
            answers=[
                PollAnswer(TextWithEntities(text, []), option=bytes([i]))
                for i, text in enumerate(options)
            ],
            hash=0,
            public_voters=False,
            multiple_choice=False,
            quiz=False,
        )
        sent = await self._call(
            WRITE, self.client.send_message(chat, file=InputMediaPoll(poll))
        )
        return _sent_id(sent)

    async def dm(self, user_id: int, text: Text) -> bool:
        """Send a direct message; False when it was refused or capped.

        Paced apart from the rest: DMs from a user account are the top
        trigger for a spam ban, so they get their own, far slower lane.
        """
        sent = await self._call(
            DM,
            self.client.send_message(user_id, text.body, **_send_kwargs(text)),
        )
        return sent is not None

    async def linked(
        self, chat: int, limit: int, below: int = 0
    ) -> list[Linked]:
        """Read up to ``limit`` posts newest first, below id ``below``.

        ``below`` 0 reads from the top. Every post comes back with all of
        its entities, so the caller can rewrite links and keep the rest.
        """
        kwargs: dict[str, object] = {'limit': limit}
        if below:
            kwargs['max_id'] = below
        got = await self._call(READ, self.client.get_messages(chat, **kwargs))
        rows = got if isinstance(got, list) else []
        return [_linked(row) for row in rows if row is not None]

    async def relink(self, chat: int, post: Linked, edit: Relinked) -> bool:
        """Edit one post to ``edit``, keeping every entity; False on failure.

        Each vendor entity is copied with its new offset and length, and a
        hidden link with its new address, so formatting and premium emoji
        survive untouched. The link preview stays on when the post had one.
        """
        ents = _reentities(post, edit)
        got = await self._call(
            WRITE,
            self.client.edit_message(
                chat,
                post.id,
                edit.text,
                formatting_entities=ents,
                link_preview=post.preview,
            ),
        )
        return got is not None

    async def posts(
        self, chat: int, ids: Sequence[int]
    ) -> dict[int, Linked] | None:
        """Read exact posts by id; a missing or deleted one is absent.

        None when the read itself failed -- the caller must not mistake an
        unreachable channel for posts that are gone.
        """
        if not ids:
            return {}
        got = await self._call(
            READ, self.client.get_messages(chat, ids=list(ids))
        )
        if got is None:
            return None
        rows = list(got) if isinstance(got, list) else [got]
        found = [_linked(row) for row in rows if row is not None]
        return {post.id: post for post in found if post.id}

    async def delete(self, chat: int, msg_id: int) -> bool:
        """Delete one post; False when Telegram refused or was unreachable."""
        got = await self._call(
            WRITE, self.client.delete_messages(chat, [msg_id])
        )
        return got is not None

    async def pin(self, chat: int, msg_id: int) -> bool:
        """Pin one post without notifying the subscribers."""
        got = await self._call(
            WRITE, self.client.pin_message(chat, msg_id, notify=False)
        )
        return got is not None

    async def unpin(self, chat: int, msg_id: int) -> bool:
        """Unpin one post; False when Telegram refused or was unreachable."""
        # Telethon's unpin returns None on success, so a wrapper says "done".

        async def work() -> bool:
            await self.client.unpin_message(chat, msg_id)
            return True

        return await self._call(WRITE, work()) is True

    async def about(self, chat: int) -> str | None:
        """Return a channel's description; None when it cannot be read."""
        from telethon.tl.functions.channels import GetFullChannelRequest

        got = await self._call(READ, self.client(GetFullChannelRequest(chat)))
        full = getattr(got, 'full_chat', None)
        if full is None:
            return None
        return str(getattr(full, 'about', '') or '')

    async def set_about(self, chat: int, about: str) -> bool:
        """Replace a channel's description; False on failure."""
        from telethon.tl.functions.messages import EditChatAboutRequest

        peer = await self._call(READ, self.client.get_input_entity(chat))
        if peer is None:
            return False
        got = await self._call(
            WRITE, self.client(EditChatAboutRequest(peer=peer, about=about))
        )
        return got is not None

    async def rights(self, chat: int) -> frozenset[str] | None:
        """Return what this account may do in a channel.

        A subset of ``post``, ``edit``, ``delete``, ``pin`` and ``info``
        (change the description); empty when it is no admin there, None
        when the channel cannot be read.
        """
        got = await self._call(READ, self.client.get_permissions(chat, 'me'))
        if got is None:
            return None
        names = {
            'post': 'post_messages',
            'edit': 'edit_messages',
            'delete': 'delete_messages',
            'pin': 'pin_messages',
            'info': 'change_info',
        }
        creator = bool(getattr(got, 'is_creator', False))
        return frozenset(
            word
            for word, attr in names.items()
            if creator or getattr(got, attr, False)
        )

    async def emoji_sets(self) -> list[EmojiSet] | None:
        """Return the account's installed custom-emoji sets, glyph by glyph.

        None when any read failed: a partial list would pass for the whole.
        """
        from telethon.tl.functions.messages import GetEmojiStickersRequest
        from telethon.tl.functions.messages import GetStickerSetRequest
        from telethon.tl.types import InputStickerSetID

        got = await self._call(
            READ, self.client(GetEmojiStickersRequest(hash=0))
        )
        if got is None:
            return None
        out: list[EmojiSet] = []
        for head in getattr(got, 'sets', None) or ():
            which = InputStickerSetID(id=head.id, access_hash=head.access_hash)
            full = await self._call(
                READ, self.client(GetStickerSetRequest(which, hash=0))
            )
            if full is None:
                return None
            out.append(
                EmojiSet(
                    str(getattr(head, 'short_name', '') or ''),
                    str(getattr(head, 'title', '') or ''),
                    _glyphs(full),
                )
            )
        return out

    async def place_scheduled(self, text: str, when: datetime) -> Placed:
        """Schedule ``text`` in Saved Messages -- never anywhere else.

        The refusals the caller must tell apart (a date too far ahead, a
        full queue) come back as an outcome; ``_call`` alone would flatten
        them into None.
        """

        async def work() -> Placed:
            try:
                sent = await self.client.send_message(
                    'me', text, schedule=when
                )
            except Exception as exc:  # noqa: BLE001 -- classified below
                return Placed(_refusal(exc))
            return Placed(SCHEDULED, _sent_id(sent))

        got = await self._call(WRITE, work())
        return got if isinstance(got, Placed) else Placed(REFUSED)

    async def scheduled_ids(self) -> list[int] | None:
        """Return the ids queued in Saved Messages; None when unreadable."""
        from telethon.tl.functions.messages import GetScheduledHistoryRequest

        peer = await self._call(READ, self.client.get_input_entity('me'))
        if peer is None:
            return None
        got = await self._call(
            READ, self.client(GetScheduledHistoryRequest(peer, 0))
        )
        if got is None:
            return None
        return [int(raw.id) for raw in getattr(got, 'messages', None) or ()]

    async def delete_scheduled(
        self, ids: list[int], chat: int | str = 'me'
    ) -> bool:
        """Delete queued messages (Saved Messages by default), unsent."""
        from telethon.tl.functions.messages import (
            DeleteScheduledMessagesRequest,
        )

        peer = await self._call(READ, self.client.get_input_entity(chat))
        if peer is None:
            return False
        got = await self._call(
            WRITE, self.client(DeleteScheduledMessagesRequest(peer, ids))
        )
        return got is not None

    async def _queue(self, chat: int) -> list[Any] | None:
        """Read a chat's scheduled messages; None when unreadable."""
        from telethon.tl.functions.messages import GetScheduledHistoryRequest

        peer = await self._call(READ, self.client.get_input_entity(chat))
        if peer is None:
            return None
        got = await self._call(
            READ, self.client(GetScheduledHistoryRequest(peer, 0))
        )
        if got is None:
            return None
        return list(getattr(got, 'messages', None) or ())

    async def queued_links(self, chat: int) -> list[Linked] | None:
        """Read a chat's scheduled queue for its links; None on failure.

        ``Linked.date`` is the hour the message goes out.
        """
        rows = await self._queue(chat)
        return None if rows is None else [_linked(raw) for raw in rows]

    async def relink_queued(
        self, chat: int, post: Linked, edit: Relinked
    ) -> bool:
        """Edit one queued message like ``relink``, keeping its hour.

        True when Telegram raised nothing; as for ``edit_scheduled``, only
        the queue read again tells whether the edit took.
        """
        ents = _reentities(post, edit)

        async def work() -> bool:
            await self.client.edit_message(
                chat,
                post.id,
                edit.text,
                formatting_entities=ents,
                link_preview=post.preview,
                schedule=datetime.fromtimestamp(post.date, UTC),
            )
            return True

        return await self._call(WRITE, work()) is True

    async def queued(self, chat: int) -> list[Queued] | None:
        """Return a chat's scheduled queue; None when it cannot be read."""
        rows = await self._queue(chat)
        if rows is None:
            return None
        return [
            Queued(
                int(raw.id),
                epoch(getattr(raw, 'date', None)),
                str(getattr(raw, 'message', '') or ''),
                int(getattr(raw, 'grouped_id', 0) or 0),
                _media_sign(getattr(raw, 'media', None)),
            )
            for raw in rows
        ]

    async def edit_scheduled(self, chat: int, msg_id: int, text: Text) -> bool:
        """Change a queued message's text and hour (``text.schedule``).

        Its media stays; a different picture is a new message.

        True when Telegram raised nothing. The message Telethon returns
        says nothing here: for a scheduled message the answer carries
        ``UpdateNewScheduledMessage``, which ``edit_message`` cannot map to
        the request (no ``random_id``), so it returns None for an edit that
        took. A caller that must know the outcome reads the queue again.
        """
        kwargs = _send_kwargs(text)
        kwargs.pop('reply_to', None)

        async def edit() -> bool:
            await self.client.edit_message(chat, msg_id, text.body, **kwargs)
            return True

        return await self._call(WRITE, edit()) is True

    async def app_config(self) -> dict[str, object] | None:
        """Return Telegram's client configuration; None when unreadable."""
        from telethon.tl.functions.help import GetAppConfigRequest

        got = await self._call(READ, self.client(GetAppConfigRequest(0)))
        raw = getattr(got, 'config', None)
        if raw is None:
            return None
        return _json_object(raw)

    def pacing(self) -> list[Lane]:
        """Report every lane of the gate, for an operator readout."""
        return self.gate.lanes()

    def strained(self, kind: str) -> bool:
        """Whether Telegram recently told us to slow this lane down.

        The gate widens a lane on a FloodWait and eases back after clean
        requests, so a widened lane IS the "we are being throttled" signal
        -- which the DM path needs, because carrying on DMing straight
        after a flood is how a user account earns a spam ban.
        """
        return self.gate.slack(kind) > 1.0

    async def _send_threaded(self, chat: int, text: Text) -> int:
        """Reply inside a discussion thread, so it lands in the comments."""
        from telethon.tl.functions.messages import SendMessageRequest
        from telethon.tl.types import InputReplyToMessage

        sent = await self._call(
            WRITE,
            self.client(
                SendMessageRequest(
                    peer=chat,
                    message=text.body,
                    entities=entities(text.body, text.spans) or None,
                    reply_to=InputReplyToMessage(
                        reply_to_msg_id=text.reply_to, top_msg_id=text.thread
                    ),
                    no_webpage=not text.preview,
                )
            ),
        )
        return _sent_id(sent)

    # --- reactions -------------------------------------------------------

    async def react(
        self, chat: int, msg_id: int, emojis: Sequence[tuple[str, str]]
    ) -> bool:
        """Place premium reactions on a message, falling back to plain ones.

        Reactions are atomic -- one request carries the account's whole set
        on that message. A chat that forbids custom emoji (or an account
        that is not Premium) gets the fallback glyphs instead, so something
        still lands.
        """
        from telethon.tl.types import ReactionCustomEmoji
        from telethon.tl.types import ReactionEmoji

        if not emojis:
            return False
        custom = [ReactionCustomEmoji(document_id=int(i)) for i, _ in emojis]
        if await self._react(chat, msg_id, custom):
            return True
        plain = [ReactionEmoji(emoticon=fb) for _, fb in emojis]
        placed = await self._react(chat, msg_id, plain)
        if placed:
            _LOG.info('custom reaction refused in %s; used plain', chat)
        return placed

    async def _react(
        self, chat: int, msg_id: int, reaction: list[object]
    ) -> bool:
        """One SendReaction call; False when Telegram refused it."""
        from telethon.tl.functions.messages import SendReactionRequest

        got = await self._call(
            REACT,
            self.client(
                SendReactionRequest(
                    peer=chat,
                    msg_id=msg_id,
                    reaction=reaction,
                    add_to_recent=True,
                )
            ),
            quiet=True,
        )
        return got is not None

    # --- stories ---------------------------------------------------------

    async def stories_feed(self, *, hidden: bool = False) -> list[PeerStories]:
        """Read the active-stories feed (contacts / followed peers only)."""
        from telethon.tl.functions.stories import GetAllStoriesRequest

        got = await self._call(
            STORY, self.client(GetAllStoriesRequest(hidden=hidden))
        )
        rows = getattr(got, 'peer_stories', None) or []
        found = [_peer_stories(row) for row in rows]
        return [row for row in found if row is not None]

    async def view_story(self, peer: object, story_id: int) -> bool:
        """Register one story view (best effort; read_stories is the mark).

        A refusal is logged rather than swallowed. These are tens of calls a
        day, not thousands, so one line per failure is a signal -- and it is
        the only thing that tells a story Telegram would not open from one we
        never asked about.
        """
        from telethon.tl.functions.stories import IncrementStoryViewsRequest

        got = await self._call(
            STORY,
            self.client(IncrementStoryViewsRequest(peer=peer, id=[story_id])),
        )
        return got is not None

    async def read_stories(self, peer: object, max_id: int) -> bool:
        """Mark a peer's stories read up to ``max_id``."""
        from telethon.tl.functions.stories import ReadStoriesRequest

        got = await self._call(
            STORY, self.client(ReadStoriesRequest(peer=peer, max_id=max_id))
        )
        return got is not None

    async def react_to_story(
        self, peer: object, story_id: int, emoji: str
    ) -> bool:
        """Leave one reaction on a story; False when it did not land.

        Capped at a few dozen a day, so a refusal is logged with the reason
        Telethon gave. Without it "no reactions today" reads identically
        whether none were planned or Telegram rejected every one.
        """
        from telethon.tl.functions.stories import SendReactionRequest
        from telethon.tl.types import ReactionEmoji

        got = await self._call(
            REACT,
            self.client(
                SendReactionRequest(
                    peer=peer,
                    story_id=story_id,
                    reaction=ReactionEmoji(emoticon=emoji),
                )
            ),
        )
        return got is not None

    async def input_peer(self, peer_id: int) -> object | None:
        """Resolve a peer to the handle the story requests want."""
        return await self._call(READ, self.client.get_input_entity(peer_id))

    # --- the one place a request actually leaves ------------------------

    async def _call(
        self, kind: str, work: Awaitable[object], *, quiet: bool = False
    ) -> object | None:
        """Wait for the gate, run one request, and account for what happened.

        Returns None on any failure -- that IS the adapter's contract, so
        callers deal in values rather than in Telethon exceptions. A slow
        call is treated as a flood Telethon already absorbed (see
        ``SLOW_CALL_SEC``) and widens the gate just as a raised one would.
        """
        await self.gate.wait(kind)
        started = time.monotonic()
        try:
            got = await work
        except Exception as exc:  # noqa: BLE001 -- the boundary: log, degrade
            if 'Flood' in type(exc).__name__:
                self.gate.flooded(kind)
                _LOG.warning('%s: flood wait, widening the gate', kind)
            elif not quiet:
                _LOG.warning(
                    '%s: request failed (%s)', kind, type(exc).__name__
                )
            return None
        if time.monotonic() - started > SLOW_CALL_SEC:
            self.gate.flooded(kind)
            _LOG.info('%s: slow round trip, widening the gate', kind)
        return got


_UTF16 = 'utf-16-le'
"""Telegram measures every entity offset in units of this encoding."""


def _units(text: str) -> int:
    """Length of ``text`` in UTF-16 code units -- Telegram's entity unit."""
    return len(text.encode(_UTF16)) // 2


def entities(text: str, spans: Sequence[Span]) -> list[object]:
    """Convert character-offset spans into Telegram message entities.

    THE conversion, and the reason the door is worth having. Telegram
    measures an entity in UTF-16 code units; everything above counts Python
    characters, and the two differ on exactly the non-BMP characters this
    account sends all day. Getting it wrong raises nothing -- it delivers a
    message whose colored glyph sits on the wrong letter -- so the
    arithmetic lives here once, under a test that pins the offsets.
    """
    from telethon.tl.types import MessageEntityBlockquote
    from telethon.tl.types import MessageEntityBold
    from telethon.tl.types import MessageEntityCustomEmoji
    from telethon.tl.types import MessageEntityItalic
    from telethon.tl.types import MessageEntityTextUrl
    from telethon.tl.types import MessageEntityUnderline

    styles = {
        ITALIC: MessageEntityItalic,
        BOLD: MessageEntityBold,
        BLOCKQUOTE: MessageEntityBlockquote,
    }
    out: list[object] = []
    for span in spans:
        at = _units(text[: span.at])
        size = _units(text[span.at : span.at + span.length])
        if span.kind == EMOJI:
            out.append(
                MessageEntityCustomEmoji(
                    offset=at, length=size, document_id=int(span.ref)
                )
            )
        elif span.kind == LINK:
            out.append(
                MessageEntityTextUrl(offset=at, length=size, url=span.ref)
            )
        elif span.kind in styles:
            out.append(styles[span.kind](offset=at, length=size))
        else:
            out.append(MessageEntityUnderline(offset=at, length=size))
    return out


def _send_kwargs(text: Text) -> dict[str, object]:
    """Return the keyword arguments one Text implies for a plain send."""
    kwargs: dict[str, object] = {'link_preview': text.preview}
    if text.html:
        kwargs['parse_mode'] = 'html'
    elif text.spans:
        kwargs['formatting_entities'] = entities(text.body, text.spans)
    if text.reply_to:
        kwargs['reply_to'] = text.reply_to
    return _scheduled(kwargs, text)


def _scheduled(kwargs: dict[str, object], text: Text) -> dict[str, object]:
    """Add the queue hour a Text carries, when it carries one."""
    if text.schedule is not None:
        kwargs['schedule'] = text.schedule
    return kwargs


def _is_image_file(media: object) -> bool:
    """Tell whether ``media`` is an image attached as a document (a file)."""
    document = getattr(media, 'document', None)
    return str(getattr(document, 'mime_type', '')).startswith('image/')


def _named_bytes(data: bytes) -> io.BytesIO:
    """Wrap image bytes so Telethon sends them as a photo, not a file."""
    buffer = io.BytesIO(data)
    buffer.name = 'picture.jpg'
    return buffer


def _caption_kwargs(text: Text) -> dict[str, object]:
    """Return the keyword arguments a Text implies for a photo caption."""
    if text.html:
        return _scheduled({'parse_mode': 'html'}, text)
    return _scheduled(
        {'formatting_entities': entities(text.body, text.spans)}, text
    )


def _album_media(frame: object) -> object:
    """Return a frame's media for ``send_file``, keeping its spoiler cover.

    A frame the draft covered with a spoiler goes out as an explicit
    InputMedia with ``spoiler=True``, so the cover does not depend on how
    the pinned Telethon converts a received message's media. A frame with no
    cover is handed over as it is.
    """
    media: Any = getattr(frame, 'media', None)
    if not getattr(media, 'spoiler', False):
        return media
    from telethon import utils
    from telethon.tl.types import InputMediaDocument
    from telethon.tl.types import InputMediaPhoto

    photo = getattr(media, 'photo', None)
    if photo is not None:
        return InputMediaPhoto(utils.get_input_photo(photo), spoiler=True)
    return InputMediaDocument(
        utils.get_input_document(media.document), spoiler=True
    )


def _album_kwargs(text: Text) -> dict[str, object]:
    """Return the keyword arguments a Text implies for an album's caption.

    Telethon sends an album through its own path, which ignores
    ``formatting_entities``; a ``parse_mode`` function that hands back the
    text with its entities as they are is the one way premium emoji and
    links survive in the caption.
    """
    if text.html:
        return _scheduled({'parse_mode': 'html'}, text)
    found = entities(text.body, text.spans)

    def keep(_: str) -> tuple[str, list[object]]:
        return text.body, found

    return _scheduled({'parse_mode': keep}, text)


def _refusal(exc: Exception) -> str:
    """Name a refused scheduled send by the error Telegram raised."""
    name = type(exc).__name__
    if 'ScheduleDateTooLate' in name:
        return TOO_LATE
    if 'ScheduleTooMuch' in name:
        return TOO_MUCH
    return REFUSED


def _json_object(raw: object) -> dict[str, object]:
    """Flatten a ``JsonObject`` (key/value pairs) into a plain dict."""
    out: dict[str, object] = {}
    for pair in getattr(raw, 'value', None) or ():
        out[str(pair.key)] = _json_value(pair.value)
    return out


def _json_value(raw: object) -> object:
    """Read one ``JsonValue``: scalars as they are, containers recursively."""
    items = getattr(raw, 'value', None)
    if isinstance(items, list):
        if items and hasattr(items[0], 'key'):
            return _json_object(raw)
        return [_json_value(item) for item in items]
    return items


def _sent_id(got: object) -> int:
    """Return the id of a message we just sent; 0 when it did not go out.

    A convenience send answers with the Message itself, but a raw request
    -- which is how a threaded reply has to be sent -- answers with an
    Updates envelope that has no ``id`` of its own; the new id rides
    inside it. Reading only the outer ``id`` made a SUCCESSFUL threaded
    send report 0, and 0 is the caller's signal that nothing landed, so a
    delivered sticker would have been sent a second time, flat.
    """
    direct = int(getattr(got, 'id', 0) or 0)
    if direct:
        return direct
    for update in getattr(got, 'updates', None) or []:
        inner = getattr(update, 'message', None)
        found = int(getattr(update, 'id', 0) or 0) or int(
            getattr(inner, 'id', 0) or 0
        )
        if found:
            return found
    return 0


def _peer(raw: object) -> Peer:
    """Read a Telethon entity into a Peer."""
    return Peer(
        id=int(getattr(raw, 'id', 0) or 0),
        username=str(getattr(raw, 'username', '') or ''),
        first_name=str(getattr(raw, 'first_name', '') or ''),
        last_name=str(getattr(raw, 'last_name', '') or ''),
        phone=str(getattr(raw, 'phone', '') or ''),
        title=str(getattr(raw, 'title', '') or ''),
    )


# Telethon keys that carry no meaning for a reader or only noise: ids and
# hashes of the file, thumbnails, peers, reactions and the text itself
# (``Msg.text`` has it, ``custom_emoji`` has the entities).
_RAW_DROP = frozenset({
    'message', 'entities', 'file_reference', 'access_hash', 'thumbs',
    'video_thumbs', 'sizes', 'peer_id', 'from_id', 'reactions', 'replies',
    'views', 'forwards', 'edit_date', 'restriction_reason', 'fwd_from',
})  # fmt: skip
RAW_CHARS = 1500
"""The most JSON characters ``Msg.raw`` may take (the site refuses more)."""


def _compact(value: object) -> object:
    """Turn a Telethon ``to_dict`` value into plain JSON, dropping noise."""
    if isinstance(value, dict):
        return {
            str(k): _compact(v) for k, v in value.items() if k not in _RAW_DROP
        }
    if isinstance(value, (list, tuple)):
        return [_compact(v) for v in value]
    if isinstance(value, (bytes, bytearray)):
        return None
    if hasattr(value, 'isoformat'):
        return value.isoformat()
    return value


def _raw(raw: object) -> dict[str, object]:
    """Return the message's compact element, or a stub when it is too big."""
    to_dict = getattr(raw, 'to_dict', None)
    if not callable(to_dict):
        return {}
    try:
        compact = _compact(to_dict())
    except (TypeError, ValueError, AttributeError):
        return {}
    if not isinstance(compact, dict):
        return {}
    if len(json.dumps(compact, ensure_ascii=False)) <= RAW_CHARS:
        return compact
    media = compact.get('media')
    return {
        '_': compact.get('_'),
        'truncated': True,
        'media': (media or {}).get('_') if isinstance(media, dict) else None,
    }


def _names(items: object) -> dict[str, object]:
    """Return document attributes keyed by their class name."""
    return {type(a).__name__: a for a in (items or [])}  # type: ignore[attr-defined]


_MEDIA_KINDS = {
    'MessageMediaPhoto': 'photo',
    'MessageMediaPoll': 'poll',
    'MessageMediaWebPage': 'page',
}


def _document_kind(attrs: dict[str, object]) -> str:
    """Return sticker | round | video | voice, else plain ``document``."""
    if 'DocumentAttributeSticker' in attrs:
        return 'sticker'
    video = attrs.get('DocumentAttributeVideo')
    if video is not None:
        return 'round' if getattr(video, 'round_message', False) else 'video'
    audio = attrs.get('DocumentAttributeAudio')
    return 'voice' if getattr(audio, 'voice', False) else 'document'


def _document_facts(doc: object) -> dict[str, object]:
    """Return kind, duration, mime, file name and size of a document."""
    attrs = _names(getattr(doc, 'attributes', None))
    timed = attrs.get('DocumentAttributeVideo') or attrs.get(
        'DocumentAttributeAudio'
    )
    file = attrs.get('DocumentAttributeFilename')
    return {
        'kind': _document_kind(attrs),
        'duration': int(getattr(timed, 'duration', 0) or 0),
        'mime': str(getattr(doc, 'mime_type', '') or ''),
        'file_name': str(getattr(file, 'file_name', '') or ''),
        'size': int(getattr(doc, 'size', 0) or 0),
    }


def _media_facts(media: object) -> dict[str, object]:
    """Return kind and file facts of a message's attachment.

    ``kind`` is photo | document | video | voice | round | sticker | poll |
    page | other; no key at all when there is no attachment. A video
    document with ``round_message`` is a circle, an audio one with
    ``voice`` a voice note.
    """
    if media is None:
        return {}
    name = type(media).__name__
    if name in _MEDIA_KINDS:
        return {'kind': _MEDIA_KINDS[name]}
    doc = getattr(media, 'document', None)
    if name != 'MessageMediaDocument' or doc is None:
        return {'kind': 'other'}
    return _document_facts(doc)


def _history_args(span: Slice) -> dict[str, object]:
    """Translate a ``Slice`` into ``get_messages`` arguments."""
    wanted: dict[str, object] = {
        'reply_to': span.under,
        'ids': span.ids,
        'offset_date': span.before,
        'offset_id': span.older_than,
    }
    kwargs = {key: value for key, value in wanted.items() if value}
    if span.mine:
        kwargs['from_user'] = 'me'
    return {'limit': span.limit, **kwargs}


def _msg(raw: object) -> Msg:
    """Read a Telethon message into a Msg."""
    reply = getattr(raw, 'reply_to', None)
    facts = _media_facts(getattr(raw, 'media', None))
    return Msg(
        id=int(getattr(raw, 'id', 0) or 0),
        chat_id=int(getattr(raw, 'chat_id', 0) or 0),
        text=str(getattr(raw, 'message', '') or ''),
        out=bool(getattr(raw, 'out', False)),
        sender_id=int(getattr(raw, 'sender_id', 0) or 0),
        reply_to=int(getattr(reply, 'reply_to_msg_id', 0) or 0),
        root=_root(reply),
        date=getattr(raw, 'date', None),
        mine_reacted=_mine(getattr(raw, 'reactions', None)),
        spans=_spans(raw),
        comments=_comments(getattr(raw, 'replies', None)),
        media=getattr(raw, 'media', None) is not None,
        grouped_id=int(getattr(raw, 'grouped_id', 0) or 0),
        quote=str(getattr(reply, 'quote_text', '') or ''),
        kind=str(facts.get('kind', '')),
        duration=int(facts.get('duration', 0)),  # type: ignore[call-overload]
        mime=str(facts.get('mime', '')),
        file_name=str(facts.get('file_name', '')),
        size=int(facts.get('size', 0)),  # type: ignore[call-overload]
        raw=_raw(raw) if facts or reply is not None else {},
        views=_count(getattr(raw, 'views', None)),
        forwards=_count(getattr(raw, 'forwards', None)),
        tallies=_tallies(getattr(raw, 'reactions', None)),
    )


def _count(value: object) -> int | None:
    """Return a reported counter as an int; None when Telegram sent none."""
    return None if value is None else int(str(value))


def _tallies(reactions: object) -> tuple[Tally, ...]:
    """Read a post's reaction tally (see ``Tally``), in Telegram's order."""
    results = getattr(reactions, 'results', None) or []
    return tuple(
        Tally(
            count=int(getattr(one, 'count', 0) or 0),
            emoji=str(getattr(kind, 'emoticon', '') or ''),
            custom=str(getattr(kind, 'document_id', '') or ''),
            paid=type(kind).__name__ == 'ReactionPaid',
        )
        for one in results
        for kind in [getattr(one, 'reaction', None)]
    )


def _comments(replies: object) -> int | None:
    """Comment count of a channel post (see ``Msg.comments``).

    Telegram fills ``replies`` for a group's reply threads too; only
    ``comments`` set marks the discussion-group count of a channel post.
    """
    if replies is None or not getattr(replies, 'comments', False):
        return None
    return int(getattr(replies, 'replies', 0) or 0)


def _linked(raw: object) -> Linked:
    """Read a vendor message into a Linked post."""
    text = str(getattr(raw, 'message', '') or '')
    units = text.encode(_UTF16)
    ents = tuple(getattr(raw, 'entities', None) or ())
    spans: list[tuple[int, int]] = []
    kinds: list[str] = []
    refs: list[str] = []
    links: list[LinkSpan] = []
    for index, entity in enumerate(ents):
        offset = int(getattr(entity, 'offset', 0) or 0)
        length = int(getattr(entity, 'length', 0) or 0)
        spans.append((offset, length))
        document = getattr(entity, 'document_id', None)
        refs.append('' if document is None else str(document))
        url = getattr(entity, 'url', None)
        if url is not None:
            links.append(LinkSpan(index, 'text', offset, length, str(url)))
            kinds.append('text')
        elif type(entity).__name__ == 'MessageEntityUrl':
            seen = units[offset * 2 : (offset + length) * 2]
            shown = seen.decode(_UTF16, errors='ignore')
            links.append(LinkSpan(index, 'url', offset, length, shown))
            kinds.append('url')
        elif document is not None:
            kinds.append('emoji')
        else:
            kinds.append('other')
    media = getattr(raw, 'media', None)
    kind = type(media).__name__
    return Linked(
        id=int(getattr(raw, 'id', 0) or 0),
        text=text,
        date=epoch(getattr(raw, 'date', None)),
        spans=tuple(spans),
        links=tuple(links),
        preview=kind == 'MessageMediaWebPage',
        raw=ents,
        kinds=tuple(kinds),
        media=media is not None and kind != 'MessageMediaWebPage',
        refs=tuple(refs),
    )


def _glyphs(full: object) -> tuple[tuple[str, str], ...]:
    """Return (document id, fallback glyph) of each emoji of a full set."""
    out: list[tuple[str, str]] = []
    for doc in getattr(full, 'documents', None) or ():
        alt = next(
            (
                str(getattr(attr, 'alt', '') or '')
                for attr in getattr(doc, 'attributes', None) or ()
                if type(attr).__name__ == 'DocumentAttributeCustomEmoji'
            ),
            '',
        )
        out.append((str(getattr(doc, 'id', '')), alt))
    return tuple(out)


def dump(post: Linked) -> dict[str, object]:
    """Return a post's text and vendor entities as plain JSON, for a log.

    What the channel editor journals before it touches a post, so an edit
    can be undone by hand: the entities in Telegram's own dict form.
    """
    ents: list[object] = []
    for entity in post.raw:
        to_dict = getattr(entity, 'to_dict', None)
        ents.append(to_dict() if callable(to_dict) else repr(entity))
    return {'id': post.id, 'text': post.text, 'entities': ents}


def _reentities(post: Linked, edit: Relinked) -> list[object]:
    """Copy each vendor entity of ``post`` onto the spans of ``edit``.

    The copies (``clones``) and premium emoji the edit adds join them; the
    list is ordered by offset, as Telegram sends it.
    """
    out = [
        _clone(entity, edit.spans[index], edit.urls.get(index, ''))
        for index, entity in enumerate(post.raw)
        if index not in edit.drop
    ]
    out += [_clone(post.raw[i], (o, n), url) for i, o, n, url in edit.clones]
    if not edit.emoji and not edit.links and not edit.italic:
        return sorted(out, key=lambda one: int(getattr(one, 'offset', 0)))
    from telethon.tl.types import MessageEntityCustomEmoji
    from telethon.tl.types import MessageEntityItalic
    from telethon.tl.types import MessageEntityTextUrl

    out += [MessageEntityItalic(offset=o, length=n) for o, n in edit.italic]
    out += [
        MessageEntityCustomEmoji(
            offset=offset, length=length, document_id=int(ident)
        )
        for offset, length, ident in edit.emoji
    ]
    out += [
        MessageEntityTextUrl(offset=offset, length=length, url=url)
        for offset, length, url in edit.links
    ]
    return sorted(out, key=lambda one: int(getattr(one, 'offset', 0)))


def _clone(entity: object, span: tuple[int, int], url: str) -> object:
    """Copy one vendor entity onto a new span (and address, unless '')."""
    clone = copy.copy(entity)
    clone.offset, clone.length = span  # type: ignore[attr-defined]
    if url:
        clone.url = url  # type: ignore[attr-defined]
    return clone


def _root(reply: object) -> int:
    """Return the post id a reply hangs under (see ``Msg.root``); 0 if none."""
    top = getattr(reply, 'reply_to_top_id', None)
    if top is not None:
        return int(top)
    return int(getattr(reply, 'reply_to_msg_id', 0) or 0)


def _spans(raw: object) -> tuple[Span, ...]:
    """Read an incoming message's formatting back into neutral spans.

    The inverse of ``entities``: UTF-16 offsets in, characters out, same
    vocabulary. A door that only converts outgoing formatting is half a
    door -- the id of a premium emoji someone SENT us is exactly what the
    operator's dump tool is for, and it should not have to name the vendor
    to read one.
    """
    text = str(getattr(raw, 'message', '') or '')
    out: list[Span] = []
    for entity in getattr(raw, 'entities', None) or []:
        kind, ref = _mark(entity)
        if kind:
            at = _chars(text, 0, int(getattr(entity, 'offset', 0) or 0))
            size = _chars(
                text,
                int(getattr(entity, 'offset', 0) or 0),
                int(getattr(entity, 'length', 0) or 0),
            )
            out.append(Span(kind, at, size, ref))
    return tuple(out)


def _mark(entity: object) -> tuple[str, str]:
    """Return one entity's (kind, ref); ('', '') for one we do not model."""
    emoji = getattr(entity, 'document_id', None)
    if emoji is not None:
        return EMOJI, str(emoji)
    url = getattr(entity, 'url', None)
    if url is not None:
        return LINK, str(url)
    if type(entity).__name__.endswith('Underline'):
        return UNDERLINE, ''
    return '', ''


def _chars(text: str, offset: int, length: int) -> int:
    """Length in CHARACTERS of the UTF-16 slice [offset, offset+length).

    ``errors='ignore'`` covers an offset that would split a surrogate
    pair. Telegram never sends one; a malformed entity that did would
    otherwise raise here and take the whole history read down with it.
    """
    units = text.encode(_UTF16)
    piece = units[offset * 2 : (offset + length) * 2]
    return len(piece.decode(_UTF16, errors='ignore'))


def _mine(reactions: object) -> bool:
    """Whether THIS account already reacted to the message.

    The reliable signal is the tally: Telegram sets ``chosen_order`` on
    every result the current account picked, however many others reacted
    after. ``recent_reactions`` is a short, capacity-capped list, so it is
    only the fallback for older layers.
    """
    results = getattr(reactions, 'results', None) or []
    if any(getattr(r, 'chosen_order', None) is not None for r in results):
        return True
    recent = getattr(reactions, 'recent_reactions', None) or []
    return any(getattr(r, 'my', False) for r in recent)


def _peer_stories(raw: object) -> PeerStories | None:
    """Read one feed entry into a PeerStories, or None when it is empty."""
    from telethon import utils

    peer = getattr(raw, 'peer', None)
    items = getattr(raw, 'stories', None) or []
    stories = tuple(
        Story(id=sid, date=epoch(getattr(item, 'date', None)))
        for item in items
        if (sid := int(getattr(item, 'id', 0) or 0)) > 0
    )
    if peer is None or not stories:
        return None
    return PeerStories(int(utils.get_peer_id(peer)), stories)


def epoch(value: object) -> float:
    """Return a Telethon date as a unix timestamp, 0 when unreadable.

    One converter for every date this adapter hands out -- a story's and a
    message's alike -- so a caller comparing two of them is comparing the
    same kind of number.
    """
    stamp = getattr(value, 'timestamp', None)
    if callable(stamp):
        return float(stamp())
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _event(raw: object) -> MemberEvent:
    """Read one admin-log row into a MemberEvent."""
    joined = bool(
        getattr(raw, 'joined', False) or getattr(raw, 'joined_invite', False)
    )
    return MemberEvent(
        id=int(getattr(raw, 'id', 0) or 0),
        user_id=int(getattr(raw, 'user_id', 0) or 0),
        joined=joined,
        left=bool(getattr(raw, 'left', False)),
    )


@dataclass(frozen=True)
class Login:
    """What it takes to open a session: where it lives and who we are.

    ``flood_sleep`` is the operator's knob for the behaviour described in
    ``connect`` -- how long a FloodWait is waited out rather than raised.
    """

    session: Path
    api_id: int
    api_hash: str
    flood_sleep: float = DEFAULT_FLOOD_SLEEP


def connect(login: Login) -> TelegramClient:
    """Build the client: gentle under floods, crash-safe session.

    Two account-friendliness measures live here because both entry points
    (the bot and the one-time login) need them:

    * ``flood_sleep_threshold`` well above Telethon's 60s default, so a
      FloodWait is waited out rather than raised (see the constant).
    * The SQLite session in WAL mode. The default DELETE journal is not
      crash-safe, and the watchdog turns a hang into a hard os._exit(1); a
      kill landing mid session-commit left the .session file corrupt
      ("database disk image is malformed") and forced a re-login every
      couple of weeks. WAL recovers on the next open; synchronous=NORMAL
      (safe under WAL) also trims fsync churn on the NAS.

    The cost is that the session is THREE files -- ``.session`` plus the
    ``-wal`` and ``-shm`` SQLite keeps beside it -- and the ``.session``
    alone is stale between checkpoints, so a backup that copies only it can
    be unusable. That is the trade this incident paid for. The bot's own
    state database refuses the same trade for the opposite reason; its
    ``JOURNAL`` in ``minions/userbot/core/state.py`` says why.
    """
    from telethon import TelegramClient

    client = TelegramClient(
        str(login.session),
        login.api_id,
        login.api_hash,
        flood_sleep_threshold=login.flood_sleep,
    )
    _wal(client)
    return client


def _wal(client: TelegramClient) -> None:
    """Put the session's SQLite file into WAL mode, if it has one.

    Best effort: an in-memory session has no connection to harden, and a
    Telethon internal that moved just leaves the default journal in place
    -- a slower session file, never a broken run.
    """
    conn = getattr(getattr(client.session, '_conn', None), 'execute', None)
    if conn is None:
        _LOG.warning('session: no file to harden; default journal kept')
        return
    conn('PRAGMA journal_mode=WAL')
    conn('PRAGMA synchronous=NORMAL')
    _LOG.info('session: WAL journal enabled (crash-safe on hard exit)')
