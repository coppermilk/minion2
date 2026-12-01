# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The board review's pure rules (core/review) and the MCP reply unwrap."""

from __future__ import annotations

import json

import pytest

from minion_core.adapters import siteboard
from minions.userbot.core import review
from minions.userbot.core.models import Approval
from minions.userbot.core.models import Draft
from minions.userbot.core.models import Group

YES = '\u0434\u0430'
NO = '\u043d\u0435\u0442'
WORDS = Approval(yes=(YES, 'ok'), no=(NO,), board='{title}|{text}|{thumb}')
SHOWN = 'Sketch|post|-'


JUDGE = review.Judge('head', WORDS)


def _thread(*replies: dict[str, object]) -> dict[str, object]:
    """Return a draft's thread: the note SHOWN and the given replies."""
    note = {'id': 10, 'text': SHOWN}
    return {'note': note, 'replies': [{'parent_id': 10, **r} for r in replies]}


def _by(
    text: str, who: tuple[str, bool] = ('head', False), at: str = 'a'
) -> dict[str, object]:
    """Return one reply: its text, (role, human) and creation time."""
    return {'text': text, 'role': who[0], 'human': who[1], 'created_at': at}


def _draft(draft_id: int = 0, text: str = 'post') -> Draft:
    """Return a draft of 'Sketch' from source messages 3 and 7."""
    return Draft(draft_id, Group(title='Sketch', msg_ids={7, 3}), text, (), '')


def test_note_text_fills_the_template() -> None:
    """The note shows the title, the post and the cover."""
    assert review.note_text(_draft(), WORDS) == SHOWN


@pytest.mark.parametrize(
    ('reply', 'expected'),
    [
        (_by(f'{YES}!'), review.YES),
        (_by(f'{NO}: later'), review.NO),
        (_by('OK, go'), review.YES),
        (_by(f'well {YES}'), review.WAIT),
        (_by(YES, ('smm', False)), review.WAIT),
        (_by(YES, ('head', True)), review.WAIT),
    ],
)
def test_verdict_reads_the_approvers_first_word(
    reply: dict[str, object], expected: str
) -> None:
    """Only the approver's own first word decides."""
    assert review.verdict(_thread(reply), SHOWN, JUDGE) == expected


def test_the_first_decisive_reply_wins() -> None:
    """An earlier no is not overturned by a later yes."""
    thread = _thread(_by(YES, at='b'), _by(NO, at='a'))
    assert review.verdict(thread, SHOWN, JUDGE) == review.NO


def test_a_yes_in_a_reply_to_another_note_is_ignored() -> None:
    """A reply under some other note is not this draft's answer."""
    thread = _thread()
    thread['replies'] = [{'parent_id': 99, **_by(YES)}]
    assert review.verdict(thread, SHOWN, JUDGE) == review.WAIT


@pytest.mark.parametrize(
    'thread', [None, {}, {'note': {'id': 10, 'text': 'x'}}]
)
def test_a_missing_or_changed_note_is_redrafted(thread: object) -> None:
    """No note, or one with other text, means drafting anew."""
    got = review.verdict(thread, SHOWN, JUDGE)  # type: ignore[arg-type]
    assert got == review.REDRAFT


def test_ref_names_the_video_and_text_and_the_note_it_replaces() -> None:
    """Same draft, same ref; other text or a replaced note, another."""
    fresh = review.ref_of(_draft())
    assert fresh.startswith(f'{review.REF_PREFIX}3-')
    assert review.ref_of(_draft(text='other')) != fresh
    assert review.ref_of(_draft(55)) == f'{fresh}-r55'


def test_ready_needs_every_part() -> None:
    """Without the token there is no way to the board."""
    full = review.ReviewParams('u', 1, 'head', 't', 300, 'tok')
    assert full.ready
    assert not review.ReviewParams('u', 1, 'head', 't', 300, '').ready


def test_mcp_reply_unwraps_structured_content() -> None:
    """The tool's JSON answer is its structuredContent."""
    raw = json.dumps(
        {'result': {'content': [], 'structuredContent': {'note': {'id': 5}}}}
    ).encode()
    assert siteboard._result('board', raw) == {'note': {'id': 5}}


def test_mcp_tool_error_is_a_refusal() -> None:
    """IsError is the site saying no, not the site being down."""
    raw = json.dumps(
        {
            'result': {
                'content': [{'type': 'text', 'text': 'no'}],
                'isError': True,
            }
        }
    ).encode()
    with pytest.raises(siteboard.BoardRefusedError):
        siteboard._result('board', raw)


@pytest.mark.parametrize('raw', [b'<html>', b'{"error": {"message": "x"}}'])
def test_mcp_garbage_is_unreachable_not_refused(raw: bytes) -> None:
    """A page that is not JSON-RPC is a failure to reach, not a no."""
    with pytest.raises(siteboard.BoardUnreachableError) as caught:
        siteboard._result('board', raw)
    assert not isinstance(caught.value, siteboard.BoardRefusedError)
