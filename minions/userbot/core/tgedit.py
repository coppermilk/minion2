# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Apply an approved package of channel edits: the pure half.

Packages come from the site's feed (``/tgedit.json``, built from the
site repository's ``data/tgedit/``)::

    {"version": 1,
     "rules": {"max_deletes": 15, "min_pause_sec": 10, ...},
     "packages": [
      {"id": "475-cleanup", "author": "audience-head", "why": "one line",
       "edits": [
        {"post": 1167, "action": "edit", "old": "exact text", "new": "..."},
        {"post": 1164, "action": "link", "old": "https://a", "new": "https://b"},
        {"post": 1142, "action": "delete"},
        {"post": 1190, "action": "drop_emoji", "old": "5413595874750148652"},
        {"post": 0, "action": "desc", "new": "appended to the about"},
        {"post": 0, "action": "pin_new", "new": "a new post, pinned"},
        {"post": 1170, "action": "pin", "new": "on"},
        {"post": 0, "action": "about", "old": "the whole current about",
         "new": "the whole new about"},
        {"post": 0, "action": "dm", "old": "@username",
         "new": "one private message, plain text, up to 1000 characters"}]}]}

Approval is the merge into the site's ``main``: the site build refuses a
package that breaks this schema, so this module only parses the feed and
dry-runs every item against the post as it is NOW. It never touches the
network or Telegram, so every rule is under a test:

* **dry run first** -- ``old`` must occur in the post's current text exactly
  once, character for character; a link's ``old`` must be the address of
  at least one of its links. Anything else is skipped, never guessed;
* **limits** -- at most ``MAX_DELETES`` deletions per package (the whole
  package is refused above that) and writes ``MIN_PAUSE_SEC`` apart; the
  feed's ``rules`` may only tighten them, never loosen;
* **the feed whole or nothing** -- a feed that does not parse, has another
  ``version``, a broken package or one id twice is refused whole;
* **never touched** -- a protected address (the chat), the protected link
  rows and every premium emoji (the "watch" buttons), and any post that is
  not in the package. An edit whose fragment cuts into formatting is
  skipped rather than allowed to shift a glyph onto the wrong letter;
* **premium emoji in new text** -- the ``new`` of an edit or a pin_new may
  carry ``<tg-emoji emoji-id="ID">glyph</tg-emoji>``; it becomes a custom
  emoji entity over the glyph. An id outside the catalog (``Guard.emoji``)
  or a broken tag skips the item: it never reaches the channel as raw
  markup or as a plain glyph. A description cannot carry entities, so a
  tag there is skipped too;
* **a link on words** -- an ``edit`` may carry ``link_to``, an ``https``
  address: the words the edit writes (``new``, which must not be empty
  and carries no premium emoji, else ``link_emoji``) become a link to
  it, a real text-url entity, never raw markup. An edit whose words meet
  another link is skipped as ``formatting``;
* **italic on words** -- an ``edit`` may carry ``italic``, a list of
  ``[offset, length]`` ranges of ``new`` in UTF-16 units: each becomes a
  real italic entity (the site turns its ``{i}..{/i}`` marks into this).
  ``new`` then carries no premium emoji and the edit no ``link_to``;
