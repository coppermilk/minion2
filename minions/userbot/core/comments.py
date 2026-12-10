# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""How many comments the channel's recent posts have, as the site reads it.

The site's ``telegram`` tool reads the channel's public web page, and that
page shows reactions and views but no comment count; the team's goal for a
post about a new video is three comments (task 213). The account sees the
count on every post it reads (``Msg.comments``), so the userbot writes it
to ``outbox/tg-comments.json`` and nas-update relays the file to the site's
inbox (kind ``tg-comments``) whenever a count changes.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from minion_core.adapters import userchat
from minions.userbot.core.models import iso

if TYPE_CHECKING:
    from collections.abc import Sequence

    from minion_core.adapters.userchat import Msg

OUTBOX_FILE = 'tg-comments.json'
# The site's inbox body format (workers/go/src/inbox.mjs, BODY_VERSION).
BODY_VERSION = 1


def counts(posts: Sequence[Msg]) -> dict[str, int]:
    """Comment count per post id, newest first, for posts that take them."""
    return {
        str(post.id): post.comments
        for post in sorted(posts, key=lambda p: p.id, reverse=True)
        if post.id and post.comments is not None
    }


def body(per_post: dict[str, int], now: float) -> dict[str, object]:
    """Build the inbox body of ``tg-comments``.

    ``discussion`` is False when not one post takes comments -- the channel
    has no linked group, or comments are off -- so the site can say why it
    has no counts instead of showing zeros.
    """
    return {
        'v': BODY_VERSION,
        'generated_at': iso(now),
        'discussion': bool(per_post),
        'posts': per_post,
    }


TEXTS_FILE = 'tg-comment-texts.json'
# The site's limits for kind ``tg-comment-texts`` (workers/go/src/inbox.mjs)
# and nas-update's OUTBOX_LIMIT: a body past it is never relayed at all.
TEXT_POSTS = 30
TEXT_MAX = 200
TEXT_CHARS = 500
BODY_LIMIT = 16000


def _js_length(value: object) -> int:
    """Length of the compact JSON as JavaScript counts it (UTF-16 units)."""
    text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    return len(text.encode('utf-16-le')) // 2


def entry(post: int, root: int, msg: Msg) -> dict[str, object] | None:
    """One comment as the site stores it; None when it has no text.

    No author, no photo: only the post, the comment's id and time, its text
    and the comment it answers (None for a first-level comment, which
    Telegram marks as a reply to the thread root).
    """
    text = ' '.join(msg.text.split())
    if not msg.id or not text:
        return None
    return {
        'post': post,
        'id': msg.id,
        'at': iso(userchat.epoch(msg.date)) if msg.date else None,
        'text': text[:TEXT_CHARS],
        'reply_to': msg.reply_to if msg.reply_to not in {0, root} else None,
    }


def text_body(
    per_post: dict[int, list[dict[str, object]]], now: float
) -> dict[str, object]:
    """Build the inbox body of ``tg-comment-texts``, as many as fit.

    ``per_post`` maps post id to its comments, oldest first. The newest
    posts and the newest comments come first and the rest is dropped at the
    limits, so one very talkative post cannot hide the others' newest.
    """
    kept: list[dict[str, object]] = []
    body: dict[str, object] = {
        'v': BODY_VERSION,
        'generated_at': iso(now),
        'comments': kept,
    }
    for post in sorted(per_post, reverse=True)[:TEXT_POSTS]:
        for one in reversed(per_post[post]):
            if len(kept) >= TEXT_MAX:
                break
            kept.append(one)
            if _js_length(body) > BODY_LIMIT:
                kept.pop()
                break
    kept.sort(key=lambda c: (-int(str(c['post'])), int(str(c['id']))))
    return body


def text_count(body: dict[str, object]) -> int:
    """How many comments a ``text_body`` result carries."""
    items = body['comments']
    return len(items) if isinstance(items, list) else 0
