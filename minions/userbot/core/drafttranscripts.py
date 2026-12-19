# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The words of the voice notes and circles Tema drops into @draft_tg.

A voice draft reaches the site as "a voice note, 40 seconds" -- the team
cannot hear it. Telegram Premium turns speech into text on its own servers
(``Account.transcribe``), so the reader of the drafts asks for the words
and sends them along as ``transcript`` in ``tg-drafts`` (daetotyoma.com
task 731; the site keeps up to 4096 characters of it).

Each message is asked for once it is seen, a few per read of the channel,
and never again once Telegram gave its final text: the words live in a
ledger file next to the outbox. Telegram may answer "still listening"
(``pending``) with what it has so far; the text counts as final when
Telegram says so, or when it gave the same text twice. A message that
keeps failing is left alone after ``TRIES`` attempts -- whatever partial
text it had is then the transcript.

Pure, no I/O: ``glue/drafts.py`` asks Telegram and keeps the ledger file.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from minion_core.adapters.userchat import Heard
    from minion_core.adapters.userchat import Msg

# The ledger of what Telegram heard, next to the outbox.
LEDGER_FILE = 'draft-transcripts.json'
# The kinds of attachment that carry speech.
KINDS = frozenset({'voice', 'round'})
# The site cuts a transcript to this many characters; so does the ledger.
TEXT_CHARS = 4096
# How many messages are asked for in one read of the channel.
PER_READ = 2
# How many answers without a final text a message gets before it is left.
TRIES = 6


def clean(text: str) -> str:
    """Return the words as one line of plain text, cut to ``TEXT_CHARS``."""
    return ' '.join(text.split())[:TEXT_CHARS]


@dataclass
class Ledger:
    """What Telegram heard, by message id.

    ``heard`` are the final transcripts; ``partial`` the last text of a
    message Telegram was still listening to; ``tries`` how many answers
    without a final text each waiting message had.
    """

    heard: dict[int, str] = field(default_factory=dict)
    partial: dict[int, str] = field(default_factory=dict)
    tries: dict[int, int] = field(default_factory=dict)

    @classmethod
    def load(cls, raw: object) -> Ledger:
        """Read the ledger file's JSON; anything unreadable starts empty.

        An empty ledger only costs the requests again: Telegram keeps the
        text it once heard and answers at once.
        """
        if not isinstance(raw, dict):
            return cls()
        return cls(
            heard=_texts(raw.get('heard')),
            partial=_texts(raw.get('partial')),
            tries={
                k: v
                for k, v in _rows(raw.get('tries'))
                if isinstance(v, int) and not isinstance(v, bool) and v > 0
            },
        )

    def dump(self) -> dict[str, object]:
        """Return the ledger as the JSON the file holds."""
        return {
            'v': 1,
            'heard': {str(k): v for k, v in sorted(self.heard.items())},
            'partial': {str(k): v for k, v in sorted(self.partial.items())},
            'tries': {str(k): v for k, v in sorted(self.tries.items())},
        }


def _rows(raw: object) -> list[tuple[int, object]]:
    """Read a JSON object keyed by message id; other keys are dropped."""
    if not isinstance(raw, dict):
        return []
    return [(int(k), v) for k, v in raw.items() if str(k).isdigit()]


def _texts(raw: object) -> dict[int, str]:
    """Read ``{message id: text}``; empty and non-text values are dropped."""
    return {k: v for k, v in _rows(raw) if isinstance(v, str) and v}


def wanted(messages: Sequence[Msg], ledger: Ledger) -> list[Msg]:
    """Return the messages to ask Telegram about in this read.

    Voice notes and circles without a final text that have tries left, the
    newest first -- the newest draft is the one the team is waiting for --
    and at most ``PER_READ`` of them.
    """
    waiting = [
        m
        for m in messages
        if m.id
        and m.kind in KINDS
        and m.id not in ledger.heard
        and ledger.tries.get(m.id, 0) < TRIES
    ]
    waiting.sort(key=lambda m: m.id, reverse=True)
    return waiting[:PER_READ]


def take(ledger: Ledger, msg_id: int, got: Heard | None) -> bool:
    """Take Telegram's answer about one message; True when it is final.

    Final is a text Telegram calls complete, or the same text twice while
    it says it is still listening. Anything else is one more try; the
    last try makes whatever partial text there is the transcript.
    """
    text = clean(got.text) if got is not None else ''
    stable = bool(text) and ledger.partial.get(msg_id) == text
    if text and (stable or not (got is not None and got.pending)):
        _settle(ledger, msg_id, text)
        return True
    if text:
        ledger.partial[msg_id] = text
    ledger.tries[msg_id] = ledger.tries.get(msg_id, 0) + 1
    if ledger.tries[msg_id] >= TRIES and msg_id in ledger.partial:
        _settle(ledger, msg_id, ledger.partial[msg_id])
        return True
    return False


def _settle(ledger: Ledger, msg_id: int, text: str) -> None:
    """Make ``text`` the transcript of the message and stop asking."""
    ledger.heard[msg_id] = text
    ledger.partial.pop(msg_id, None)
    ledger.tries.pop(msg_id, None)


def forget(ledger: Ledger, messages: Sequence[Msg]) -> None:
    """Drop what is kept about messages the channel no longer shows."""
    seen = {m.id for m in messages}
    if not seen:
        return
    ledger.heard = {k: v for k, v in ledger.heard.items() if k in seen}
    ledger.partial = {k: v for k, v in ledger.partial.items() if k in seen}
    ledger.tries = {k: v for k, v in ledger.tries.items() if k in seen}