* **no channel text without a premium emoji** -- a pin_new whose ``new``
  carries no tag, and an edit that writes words into a post left without
  any premium emoji, are skipped as ``no_premium_emoji`` (the channel's
  rule: every text carries an emoji of Tema's sets). An edit only
  removing words passes: it writes nothing new. A description cannot
  carry entities at all (Telegram does not take a custom emoji there),
  so the rule does not apply to it: ``about`` replaces the whole
  description with plain text, ``old`` being the current one character
  for character. The append ``desc`` stays skipped for good;
* **dropping a premium emoji** -- ``drop_emoji`` takes ``old``, the id of
  one premium emoji, and removes EVERY occurrence of it from the post
  with its glyph and one space (before it, else after); the text around it and
  every other entity stay (shifted). Only ids in ``DROPPABLE`` may go
  (widening the list is a decision, not a package); any other id is
  ``protected``. An id the post does not carry is ``not_found``; a post
  that would be left without any other premium emoji is
  ``no_premium_emoji``;
* **pin / unpin** -- ``pin`` on an existing post: ``new`` is ``on`` (pin
  without notifying) or ``off`` (unpin). The post must exist.

Offsets are UTF-16 code units, Telegram's entity unit, as in ``relink``.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from dataclasses import field
from typing import cast

from minion_core.richtext import EMOJI as EMOJI_SPAN
from minion_core.richtext import Span
from minions.userbot.core import relink

EDIT = 'edit'
DELETE = 'delete'
LINK = 'link'
DESC = 'desc'
PIN_NEW = 'pin_new'
PIN = 'pin'
ABOUT = 'about'
DROP_EMOJI = 'drop_emoji'
DM = 'dm'
ACTIONS = (EDIT, DELETE, LINK, DESC, PIN_NEW, PIN, ABOUT, DROP_EMOJI, DM)
CHANNEL_ACTIONS = (DESC, PIN_NEW, ABOUT, DM)
"""Actions with ``post`` 0: the channel itself, or a private message."""
PIN_ON, PIN_OFF = 'on', 'off'
PIN_STATES = (PIN_ON, PIN_OFF)
"""What a ``pin`` item's ``new`` says: pin the post, or unpin it."""

MAX_DELETES = 15
"""Hard ceiling on deletions per package; the config may only lower it."""
MIN_PAUSE_SEC = 10.0
"""Hard floor between two writes; the config may only raise it."""
ABOUT_LIMIT = 255
"""Telegram's limit on a channel description, in characters."""
DM_LIMIT = 1000
"""The longest private message the site's ``dm`` action may carry."""

APPLIED = 'applied'
SKIPPED = 'skipped'
ERROR = 'error'
DRY_OK = 'dry_ok'
"""Item outcomes: done, refused by a rule, failed in Telegram, would apply."""

NOT_FOUND = 'not_found'
AMBIGUOUS = 'ambiguous'
NO_POST = 'no_post'
PROTECTED = 'protected'
FORMATTING = 'formatting'
NOT_EMPTY = 'not_empty'
ALREADY = 'already'
TOO_LONG = 'too_long'
NO_RIGHTS = 'no_rights'
CONFLICT = 'conflict'
FAILED = 'failed'
MARKUP = 'markup'
LINK_EMOJI = 'link_emoji'
UNKNOWN_EMOJI = 'unknown_emoji'
NO_PREMIUM_EMOJI = 'no_premium_emoji'
"""Why an item was skipped or failed; the config maps each to words."""

EMOJI = 'emoji'
"""The entity kind of a premium (custom) emoji."""
NEW_LINK = 'new_link'
"""The entity kind of a link an edit just put on its words."""
ITALIC = 'italic'
"""The entity kind of italic an edit just put on its words."""
LINK_LIMIT = 2000
"""Longest address an edit may link to, in characters."""

DROPPABLE = frozenset({'5413595874750148652'})
"""Premium-emoji ids ``drop_emoji`` may remove: no. 51, red speech bubbles."""

_KEYS = frozenset(
    {'post', 'action', 'old', 'new', 'only_if_empty', 'link_to', 'italic'}
)
_RANGE = ('offset', 'length')
_PACKAGE_KEYS = frozenset({'id', 'author', 'why', 'edits'})
_ID = re.compile(r'[0-9]+-[a-z0-9]+(?:-[a-z0-9]+)*')
"""A package id: the number of the note it came from, a dash, a word."""
_UTF16 = 'utf-16-le'
_SPACE = b' \x00'
"""A plain space as UTF-16 little-endian bytes."""
_TAG = re.compile(
    r'<tg-emoji emoji-id="([0-9]{1,20})">([^<>]{1,16})</tg-emoji>'
)
"""One premium emoji in new text: its id and the glyph it covers."""
_ADDRESS = re.compile(r'https://[^\s<>"\'\x00-\x1f\x7f]+')
"""An address a link may point to: https, no space, quote or angle."""
_EMOJI_ID = re.compile(r'[0-9]{1,20}')
_TAG_PIECE = re.compile(r'</?tg-emoji|emoji-id=')
_USERNAME = re.compile(r'@[A-Za-z][A-Za-z0-9_]{4,31}')
"""The addressee of a ``dm``: an @username, as Telegram allows one."""
"""What is left of a tag that ``_TAG`` did not read: broken markup."""


class PackageError(ValueError):
    """The package cannot be applied at all; the message says why."""


@dataclass(frozen=True)
class Item:
    """One edit of the package, as written in its file."""

    post: int
    action: str
    old: str = ''
    new: str = ''
    only_if_empty: bool = False
    link_to: str = ''
    """An ``edit`` only: the address the words of ``new`` link to."""
    italic: tuple[tuple[int, int], ...] = ()
    """An ``edit`` only: ``(offset, length)`` ranges of ``new``, UTF-16."""


@dataclass(frozen=True)
class Outcome:
    """What happened (or would happen) to one item, and why.

    ``count`` is how many places the item changes: a ``link`` moves every
    link with its address (post 1045 has two), anything else one.
    """

    item: Item
    status: str
    reason: str = ''
    count: int = 1


@dataclass(frozen=True)
class Guard:
    """What the editor never touches, from ``engines.tgedit``."""

    urls: tuple[str, ...] = ()
    link_texts: tuple[str, ...] = ()
    emoji: frozenset[str] = frozenset()
    """The premium-emoji ids a new text may carry: the catalog."""

    def names(self, text: str) -> bool:
        """Whether ``text`` names a protected address."""
        return any(url and url in text for url in self.urls)


@dataclass(frozen=True)
class Post:
    """One post as read: text, every entity's span and kind, its links.

    ``kinds`` is parallel to ``spans`` (``EMOJI``, ``relink.HIDDEN``,
    ``relink.VISIBLE`` or anything else); ``links`` index into ``spans``.
    """

    id: int
    text: str
    spans: tuple[tuple[int, int], ...]
    kinds: tuple[str, ...]
    links: tuple[tuple[int, str], ...]
    media: bool = False
    refs: tuple[str, ...] = ()
    """Parallel to ``spans``: a premium emoji's id, else ''."""


@dataclass(frozen=True)
class PostPlan:
    """One post after the dry run: each item's outcome and the new post.

    ``text``/``spans`` are the post once every passing item is applied;
    ``urls`` maps an entity index to its new address. ``emoji`` are the
    premium emoji the edits add, ``(offset, length, id)`` in UTF-16 units
    of ``text``. ``delete`` is set when the one item is a passing deletion.
    """

    post_id: int
    outcomes: tuple[Outcome, ...]
    text: str = ''
    spans: tuple[tuple[int, int], ...] = ()
    urls: dict[int, str] = field(default_factory=dict)
    emoji: tuple[tuple[int, int, str], ...] = ()
    delete: bool = False
    links: tuple[tuple[int, int, str], ...] = ()
    """Links the edits put on words: ``(offset, length, address)``, UTF-16."""
    drop: frozenset[int] = frozenset()
    """Indexes of the post's own entities to leave out of the written post."""
    italic: tuple[tuple[int, int], ...] = ()
    """Italic the edits put on words: ``(offset, length)``, UTF-16."""

    @property
    def changes(self) -> bool:
        """Whether anything passed the dry run (a write is due)."""
        return any(one.status == DRY_OK for one in self.outcomes)


# ------------------------------------------------------------- parsing


@dataclass(frozen=True)
class Package:
    """One package file: who asked for it, why, and its edits in order."""

    id: str
    author: str
    why: str
    items: tuple[Item, ...]


def parse(raw: object) -> Package:
    """Read one package of the feed.

    Raises ``PackageError`` naming the first problem: not an object, an
    unknown key or action, a missing field, or an id that is not
    ``<number>-<word>`` (the id is what ``tgedit.json`` remembers). A
    package is applied whole or not at all, so a typo stops it before
    anything is touched.
    """
    if not isinstance(raw, dict):
        msg = 'a package is a JSON object'
        raise PackageError(msg)
    name = _id(raw.get('id'))
    unknown = set(raw) - _PACKAGE_KEYS
    if unknown:
        msg = f'{name}: unknown key(s) {sorted(unknown)}'
        raise PackageError(msg)
    author, why = _head(raw, name)
    edits = raw.get('edits')
    if not isinstance(edits, list) or not edits:
        msg = f'{name}: edits must be a non-empty list'
        raise PackageError(msg)
    try:
        items = tuple(_item(n, one) for n, one in enumerate(edits, start=1))
    except PackageError as exc:
        msg = f'{name}: {exc}'
        raise PackageError(msg) from exc
    return Package(name, author, why, items)


def _id(value: object) -> str:
    """Return a package id, ``<number>-<word>``."""
    if not isinstance(value, str) or not _ID.fullmatch(value):
        msg = f'id {value!r} must be <number>-<word>'
        raise PackageError(msg)
    return value


def _head(raw: dict[str, object], name: str) -> tuple[str, str]:
    """Return the package's (author, why)."""
    author, why = raw.get('author'), raw.get('why')
    if not isinstance(author, str) or not author.strip():
        msg = f'{name}: author must name the role that asked for it'
        raise PackageError(msg)
    if not isinstance(why, str) or not why.strip() or '\n' in why:
        msg = f'{name}: why must be one line'
        raise PackageError(msg)
    return author.strip(), why.strip()


def _fail(n: int, why: str) -> PackageError:
    """Build the error for edit ``n``."""
    return PackageError(f'edit {n}: {why}')


def _item(n: int, raw: object) -> Item:
    """Validate one edit; ``n`` numbers it in the error."""
    if not isinstance(raw, dict):
        raise _fail(n, 'not an object')
    unknown = set(raw) - _KEYS
    if unknown:
        raise _fail(n, f'unknown key(s) {sorted(unknown)}')
    item = Item(
        post=_whole(n, raw.get('post')),
        action=_action(n, raw.get('action')),
        old=_text(n, raw.get('old', '')),
        new=_text(n, raw.get('new', '')),
        only_if_empty=raw.get('only_if_empty', False) is True,
        link_to=_address(n, raw.get('link_to', '')),
        italic=_italic(n, raw.get('italic', ())),
    )
    _require(n, item)
    return item


def _whole(n: int, value: object) -> int:
    """Return a post number (0 = the channel itself)."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise _fail(n, 'post must be a whole number >= 0')
    return value


def _action(n: int, value: object) -> str:
    """Return a known action."""
    if not isinstance(value, str) or value not in ACTIONS:
        raise _fail(n, f'action {value!r} is not one of {ACTIONS}')
    return value


def _text(n: int, value: object) -> str:
    """Return an old/new field."""
    if not isinstance(value, str):
        raise _fail(n, 'old and new must be text')
    return value


def _address(n: int, value: object) -> str:
    """Return a ``link_to``: '' (none) or one https address."""
    if value == '':
        return ''
    if (
        not isinstance(value, str)
        or len(value) > LINK_LIMIT
        or not _ADDRESS.fullmatch(value)
    ):
        raise _fail(n, 'link_to must be one https address')
    return value


def _italic(n: int, value: object) -> tuple[tuple[int, int], ...]:
    """Return the ``italic`` ranges: a list of [offset, length] pairs."""
    if value == ():
        return ()
    if not isinstance(value, list) or not value:
        raise _fail(n, 'italic must be a non-empty list of [offset, length]')
    return tuple(_range(n, pair) for pair in value)


def _range(n: int, pair: object) -> tuple[int, int]:
    """Return one italic (offset, length): whole numbers, length >= 1."""
    parts = tuple(pair) if isinstance(pair, list) else ()
    bad = _fail(n, 'italic must be a list of [offset, length]')
    if len(parts) != len(_RANGE):
        raise bad
    offset, length = parts
    if not (_whole_number(offset) and _whole_number(length)):
        raise bad
    if offset < 0 or length < 1:
        raise bad
    return offset, length


def _whole_number(value: object) -> bool:
    """Whether ``value`` is an int (and not a bool)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _require(n: int, item: Item) -> None:
    """Check the fields each action needs."""
    on_channel = item.action in CHANNEL_ACTIONS
    if on_channel != (item.post == 0):
        raise _fail(
            n, f'{item.action} needs post {"0" if on_channel else ">0"}'
        )
    needs_old = item.action in {EDIT, LINK, ABOUT, DROP_EMOJI, DM}
    needs_new = item.action in {LINK, DESC, PIN_NEW, PIN, ABOUT, DM}
    if (needs_old and not item.old) or (needs_new and not item.new):
        raise _fail(n, f'{item.action} needs a non-empty old/new')
    if item.action == PIN and item.new not in PIN_STATES:
        raise _fail(n, f'pin needs new to be one of {PIN_STATES}')
    _require_drop(n, item)
    _require_dm(n, item)
    if item.link_to and (item.action != EDIT or not item.new):
        raise _fail(n, 'link_to goes with an edit that has a new text')
    _require_italic(n, item)


def _require_italic(n: int, item: Item) -> None:
    """Check ``italic``: an edit with new words, no link, ranges inside."""
    if not item.italic:
        return
    if item.action != EDIT or not item.new or item.link_to:
        raise _fail(n, 'italic goes with an edit that has a new text')
    if any(o + size > _units(item.new) for o, size in item.italic):
        raise _fail(n, 'italic range lies outside new')


def _require_dm(n: int, item: Item) -> None:
    """Check a ``dm``: ``old`` is the addressee's @username."""
    if item.action == DM and not _USERNAME.fullmatch(item.old):
        raise _fail(n, 'dm needs old to be an @username')


def _require_drop(n: int, item: Item) -> None:
    """Check a ``drop_emoji``: ``old`` is an emoji id and ``new`` is empty."""
    if item.action == DROP_EMOJI and (
        item.new or not _EMOJI_ID.fullmatch(item.old)
    ):
        raise _fail(n, 'drop_emoji needs old = an emoji id and no new')


def check_limits(items: tuple[Item, ...], max_deletes: int) -> None:
    """Refuse a package with more deletions than allowed (whole package)."""
    cap = min(max(0, max_deletes), MAX_DELETES)
    deletes = sum(1 for one in items if one.action == DELETE)
    if deletes > cap:
        msg = f'{deletes} deletions in one package, at most {cap}'
        raise PackageError(msg)


# ----------------------------------------------------------------- feed


FEED_VERSION = 1
"""The one feed layout this engine reads; any other is refused whole."""


class FeedError(ValueError):
    """The feed is refused whole; the message says why."""


@dataclass(frozen=True)
class Rules:
    """The feed's limits; ``tighten`` keeps the stricter of them and ours."""

    max_deletes: int = MAX_DELETES
    min_pause_sec: float = MIN_PAUSE_SEC

    def tighten(self, max_deletes: int, pause_sec: float) -> Rules:
        """Return the stricter of these rules and ``(max_deletes, pause)``.

        Never looser than the hard limits, whatever either side says.
        """
        return Rules(
            max_deletes=max(
                0, min(self.max_deletes, max_deletes, MAX_DELETES)
            ),
            min_pause_sec=max(self.min_pause_sec, pause_sec, MIN_PAUSE_SEC),
        )


@dataclass(frozen=True)
class Feed:
    """The feed: its limits and every package in it, in order."""

    rules: Rules
    packages: tuple[Package, ...]


def parse_feed(text: str) -> Feed:
    """Read the feed's text; raise ``FeedError`` on any problem.

    The site build checks the same schema, so a problem here means the
    two drifted apart: nothing is applied until a reviewed fix ships.
    """
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        msg = f'the feed does not parse: {exc.msg} at {exc.pos}'
        raise FeedError(msg) from exc
    if not isinstance(raw, dict):
        msg = 'the feed is not a JSON object'
        raise FeedError(msg)
    version = raw.get('version')
    if version != FEED_VERSION or isinstance(version, bool):
        msg = f'feed version {version!r}, this engine reads {FEED_VERSION}'
        raise FeedError(msg)
    packages = _packages(raw.get('packages'))
    return Feed(_rules(raw.get('rules', {})), packages)


def _packages(rows: object) -> tuple[Package, ...]:
    """Read the feed's packages; one bad package or a twice id refuses all."""
    if not isinstance(rows, list):
        msg = 'the feed has no packages list'
        raise FeedError(msg)
    try:
        packages = tuple(parse(one) for one in rows)
    except PackageError as exc:
        msg = f'the feed carries a broken package: {exc}'
        raise FeedError(msg) from exc
    ids = [one.id for one in packages]
    twice = sorted({one for one in ids if ids.count(one) > 1})
    if twice:
        msg = f'the feed carries id(s) {twice} more than once'
        raise FeedError(msg)
    return packages


def _rules(raw: object) -> Rules:
    """Read the feed's ``rules``; a missing limit keeps the hard one."""
    if not isinstance(raw, dict):
        msg = 'the feed rules are not an object'
        raise FeedError(msg)
    deletes = raw.get('max_deletes', MAX_DELETES)
    pause = raw.get('min_pause_sec', MIN_PAUSE_SEC)
    if not isinstance(deletes, int) or isinstance(deletes, bool):
        msg = f'feed rules: max_deletes {deletes!r} is not a whole number'
        raise FeedError(msg)
    if not isinstance(pause, (int, float)) or isinstance(pause, bool):
        msg = f'feed rules: min_pause_sec {pause!r} is not a number'
        raise FeedError(msg)
    return Rules(max_deletes=deletes, min_pause_sec=float(pause))


# --------------------------------------------------------------- markup


class MarkupError(ValueError):
    """A new text's premium emoji cannot be sent; ``reason`` says why."""

    def __init__(self, reason: str) -> None:
        """Keep the skip reason (``MARKUP`` or ``UNKNOWN_EMOJI``)."""
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Markup:
    """A new text read from its tags: the plain text and its emoji runs.

    ``spans`` count Python characters (``richtext``), as a send expects.
    """

    text: str
    spans: tuple[Span, ...] = ()


def read_markup(new: str, known: frozenset[str]) -> Markup:
    """Turn ``<tg-emoji>`` tags into plain text plus premium-emoji spans.

    Raises ``MarkupError``: ``UNKNOWN_EMOJI`` for an id not in ``known``
    (Telegram would show a hole, or refuse), ``MARKUP`` for a tag it cannot
    read -- either way the item is skipped, never sent half-converted.
    """
    parts: list[str] = []
    spans: list[Span] = []
    cursor = 0
    for match in _TAG.finditer(new):
        ident, glyph = match.group(1), match.group(2)
        if ident not in known:
            raise MarkupError(UNKNOWN_EMOJI)
        parts.append(new[cursor : match.start()])
        at = sum(len(one) for one in parts)
        spans.append(Span(EMOJI_SPAN, at, len(glyph), ident))
        parts.append(glyph)
        cursor = match.end()
    parts.append(new[cursor:])
    text = ''.join(parts)
    if _TAG_PIECE.search(text):
        raise MarkupError(MARKUP)
    return Markup(text, tuple(spans))


# -------------------------------------------------------------- dry run


def _units(text: str) -> int:
    """Length of ``text`` in UTF-16 code units."""
    return len(text.encode(_UTF16)) // 2


def _overlaps(span: tuple[int, int], where: tuple[int, int]) -> bool:
    """Whether a span shares a unit with the (offset, length) ``where``."""
    (offset, length), (at, size) = span, where
    return offset < at + size and at < offset + length


def _inside(span: tuple[int, int], where: tuple[int, int]) -> bool:
    """Whether the (offset, length) ``where`` lies wholly inside ``span``."""
    (offset, length), (at, size) = span, where
    return offset <= at and at + size <= offset + length


@dataclass
class _Draft:
    """A post being edited in memory, item by item."""

    post: Post
    guard: Guard
    text: str = ''
    spans: list[tuple[int, int]] = field(default_factory=list)
    kinds: list[str] = field(default_factory=list)
    urls: dict[int, str] = field(default_factory=dict)
    added: dict[int, str] = field(default_factory=dict)
    """Entity index -> id of a premium emoji an edit added."""
    linked: dict[int, str] = field(default_factory=dict)
    """Entity index -> address of a link an edit put on its words."""
    slanted: set[int] = field(default_factory=set)
    """Indexes of the italic entities an edit put on its words."""
    dropped: set[int] = field(default_factory=set)
    """Indexes of the post's own emoji a ``drop_emoji`` removed."""

    def __post_init__(self) -> None:
        """Start from the post as read."""
        self.text = self.post.text
        self.spans = list(self.post.spans)
        self.kinds = list(self.post.kinds)

    def emoji(self) -> tuple[tuple[int, int, str], ...]:
        """Return the added emoji as (offset, length, id), in UTF-16."""
        return tuple(
            (*self.spans[i], ident) for i, ident in self.added.items()
        )

    def italics(self) -> tuple[tuple[int, int], ...]:
        """Return the added italic as (offset, length), in UTF-16."""
        return tuple(self.spans[i] for i in sorted(self.slanted))

    def links(self) -> tuple[tuple[int, int, str], ...]:
        """Return the added links as (offset, length, address), in UTF-16."""
        return tuple((*self.spans[i], url) for i, url in self.linked.items())

    def shown(self, index: int) -> str:
        """Return the text an entity currently covers."""
        offset, length = self.spans[index]
        units = self.text.encode(_UTF16)
        return units[offset * 2 : (offset + length) * 2].decode(
            _UTF16, errors='ignore'
        )

    def url(self, index: int, read: str) -> str:
        """Return a link entity's current address."""
        if self.kinds[index] == relink.VISIBLE:
            return self.shown(index)
        return self.urls.get(index, read)

    def locked(self, index: int) -> bool:
        """Whether an entity is never touched: emoji or a protected link."""
        kind = self.kinds[index]
        if kind == EMOJI:
            return True
        links = dict(self.post.links)
        if index not in links:
            return False
        shown = self.shown(index)
        return self.guard.names(self.url(index, links[index])) or any(
            word and word in shown for word in self.guard.link_texts
        )

    def splice(self, where: tuple[int, int], new: str) -> None:
        """Replace the (offset, length) ``where``, shifting every span."""
        got = relink.splice(
            relink.Edit(self.text, tuple(self.spans)), where, new
        )
        self.text, self.spans = got.text, list(got.spans)

    def edit(self, item: Item) -> str:
        """Dry-run and apply one text edit; return '' or why it is skipped."""
        new = self._words(item)
        if isinstance(new, str):
            return new
        count = self.text.count(item.old)
        if count != 1:
            return NOT_FOUND if count == 0 else AMBIGUOUS
        where = (
            _units(self.text[: self.text.index(item.old)]),
            _units(item.old),
        )
        why = (
            self._cuts(where, removes=not new.text)
            or self._nested(where, item.link_to)
            or self._bare(new)
        )
        if not why:
            self.splice(where, new.text)
            self._decorate(where[0], new)
            if item.link_to:
                self._enlink(where[0], new.text, item.link_to)
            self._enslant(where[0], item.italic)
        return why

    def _words(self, item: Item) -> Markup | str:
        """Return the new words read from their tags, or why it is skipped."""
        guard = self.guard
        if any(map(guard.names, (item.old, item.new, item.link_to))):
            return PROTECTED
        try:
            new = read_markup(item.new, guard.emoji)
        except MarkupError as exc:
            return exc.reason
        # a link covers words, not a premium emoji
        if item.link_to and new.spans:
            return LINK_EMOJI
        # italic ranges count the plain words: emoji in them would shift them
        return FORMATTING if item.italic and new.spans else new

    def _nested(self, where: tuple[int, int], url: str) -> str:
        """Return ``FORMATTING`` when a link would meet another link.

        A link on words that sit in, touch or swallow another link (one
        of the post's or one an earlier edit added) cannot be sent.
        """
        if not url:
            return ''
        for index, span in enumerate(self.spans):
            kind = self.kinds[index]
            if kind in {relink.HIDDEN, relink.VISIBLE, NEW_LINK} and (
                _overlaps(span, where)
            ):
                return FORMATTING
        return ''

    def _enlink(self, at: int, text: str, url: str) -> None:
        """Add the link entity over the words just spliced in at ``at``.

        Added after the splice, like an emoji: later edits shift it, and
        ``_nested`` keeps another link off it.
        """
        self.spans.append((at, _units(text)))
        self.kinds.append(NEW_LINK)
        self.linked[len(self.spans) - 1] = url

    def _enslant(self, at: int, ranges: tuple[tuple[int, int], ...]) -> None:
        """Add the italic entities over the words just spliced in at ``at``.

        Added after the splice, like a link: later edits shift them, and
        ``_cuts`` keeps a cut from crossing their edges.
        """
        for offset, length in ranges:
            self.spans.append((at + offset, length))
            self.kinds.append(ITALIC)
            self.slanted.add(len(self.spans) - 1)

    def _bare(self, new: Markup) -> str:
        """Return ``NO_PREMIUM_EMOJI`` when ``new`` would leave the post bare.

        Words written into a post that has no premium emoji and brings
        none break the channel's rule; removing words writes nothing. The
        post's own emoji are locked, so no edit can strip them later.
        """
        if new.text and not new.spans and EMOJI not in self.kinds:
            return NO_PREMIUM_EMOJI
        return ''

    def _decorate(self, at: int, new: Markup) -> None:
        """Add the premium emoji of text just spliced in at unit ``at``.

        Added after the splice, so they are not shifted by it; later edits
        shift them like any entity, and ``locked`` keeps them untouched.
        """
        for span in new.spans:
            offset = at + _units(new.text[: span.at])
            glyph = new.text[span.at : span.at + span.length]
            self.spans.append((offset, _units(glyph)))
            self.kinds.append(EMOJI)
            self.added[len(self.spans) - 1] = span.ref

    def _cuts(self, where: tuple[int, int], *, removes: bool) -> str:
        """Return why replacing ``where`` would break an entity, or ''.

        A fragment may sit inside an entity (a word inside bold) or clear
        of it; one that cuts across an entity's edge, swallows a whole
        entity, or touches a locked one is refused.
        """
        for index, span in enumerate(self.spans):
            if not _overlaps(span, where):
                continue
            if self.locked(index):
                return PROTECTED
            if not _inside(span, where) or (span == where and removes):
                return FORMATTING
        return ''

    def drop_emoji(self, item: Item) -> str:
        """Dry-run and apply one ``drop_emoji``; '' or why it is skipped.

        All occurrences go or none: a single one that cannot be cut cleanly
        skips the item, so a post is never left half done.
        """
        hits = self._drop_targets(item)
        if isinstance(hits, str):
            return hits
        cuts: list[tuple[int, int]] = []
        for index in hits:
            cut = self._glyph_cut(index)
            if isinstance(cut, str):
                return cut
            cuts.append(cut)
        # right to left, so an earlier cut's offsets are still valid
        for index, where in sorted(
            zip(hits, cuts, strict=True),
            key=lambda pair: pair[1],
            reverse=True,
        ):
            self.splice(where, '')
            self.dropped.add(index)
        return ''

    def _drop_targets(self, item: Item) -> list[int] | str:
        """Return the entities a ``drop_emoji`` removes, or why not."""
        if item.old not in DROPPABLE:
            return PROTECTED
        hits = [
            i
            for i, ref in enumerate(self.post.refs)
            if ref == item.old
            and self.kinds[i] == EMOJI
            and i not in self.dropped
        ]
        if not hits:
            return NOT_FOUND
        kept = (
            i
            for i, kind in enumerate(self.kinds)
            if kind == EMOJI and i not in self.dropped and i not in hits
        )
        return hits if next(kept, None) is not None else NO_PREMIUM_EMOJI

    def _glyph_cut(self, index: int) -> tuple[int, int] | str:
        """Return what one emoji's removal cuts, or why it cannot be cut.

        The cut is the glyph plus one space: the one before it, else (the
        emoji opens a line) the one after it.
        """
        offset, length = self.spans[index]
        units = self.text.encode(_UTF16)
        before = offset > 0 and units[(offset - 1) * 2 : offset * 2] == _SPACE
        after = (
            units[(offset + length) * 2 : (offset + length + 1) * 2] == _SPACE
        )
        if before:
            where = (offset - 1, length + 1)
        else:
            where = (offset, length + 1 if after else length)
        return self._clash(where, index) or where

    def _clash(self, where: tuple[int, int], own: int) -> str:
        """Return why another entity forbids cutting ``where``, or ''.

        An entity may hold the cut whole (bold around it) or stay clear of
        it; one the cut crosses or swallows, or a locked one, refuses it.
        """
        near = [
            i
            for i, span in enumerate(self.spans)
            if i != own and i not in self.dropped and _overlaps(span, where)
        ]
        if any(self.locked(i) for i in near):
            return PROTECTED
        crossing = (
            not _inside(self.spans[i], where) or self.spans[i] == where
            for i in near
        )
        return FORMATTING if any(crossing) else ''

    def link(self, item: Item) -> tuple[str, int]:
        """Dry-run and apply one address change: ('', links moved) or why.

        Every link whose address is exactly ``old`` moves; unlike a text
        fragment, two equal addresses are one target, not an ambiguity.
        """
        if self.guard.names(item.old) or self.guard.names(item.new):
            return PROTECTED, 0
        hits = [
            i for i, read in self.post.links if self.url(i, read) == item.old
        ]
        if not hits:
            return NOT_FOUND, 0
        if any(self.locked(i) for i in hits):
            return PROTECTED, 0
        for index in sorted(hits, key=lambda i: self.spans[i], reverse=True):
            self._readdress(index, item.new)
        return '', len(hits)

    def _readdress(self, index: int, new: str) -> None:
        """Point one link at ``new``: a visible one changes its text too."""
        if self.kinds[index] == relink.VISIBLE:
            self.splice(self.spans[index], new)
        else:
            self.urls[index] = new


def plan_post(
    post: Post | None, items: tuple[Item, ...], guard: Guard
) -> PostPlan:
    """Dry-run every item of ONE post against its current state.

    Items apply in package order to the post as the earlier ones left it,
    so two fragments of the same post both land. A deletion must be the
    post's only item: deleting and editing one post is a contradiction.
    """
    if post is None:
        return _skip(items, NO_POST)
    if any(one.action == DELETE for one in items):
        if len(items) > 1:
            return _skip(items, CONFLICT)
        return _plan_delete(post, items[0], guard)
    draft = _Draft(post, guard)
    outcomes: list[Outcome] = []
    for item in items:
        why, count = _run(draft, item)
        outcomes.append(
            Outcome(item, SKIPPED, why)
            if why
            else Outcome(item, DRY_OK, count=count)
        )
    return PostPlan(
        post.id,
        tuple(outcomes),
        draft.text,
        tuple(draft.spans[: len(post.spans)]),
        draft.urls,
        draft.emoji(),
        links=draft.links(),
        drop=frozenset(draft.dropped),
        italic=draft.italics(),
    )


def _run(draft: _Draft, item: Item) -> tuple[str, int]:
    """Dry-run one item of a post: (why it is skipped or '', places moved)."""
    if item.action == EDIT:
        return draft.edit(item), 1
    if item.action == DROP_EMOJI:
        return draft.drop_emoji(item), 1
    return draft.link(item)


def _plan_delete(post: Post, item: Item, guard: Guard) -> PostPlan:
    """Dry-run one deletion."""
    names = guard.names(post.text) or any(
        guard.names(url) for _, url in post.links
    )
    if names:
        return _skip((item,), PROTECTED)
    if item.only_if_empty and (post.text.strip() or post.media):
        return _skip((item,), NOT_EMPTY)
    return PostPlan(post.id, (Outcome(item, DRY_OK),), delete=True)


def _skip(items: tuple[Item, ...], reason: str) -> PostPlan:
    """Return a plan that skips every item of one post for one reason."""
    return PostPlan(
        items[0].post, tuple(Outcome(one, SKIPPED, reason) for one in items)
    )


def plan_about(about: str, item: Item, guard: Guard) -> tuple[str, str]:
    """Dry-run a description append: always ('', why).

    A description is plain text: premium-emoji markup there is skipped,
    and text without it breaks the channel's premium-emoji rule -- so no
    append passes. The reasons checked first still say what else is wrong
    with it (protected, already there, too long).
    """
    if guard.names(item.new):
        return '', PROTECTED
    if _TAG_PIECE.search(item.new):
        return '', MARKUP
    if about.endswith(item.new):
        return '', ALREADY
    after = about + item.new
    if len(after) > ABOUT_LIMIT:
        return '', TOO_LONG
    return '', NO_PREMIUM_EMOJI


def plan_about_set(about: str, item: Item, guard: Guard) -> str:
    """Dry-run a whole new description: '' when it may be written, else why.

    ``item.old`` must be the current description exactly (the journal keeps
    it, so the change can be rolled back by writing ``old`` again). It is
    plain text: Telegram takes no entities there, so the channel's
    premium-emoji rule does not apply to it.
    """
    problems = (
        (guard.names(item.new), PROTECTED),
        (bool(_TAG_PIECE.search(item.new)), MARKUP),
        (about == item.new, ALREADY),
        (about != item.old, NOT_FOUND),
        (len(item.new) > ABOUT_LIMIT, TOO_LONG),
    )
    return next((why for hit, why in problems if hit), '')


def plan_dm(item: Item, guard: Guard) -> str:
    """Dry-run a private message: '' when it may go out, else why not.

    The text goes out as it is written: plain, no premium-emoji markup.
    """
    problems = (
        (bool(_TAG_PIECE.search(item.new)), MARKUP),
        (guard.names(item.new), PROTECTED),
        (len(item.new) > DM_LIMIT, TOO_LONG),
    )
    return next((why for hit, why in problems if hit), '')


def plan_pin(recent: list[str], item: Item, guard: Guard) -> str:
    """Dry-run a new pinned post: '' when it may go out, else why not.

    ``recent`` are plain texts, so the post is compared without its tags;
    what goes out is ``read_markup(item.new, guard.emoji)``.
    """
    if guard.names(item.new):
        return PROTECTED
    try:
        new = read_markup(item.new, guard.emoji)
    except MarkupError as exc:
        return exc.reason
    if not new.spans:
        return NO_PREMIUM_EMOJI
    if new.text.strip() in {one.strip() for one in recent}:
        return ALREADY
    return ''


def by_post(items: tuple[Item, ...]) -> dict[int, tuple[Item, ...]]:
    """Group the edit/link/delete items by post, in order.

    Channel items and pins are written by their own steps.
    """
    out: dict[int, list[Item]] = {}
    for item in items:
        if item.action not in CHANNEL_ACTIONS and item.action != PIN:
            out.setdefault(item.post, []).append(item)
    return {post: tuple(group) for post, group in out.items()}


# --------------------------------------------------------------- report


def report(outcomes: list[Outcome], labels: dict[str, str]) -> list[str]:
    """Render ``post N . action -> outcome (reason)``, one line per item.

    An item that changed more than one place adds ``, replaced N``.
    ``labels`` maps the status and reason codes to the words the log
    shows; a code without a label is shown as is.
    """
    lines: list[str] = []
    for one in outcomes:
        where = (
            labels.get('channel', 'channel')
            if one.item.post == 0
            else (f'{labels.get("post", "post")} {one.item.post}')
        )
        said = labels.get(one.status, one.status)
        why = f' ({labels.get(one.reason, one.reason)})' if one.reason else ''
        times = (
            f', {labels.get("replaced", "replaced")} {one.count}'
            if one.count > 1
            else ''
        )
        lines.append(f'{where} . {one.item.action} -> {said}{why}{times}')
    return lines


def tally(outcomes: list[Outcome]) -> dict[str, int]:
    """Count the outcomes by status, for the report's first line."""
    out: dict[str, int] = {}
    for one in outcomes:
        out[one.status] = out.get(one.status, 0) + 1
    return out


REPORT_VERSION = 1
REPORT_LIMIT = 3900
"""Characters (UTF-16 units, as JS counts) the report may take: the site
keeps 4000 of a version report's ``details`` and cuts the rest, which
would no longer be JSON."""


def _js_length(value: object) -> int:
    """Length of ``JSON.stringify(value)`` in JS: UTF-16 code units."""
    text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    return len(text.encode('utf-16-le')) // 2


def _iso(at: object) -> str:
    """Render a journal row's epoch as UTC ISO-8601 (``''`` if absent)."""
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        return ''
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(at))


