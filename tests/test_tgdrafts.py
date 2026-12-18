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
from minion_core.richtext import EMOJI
from minion_core.richtext import LINK
from minion_core.richtext import Span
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


def test_custom_emoji_keep_their_id_and_place() -> None:
    """Only emoji spans leave, as offset/length/id; plain text has no key."""
    spans = (Span(EMOJI, 3, 1, '5300000000000000001'), Span(LINK, 0, 2, 'u'))
    got = tgdrafts.entry(_msg(9, 'ab \u2614 c', spans=spans))
    assert got is not None
    assert got['custom_emoji'] == [
        {'offset': 3, 'length': 1, 'id': '5300000000000000001'}
    ]
    plain = tgdrafts.entry(_msg(10, 'no emoji', spans=spans[1:]))
    assert plain is not None
    assert 'custom_emoji' not in plain


def test_an_emoji_cut_off_by_the_text_limit_is_dropped() -> None:
    """A run past TEXT_CHARS points outside the text that is sent."""
    text = 'x' * (tgdrafts.TEXT_CHARS + 5)
    spans = (
        Span(EMOJI, tgdrafts.TEXT_CHARS - 1, 1, '1'),
        Span(EMOJI, tgdrafts.TEXT_CHARS, 1, '2'),
    )
    got = tgdrafts.entry(_msg(11, text, spans=spans))
    assert got is not None
    assert [e['id'] for e in got['custom_emoji']] == ['1']  # type: ignore[attr-defined]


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


def test_entry_carries_reply_kind_and_file_facts() -> None:
    """A reply, voice facts and raw reach the site; empty ones do not."""
    voice = tgdrafts.entry(
        _msg(
            31,
            media=True,
            reply_to=27,
            quote='post',
            kind='voice',
            duration=12,
            mime='audio/ogg',
            size=4096,
            raw={'_': 'Message'},
        )
    )
    assert voice is not None
    assert voice['reply_to_msg_id'] == 27  # noqa: PLR2004
    assert voice['reply_quote'] == 'post'
    assert (voice['kind'], voice['duration']) == ('voice', 12)
    assert (voice['mime'], voice['size']) == ('audio/ogg', 4096)
    assert voice['raw'] == {'_': 'Message'}
    plain = tgdrafts.entry(_msg(32, 'text'))
    assert plain is not None
    assert set(plain) == {'msg_id', 'at', 'text', 'media', 'grouped_id'}


def _tl(name: str, **fields: object) -> SimpleNamespace:
    """Return a stand-in for a Telethon class (the adapter reads its name)."""
    return type(name, (SimpleNamespace,), {})(**fields)


def _doc(*attrs: object, mime: str = 'video/mp4') -> SimpleNamespace:
    doc = SimpleNamespace(attributes=list(attrs), mime_type=mime, size=900)
    return _tl('MessageMediaDocument', document=doc)


def test_media_facts_name_the_attachment() -> None:
    """Photo, voice, circle, video, sticker and a plain image document."""
    facts = userchat._media_facts
    assert facts(None) == {}
    assert facts(_tl('MessageMediaPhoto')) == {'kind': 'photo'}
    assert facts(_tl('MessageMediaPoll'))['kind'] == 'poll'
    assert facts(_tl('MessageMediaWebPage'))['kind'] == 'page'
    assert facts(_tl('MessageMediaGeo'))['kind'] == 'other'
    voice = _tl('DocumentAttributeAudio', voice=True, duration=7)
    got = facts(_doc(voice, mime='audio/ogg'))
    assert (got['kind'], got['duration'], got['mime']) == (
        'voice',
        7,
        'audio/ogg',
    )
    video = _tl('DocumentAttributeVideo', round_message=False, duration=3)
    assert facts(_doc(video))['kind'] == 'video'
    circle = _tl('DocumentAttributeVideo', round_message=True, duration=3)
    assert facts(_doc(circle))['kind'] == 'round'
    assert facts(_doc(_tl('DocumentAttributeSticker')))['kind'] == 'sticker'
    named = _tl('DocumentAttributeFilename', file_name='download (8).jpg')
    got = facts(_doc(named, mime='image/jpeg'))
    assert (got['kind'], got['file_name'], got['size']) == (
        'document',
        'download (8).jpg',
        900,
    )


def test_raw_drops_noise_and_stays_small() -> None:
    """Hashes, bytes and thumbnails leave; a too big element becomes a stub."""
    big = SimpleNamespace(
        to_dict=lambda: {
            '_': 'Message',
            'id': 5,
            'message': 'text is elsewhere',
            'date': SEEN,
            'media': {
                '_': 'MessageMediaDocument',
                'document': {'access_hash': 1, 'thumbs': [1], 'blob': b'x'},
            },
        }
    )
    got = userchat._raw(big)
    assert got['id'] == 5  # noqa: PLR2004
    assert 'message' not in got
    assert got['date'] == SEEN.isoformat()
    assert got['media'] == {
        '_': 'MessageMediaDocument',
        'document': {'blob': None},
    }
    huge = SimpleNamespace(
        to_dict=lambda: {
            '_': 'Message',
            'media': {'_': 'X', 'pad': 'a' * 2000},
        }
    )
    assert userchat._raw(huge) == {
        '_': 'Message',
        'truncated': True,
        'media': 'X',
    }
    assert userchat._raw(object()) == {}
