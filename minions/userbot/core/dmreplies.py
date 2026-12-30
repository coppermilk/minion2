# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The private chats the site wrote into, both sides, as the site reads them.

The site's ``tg_dm`` action writes to one @username at a time and journals
it (``what == 'dm'``). The owner asked whether the team can read the
answer (site task 885), and later for the whole conversation: he answers
people in Telegram himself, and a role that saw only the addressee's side
wrote to them again. So the chats of those addressees are read whole --
what they wrote (``replies``) and what went out from this account
(``sent``), by the site or by the owner's own hand. Every other private
chat of the account is never opened, listed or stored. The file goes to
``outbox/`` and nas-update relays it to the site's inbox (kind
``tg-dm-replies``).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from minion_core.adapters import userchat
from minions.userbot.core.models import iso

if TYPE_CHECKING:
    from collections.abc import Iterable
    from collections.abc import Sequence

    from minion_core.adapters.userchat import Msg

OUTBOX_FILE = 'tg-dm-replies.json'
# The site's inbox body format (workers/go/src/inbox.mjs, BODY_VERSION).
BODY_VERSION = 1
# The site's limits for kind ``tg-dm-replies`` and nas-update's
# OUTBOX_LIMIT: a body past the byte limit is never relayed at all.
TEXT_CHARS = 1000
REPLIES_MAX = 100
SENT_MAX = 100
BODY_LIMIT = 16000
# Messages read per addressee chat, newest first. A chat that fills the
# read may hold older ones, so it is named in ``cut``.
READ_PER_CHAT = 50
# One addressee costs one read; the journal may name many over the years.
ADDRESSEES_MAX = 50


def addressees(journal_lines: Iterable[str]) -> list[str]:
    """List the @usernames we wrote to, newest first, each once, lower case.

    A journal row is written before the send (the before-image), so a row
    whose send failed names an addressee too; reading that chat finds
    nothing, which costs one read and leaks nothing.
    """
    seen: dict[str, None] = {}
    for line in reversed(list(journal_lines)):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get('what') != 'dm':
            continue
        to = row.get('to')
        if isinstance(to, str) and to.startswith('@') and len(to) > 1:
            seen.setdefault(to.lower(), None)
    return list(seen)[:ADDRESSEES_MAX]


def entry(username: str, msg: Msg) -> dict[str, object] | None:
    """One message of a chat as the site stores it; None for an empty one.

    The addressee's message names them in ``from``, ours in ``to``: the
    site tells the two sides apart by that key. A message with neither
    text nor an attachment (a service line) says nothing and is left out.
    """
    text = ' '.join(msg.text.split())
    if not msg.id or not (text or msg.media):
        return None
    row: dict[str, object] = {
        'to' if msg.out else 'from': username,
        'id': msg.id,
        'at': iso(userchat.epoch(msg.date)) if msg.date else None,
        'text': text[:TEXT_CHARS],
    }
    if msg.media:
        row['media'] = True
    return row


def chat_of(row: dict[str, object]) -> str:
    """Name the @username a row belongs to, whichever side wrote it."""
    return str(row.get('to') or row.get('from') or '')


def _js_length(value: object) -> int:
    """Length of the compact JSON as JavaScript counts it (UTF-16 units)."""
    text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    return len(text.encode('utf-16-le')) // 2


def _newest_first(
    rows: Iterable[dict[str, object]],
) -> list[dict[str, object]]:
    """Order rows newest first; the message id settles one second."""
    return sorted(
        rows,
        key=lambda r: (str(r['at'] or ''), int(str(r['id']))),
        reverse=True,
    )


def _last_words_first(
    rows: Iterable[dict[str, object]],
) -> list[dict[str, object]]:
    """Order rows so the last message of every chat comes before the rest.

    Who wrote last is what the site needs of every chat, so those rows
    take their room first; the others follow, newest first.
    """
    heads: list[dict[str, object]] = []
    rest: list[dict[str, object]] = []
    seen: set[str] = set()
    for row in _newest_first(rows):
        (rest if chat_of(row) in seen else heads).append(row)
        seen.add(chat_of(row))
    return heads + rest


def body(
    rows: Sequence[dict[str, object]],
    now: float,
    full: Iterable[str] = (),
) -> dict[str, object]:
    """Build the inbox body of ``tg-dm-replies``: newest first, as fit.

    ``replies`` holds the addressees' rows and ``sent`` ours. ``cut``
    names the chats that are not whole: one whose read was full
    (``full``), or one that lost a row to a limit here. The last message
    of every chat goes in first, then the rest newest first; once a row
    is left out no later one goes in, so no chat shows a hole.
    """
    replies: list[dict[str, object]] = []
    sent: list[dict[str, object]] = []
    cut = {name.lower() for name in full}
    out: dict[str, object] = {
        'v': BODY_VERSION,
        'generated_at': iso(now),
        'replies': replies,
        'sent': sent,
        'cut': [],
    }
    # The names of the cut chats are written last; their room is kept
    # free from the start, as if every chat were to be cut.
    room = BODY_LIMIT - _js_length(sorted({chat_of(r) for r in rows} | cut))
    closed = False
    for row in _last_words_first(rows):
        side, cap = (sent, SENT_MAX) if 'to' in row else (replies, REPLIES_MAX)
        if not closed and len(side) < cap:
            side.append(row)
            if _js_length(out) <= room:
                continue
            side.pop()
        closed = True
        cut.add(chat_of(row))
    out['cut'] = sorted(cut)
    return out
