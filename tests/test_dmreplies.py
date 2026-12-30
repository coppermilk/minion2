# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The chats the site wrote into, both sides, for the site's inbox."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC
from datetime import datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING

from minion_core.adapters import userchat
from minions.userbot.core import dmreplies
from minions.userbot.glue.dmreplies import DmReplies
from minions.userbot.glue.dmreplies import ReplyDeps

if TYPE_CHECKING:
    from pathlib import Path

NOW = 1_764_230_400.0  # 2025-11-27T08:00:00Z
WHEN = datetime(2025, 11, 27, 7, 0, tzinfo=UTC)
LUCY = '@lucyhatesu'


def _row(what: str, to: str) -> str:
    return json.dumps({'at': 1.0, 'package': 'p', 'what': what, 'to': to})


def test_addressees_are_the_dm_rows_only_each_once() -> None:
    """Pins and junk lines name nobody; a repeat is one addressee."""
    lines = [
        _row('dm', '@Lucyhatesu'),
        _row('pin', '@someone'),
        'not json',
        _row('dm', '@other'),
        _row('dm', LUCY),
    ]
    assert dmreplies.addressees(lines) == [LUCY, '@other']


def test_a_row_without_an_at_sign_names_nobody() -> None:
    """The addressee is an @username, as the site's dm action demands."""
    assert dmreplies.addressees([_row('dm', 'lucy'), _row('dm', '@')]) == []


def test_our_message_names_the_addressee_in_to() -> None:
    """Ours goes out under ``to``, theirs under ``from``: both are kept."""
    ours = userchat.Msg(id=1, text='hi', out=True, date=WHEN)
    theirs = userchat.Msg(id=2, text='hello', date=WHEN)
    assert dmreplies.entry(LUCY, ours) == {
        'to': LUCY,
        'id': 1,
        'at': '2025-11-27T07:00:00Z',
        'text': 'hi',
    }
    got = dmreplies.entry(LUCY, theirs)
    assert got is not None
    assert got['from'] == LUCY
    assert 'to' not in got


def test_a_message_without_text_is_kept_only_with_an_attachment() -> None:
    """A voice note is part of the talk; a blank service line is not."""
    blank = userchat.Msg(id=2, text='  ', date=WHEN)
    voice = userchat.Msg(id=3, text='', media=True, date=WHEN)
    assert dmreplies.entry(LUCY, blank) is None
    got = dmreplies.entry(LUCY, voice)
    assert got is not None
    assert (got['text'], got['media']) == ('', True)


def test_a_reply_is_cut_to_the_text_limit() -> None:
    """A long answer is cut at 1000 characters, spaces folded."""
    long = userchat.Msg(id=3, text='a  b ' * 1000, date=WHEN)
    got = dmreplies.entry(LUCY, long)
    assert got is not None
    assert len(str(got['text'])) == dmreplies.TEXT_CHARS
    assert got['from'] == LUCY
    assert got['at'] == '2025-11-27T07:00:00Z'


def test_body_keeps_the_newest_replies_within_the_limit() -> None:
    """More replies than the cap: the newest stay."""
    rows = [
        {
            'from': LUCY,
            'id': i,
            'at': f'2025-11-27T07:{i % 60:02d}:00Z',
            'text': 'x',
        }
        for i in range(dmreplies.REPLIES_MAX + 5)
    ]
    got = dmreplies.body(rows, NOW)
    assert len(got['replies']) == dmreplies.REPLIES_MAX  # type: ignore[arg-type]
    assert got['cut'] == [LUCY]


def _talk(count: int, text: str = 'x') -> list[dict[str, object]]:
    """Build a chat of ``count`` messages, ours and hers by turns."""
    return [
        {
            'to' if i % 2 else 'from': LUCY,
            'id': i + 1,
            'at': f'2025-11-27T07:{i:02d}:00Z',
            'text': text,
        }
        for i in range(count)
    ]


def test_body_splits_the_sides_and_names_a_full_read_as_cut() -> None:
    """Both sides fit: nothing is cut but the chat whose read was full."""
    got = dmreplies.body(_talk(4), NOW, full=['@Other'])
    assert [r['id'] for r in got['replies']] == [3, 1]  # type: ignore[attr-defined]
    assert [r['id'] for r in got['sent']] == [4, 2]  # type: ignore[attr-defined]
    assert got['cut'] == ['@other']


def test_body_past_the_limit_drops_the_oldest_and_leaves_no_hole() -> None:
    """Rows that do not fit are the oldest of both sides, as one tail."""
    rows = _talk(40, 'y' * dmreplies.TEXT_CHARS)
    got = dmreplies.body(rows, NOW)
    text = json.dumps(got, ensure_ascii=False, separators=(',', ':'))
    assert len(text) <= dmreplies.BODY_LIMIT
    kept = sorted(
        int(r['id'])
        for r in [*got['replies'], *got['sent']]  # type: ignore[misc]
    )
    assert kept
    assert kept == list(range(kept[0], 41))
    assert got['cut'] == [LUCY]


