# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The board review's pure rules (core/review) and the MCP reply unwrap."""

from __future__ import annotations

import asyncio
import dataclasses
import json

import pytest

from minion_core.adapters import siteboard
from minions.userbot.core import review
from minions.userbot.core.models import Approval
from minions.userbot.core.models import Draft
from minions.userbot.core.models import Group
from minions.userbot.glue import board

YES = '\u0434\u0430'
NO = '\u043d\u0435\u0442'
WORDS = Approval(yes=(YES, 'ok'), no=(NO,), board='{title}|{text}|{thumb}')
SHOWN = 'Sketch|post|-'


JUDGE = review.Judge('head', 'userbot', WORDS)
# The draft note as the site's board returns it (shape of board.mjs shape()):
# a root note, signed by the poster's role, not a person.
NOTE = {
    'id': 10,
    'board': 'admin',
    'kind': 'question',
    'parent_id': None,
    'text': SHOWN,
    'tags': ['review'],
    'role': 'userbot',
    'human': False,
    'created_at': '2026-12-01T12:00:00.000Z',
}


def _thread(*replies: dict[str, object]) -> dict[str, object]:
    """Return a draft's thread: the poster's NOTE and the given replies."""
    return {
        'note': dict(NOTE),
        'replies': [{'parent_id': 10, **r} for r in replies],
    }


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
    assert review.note_text(_draft(), WORDS, 1309) == SHOWN
    named = Approval(board='#{thread}')
    assert review.note_text(_draft(), named, 1309) == '#1309'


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
    assert review.verdict(_thread(reply), JUDGE) == expected


def test_the_first_decisive_reply_wins() -> None:
    """An earlier no is not overturned by a later yes."""
    thread = _thread(_by(YES, at='b'), _by(NO, at='a'))
    assert review.verdict(thread, JUDGE) == review.NO


def test_a_yes_in_a_reply_to_another_note_is_ignored() -> None:
    """A reply under some other note is not this draft's answer."""
    thread = _thread()
    thread['replies'] = [{'parent_id': 99, **_by(YES)}]
    assert review.verdict(thread, JUDGE) == review.WAIT


@pytest.mark.parametrize(
    'note',
    [
        None,
        {**NOTE, 'role': 'smm'},  # another role's note
        {**NOTE, 'human': True},  # a person's note
        {**NOTE, 'parent_id': 7},  # a reply, not a root note
    ],
)
def test_a_note_that_is_not_the_posters_root_is_redrafted(
    note: dict[str, object] | None,
) -> None:
    """No note, or one the poster did not sign as a root, means anew."""
    thread = {'note': note, 'replies': []} if note else {}
    assert review.verdict(thread, JUDGE) == review.REDRAFT


def test_the_note_text_does_not_decide() -> None:
    """The server normalises text; a changed text is still the draft."""
    thread = _thread(_by(YES))
    thread['note'] = {**NOTE, 'text': 'normalised'}
    assert review.verdict(thread, JUDGE) == review.YES


def test_ref_names_the_video_and_text_and_the_note_it_replaces() -> None:
    """Same draft, same ref; other text or a replaced note, another."""
    fresh = review.ref_of(_draft())
    assert fresh.startswith(f'{review.REF_PREFIX}3-')
    assert review.ref_of(_draft(text='other')) != fresh
    assert review.ref_of(_draft(55)) == f'{fresh}-r55'


def test_ready_needs_every_part() -> None:
    """Without the token there is no way to the board."""
    full = review.ReviewParams('u', 1, 'head', 'bot', 't', 300, 'tok')
    assert full.ready
    assert not dataclasses.replace(full, token='').ready
    assert not dataclasses.replace(full, poster='').ready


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


def test_a_draft_goes_to_the_board_as_a_root_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contract: no parent, so the approver's reply lands under the draft.

    The board flattens a reply to a reply into the thread's root
    (daetotyoma.com workers/go/src/board.mjs), so a draft posted under the
    review thread would never see its own answers.
    """
    calls: list[tuple[str, dict[str, object]]] = []

    def call(
        _endpoint: object, tool: str, arguments: dict[str, object]
    ) -> dict[str, object]:
        calls.append((tool, arguments))
        return {'note': {'id': 42, 'parent_id': None}}

    monkeypatch.setattr(siteboard, 'call', call)
    params = review.ReviewParams('u', 1309, 'head', 'bot', 't', 300, 'tok')
    got = asyncio.run(board.SiteBoard(params).post_draft('text', 'ref'))

    assert got == 42  # noqa: PLR2004 -- the id the fake board gave
    [(tool, arguments)] = calls
    assert tool == 'board_post'
    assert 'parent' not in arguments
