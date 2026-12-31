# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The pictures of Tema's drafts in @draft_tg, a few at a time, for the site.

``core/tgdrafts`` tells the site what each draft says; this module is what
lets the site's team SEE it (daetotyoma.com task 729): a photo, an image
sent as a file, or one frame of a video is shrunk to a small JPEG and
handed to the site's inbox as the kind ``tg-draft-files`` -- ``{v, msg_id,
mime, name, content_base64}``, one file per message.

The outbox holds one file per kind and nas-update relays it when it
changes, so new pictures cannot all lie there at once. They take turns:
what lies in the outbox stays until the site says it has it. The site says
so in the public feed the poster already reads -- ``draft_files`` in
``/post-approvals.json`` lists the message ids whose file it stored -- and
only then does the next turn take the place. No picture is ever counted as
sent because time passed: a relay that is down, or a site that refuses,
costs a wait, not a picture. A picture the site keeps not confirming gives
its place to the others after ``HOLD_SEC`` and comes round again later.

One turn is as many pictures as fit the body limit of the kind, when the
site says it takes them together: ``draft_files_batch`` in the same feed
is how many files one body may carry, and the body is then ``{v, files:
[{msg_id, mime, name, content_base64}, ...]}``. A site that does not say
so gets one picture per body in the old format, so the bot and the site
can be updated in either order. The site answers a repeated picture
without storing a second file, alone or in a batch.

Pure, no I/O: ``glue/draftfiles.py`` reads Telegram, the feed and the
ledger file and writes what this module decides.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from dataclasses import field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from minion_core.adapters.userchat import Msg

KIND = 'tg-draft-files'
OUTBOX_FILE = f'{KIND}.json'
# The body limit of the kind, in characters of compact JSON as JavaScript
# counts them: the site's (INBOX_KINDS) and nas-update's (OUTBOX_LIMITS).
BODY_LIMIT = 600_000
# The key of the site's feed that says how many files one body may carry,
# and the most this bot puts into one whatever the site allows.
BATCH_KEY = 'draft_files_batch'
BATCH_MAX = 8
# The ledger of what was offered and what the site confirmed.
LEDGER_FILE = 'draft-files.json'
# The site's inbox body format (workers/go/src/inbox.mjs).
BODY_VERSION = 1
# The key of the site's feed that lists the message ids it has a file for.
RECEIPT_KEY = 'draft_files'
MIME = 'image/jpeg'
# Longest side of the picture sent, and the size its quality aims at.
SIDE_PX = 1280
TARGET_BYTES = 300_000
# A picture that stays larger than this is not sent: in base64 it would not
# fit the body limit of the kind (600 000 characters on the site and in
# nas-update's OUTBOX_LIMITS).
MAX_BYTES = 400_000
# An image file larger than this is not downloaded to be shrunk.
SOURCE_MAX_BYTES = 30 * 1024 * 1024
# How long one picture waits in the outbox for the site's receipt before
# the others get their turn, and how long it then rests before its next.
HOLD_SEC = 3600.0
REST_SEC = 3600.0
# How many confirmed ids the ledger remembers (the newest).
DONE_KEPT = 500
NAME_CHARS = 100

FULL = 'full'
PREVIEW = 'preview'

NOT_AN_IMAGE = 'not_an_image'
TOO_BIG = 'too_big'


def source(msg: Msg) -> str:
    """Return how the picture of ``msg`` is fetched; '' when it has none.

    ``FULL`` is the attachment itself (a photo, an image sent as a file),
    ``PREVIEW`` its largest thumbnail (a video or a circle: one frame, the
    video is not downloaded). A voice note, a sticker, a poll and any
    other file have no picture to show.
    """
    if msg.kind == 'photo':
        return FULL
    if msg.kind == 'document' and msg.mime.startswith('image/'):
        return FULL if msg.size <= SOURCE_MAX_BYTES else ''
    if msg.kind in {'video', 'round'}:
        return PREVIEW
    return ''


def name(msg: Msg) -> str:
    """Return the file name the site stores: the sender's stem, as .jpg.

    A photo and a video have no name in Telegram, so theirs is the kind
    and the message id (``photo-20.jpg``).
    """
    stem = PurePosixPath(msg.file_name.replace('\\', '/')).stem.strip()
    return f'{stem[:NAME_CHARS] or f"{msg.kind}-{msg.id}"}.jpg'


def entry(msg: Msg, picture: bytes) -> dict[str, object]:
    """Build one file of a ``tg-draft-files`` body: whose it is, its bytes."""
    return {
        'msg_id': msg.id,
        'mime': MIME,
        'name': name(msg),
        'content_base64': base64.b64encode(picture).decode('ascii'),
    }


def body(msg: Msg, picture: bytes) -> dict[str, object]:
    """Build the inbox body of ``tg-draft-files`` for one message."""
    return {'v': BODY_VERSION, **entry(msg, picture)}


def batch_body(entries: Sequence[dict[str, object]]) -> dict[str, object]:
    """Build the inbox body that carries several files (``entry`` each)."""
    return {'v': BODY_VERSION, 'files': list(entries)}


def js_length(value: object) -> int:
    """Length of ``value`` as compact JSON, in JavaScript's characters.

    The site and nas-update measure a body this way (UTF-16 units of
    ``JSON.stringify``), so a name with letters outside the basic plane
    counts as they count it.
    """
    text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    return len(text.encode('utf-16-le')) // 2


def fits(entries: Sequence[dict[str, object]]) -> bool:
    """Whether ``entries`` in one body stay within the limit of the kind."""
    return js_length(batch_body(entries)) <= BODY_LIMIT


