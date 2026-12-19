# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The words of voice drafts for the site (daetotyoma.com task 731)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC
from datetime import datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING

from minion_core.adapters import userchat
from minion_core.adapters.userchat import Gate
from minion_core.adapters.userchat import Heard
from minion_core.adapters.userchat import Pace
from minions.userbot.core import drafttranscripts
from minions.userbot.core import tgdrafts
from minions.userbot.core.drafttranscripts import Ledger
from minions.userbot.glue.drafts import DraftDeps
from minions.userbot.glue.drafts import DraftReader
from tests.conftest import install_telethon_stub

if TYPE_CHECKING:
    from pathlib import Path

NOW = 1_764_230_400.0  # 2025-11-27T08:00:00Z
SEEN = datetime(2025, 11, 27, 7, 0, tzinfo=UTC)


def _msg(mid: int, text: str = '', **over: object) -> userchat.Msg:
    fields: dict[str, object] = {
        'id': mid,
        'text': text,
        'date': SEEN,
        **over,
    }
    return userchat.Msg(**fields)  # type: ignore[arg-type]


def _voice(mid: int, kind: str = 'voice') -> userchat.Msg:
    return _msg(mid, media=True, kind=kind, duration=40)


def test_only_voice_notes_and_circles_are_asked_for() -> None:
    """A photo, a video and plain text carry no speech to ask about."""
    rows = [
        _msg(1, 'text'),
        _msg(2, media=True, kind='photo'),
        _msg(3, media=True, kind='video'),
        _voice(4),
        _voice(5, 'round'),
    ]
    got = drafttranscripts.wanted(rows, Ledger())
    assert [m.id for m in got] == [5, 4]


def test_the_newest_come_first_and_a_read_asks_for_a_few() -> None:
    """One read of the channel never costs more than PER_READ requests."""
    rows = [_voice(i) for i in range(1, 8)]
    got = drafttranscripts.wanted(rows, Ledger())
    assert [m.id for m in got] == [7, 6][: drafttranscripts.PER_READ]
    assert len(got) == drafttranscripts.PER_READ


def test_a_heard_message_is_never_asked_again() -> None:
    """The final text is kept; the request is not repeated."""
    ledger = Ledger(heard={7: 'hello'})
    got = drafttranscripts.wanted([_voice(7), _voice(6)], ledger)
    assert [m.id for m in got] == [6]


def test_a_final_text_settles_the_message() -> None:
    """Telegram's complete answer is the transcript, as one clean line."""
    ledger = Ledger()
    done = drafttranscripts.take(ledger, 7, Heard('  two\n words  '))
    assert done
    assert ledger.heard == {7: 'two words'}
    assert ledger.tries == {}


def test_a_pending_text_waits_until_it_stops_changing() -> None:
    """Still listening: the same text twice in a row counts as final."""
    ledger = Ledger()
    assert not drafttranscripts.take(ledger, 7, Heard('one', pending=True))
    assert ledger.heard == {}
    assert not drafttranscripts.take(ledger, 7, Heard('one two', pending=True))
    assert drafttranscripts.take(ledger, 7, Heard('one two', pending=True))
    assert ledger.heard == {7: 'one two'}
    assert ledger.partial == {}


def test_a_failed_request_is_a_try_and_tries_run_out() -> None:
    """No Premium, a gone message, a busy Telegram: asked a few times."""
    ledger = Ledger()
    row = _voice(7)
    for _ in range(drafttranscripts.TRIES):
        assert drafttranscripts.wanted([row], ledger) == [row]
        assert not drafttranscripts.take(ledger, 7, None)
    assert drafttranscripts.wanted([row], ledger) == []
    assert ledger.heard == {}


def test_an_empty_answer_is_not_a_transcript() -> None:
    """Silence stays without the field instead of an empty transcript."""
    ledger = Ledger()
    assert not drafttranscripts.take(ledger, 7, Heard(''))
    assert ledger.heard == {}
    assert ledger.tries == {7: 1}


