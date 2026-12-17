# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Tema's half-ready posts from the closed channel @draft_tg, for the site.

Tema drops drafts (text, often with a photo) into the channel; the site's
team picks one up through ``post_own`` (daetotyoma.com task 627). Only the
fields the site's inbox keeps (``tg-drafts``, workers/go/src/inbox.mjs)
leave here: message id, time, text, whether a photo or file is attached,
the album number, the custom emoji of the text, the reply it is, the
attachment's kind and file facts and the compact ``raw`` element. No author
and no file -- Telegram keeps the media and the poster sends it again by
message id.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from minion_core.richtext import EMOJI
from minions.userbot.core.models import iso

if TYPE_CHECKING:
    from collections.abc import Sequence

    from minion_core.adapters.userchat import Msg

OUTBOX_FILE = 'tg-drafts.json'
# The site's inbox body format (workers/go/src/inbox.mjs).
BODY_VERSION = 1
MESSAGES = 30
TEXT_CHARS = 4096


def custom_emoji(msg: Msg) -> list[dict[str, object]]:
    """Return the text's custom emoji as ``{offset, length, id}`` (characters).

    The glyph in ``text`` is only the fallback a client without the emoji
    shows; the id is what lets the poster put the same emoji back. A run
    cut off by ``TEXT_CHARS`` is left out: it points past the sent text.
    """
    return [
        {'offset': s.at, 'length': s.length, 'id': s.ref}
        for s in msg.spans
        if s.kind == EMOJI and s.ref and s.at + s.length <= TEXT_CHARS
    ]


def extras(msg: Msg) -> dict[str, object]:
    """Return what a reader needs beside the text; absent fields are left out.

    The reply (id and the quoted part), the attachment's kind and file
    facts, and ``raw`` -- the compact element of the message. A message
    that answers another is how a reader ties "post unchanged" to the draft
    it is about.
    """
    found: dict[str, object] = {
        'reply_to_msg_id': msg.reply_to,
        'reply_quote': msg.quote[:TEXT_CHARS],
        'kind': msg.kind,
        'duration': msg.duration,
        'mime': msg.mime,
        'file_name': msg.file_name,
        'size': msg.size,
        'raw': msg.raw,
    }
    return {key: value for key, value in found.items() if value}


def entry(msg: Msg) -> dict[str, object] | None:
    """One draft as the site stores it; None without text and media."""
    if not msg.id or not (msg.text.strip() or msg.media):
        return None
    row: dict[str, object] = {
        'msg_id': msg.id,
        'at': iso(msg.date.timestamp()) if msg.date else None,
        'text': msg.text[:TEXT_CHARS],
        'media': msg.media,
        'grouped_id': msg.grouped_id or None,
    }
    if emoji := custom_emoji(msg):
        row['custom_emoji'] = emoji
    row.update(extras(msg))
    return row


def body(messages: Sequence[Msg], now: float) -> dict[str, object]:
    """Build the inbox body of ``tg-drafts``: the last drafts, newest first."""
    rows = [e for m in messages if (e := entry(m))]
    rows.sort(key=lambda e: int(str(e['msg_id'])), reverse=True)
    return {
        'v': BODY_VERSION,
        'generated_at': iso(now),
        'messages': rows[:MESSAGES],
    }