def _pass_key(row: dict[str, object]) -> tuple[str, str] | None:
    """Return (package, mode) of an outcome or refusal row, else None."""
    package, mode = row.get('package'), row.get('mode')
    if row.get('what') not in {'outcome', 'refused'}:
        return None
    if not isinstance(package, str) or mode not in {'dry', 'on'}:
        return None
    return package, str(mode)


def _add_row(one: dict[str, object], row: dict[str, object]) -> None:
    """Add one journal row to its package's pass."""
    one['at'] = _iso(row.get('at')) or one['at']
    if row.get('what') == 'refused':
        one['refused'] = str(row.get('why', ''))[:200]
        return
    item = [row.get('post'), row.get('action'), row.get('status')]
    if row.get('reason'):
        item.append(row.get('reason'))
    cast('list[object]', one['items']).append(item)


def _passes(rows: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    """Fold the journal into one pass per package: ``on`` beats ``dry``.

    A package is handled once per mode (``tgedit.json``), so its rows of
    one mode are one pass; the ``on`` pass is what the channel got, and a
    dry row after it changes nothing.
    """
    out: dict[str, dict[str, object]] = {}
    for row in rows:
        key = _pass_key(row)
        if key is None:
            continue
        package, mode = key
        one = out.get(package)
        if one is None or (one['mode'], mode) == ('dry', 'on'):
            one = {'id': package, 'mode': mode, 'at': '', 'items': []}
            out[package] = one
        if one['mode'] == mode:
            _add_row(one, row)
    return out


def summary(rows: list[dict[str, object]], now: float) -> dict[str, object]:
    """Return the engine's report for the site from the journal's rows.

    ``{v, generated_at, packages: [{id, mode, at, items: [[post, action,
    status, reason?]], refused?}]}``, newest package first. The site
    takes a package handled ``on`` out of its feed and shows its items:
    applied in the archive, skipped and failed with the reason. Oldest
    packages are dropped until it fits ``REPORT_LIMIT`` (the site keeps
    the earlier reports, so a dropped package stays known there), and
    ``dropped`` says how many.
    """
    packages = sorted(
        _passes(rows).values(), key=lambda one: str(one['at']), reverse=True
    )
    body: dict[str, object] = {
        'v': REPORT_VERSION,
        'generated_at': _iso(now),
        'packages': packages,
    }
    dropped = 0
    while _js_length(body) > REPORT_LIMIT and packages:
        packages.pop()
        dropped += 1
        body['dropped'] = dropped
    return body