def test_the_last_try_keeps_what_was_heard_so_far() -> None:
    """A text that never settles is still better than none."""
    ledger = Ledger()
    for n in range(drafttranscripts.TRIES):
        done = drafttranscripts.take(
            ledger, 7, Heard(f'part {n}', pending=True)
        )
    assert done
    assert ledger.heard == {7: f'part {drafttranscripts.TRIES - 1}'}


def test_a_transcript_is_cut_to_what_the_site_keeps() -> None:
    """The site stores 4096 characters of it; so does the ledger."""
    ledger = Ledger()
    drafttranscripts.take(ledger, 7, Heard('a' * 5000))
    assert len(ledger.heard[7]) == drafttranscripts.TEXT_CHARS


def test_messages_gone_from_the_channel_are_forgotten() -> None:
    """The ledger holds only what the last read of the channel showed."""
    ledger = Ledger(heard={1: 'old', 7: 'new'}, partial={2: 'x'}, tries={2: 1})
    drafttranscripts.forget(ledger, [_voice(7)])
    assert ledger.heard == {7: 'new'}
    assert ledger.partial == {}
    assert ledger.tries == {}
    drafttranscripts.forget(ledger, [])
    assert ledger.heard == {7: 'new'}


def test_the_ledger_survives_the_file_and_a_broken_one_is_empty() -> None:
    """What the file holds is read back; garbage starts from nothing."""
    ledger = Ledger(heard={7: 'new'}, partial={6: 'half'}, tries={6: 2})
    again = Ledger.load(json.loads(json.dumps(ledger.dump())))
    assert again == ledger
    assert Ledger.load(None) == Ledger()
    assert Ledger.load(
        {'heard': {'x': 'y', '7': ''}, 'tries': {'6': 'z'}}
    ) == (Ledger())


def test_the_entry_carries_the_transcript() -> None:
    """The words go next to the voice note's facts; none -- no key."""
    got = tgdrafts.entry(_voice(7), 'hello there')
    assert got is not None
    assert got['transcript'] == 'hello there'
    assert got['kind'] == 'voice'
    plain = tgdrafts.entry(_voice(7))
    assert plain is not None
    assert 'transcript' not in plain


def test_a_body_over_the_limit_drops_the_oldest_transcripts() -> None:
    """Every draft stays; the words of the oldest go first."""
    rows = [_voice(i) for i in range(1, 21)]
    heard = {m.id: 'b' * tgdrafts.TEXT_CHARS for m in rows}
    body = tgdrafts.body(rows, NOW, heard)
    assert tgdrafts.units(body) <= tgdrafts.BODY_CHARS
    messages = body['messages']
    assert isinstance(messages, list)
    assert len(messages) == len(rows)
    kept = [m['msg_id'] for m in messages if 'transcript' in m]
    assert kept
    assert kept == sorted(kept, reverse=True)
    assert kept[0] == rows[-1].id
    assert len(kept) < len(rows)


def test_units_count_the_way_javascript_does() -> None:
    """A character outside the BMP is two units; Cyrillic is one."""
    assert tgdrafts.units('\u0436') == len('"x"')
    assert tgdrafts.units('\U0001f600') == len('"xx"')
    assert tgdrafts.units({'a': [1, 2]}) == len('{"a":[1,2]}')


def _reader(
    tmp_path: Path,
    rows: list[userchat.Msg],
    answers: dict[int, Heard | None],
) -> tuple[DraftReader, list[int]]:
    asked: list[int] = []

    async def history(
        _chat: object, _slice: userchat.Slice
    ) -> list[userchat.Msg]:
        return list(rows)

    async def transcribe(_chat: object, msg_id: int) -> Heard | None:
        asked.append(msg_id)
        return answers.get(msg_id)

    account = SimpleNamespace(history=history, transcribe=transcribe)
    deps = DraftDeps(
        account=account,  # type: ignore[arg-type]
        outbox=tmp_path / 'outbox',
        transcripts=tmp_path / drafttranscripts.LEDGER_FILE,
    )
    return DraftReader(deps), asked


