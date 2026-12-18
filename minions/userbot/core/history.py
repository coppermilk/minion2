# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""A channel's past posts, cut into outbox files the site's inbox can take.

One-off export (task 741): the site has no post older than the public page
reaches, so the account reads the channel's history for a period and writes
each post's text, views, forwards, comment count and reactions. nas-update
relays every ``<kind>.json`` of the outbox whose body is at most
``BODY_LIMIT`` characters, so a period of posts is packed into numbered
parts ``tg-history-1.json`` ... ``tg-history-N.json``; the site names each
kind in its inbox (a part it does not know is refused, never lost).
"""

from __future__ import annotations

import json
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING

from minion_core.adapters import userchat
from minions.userbot.core.models import iso

if TYPE_CHECKING:
    from collections.abc import Iterable
    from collections.abc import Sequence

    from minion_core.adapters.userchat import Msg
    from minion_core.adapters.userchat import Tally

# The site's inbox body format (workers/go/src/inbox.mjs, BODY_VERSION).
BODY_VERSION = 1
# nas-update's OUTBOX_LIMIT: a longer body is never relayed.
BODY_LIMIT = 16000
PARTS = 6
KIND = 'tg-history'
REQUEST_FILE = 'history-request.json'


class TooLongError(ValueError):
    """The period's posts do not fit in ``PARTS`` files."""


def kind_of(part: int) -> str:
    """Outbox kind (and file stem) of the 1-based ``part``."""
    return f'{KIND}-{part}'


def period(request: object) -> tuple[datetime, datetime]:
    """Read ``{"from": "YYYY-MM-DD", "to": "YYYY-MM-DD"}`` (both days kept).

    Returns the UTC moments [start, end): midnight of ``from`` and midnight
    after ``to``. A bad request raises ``ValueError`` with what is wrong.
    """
    if not isinstance(request, dict):
        msg = 'request is not an object'
        raise ValueError(msg)  # noqa: TRY004 -- one error type for a bad file
    try:
        first = date.fromisoformat(str(request['from']))
        last = date.fromisoformat(str(request['to']))
    except (KeyError, ValueError) as exc:
        msg = f'request needs "from" and "to" as YYYY-MM-DD ({exc})'
        raise ValueError(msg) from exc
    if last < first:
        msg = '"to" is before "from"'
        raise ValueError(msg)
    start = datetime(first.year, first.month, first.day, tzinfo=UTC)
    end = datetime(last.year, last.month, last.day, tzinfo=UTC)
    return start, end + timedelta(days=1)


def within(posts: Iterable[Msg], start: datetime, end: datetime) -> list[Msg]:
    """Keep the posts dated in [start, end) that say something, oldest first.

    A service line (member joined, pinned) has no text and no media and is
    dropped; a post whose date is unknown cannot be placed and is dropped.
    """
    kept = [
        p
        for p in posts
        if p.id and p.date and start <= p.date < end and (p.text or p.media)
    ]
    return sorted(kept, key=lambda p: p.id)


def _reaction(one: Tally) -> dict[str, object]:
    """One reaction as ``{emoji | custom | paid, count}``."""
    if one.paid:
        return {'paid': True, 'count': one.count}
    if one.custom:
        return {'custom': one.custom, 'count': one.count}
    return {'emoji': one.emoji, 'count': one.count}


def row(post: Msg) -> dict[str, object]:
    """One post as the site stores it: text and numbers, no media.

    ``media`` only says a photo or video went with the post; the file is
    never read.
    """
    return {
        'id': post.id,
        'at': iso(userchat.epoch(post.date)),
        'text': post.text,
        'media': post.media,
        'views': post.views,
        'forwards': post.forwards,
        'comments': post.comments,
        'reactions': [_reaction(one) for one in post.tallies],
    }


def _js_length(value: object) -> int:
    """Length of the compact JSON as JavaScript counts it (UTF-16 units)."""
    text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    return len(text.encode('utf-16-le')) // 2


def parts(
    rows: Sequence[dict[str, object]], now: float, *, complete: bool
) -> list[dict[str, object]]:
    """Pack ``rows`` (oldest first) into bodies of at most ``BODY_LIMIT``.

    ``complete`` is whether the read got past the period's start; it rides
    in every part so the reader knows the first post is the first there is
    or merely the last one that was reached. Raises ``TooLongError`` when
    ``PARTS`` files are not enough: a silently cut period would pass for a
    whole one.
    """
    head: dict[str, object] = {
        'v': BODY_VERSION,
        'generated_at': iso(now),
        'complete': complete,
    }
    packed: list[list[dict[str, object]]] = [[]]
    for one in rows:
        if _js_length(_body(head, (0, 0), [*packed[-1], one])) > BODY_LIMIT:
            packed.append([])
        packed[-1].append(one)
    if len(packed) > PARTS:
        msg = f'{len(rows)} posts need {len(packed)} files, limit {PARTS}'
        raise TooLongError(msg)
    return [
        _body(head, (number, len(packed)), chunk)
        for number, chunk in enumerate(packed, 1)
    ]


def _body(
    head: dict[str, object],
    place: tuple[int, int],
    chunk: list[dict[str, object]],
) -> dict[str, object]:
    """Build the inbox body of one part; ``place`` is (part, parts in all)."""
    number, total = place
    return {**head, 'part': number, 'of': total, 'posts': chunk}
