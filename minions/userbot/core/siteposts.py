# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The site's approved posts: the feed in, a message to send out.

Pure, no I/O: ``glue/aggregator.py`` reads the feed and sends what this
module returns.

The way (daetotyoma.com task 421): the site composes the whole post about
a new video -- the announce phrase, the title, the short links, the cover
-- and its approver says yes there. The public feed
``/post-approvals.json`` lists only approved posts. This bot publishes
each one once, exactly as written: it composes nothing, picks nothing and
sends nothing back to the site.

The text carries five tags and nothing else:

* ``<tg-emoji emoji-id="...">X</tg-emoji>`` -- a premium emoji, ``X``
  being the glyph a client without premium shows;
* ``<a href="...">label</a>`` -- a hidden link, underlined as every link
  of the channel's posts is;
* ``<i>words</i>`` and ``<b>words</b>`` -- italic and bold words, plain
  text inside: they do not nest and do not wrap another tag;
* ``<blockquote>words</blockquote>`` -- a quote, at most one per post,
  plain text inside: it does not nest and does not wrap another tag.

Everything else is literal, with ``&amp;``, ``&lt;`` and ``&gt;`` standing
for the three characters. A text with any other tag is refused rather
than published with the tag showing.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from dataclasses import replace
from datetime import datetime

from minion_core.richtext import BLOCKQUOTE
from minion_core.richtext import BOLD
from minion_core.richtext import EMOJI
from minion_core.richtext import ITALIC
from minion_core.richtext import LINK
from minion_core.richtext import UNDERLINE
from minion_core.richtext import Span
from minions.userbot.engines.premium_emoji import PremiumMessage

FEED_VERSION = 2
# The closed channel of Tema's drafts; a feed post may name one of its
# messages (``draft``) whose photo or file goes out with the post.
DRAFT_CHAT = 'draft_tg'
# Telegram's limits for a poll; the site checks the same before approval.
QUESTION_MAX = 255
OPTION_MAX = 100
OPTIONS_MIN, OPTIONS_MAX = 2, 10
_KEY_RE = re.compile(r'[a-z0-9-]{1,64}')
_TAG_RE = re.compile(
    r'<tg-emoji emoji-id="(?P<id>\d+)">(?P<glyph>[^<]*)</tg-emoji>'
    r'|<a href="(?P<url>[^"<>]*)">(?P<label>[^<]*)</a>'
    r'|<(?P<style>[ib])>(?P<words>[^<]+)</(?P=style)>'
    r'|<blockquote>(?P<quote>[^<]+)</blockquote>'
)


@dataclass(frozen=True)
class PosterParams:
    """Where the approved posts come from and how they are read."""

    feed_url: str = ''  # the site's /post-approvals.json; '' = off
    poll_sec: float = 300.0
    # An approval older than this is never published: a bot that lost its
    # memory must not replay the feed's whole history into the channel.
    max_age_sec: float = 259200.0
    # Put a post that is approved for a later hour into Telegram's own
    # scheduled messages (site task 784). Off until the owner says yes.
    native_schedule: bool = False


@dataclass(frozen=True)
class SitePoll:
    """An approved poll: anonymous, one answer, no quiz -- only these."""

    question: str
    options: tuple[str, ...]


@dataclass(frozen=True)
class SitePost:
    """One approved post: its key, the text to send, the cover, when.

    A poll (feed ``kind`` ``poll``) carries ``poll`` and no text. A post
    made from a draft carries ``draft_msg``, the id of its message in
    ``DRAFT_CHAT``; 0 = none. Such a post may have an empty ``markup``: the
    picture goes out without a caption. ``draft_single`` says that message
    goes out alone even when it is a frame of an album (feed
    ``draft.single``). ``draft_more`` names further messages of
    ``DRAFT_CHAT`` that go out with it as one album, in that order (feed
    ``draft.more``).
    """

    key: str
    title: str
    markup: str
    links: dict[str, str]
    cover: str  # '' = no cover, the post goes out as text
    approved_at: float  # epoch; 0 when the feed's date is unreadable
    poll: SitePoll | None = None
    draft_msg: int = 0
    draft_single: bool = False
    draft_more: tuple[int, ...] = ()
    # The post's first comment, in the post's own markup; '' = none.
    comment: str = ''
    # A picture for the first comment: a message of DRAFT_CHAT; 0 = none.
    comment_draft_msg: int = 0
    # When the post may go out (epoch); None = as soon as it is approved.
    publish_at: float | None = None
    # The feed carried a publish_at that is not a date with a zone: the
    # post is held back, since its hour is unknown.
    publish_at_unreadable: bool = False

    @property
    def nativable(self) -> bool:
        """Whether Telegram's own scheduler may hold this post.

        Not a poll, and not a post with a first comment: the comment is
        sent by this bot after the post, which a message queued inside
        Telegram cannot trigger. Those stay with the site's schedule.
        """
        return (
            self.poll is None
            and not self.comment
            and not self.comment_draft_msg
            and self.publish_at is not None
        )