def _written(tmp_path: Path) -> dict[int, dict[str, object]]:
    path = tmp_path / 'outbox' / tgdrafts.OUTBOX_FILE
    body = json.loads(path.read_text())
    return {m['msg_id']: m for m in body['messages']}


def test_the_reader_writes_the_words_and_asks_once(tmp_path: Path) -> None:
    """The transcript reaches the file; the next read asks nothing."""
    rows = [_msg(8, 'text'), _voice(7)]
    reader, asked = _reader(tmp_path, rows, {7: Heard('a joke about tea')})
    assert asyncio.run(reader.read(NOW))
    assert _written(tmp_path)[7]['transcript'] == 'a joke about tea'
    assert 'transcript' not in _written(tmp_path)[8]
    assert not asyncio.run(reader.read(NOW + 600))
    assert asked == [7]
    ledger = json.loads((tmp_path / drafttranscripts.LEDGER_FILE).read_text())
    assert ledger['heard'] == {'7': 'a joke about tea'}


def test_a_refusal_keeps_the_drafts_and_asks_again(tmp_path: Path) -> None:
    """Without the words the draft still goes out; later reads retry."""
    reader, asked = _reader(tmp_path, [_voice(7)], {7: None})
    assert asyncio.run(reader.read(NOW))
    assert 'transcript' not in _written(tmp_path)[7]
    for n in range(1, drafttranscripts.TRIES + 3):
        asyncio.run(reader.read(NOW + 600 * n))
    assert asked == [7] * drafttranscripts.TRIES


def test_the_words_arrive_on_a_later_read(tmp_path: Path) -> None:
    """A late transcript changes the file, so it is written again."""
    answers: dict[int, Heard | None] = {7: None}
    reader, _asked = _reader(tmp_path, [_voice(7)], answers)
    assert asyncio.run(reader.read(NOW))
    answers[7] = Heard('now i hear it')
    assert asyncio.run(reader.read(NOW + 600))
    assert _written(tmp_path)[7]['transcript'] == 'now i hear it'


def test_without_a_ledger_nothing_is_asked(tmp_path: Path) -> None:
    """The words are an option of the profile's wiring, off by default."""

    async def history(
        _chat: object, _slice: userchat.Slice
    ) -> list[userchat.Msg]:
        return [_voice(7)]

    account = SimpleNamespace(history=history)
    reader = DraftReader(
        DraftDeps(
            account=account,  # type: ignore[arg-type]
            outbox=tmp_path / 'outbox',
        )
    )
    assert asyncio.run(reader.read(NOW))
    assert 'transcript' not in _written(tmp_path)[7]


class _Client:
    """A Telethon client that answers one raw request."""

    def __init__(self, answer: object) -> None:
        self.answer = answer
        self.requests: list[object] = []

    async def __call__(self, request: object) -> object:
        self.requests.append(request)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_the_account_asks_telegram_for_the_words() -> None:
    """One messages.transcribeAudio request for the chat and the message."""
    install_telethon_stub()
    client = _Client(SimpleNamespace(text='hello', pending=True))
    account = userchat.Account(client, Gate({}, Pace()))
    got = asyncio.run(account.transcribe('draft_tg', 7))
    assert got == Heard('hello', pending=True)
    (request,) = client.requests
    assert type(request).__name__ == 'TranscribeAudioRequest'
    assert (request.peer, request.msg_id) == ('draft_tg', 7)  # type: ignore[attr-defined]


def test_a_refused_request_is_none() -> None:
    """No Premium, no voice in the message: the caller gets None."""
    install_telethon_stub()
    client = _Client(RuntimeError('PREMIUM_ACCOUNT_REQUIRED'))
    account = userchat.Account(client, Gate({}, Pace()))
    assert asyncio.run(account.transcribe('draft_tg', 7)) is None
