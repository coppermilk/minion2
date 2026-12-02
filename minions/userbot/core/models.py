# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Value types and small time helpers shared across the userbot.

The dataclasses (Config, Posted, Emoji, Consts) and the timestamp helper
live in one dependency-free place that the other modules can import
without pulling in Telethon.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC
from datetime import datetime


def iso(ts: float) -> str:
    """Return a unix timestamp as an ISO-8601 UTC string (second precision)."""
    return datetime.fromtimestamp(ts, tz=UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


@dataclass(frozen=True)
class Config:
    """The chats the bot works in, all resolved from the env."""

    source: int
    targets: tuple[int, ...]
    test_target: int  # TEST_CHAT_ID: where posts go in test mode (0 = unset)


@dataclass(frozen=True)
class Posted:
    """A readable record of one video that was posted (state log + dedup)."""

    title: str
    at: float  # unix epoch, UTC -- ISO is a RENDERING, made in status.py
    links: dict[str, str]  # platform -> url
    # Source messages a post consumed when this bot still collected the
    # links itself; empty for every post since (the column stays).
    msg_ids: list[int]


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
    """Texts, icons and emoji the bot shows, loaded from JSON."""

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
