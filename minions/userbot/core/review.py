# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""A draft's review on the team board: the note, its ref, the verdict.

Pure, no I/O: ``glue/board.py`` carries the notes, ``glue/aggregator.py``
acts on what this module decides.

The rule the whole thing rests on: a draft is approved ONLY by a reply in
its own thread, signed by the approver role -- and the signature is the
one the board's server put on the reply from the writer's token, never a
name written in the text. A "yes" from anyone else, a "yes" in another
draft's thread, or a note that is not the poster's own root note,
publishes nothing.

The board keeps replies one level deep: a reply to a reply lands under
the thread's root (daetotyoma.com ``workers/go/src/board.mjs``). So each
draft is a ROOT note -- its replies then carry its id as ``parent_id`` --
and it names the review thread in its text instead of hanging under it.
Its own note is recognised by the server's signature (the poster's role,
not a person, no parent), never by comparing text: the server normalises
what it stores (NFC, blank lines, trailing spaces).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

    from minions.userbot.core.models import Approval
    from minions.userbot.core.models import Draft

YES = 'yes'
NO = 'no'
REDRAFT = 'redraft'  # the note is gone or not the poster's: draft anew
WAIT = ''  # no verdict yet
# Characters trimmed off a reply's first word: "da," and "net:" count.
WORD_TRIM = ' .,!:;\u2014-\n'
REF_PREFIX = 'userbot-draft:'
REF_HASH = 12  # hex digits of the text's SHA-256 in a ref


@dataclass(frozen=True)
class ReviewParams:
    """Where drafts go on the board and who approves them (``review``)."""

    url: str = ''  # the site's MCP endpoint
    thread: int = 0  # the board thread the drafts belong to (named in text)
    approver: str = ''  # the role id whose reply decides
    poster: str = ''  # the role id the poster's token signs as
    tags: str = ''  # comma-separated; the approver's wake tag among them
    poll_sec: float = 300.0
    token: str = ''  # the poster's own role token, from the environment

    @property
    def ready(self) -> bool:
        """Whether every part of the way to the board is set."""
        return bool(
            self.url
            and self.thread
            and self.approver
            and self.poster
            and self.token
        )


def note_text(draft: Draft, words: Approval, thread: int) -> str:
    """Return the board note that shows a draft: the post, then its cover."""
    return (
        words.board.replace('{title}', draft.group.title)
        .replace('{thread}', str(thread))
        .replace('{text}', draft.text)
        .replace('{thumb}', draft.thumb or '-')
    )


def ref_of(draft: Draft) -> str:
    """Return the note's dedup ref: the video's first message + the text.

    A post that went out but was not yet saved gets the note it already
    has on a retry; a redraft of the same video with another text gets a
    new one. Re-posting a draft that already has a note (it is gone, or
    is not the poster's) names that note too, so the board makes a fresh
    one instead of handing the bad one back.
    """
    first = min(draft.group.msg_ids) if draft.group.msg_ids else 0
    digest = hashlib.sha256(draft.text.encode('utf-8')).hexdigest()
    ref = f'{REF_PREFIX}{first}-{digest[:REF_HASH]}'
    return f'{ref}-r{draft.draft_id}' if draft.draft_id else ref


@dataclass(frozen=True)
class Judge:
    """Whose reply decides, whose note is the draft, and the words."""

    approver: str
    poster: str
    words: Approval


def verdict(thread: Mapping[str, object] | None, judge: Judge) -> str:
    """Return YES, NO, REDRAFT or WAIT for one draft's thread.

    The note must be the poster's own root note (server signature);
    anything else -- none, a person's, another role's, a reply -- is
    drafted anew. Then the first reply of the approver role (``human``
    false) under that very note whose first word is a yes or a no word
    decides. Anything else in the thread is talk.
    """
    note = thread.get('note') if thread else None
    if not isinstance(note, dict) or not _own_root(note, judge.poster):
        return REDRAFT
    replies = _dicts(thread.get('replies') if thread else None)
    for reply in sorted(replies, key=_order):
        if _signed_by(reply, judge.approver, note.get('id')):
            found = _decision(str(reply.get('text', '')), judge.words)
            if found:
                return found
    return WAIT


def _own_root(note: Mapping[str, object], poster: str) -> bool:
    """Whether a note is the poster role's own (not a person's) root note."""
    return (
        note.get('role') == poster
        and note.get('human') is False
        and note.get('parent_id') is None
    )


def _signed_by(reply: Mapping[str, object], role: str, note: object) -> bool:
    """Whether a reply is the role's own (not a person's) under ``note``."""
    return (
        reply.get('role') == role
        and reply.get('human') is False
        and reply.get('parent_id') == note
    )


def _decision(text: str, words: Approval) -> str:
    """YES or NO by a reply's first word; WAIT for anything else."""
    head = text.strip().split(maxsplit=1)
    word = head[0].strip(WORD_TRIM).lower() if head else ''
    if word in words.yes:
        return YES
    return NO if word in words.no else WAIT


def _dicts(value: object) -> list[dict[str, object]]:
    """Return the dict items of a JSON list; anything else is empty."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _order(reply: Mapping[str, object]) -> tuple[str, int]:
    """Oldest first: by creation time, then id."""
    raw_id = reply.get('id')
    return str(reply.get('created_at', '')), (
        raw_id if isinstance(raw_id, int) else 0
    )