def batch_size(raw: str) -> int:
    """Return how many files the site takes in one body, from its feed.

    1 when the feed does not say (a site older than the batch, or a feed
    that cannot be read): one file in the old body format is what every
    site accepts. Never more than ``BATCH_MAX``.
    """
    try:
        data = json.loads(raw)
    except ValueError:
        return 1
    size = data.get(BATCH_KEY) if isinstance(data, dict) else None
    if not isinstance(size, int) or isinstance(size, bool):
        return 1
    return min(max(size, 1), BATCH_MAX)


def receipt(raw: str) -> frozenset[int] | None:
    """Return the message ids the site has a file for, from its feed.

    None when the feed does not say (not JSON, no ``draft_files`` key --
    a site that does not take the files yet, or could not read its list):
    "unknown" must never pass for "none".
    """
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    ids = data.get(RECEIPT_KEY) if isinstance(data, dict) else None
    if not isinstance(ids, list):
        return None
    return frozenset(_ids(ids))


def _ids(values: list[object]) -> set[int]:
    """Keep the message ids of a JSON list: positive integers."""
    return {
        v
        for v in values
        if isinstance(v, int) and not isinstance(v, bool) and v > 0
    }


@dataclass
class Ledger:
    """What was offered to the site and what it confirmed.

    ``current`` are the messages whose pictures lie in the outbox (empty =
    none) since ``since``; ``done`` are the ids the site confirmed;
    ``skipped`` the ids that can never be sent, with the reason;
    ``offered`` when each waiting message last had its turn (an offer or a
    failed download).
    """

    current: set[int] = field(default_factory=set)
    since: float = 0.0
    done: set[int] = field(default_factory=set)
    skipped: dict[int, str] = field(default_factory=dict)
    offered: dict[int, float] = field(default_factory=dict)

    @classmethod
    def load(cls, raw: object) -> Ledger:
        """Read the ledger file's JSON; anything unreadable starts empty.

        An empty ledger is filled again by the site's receipt, and a
        picture offered twice the site answers as a repeat without storing
        a second file -- so a lost ledger costs traffic, never a duplicate.
        ``current`` was one id before pictures went several at a time: a
        file written then is read as that one picture.
        """
        if not isinstance(raw, dict):
            return cls()
        since = raw.get('since')
        done = raw.get('done')
        current = raw.get('current')
        return cls(
            current=_ids(current if isinstance(current, list) else [current]),
            since=float(since) if isinstance(since, int | float) else 0.0,
            done=_ids(done) if isinstance(done, list) else set(),
            skipped={
                k: v
                for k, v in _rows(raw.get('skipped'))
                if isinstance(v, str)
            },
            offered={
                k: float(v)
                for k, v in _rows(raw.get('offered'))
                if isinstance(v, int | float)
            },
        )

    def confirm(self, got: frozenset[int]) -> None:
        """Remember the ids the site confirmed, the newest ``DONE_KEPT``."""
        self.done |= got
        if len(self.done) > DONE_KEPT:
            self.done = set(sorted(self.done)[-DONE_KEPT:])

    def dump(self) -> dict[str, object]:
        """Return the ledger as the JSON the file holds."""
        return {
            'v': 1,
            'current': sorted(self.current),
            'since': self.since,
            'done': sorted(self.done),
            'skipped': {str(k): v for k, v in sorted(self.skipped.items())},
            'offered': {str(k): v for k, v in sorted(self.offered.items())},
        }


def _rows(raw: object) -> list[tuple[int, object]]:
    """Read a JSON object keyed by message id; other keys are dropped."""
    if not isinstance(raw, dict):
        return []
    return [(int(k), v) for k, v in raw.items() if str(k).isdigit()]


def settle(ledger: Ledger, got: frozenset[int] | None, now: float) -> None:
    """Take the site's receipt into the ledger and free the outbox if due.

    The outbox is free once every picture in it is confirmed. Unconfirmed
    ones keep it for ``HOLD_SEC`` and then step aside for the others --
    but only when the site did answer (``got`` is not None): while the
    site does not say what it has, nothing moves and nothing is skipped.
    """
    if got is None:
        return
    ledger.confirm(got)
    ledger.current -= ledger.done
    if ledger.current and now - ledger.since >= HOLD_SEC:
        for msg_id in ledger.current:
            ledger.offered[msg_id] = now
        ledger.current = set()


def forget(ledger: Ledger, messages: Sequence[Msg]) -> None:
    """Drop the waiting marks of messages the channel no longer shows."""
    seen = {m.id for m in messages}
    if not seen:
        return
    ledger.skipped = {k: v for k, v in ledger.skipped.items() if k in seen}
    ledger.offered = {k: v for k, v in ledger.offered.items() if k in seen}


def queue(messages: Sequence[Msg], ledger: Ledger, now: float) -> list[Msg]:
    """Return the messages whose pictures wait for the outbox, in turn.

    The messages with a picture that the site has not confirmed and that
    are not resting after a turn: the one whose last turn is the oldest
    first, a never-offered one before any other, the oldest message first.
    """
    waiting = [
        m
        for m in messages
        if m.id
        and source(m)
        and m.id not in ledger.done
        and m.id not in ledger.skipped
        and (
            m.id not in ledger.offered
            or now - ledger.offered[m.id] >= REST_SEC
        )
    ]
    return sorted(waiting, key=lambda m: (ledger.offered.get(m.id, 0.0), m.id))


def next_up(messages: Sequence[Msg], ledger: Ledger, now: float) -> Msg | None:
    """Return the message whose picture goes to the outbox next, if any."""
    return next(iter(queue(messages, ledger, now)), None)
