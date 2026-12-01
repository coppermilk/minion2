# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The poster's on-disk shapes: a published post, and a group still waiting.

Each is a ROW now, in ``posted`` or ``pending``, and these four functions are
the schema of it. They are here rather than in ``glue/aggregator.py`` because
they are the FORMAT, not the behaviour: a reader of a saved row should be
able to learn what every column means without reading the posting loop.

Two things stay JSON inside a row, and it is a distinction worth keeping
straight. ``links`` is a platform->url map and ``items`` a platform->item
map, both belonging to ONE publication -- composite values of their row, not
collections of entities anything queries across. The rule that emptied the
state blob is about plurals that grow with the world; these grow with the
number of platforms, which is four.

Time is an epoch here, as everywhere else in the file. It used to be an ISO
string in this one place, so the re-post guard parsed a date on every
comparison and a corrupt one had to be given a meaning. ISO is a RENDERING
and lives in ``glue/status.py``, where somebody reads it.

Storage itself is not here. It used to be -- a hand-rolled JSON file per
service, three of them under three naming conventions, each with its own
write-to-temp-and-rename dance. ``core/state.py`` owns it now.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from typing import Any
from typing import Protocol

from minion_core.richtext import Span
from minions.userbot.core import codec
from minions.userbot.core.models import Draft
from minions.userbot.core.models import Group
from minions.userbot.core.models import Item
from minions.userbot.core.models import Posted

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Mapping

SPAN_FIELDS = 4  # kind, at, length, ref
DRAFT_COLUMNS = (
    'draft_id',
    'title',
    'since',
    'items',
    'msg_ids',
    'text',
    'spans',
    'thumb',
)


class Columns(Protocol):
    """A row read by column name: a ``sqlite3.Row`` or a plain dict."""

    def __getitem__(self, key: str, /) -> Any:  # noqa: ANN401 -- as sqlite3.Row
        """Return one column's value."""


def posted_row(post: Posted) -> tuple[object, ...]:
    """Return a Posted record as the columns of its row."""
    return (
        post.title,
        post.at,
        json.dumps(post.links),
        json.dumps(sorted(post.msg_ids)),
    )


def posted_from_row(row: sqlite3.Row) -> Posted:
    """Rebuild a Posted record from its row."""
    return Posted(
        title=str(row['title']),
        at=float(row['at']),
        links={k: str(v) for k, v in _table(row['links']).items()},
        msg_ids=[codec.whole(i) for i in _list(row['msg_ids'])],
    )


def pending_row(group: Group) -> tuple[object, ...]:
    """Return a pending Group as the columns of its row."""
    items = {
        key: {
            'url': item.url,
            'thumbnail': item.thumbnail,
            'duration': item.duration,
            'msg_id': item.msg_id,
            'username': item.username,
        }
        for key, item in group.items.items()
    }
    return (
        group.title,
        group.created_at,
        json.dumps(items),
        json.dumps(sorted(group.msg_ids)),
    )


def _item(key: str, title: str, value: dict[str, object]) -> Item:
    """Rebuild one platform's item from its pending block."""
    return Item(
        key=key,
        platform=key,
        title=title,
        url=codec.text(value.get('url')),
        thumbnail=codec.text(value.get('thumbnail')),
        duration=codec.text(value.get('duration')),
        msg_id=codec.whole(value.get('msg_id')),
        username=codec.text(value.get('username')),  # old rows lack it -> ''
    )


def pending_from_row(row: Columns) -> Group:
    """Rebuild a Group from its row in ``pending`` or ``drafts``.

    A draft carries its group in the same columns ``pending_row`` writes.
    """
    title = str(row['title'])
    items = {
        key: _item(key, title, codec.table(value))
        for key, value in _table(row['items']).items()
    }
    # The sender is the same across a group's items; take the first non-empty.
    username = next((it.username for it in items.values() if it.username), '')
    return Group(
        title=title,
        username=username,
        items=items,
        msg_ids={codec.whole(i) for i in _list(row['msg_ids'])},
        created_at=float(row['since']),
    )


def draft_row(draft: Draft) -> tuple[object, ...]:
    """Return the ``drafts`` row for a draft.

    The group rides as its ``pending`` columns, so a draft reads back with
    the same code a waiting group does; the post is kept as shown.
    """
    title, since, items, ids = pending_row(draft.group)
    spans = [[s.kind, s.at, s.length, s.ref] for s in draft.spans]
    return (
        draft.draft_id,
        title,
        since,
        items,
        ids,
        draft.text,
        json.dumps(spans, ensure_ascii=False),
        draft.thumb,
    )


def draft_from_row(row: Columns) -> Draft:
    """Rebuild a draft from its row in ``drafts``."""
    return Draft(
        draft_id=int(row['draft_id']),
        group=pending_from_row(row),
        text=str(row['text']),
        spans=tuple(
            span
            for span in map(_span, _list(row['spans']))
            if span is not None
        ),
        thumb=str(row['thumb']),
    )


def draft_from_record(raw: Mapping[str, object]) -> Draft | None:
    """Rebuild a draft from one record of the old ``drafts.json``.

    PR #110 kept drafts in that file, not in the table; its records carry the
    same columns a ``drafts`` row does, except ``spans``, which is an array
    rather than JSON text. None when the record has no draft message id.
    """
    if codec.whole(raw.get('draft_id')) <= 0:
        return None
    spans = raw.get('spans')
    columns = {name: raw.get(name) for name in DRAFT_COLUMNS}
    columns['spans'] = spans if isinstance(spans, str) else json.dumps(spans)
    return draft_from_row(columns)


def _span(raw: object) -> Span | None:
    """Rebuild one span from its ``[kind, at, length, ref]`` row."""
    values = codec.rows(raw)
    if len(values) != SPAN_FIELDS:
        return None
    kind, at, length, ref = values
    return Span(
        codec.text(kind), codec.whole(at), codec.whole(length), codec.text(ref)
    )


def _table(raw: object) -> dict[str, object]:
    """Read one JSON column as an object; an empty one when it is not."""
    try:
        return codec.table(json.loads(str(raw)))
    except (TypeError, ValueError):
        return {}


def _list(raw: object) -> list[object]:
    """Read one JSON column as an array; an empty one when it is not."""
    try:
        return codec.rows(json.loads(str(raw)))
    except (TypeError, ValueError):
        return []