def test_every_chat_keeps_its_last_message_when_room_is_short() -> None:
    """An old chat is not pushed out whole by a busy new one."""
    old = {'from': '@old_chat', 'id': 1, 'at': '2025-11-01T07:00:00Z'}
    rows = [{**old, 'text': 'still waiting'}]
    rows += _talk(40, 'y' * dmreplies.TEXT_CHARS)
    got = dmreplies.body(rows, NOW)
    assert [r['text'] for r in got['replies'] if r['from'] == '@old_chat'] == [  # type: ignore[attr-defined]
        'still waiting'
    ]
    assert got['cut'] == [LUCY]


def _reader(
    tmp_path: Path,
    chats: dict[str, list[userchat.Msg]],
    lines: list[str],
) -> tuple[DmReplies, list[str]]:
    asked: list[str] = []

    async def history(chat: str, piece: userchat.Slice) -> list[userchat.Msg]:
        asked.append(chat)
        assert piece.limit == dmreplies.READ_PER_CHAT
        return chats.get(chat, [])

    journal = tmp_path / 'tgedit.journal'
    journal.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    deps = ReplyDeps(
        account=SimpleNamespace(history=history),  # type: ignore[arg-type]
        journal=journal,
        outbox=tmp_path / 'outbox',
    )
    return DmReplies(deps), asked


def test_the_addressees_answer_is_written_and_nobody_else_is_read(
    tmp_path: Path,
) -> None:
    """Her answer and our message are both kept; only her chat is read."""
    chats = {
        LUCY: [
            userchat.Msg(id=11, text='thanks!', date=WHEN),
            userchat.Msg(id=10, text='hello', out=True, date=WHEN),
        ]
    }
    reader, asked = _reader(tmp_path, chats, [_row('dm', LUCY)])
    assert asyncio.run(reader.read(NOW)) is True
    assert asked == [LUCY]
    path = tmp_path / 'outbox' / dmreplies.OUTBOX_FILE
    got = json.loads(path.read_text())
    assert [(r['from'], r['text']) for r in got['replies']] == [
        (LUCY, 'thanks!')
    ]
    assert [(r['to'], r['text']) for r in got['sent']] == [(LUCY, 'hello')]
    assert got['cut'] == []


def test_no_journal_means_no_read_and_no_file(tmp_path: Path) -> None:
    """Nobody was written to: no chat is opened."""
    reader, asked = _reader(tmp_path, {}, [])
    reader.deps.journal.unlink()
    assert asyncio.run(reader.read(NOW)) is False
    assert asked == []
    assert not (tmp_path / 'outbox' / dmreplies.OUTBOX_FILE).exists()


def test_an_unreadable_chat_keeps_its_last_rows(tmp_path: Path) -> None:
    """A failed read must not tell the site the answer was deleted."""
    good = {
        LUCY: [
            userchat.Msg(id=11, text='thanks!', date=WHEN),
            userchat.Msg(id=10, text='hello', out=True, date=WHEN),
        ]
    }
    reader, _ = _reader(tmp_path, good, [_row('dm', LUCY)])
    asyncio.run(reader.read(NOW))
    bad, _ = _reader(tmp_path, {}, [_row('dm', LUCY)])
    asyncio.run(bad.read(NOW + 600))
    path = tmp_path / 'outbox' / dmreplies.OUTBOX_FILE
    got = json.loads(path.read_text())
    assert got['replies'][0]['text'] == 'thanks!'
    assert got['sent'][0]['text'] == 'hello'


def test_a_file_of_the_older_reader_is_read_without_its_sent(
    tmp_path: Path,
) -> None:
    """The file on the NAS today has only ``replies``: they are kept."""
    reader, _ = _reader(tmp_path, {}, [_row('dm', LUCY)])
    path = tmp_path / 'outbox' / dmreplies.OUTBOX_FILE
    path.parent.mkdir(parents=True)
    old = {
        'v': 1,
        'generated_at': '2025-11-27T07:00:00Z',
        'replies': [
            {'from': LUCY, 'id': 11, 'at': None, 'text': 'thanks!'},
        ],
    }
    path.write_text(json.dumps(old), encoding='utf-8')
    assert asyncio.run(reader.read(NOW)) is True
    got = json.loads(path.read_text())
    assert [r['id'] for r in got['replies']] == [11]
    assert got['sent'] == []


def test_a_full_read_marks_the_chat_as_cut(tmp_path: Path) -> None:
    """A chat that fills the read may hold older messages: say so."""
    many = [
        userchat.Msg(id=i, text='x', out=bool(i % 2), date=WHEN)
        for i in range(dmreplies.READ_PER_CHAT, 0, -1)
    ]
    reader, _ = _reader(tmp_path, {LUCY: many}, [_row('dm', LUCY)])
    asyncio.run(reader.read(NOW))
    path = tmp_path / 'outbox' / dmreplies.OUTBOX_FILE
    assert json.loads(path.read_text())['cut'] == [LUCY]


def test_a_pass_that_changes_nothing_leaves_the_file(tmp_path: Path) -> None:
    """Only the time differs: the file stays, so the relay sends nothing."""
    chats = {LUCY: [userchat.Msg(id=11, text='thanks!', date=WHEN)]}
    reader, _ = _reader(tmp_path, chats, [_row('dm', LUCY)])
    assert asyncio.run(reader.read(NOW)) is True
    assert asyncio.run(reader.read(NOW + 600)) is False