def parse_feed(raw: str) -> list[SitePost]:
    """Read ``/post-approvals.json``, oldest approval first.

    ValueError when the document is not that feed. An item without a key,
    or with neither a text nor a draft's photo, is skipped: one broken item
    must not hold back the rest.
    """
    return _read(raw, 'posts')


def parse_scheduled(raw: str) -> list[SitePost]:
    """Read the feed's ``scheduled`` list: approved, hour still ahead.

    Same items as ``posts``. A feed without the key (an older site) has
    none, which is not an error.
    """
    return _read(raw, 'scheduled')


def _read(raw: str, field: str) -> list[SitePost]:
    """Return the items of one list of the feed, oldest approval first."""
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get('version') != FEED_VERSION:
        msg = f'not a post-approvals feed (version {FEED_VERSION})'
        raise ValueError(msg)
    items = data.get(field)
    posts = [
        post
        for item in (items if isinstance(items, list) else [])
        if isinstance(item, dict) and (post := _post(item)) is not None
    ]
    return sorted(posts, key=lambda p: p.approved_at)


def _post(item: dict[str, object]) -> SitePost | None:
    """Return one feed item as a SitePost; None when it is not one."""
    key, text = item.get('id'), item.get('text')
    if not isinstance(key, str) or not _KEY_RE.fullmatch(key):
        return None
    post = _body_post(key, text, item)
    if post is None or item.get('publish_at') is None:
        return post  # a null is the same as no field
    when = _publish_epoch(item['publish_at'])
    return replace(post, publish_at=when, publish_at_unreadable=when is None)


def _body_post(
    key: str, text: object, item: dict[str, object]
) -> SitePost | None:
    """Return the post or poll an item describes, without its schedule."""
    if item.get('kind') == 'poll':
        return _poll_post(key, item)
    draft_msg = _draft_msg(item.get('draft'))
    # A photo may go out with no words; a post with neither is no post.
    if not isinstance(text, str) or not (text or draft_msg):
        return None
    links = item.get('links')
    cover = item.get('cover')
    comment = item.get('comment')
    return SitePost(
        key=key,
        title=str(item.get('title') or ''),
        markup=text,
        links={
            str(net): url
            for net, url in (links if isinstance(links, dict) else {}).items()
            if isinstance(url, str) and url.startswith('https://')
        },
        cover=cover
        if isinstance(cover, str) and cover.startswith('https://')
        else '',
        approved_at=_epoch(item.get('approved_at')),
        draft_msg=draft_msg,
        draft_single=_draft_single(item.get('draft')),
        draft_more=_draft_more(item.get('draft')),
        comment=comment if isinstance(comment, str) else '',
        comment_draft_msg=_message_id(item.get('comment_draft_msg_id')),
    )


def _draft_msg(draft: object) -> int:
    """Message id from the feed's ``draft``; 0 unless it names DRAFT_CHAT."""
    if not isinstance(draft, dict) or draft.get('chat') != DRAFT_CHAT:
        return 0
    msg_id = draft.get('msg_id')
    if not isinstance(msg_id, int) or isinstance(msg_id, bool):
        return 0
    return max(msg_id, 0)


def _draft_single(draft: object) -> bool:
    """Whether the feed's ``draft`` names one frame, not its whole album.

    Only the JSON ``true`` counts, and only on a draft that names a
    message: anything else keeps the album whole, as before the flag.
    """
    return (
        _draft_msg(draft) > 0
        and isinstance(draft, dict)
        and draft.get('single') is True
    )


