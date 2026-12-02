# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The poster's on-disk shape: one published post, one row of ``posted``.

These two functions are the schema of that row. They are here rather than
in ``glue/aggregator.py`` because they are the FORMAT, not the behaviour:
a reader of a saved row should be able to learn what every column means
without reading the posting loop.

``links`` stays JSON inside the row: a platform->url map belonging to ONE
publication, a composite value of its row, not a collection anything
queries across.

Time is an epoch here, as everywhere else in the file. ISO is a RENDERING
and lives in ``glue/status.py``, where somebody reads it.

Storage itself is not here: ``core/state.py`` owns it.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from minions.userbot.core import codec
from minions.userbot.core.models import Posted

if TYPE_CHECKING:
    import sqlite3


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
