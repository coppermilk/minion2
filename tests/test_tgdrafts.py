# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The drafts of @draft_tg for the site's inbox (daetotyoma.com task 627)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC
from datetime import datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING

from minion_core.adapters import userchat
from minions.userbot.core import tgdrafts
from minions.userbot.glue.drafts import DraftDeps
from minions.userbot.glue.drafts import DraftReader

if TYPE_CHECKING:
    from pathlib import Path

NOW = 1_764_230_400.0  # 2025-11-27T08:00:00Z
SEEN = datetime(2025, 11, 27, 7, 0, tzinfo=UTC)
ALBUM = 13_000_000_000_000_001
FIVE = 5


def _msg(mid: int, text: str = '', **over: object) -> userchat.Msg:
    fields: dict[str, object] = {
        'id': mid,
        'text': text,
        'sender_id': 777,  # an author: must never reach the file
        'date': SEEN,
        **over,
    }
    return userchat.Msg(**fields)  # type: ignore[arg-type]


def test_entry_keeps_only_what_the_site_stores() -> None:
    """Id, time, text, media flag and album number; no author."""
    got = tgdrafts.entry(_msg(5, 'bingo', media=True, grouped_id=ALBUM))
    assert got == {
        'msg_id': 5,
        'at': '2025-11-27T07:00:00Z',
        'text': 'bingo',
        'media': True,
        'grouped_id': ALBUM,
    }
    plain = tgdrafts.entry(_msg(6, 'text only'))
    assert plain is not None
    assert (plain['media'], plain['grouped_id']) == (False, None)


def test_an_empty_message_is_not_a_draft() -> None:
    """No text and no media (a service message): left out."""
    assert tgdrafts.entry(_msg(7, '  ')) is None
    assert tgdrafts.entry(_msg(8, '', media=True)) is not None


def test_body_is_newest_first_and_capped() -> None:
    """The last MESSAGES drafts, the newest at the top."""
    rows = [_msg(i, f't{i}') for i in range(1, tgdrafts.MESSAGES + 6)]
    got = tgdrafts.body(rows, NOW)
    ids = [m['msg_id'] for m in got['messages']]  # type: ignore[attr-defined]
    assert ids[0] == tgdrafts.MESSAGES + 5
    assert len(ids) == tgdrafts.MESSAGES
    assert (got['v'], got['generated_at']) == (1, '2025-11-27T08:00:00Z')


def _reader(tmp_path: Path, rows: list[userchat.Msg]) -> DraftReader:
    async def history(chat: str, piece: userchat.Slice) -> list[userchat.Msg]:
        assert (chat, piece) == ('draft_tg', userchat.Slice(limit=30))
        return rows

    deps = DraftDeps(
        account=SimpleNamespace(history=history),  # type: ignore[arg-type]
        outbox=tmp_path / 'outbox',
    )
    return DraftReader(deps)


def test_read_writes_the_outbox_file(tmp_path: Path) -> None:
    """One history read of @draft_tg becomes tg-drafts.json."""
    reader = _reader(tmp_path, [_msg(5, 'hi', media=True)])
    assert asyncio.run(reader.read(NOW)) is True
    path = tmp_path / 'outbox' / tgdrafts.OUTBOX_FILE
    assert json.loads(path.read_text())['messages'][0]['msg_id'] == FIVE


def test_a_later_read_with_the_same_drafts_rewrites_nothing(
    tmp_path: Path,
) -> None:
    """Only the time differs: the file stays, so the relay sends nothing."""
    reader = _reader(tmp_path, [_msg(5, 'hi')])
    asyncio.run(reader.read(NOW))
    assert asyncio.run(reader.read(NOW + 600)) is False


def test_an_empty_read_keeps_the_last_file(tmp_path: Path) -> None:
    """An unreadable channel is not a channel without drafts."""
    asyncio.run(_reader(tmp_path, [_msg(5, 'hi')]).read(NOW))
    assert asyncio.run(_reader(tmp_path, []).read(NOW + 60)) is False
    path = tmp_path / 'outbox' / tgdrafts.OUTBOX_FILE
    assert json.loads(path.read_text())['messages'][0]['msg_id'] == FIVE