def _draft_more(draft: object) -> tuple[int, ...]:
    """Return the further frames the feed's ``draft`` names.

    They count only on a single frame (``single: true``): a whole album
    already brings its frames. Each id once, never the draft's own, in
    the feed's order; the album's size is cut where it is sent.
    """
    if not _draft_single(draft) or not isinstance(draft, dict):
        return ()
    more = draft.get('more')
    seen = {_draft_msg(draft)}
    kept: list[int] = []
    for value in more if isinstance(more, list) else []:
        msg_id = _message_id(value)
        if msg_id and msg_id not in seen:
            seen.add(msg_id)
            kept.append(msg_id)
    return tuple(kept)


def _message_id(value: object) -> int:
    """Message id from a feed number; 0 when it is not a positive integer."""
    if not isinstance(value, int) or isinstance(value, bool):
        return 0
    return max(value, 0)


def _poll_post(key: str, item: dict[str, object]) -> SitePost | None:
    """Return a ``kind: poll`` item as a SitePost; None when it is unsound.

    Out-of-limit or malformed polls are skipped, not trimmed: the site
    approved exactly this wording, so anything else must not go out.
    """
    question, options = item.get('question'), item.get('options')
    if not isinstance(question, str) or not 0 < len(question) <= QUESTION_MAX:
        return None
    if (
        not isinstance(options, list)
        or not OPTIONS_MIN <= len(options) <= OPTIONS_MAX
        or not all(
            isinstance(o, str) and 0 < len(o) <= OPTION_MAX for o in options
        )
    ):
        return None
    return SitePost(
        key=key,
        title=question,
        markup='',
        links={},
        cover='',
        approved_at=_epoch(item.get('approved_at')),
        poll=SitePoll(question, tuple(options)),
    )


def _epoch(value: object) -> float:
    """Return an ISO date as an epoch; 0 when it is not a date."""
    if not isinstance(value, str):
        return 0.0
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return 0.0


def _publish_epoch(value: object) -> float | None:
    """Return the feed's publish_at as an epoch; None when unreadable.

    The site writes UTC (``...Z``). A date without a zone is refused, not
    guessed at: a post published hours off its plan is worse than a held one.
    """
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return None
    return when.timestamp() if when.tzinfo is not None else None


def message_of(markup: str) -> PremiumMessage:
    """Turn the site's text into the message to send.

    ValueError when the text carries a tag this module does not know:
    the post is then not published at all.
    """
    parts: list[str] = []
    spans: list[Span] = []
    at = 0  # position in the assembled text, in characters
    cursor = 0  # position in the markup

    def literal(chunk: str) -> None:
        nonlocal at
        if '<' in chunk or '>' in chunk:
            msg = f'unknown markup near {chunk[:40]!r}'
            raise ValueError(msg)
        plain = html.unescape(chunk)
        parts.append(plain)
        at += len(plain)

    for match in _TAG_RE.finditer(markup):
        literal(markup[cursor : match.start()])
        glyph, found = _spans_of(match, at)
        spans.extend(found)
        parts.append(glyph)
        at += len(glyph)
        cursor = match.end()
    literal(markup[cursor:])
    if markup.count('<blockquote>') > 1:
        msg = 'unknown markup: a second blockquote in a post'
        raise ValueError(msg)
    return PremiumMessage(''.join(parts), tuple(spans))


def _spans_of(match: re.Match[str], at: int) -> tuple[str, list[Span]]:
    """Return a tag's visible text and its spans, placed at ``at``."""
    if match.group('id') is not None:
        glyph = html.unescape(match.group('glyph'))
        return glyph, [Span(EMOJI, at, len(glyph), match.group('id'))]
    if match.group('quote') is not None:
        words = html.unescape(match.group('quote'))
        return words, [Span(BLOCKQUOTE, at, len(words))]
    if match.group('style') is not None:
        words = html.unescape(match.group('words'))
        kind = ITALIC if match.group('style') == 'i' else BOLD
        return words, [Span(kind, at, len(words))]
    label = html.unescape(match.group('label'))
    url = html.unescape(match.group('url'))
    return label, [
        Span(LINK, at, len(label), url),
        Span(UNDERLINE, at, len(label)),
    ]
