# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""A draft's review on the site: the outbox file out, the verdict back.

Pure, no I/O: ``glue/approvals.py`` writes the file and reads the feed,
``glue/aggregator.py`` acts on what this module decides.

The way (daetotyoma.com task 404, no team board, no token): every draft
that waits goes into ``outbox/post-drafts.json``; nas-update relays it to
the site's inbox, where the approver answers yes or no with the site's
own commands. The answers come back in the public feed
``/post-approvals.json``.

The rule the whole thing rests on: a draft goes out ONLY when the feed
lists its key under ``approved`` AND the text there is this draft's text,
character for character. The inbox file can be written by more than this
bot, so a yes to someone else's text under our key publishes nothing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

    from minions.userbot.core.models import Draft

YES = 'yes'
NO = 'no'
WAIT = ''  # no verdict yet
MISMATCH = 'mismatch'  # a yes to another text under this key: never posts

OUTBOX_FILE = 'post-drafts.json'
OUTBOX_VERSION = 1
# The site's limits (workers/go/src/inbox.mjs): drafts per file, text
# length, posts per published record and the whole body in UTF-16 units.
DRAFTS_CAP = 10
PUBLISHED_CAP = 20
TEXT_LIMIT = 4096
BODY_LIMIT = 16000


@dataclass(frozen=True)
class ReviewParams:
    """Where the answers come from and how often (``review``)."""

    feed_url: str = ''  # the site's public /post-approvals.json
    poll_sec: float = 300.0

    @property
    def ready(self) -> bool:
        """Whether the feed is set."""
        return bool(self.feed_url)


@dataclass(frozen=True)
class Feed:
    """The site's answers: approved key -> text, and the declined keys."""

    approved: dict[str, str]
    declined: frozenset[str]


@dataclass(frozen=True)
class Published:
    """A draft that went out: its key, the channel posts, when (ISO)."""

    key: str
    posts: tuple[int, ...]
    at: str


def key_of(draft: Draft) -> str:
    """Return the draft's key on the site: first source message + number.

    A newer draft of the same video gets a new number, so a yes to the
    old one does not publish it.
    """
    first = min(draft.group.msg_ids) if draft.group.msg_ids else 0
    return f'{first}-{draft.draft_id}'


def next_draft_id(now: float, taken: Iterable[int]) -> int:
    """Return a new draft number: the epoch second, above every taken one."""
    return max(int(now), max(taken, default=0) + 1)


def outbox_body(
    drafts: Iterable[Draft], published: Iterable[Published], generated: str
) -> tuple[dict[str, object], list[str]]:
    """Return the outbox document and the keys left out of it.

    Oldest drafts first; one that does not fit the site's limits (count,
    text, body) is left out and named, so the caller can log it. It
    stays in the bot and goes in once older ones are decided.
    """
    body: dict[str, object] = {
        'v': OUTBOX_VERSION,
        'generated_at': generated,
        'drafts': [],
        'published': [
            {'id': p.key, 'posts': list(p.posts), 'at': p.at}
            for p in list(published)[-PUBLISHED_CAP:]
        ],
    }
    items: list[dict[str, object]] = body['drafts']  # type: ignore[assignment]
    left: list[str] = []
    for draft in sorted(drafts, key=lambda d: d.draft_id):
        item = _item(draft)
        items.append(item)
        if (
            len(items) > DRAFTS_CAP
            or len(draft.text) > TEXT_LIMIT
            or js_length(body) > BODY_LIMIT
        ):
            items.pop()
            left.append(key_of(draft))
    return body, left


def _item(draft: Draft) -> dict[str, object]:
    """One draft as the site reads it: the post exactly as it will go."""
    links = {
        key: item.url
        for key, item in sorted(draft.group.items.items())
        if item.url.startswith('https://')
    }
    return {
        'id': key_of(draft),
        'title': draft.group.title,
        'text': draft.text,
        'links': links,
        'thumb': draft.thumb if draft.thumb.startswith('https://') else None,
    }


def js_length(body: object) -> int:
    """Return ``JSON.stringify(body)`` length in UTF-16 units (the site's)."""
    raw = json.dumps(body, ensure_ascii=False, separators=(',', ':'))
    return len(raw.encode('utf-16-le')) // 2


def parse_feed(raw: str) -> Feed:
    """Read ``/post-approvals.json``; ValueError when it is not that."""
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get('version') != 1:
        msg = 'not a post-approvals feed (version 1)'
        raise ValueError(msg)
    approved: dict[str, str] = {}
    for item in _dicts(data.get('approved')):
        key, text = item.get('id'), item.get('text')
        if isinstance(key, str) and isinstance(text, str):
            approved[key] = text
    declined = data.get('declined')
    keys = declined if isinstance(declined, list) else []
    return Feed(approved, frozenset(k for k in keys if isinstance(k, str)))


def verdict(feed: Feed, draft: Draft) -> str:
    """Return YES, NO, MISMATCH or WAIT for one draft by the feed."""
    key = key_of(draft)
    if key in feed.approved:
        return YES if feed.approved[key] == draft.text else MISMATCH
    return NO if key in feed.declined else WAIT


def _dicts(value: object) -> list[dict[str, object]]:
    """Return the dict items of a JSON list; anything else is empty."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]
