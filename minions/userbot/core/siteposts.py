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

The text carries two tags and nothing else:

* ``<tg-emoji emoji-id="...">X</tg-emoji>`` -- a premium emoji, ``X``
  being the glyph a client without premium shows;
* ``<a href="...">label</a>`` -- a hidden link, underlined as every link
  of the channel's posts is.

Everything else is literal, with ``&amp;``, ``&lt;`` and ``&gt;`` standing
for the three characters. A text with any other tag is refused rather
than published with the tag showing.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from datetime import datetime

from minion_core.richtext import EMOJI
from minion_core.richtext import LINK
from minion_core.richtext import UNDERLINE
from minion_core.richtext import Span
from minions.userbot.engines.premium_emoji import PremiumMessage

FEED_VERSION = 2
_KEY_RE = re.compile(r'[a-z0-9-]{1,64}')
_TAG_RE = re.compile(
    r'<tg-emoji emoji-id="(?P<id>\d+)">(?P<glyph>[^<]*)</tg-emoji>'
    r'|<a href="(?P<url>[^"<>]*)">(?P<label>[^<]*)</a>'
)


@dataclass(frozen=True)
class PosterParams:
    """Where the approved posts come from and how they are read."""

    feed_url: str = ''  # the site's /post-approvals.json; '' = off
    poll_sec: float = 300.0
    # An approval older than this is never published: a bot that lost its
    # memory must not replay the feed's whole history into the channel.
    max_age_sec: float = 259200.0


@dataclass(frozen=True)
class SitePost:
    """One approved post: its key, the text to send, the cover, when."""

    key: str
    title: str
    markup: str
    links: dict[str, str]
    cover: str  # '' = no cover, the post goes out as text
    approved_at: float  # epoch; 0 when the feed's date is unreadable


def parse_feed(raw: str) -> list[SitePost]:
    """Read ``/post-approvals.json``, oldest approval first.

    ValueError when the document is not that feed. An item without a key
    or a text is skipped: one broken item must not hold back the rest.
    """
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get('version') != FEED_VERSION:
        msg = f'not a post-approvals feed (version {FEED_VERSION})'
        raise ValueError(msg)
    items = data.get('posts')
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
    if not isinstance(text, str) or not text:
        return None
    links = item.get('links')
    cover = item.get('cover')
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
    )


def _epoch(value: object) -> float:
    """Return an ISO date as an epoch; 0 when it is not a date."""
    if not isinstance(value, str):
        return 0.0
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return 0.0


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
        if match.group('id') is not None:
            glyph = html.unescape(match.group('glyph'))
            spans.append(Span(EMOJI, at, len(glyph), match.group('id')))
        else:
            glyph = html.unescape(match.group('label'))
            url = html.unescape(match.group('url'))
            spans.append(Span(LINK, at, len(glyph), url))
            spans.append(Span(UNDERLINE, at, len(glyph)))
        parts.append(glyph)
        at += len(glyph)
        cursor = match.end()
    literal(markup[cursor:])
    return PremiumMessage(''.join(parts), tuple(spans))
