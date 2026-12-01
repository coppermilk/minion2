# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Value types and small time helpers shared across the aggregator.

Extracted from ``main`` so the dataclasses (Config, Item, Group, Posted,
Consts) and the timestamp helpers live in one dependency-free place that the
other aggregator modules can import without pulling in Telethon.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import asyncio

    from minion_core.richtext import Span


def iso(ts: float) -> str:
    """Return a unix timestamp as an ISO-8601 UTC string (second precision)."""
    return datetime.fromtimestamp(ts, tz=UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def parse_iso(text: str) -> float:
    """Return an ISO-8601 UTC string as a unix timestamp; NOW if unreadable.

    Not 0, and the difference matters: the only caller is the re-post guard,
    which asks ``now - parse_iso(post.at) <= window``. Reading a corrupt
    stamp as now makes that record look freshly posted and BLOCKS the
    re-post; reading it as 0 would make it ancient and let a duplicate
    through. A state file damaged mid-write should cost a missed post, not a
    double one, so the guard errs shut.
    """
    try:
        return datetime.fromisoformat(text).timestamp()
    except (ValueError, TypeError):
        return time.time()


# The incoming-message JSON keys, so a typo in the API can be fixed in the
# constants file (the "fields" object) without touching code.
DEFAULT_FIELDS = {
    'action': 'action',
    'caption': 'caption',
    'platform': 'platform',
    'link': 'link',
    'thumbnail': 'thumnailUrl',
    'duration': 'duration',
    # Optional: who submitted the video. Absent -> '' (one global bucket, the
    # old single-sender behaviour); present -> videos group per sender, so two
    # people's similar titles never collapse into one post.
    'username': 'username',
}
# Thumbnail key spellings seen in the wild; any is accepted (optional field).
THUMB_ALIASES = ('thumbnail', 'thumbnailUrl', 'thumnailUrl')


@dataclass(frozen=True)
class Config:
    """Runtime settings for the aggregator, all resolved from the env."""

    source: int
    targets: tuple[int, ...]
    test_target: int  # TEST_CHAT_ID: where posts go in test mode (0 = unset)
    platforms: tuple[str, ...]
    threshold: float
    timeout: float
    backfill: int
    max_duration: int
    # Do not re-post a video whose title is >= threshold similar to a recent
    # post. Guards against the source re-delivering the same video (new message
    # ids -- e.g. an upstream re-emit after the chat's auto-delete clears the
    # old ones), which the per-message-id guard cannot catch. Two windows, and
    # a match in EITHER one blocks the re-post:
    #   repost_guard      -- time window in seconds (0 disables this window).
    #   repost_guard_count -- how many of the most recent posted videos to
    #                         guard against, regardless of time (0 disables).
    # The count window is clock-independent, so it holds through restarts and
    # source floods that the time window can miss.
    repost_guard: float
    repost_guard_count: int
    # The owner signs off every post: a finished group goes to the source
    # chat as a draft, and only a reply of yes publishes it -- once, exactly
    # as drafted. Last, with a default, so positional Config(...) stays valid.
    approval: bool = False


@dataclass(frozen=True)
class Item:
    """One platform's message about a video."""

    key: str  # normalized platform, e.g. 'youtube'
    platform: str  # display name as received
    title: str
    url: str
    thumbnail: str
    duration: str
    msg_id: int
    username: str = ''  # who submitted it (optional); '' = unknown


@dataclass
class Group:
    """A set of platform items believed to be the same video."""

    title: str
    items: dict[str, Item] = field(default_factory=dict)
    msg_ids: set[int] = field(default_factory=set)
    created_at: float = field(default_factory=time.time)
    task: asyncio.Task[None] | None = None
    # Last, so positional Group(title, items, ...) calls are unchanged.
    username: str = ''  # the submitter, so groups never cross senders


@dataclass(frozen=True)
class Draft:
    """A finished post waiting for the approver's answer on the board.

    The post is kept as it was SHOWN -- text, spans, cover -- not as the
    group it came from: what goes out on yes is what the approver read,
    never a fresh render with another announce phrase or emoji.
    """

    draft_id: int  # the draft's note on the team board
    group: Group
    text: str
    spans: tuple[Span, ...]
    thumb: str


@dataclass(frozen=True)
class Posted:
    """A readable record of one video that was posted (state log + dedup)."""

    title: str
    at: float  # unix epoch, UTC -- ISO is a RENDERING, made in status.py
    links: dict[str, str]  # platform -> url
    msg_ids: list[int]  # the source messages consumed by this post


@dataclass(frozen=True)
class Comment:
    """A comment to maybe reaction: chat, thread root, message id and text."""

    chat: int
    root: int
    msg_id: int
    text: str = ''  # a snippet of what the commenter wrote (for /status)
    # Whether this account's own reaction is already sitting on it -- which
    # means the OPERATOR put it there by hand, since the bot has not acted on
    # this comment yet. It rides along from the scan (``userchat.Msg`` carries
    # it), so knowing costs nothing; dropping it here is what made a
    # hand-placed like invisible to the ledger.
    mine_reacted: bool = False
    # When it was WRITTEN, as an epoch. Rides along from the same scan, and
    # is how "we do not answer anything older than a day" is decided: the
    # scheduling horizon next to it measures from NOW, which says nothing
    # about a comment the rescan dug up from last week. 0 means the date was
    # unreadable, which reads as fresh.
    at: float = 0.0


@dataclass(frozen=True)
class Approval:
    """The approver's answer words and the lines around a draft.

    Non-ASCII, so it lives in the JSON (``texts.approval``), not here.
    ``yes`` and ``no`` are whole replies, compared lowercased and trimmed.
    """

    yes: tuple[str, ...] = ()
    no: tuple[str, ...] = ()
    # the draft's board note; {title}, {thread}, {text}, {thumb}
    board: str = ''
    posted: str = ''  # after yes went out; {title} and {posts}
    declined: str = ''  # after no; {title}
    stale: str = ''  # a yes/no to a draft that a newer one replaced
    failed: str = ''  # yes, but nothing went out; the draft stays


@dataclass(frozen=True)
class Footer:
    """The closing line of a video post: plain lead-in text, then one link.

    Empty ``text`` = no footer. Non-ASCII, so it lives in the JSON
    (``post.footer``), not here.
    """

    text: str = ''
    label: str = ''
    url: str = ''


@dataclass(frozen=True)
class Emoji:
    """One entry of the unified premium-emoji catalog.

    The whole catalog is a single JSON array, each entry tagged with the
    role it plays; this is that entry, whichever role it is. The reaction
    engine used to call the identical record a ``ReactionEmoji`` while the
    post renderer passed it around as a bare dict -- one concept wearing
    two costumes, and the dict half is what made this package unreadable
    to a type checker.

    ``id`` empty means "not a premium emoji": the ``fallback`` glyph is
    sent as plain text, which is also how an absent entry renders.
    """

    id: str = ''
    fallback: str = ''
    kind: str = ''  # love | lead | arrow | platform | reaction | like
    name: str = ''  # the platform it stands for, when kind is 'platform'
    base: float = 1.0  # a priori preference in a reaction pool
    tags: tuple[str, ...] = ()  # e.g. ('sleepy',), ('bodry', 'newyear')


@dataclass(frozen=True)
class Consts:
    """Randomizable texts and emoji for the post, loaded from JSON."""

    fields: dict[str, str]
    action_value: str
    author: str
    announce: list[str]
    love: list[Emoji]
    lead: list[Emoji]  # random premium emoji that leads the caption line
    arrow_down: list[Emoji]
    view_label: list[str]
    column_separator: str
    rows: list[list[str]]
    platform_emoji: dict[str, Emoji]
    sample_short: str
    sample_long: str
    status_help: str  # the /status legend (expected behaviour), from JSON
    help_text: str  # the /help menu (plain-language command list), from JSON
    help_hint: str  # nudge shown for an unknown /command, from JSON
    # Substrings that mark a comment as wanting a real reply (business/outreach
    # terms + any non-ASCII marks): a sticker is suppressed there, a plain
    # reaction goes instead. Non-ASCII, so it lives in the JSON, not here.
    human_words: tuple[str, ...]
    # /status icons (emoji, so JSON not source): one glyph per section --
    # title, routing, videos, reactions, greeter, users, stories, schedule,
    # services, legend -- plus the on/off dots and the bullet/arrow. A key
    # the report asks for and the file lacks renders that section bare;
    # tests/test_status.py holds the guard that keeps the two in step.
    status: dict[str, str]
    emoji_all: list[Emoji]  # the whole catalog, in file order
    # The link domain of the site's shortener (``daetotyoma.com``): every
    # video link in the post is rewritten to its trackable short address,
    # ``<network>.<domain>/<code>``, by ``core/shortlinks``. Empty = off, the
    # links go out as they arrived. Last, with a default, so the positional
    # ``Consts(...)`` constructions elsewhere stay valid.
    short_link_domain: str = ''
    # The last line of a post that carries the link grid (the "View" rows):
    # a lead-in and one link (the brands' way in, ``tg-collabs?s=tg-post``).
    # Posts without links get none. Default = off, for the same positional
    # ``Consts(...)`` reason as above.
    footer: Footer = Footer()
    approval: Approval = Approval()
