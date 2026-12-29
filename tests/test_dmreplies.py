# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Replies to the site's private messages for the site's inbox (task 885)."""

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


def test_our_own_and_empty_messages_are_not_replies() -> None:
    """Only what the addressee wrote counts, and only with text."""
    ours = userchat.Msg(id=1, text='hi', out=True, date=WHEN)
    blank = userchat.Msg(id=2, text='  ', date=WHEN)
    assert dmreplies.entry(LUCY, ours) is None
    assert dmreplies.entry(LUCY, blank) is None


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
    """Our message is skipped, her answer is kept; only her chat is read."""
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
    got = json.loads(path.read_text())['replies']
    assert [(r['from'], r['text']) for r in got] == [(LUCY, 'thanks!')]


def test_no_journal_means_no_read_and_no_file(tmp_path: Path) -> None:
    """Nobody was written to: no chat is opened."""
    reader, asked = _reader(tmp_path, {}, [])
    reader.deps.journal.unlink()
    assert asyncio.run(reader.read(NOW)) is False
    assert asked == []
    assert not (tmp_path / 'outbox' / dmreplies.OUTBOX_FILE).exists()


def test_an_unreadable_chat_keeps_its_last_rows(tmp_path: Path) -> None:
    """A failed read must not tell the site the answer was deleted."""
    good = {LUCY: [userchat.Msg(id=11, text='thanks!', date=WHEN)]}
    reader, _ = _reader(tmp_path, good, [_row('dm', LUCY)])
    asyncio.run(reader.read(NOW))
    bad, _ = _reader(tmp_path, {}, [_row('dm', LUCY)])
    asyncio.run(bad.read(NOW + 600))
    path = tmp_path / 'outbox' / dmreplies.OUTBOX_FILE
    assert json.loads(path.read_text())['replies'][0]['text'] == 'thanks!'


def test_a_pass_that_changes_nothing_leaves_the_file(tmp_path: Path) -> None:
    """Only the time differs: the file stays, so the relay sends nothing."""
    chats = {LUCY: [userchat.Msg(id=11, text='thanks!', date=WHEN)]}
    reader, _ = _reader(tmp_path, chats, [_row('dm', LUCY)])
    assert asyncio.run(reader.read(NOW)) is True
    assert asyncio.run(reader.read(NOW + 600)) is False
