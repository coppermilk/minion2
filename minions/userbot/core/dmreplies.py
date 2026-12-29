# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Replies to the private messages the site sent, as the site reads them.

The site's ``tg_dm`` action writes to one @username at a time and journals
it (``what == 'dm'``). The owner asked whether the team can read the
answer (site task 885). Only the chats of those addressees are read, and
only the messages they wrote; every other private chat of the account is
never opened, listed or stored. The file goes to ``outbox/`` and
nas-update relays it to the site's inbox (kind ``tg-dm-replies``).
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
BODY_LIMIT = 64000
# Messages read per addressee chat, newest first.
READ_PER_CHAT = 20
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
    """One incoming message as the site stores it; None for our own or empty.

    A message of ours (``out``) or one without text is not a reply.
    """
    text = ' '.join(msg.text.split())
    if msg.out or not msg.id or not text:
        return None
    return {
        'from': username,
        'id': msg.id,
        'at': iso(userchat.epoch(msg.date)) if msg.date else None,
        'text': text[:TEXT_CHARS],
    }


def _js_length(value: object) -> int:
    """Length of the compact JSON as JavaScript counts it (UTF-16 units)."""
    text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    return len(text.encode('utf-16-le')) // 2


def body(rows: Sequence[dict[str, object]], now: float) -> dict[str, object]:
    """Build the inbox body of ``tg-dm-replies``: newest first, as fit."""
    kept: list[dict[str, object]] = []
    out: dict[str, object] = {
        'v': BODY_VERSION,
        'generated_at': iso(now),
        'replies': kept,
    }
    ordered = sorted(rows, key=lambda r: str(r['at'] or ''), reverse=True)
    for row in ordered[:REPLIES_MAX]:
        kept.append(row)
        if _js_length(out) > BODY_LIMIT:
            kept.pop()
            break
    return out
