# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Export of the channel's past posts (task 741)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC
from datetime import datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from minion_core.adapters import userchat
from minions.userbot.core import history
from minions.userbot.glue.history import ExportDeps
from minions.userbot.glue.history import HistoryExport

if TYPE_CHECKING:
    from pathlib import Path

NOW = 1_764_230_400.0
START = datetime(2025, 11, 1, tzinfo=UTC)
END = datetime(2026, 2, 1, tzinfo=UTC)
CHANNEL = -100123
TWO = 2
THREE = 3


def at(month: int, day: int, year: int = 2025) -> datetime:
    """Return a moment of a post's day."""
    return datetime(year, month, day, 12, tzinfo=UTC)


def post(msg_id: int, when: datetime, text: str = 'hi') -> userchat.Msg:
    """Build a post with a text."""
    return userchat.Msg(id=msg_id, text=text, date=when, views=10)


def test_a_message_reads_its_numbers_and_reactions() -> None:
    """Views, forwards and every kind of reaction come off the message."""
    star = type('ReactionPaid', (), {})()
    raw = SimpleNamespace(
        id=7,
        views=120,
        forwards=None,
        reactions=SimpleNamespace(
            results=[
                SimpleNamespace(
                    count=5, reaction=SimpleNamespace(emoticon='\u2764')
                ),
                SimpleNamespace(
                    count=2, reaction=SimpleNamespace(document_id=99)
                ),
                SimpleNamespace(count=TWO, reaction=star),
            ]
        ),
    )
    got = userchat._msg(raw)
    assert got.views == 120  # noqa: PLR2004
    assert got.forwards is None
    assert [(t.emoji, t.custom, t.paid) for t in got.tallies] == [
        ('\u2764', '', False),
        ('', '99', False),
        ('', '', True),
    ]


def test_a_message_without_reactions_has_none() -> None:
    """No tally is an empty tuple, not an error."""
    assert userchat._msg(SimpleNamespace(id=1)).tallies == ()


def test_the_period_keeps_both_days() -> None:
    """``to`` is a day kept: the end is midnight after it."""
    start, end = history.period({'from': '2025-11-01', 'to': '2026-01-31'})
    assert (start, end) == (START, END)


@pytest.mark.parametrize(
    'request_body',
    [
        None,
        {},
        {'from': 'x', 'to': '2026-01-01'},
        {'from': '2026-02-01', 'to': '2026-01-01'},
    ],
)
def test_a_bad_request_is_refused(request_body: object) -> None:
    """Not an object, missing, unparsable or backwards: ValueError."""
    with pytest.raises(ValueError):  # noqa: PT011 -- the message varies
        history.period(request_body)


def test_within_drops_the_outside_and_service_lines() -> None:
    """Edges: start kept, end dropped; empty service lines dropped."""
    posts = [
        post(3, END),
        post(2, START),
        post(1, at(10, 31)),
        userchat.Msg(id=4, date=at(12, 1)),
        userchat.Msg(id=5, date=at(12, 2), media=True),
    ]
    assert [p.id for p in history.within(posts, START, END)] == [TWO, 5]


def test_a_row_carries_text_and_numbers_but_no_media() -> None:
    """The post as the site stores it; the paid reaction has no glyph."""
    one = userchat.Msg(
        id=9,
        text='t',
        date=at(11, 2),
        media=True,
        views=5,
        forwards=1,
        comments=0,
        tallies=(userchat.Tally(count=3, paid=True),),
    )
    assert history.row(one) == {
        'id': 9,
        'at': '2025-11-02T12:00:00Z',
        'text': 't',
        'media': True,
        'views': 5,
        'forwards': 1,
        'comments': 0,
        'reactions': [{'paid': True, 'count': 3}],
    }


def test_parts_fit_the_relay_limit_and_keep_every_post() -> None:
    """A long period splits; every part is within the limit, order kept."""
    rows = [history.row(post(i, at(11, 1), 'x' * 3000)) for i in range(1, 13)]
    bodies = history.parts(rows, NOW, complete=True)
    assert len(bodies) > 1
    assert all(history._js_length(b) <= history.BODY_LIMIT for b in bodies)
    assert [b['part'] for b in bodies] == list(range(1, len(bodies) + 1))
    assert {b['of'] for b in bodies} == {len(bodies)}
    ids = [r['id'] for b in bodies for r in b['posts']]  # type: ignore[attr-defined]
    assert ids == list(range(1, 13))


def test_an_empty_period_is_one_empty_part() -> None:
    """No posts still says so, with the completeness flag."""
    (body,) = history.parts([], NOW, complete=False)
    assert body['posts'] == []
    assert body['complete'] is False


def test_too_many_parts_is_an_error_not_a_cut() -> None:
    """A period that does not fit is refused whole."""
    rows = [history.row(post(i, at(11, 1), 'x' * 8000)) for i in range(20)]
    with pytest.raises(history.TooLongError):
        history.parts(rows, NOW, complete=True)


class Channel:
    """A channel of posts that answers ``history`` like the account."""

    def __init__(self, posts: list[userchat.Msg]) -> None:
        """Hold the posts, newest first."""
        self.posts = sorted(posts, key=lambda p: p.id, reverse=True)
        self.calls: list[userchat.Slice] = []

    async def history(
        self, chat: int, span: userchat.Slice
    ) -> list[userchat.Msg]:
        """Newest first, below ``older_than``, ``limit`` of them."""
        assert chat == CHANNEL
        self.calls.append(span)
        below = [
            p
            for p in self.posts
            if not span.older_than or p.id < span.older_than
        ]
        return below[: span.limit]


def exporter(
    tmp_path: Path, posts: list[userchat.Msg]
) -> tuple[HistoryExport, Channel]:
    """Build an exporter over a fake channel, with an outbox."""
    (tmp_path / 'outbox').mkdir()
    channel = Channel(posts)
    deps = ExportDeps(
        account=channel,  # type: ignore[arg-type]
        channel=lambda: CHANNEL,
        request=tmp_path / history.REQUEST_FILE,
        outbox=tmp_path / 'outbox',
    )
    return HistoryExport(deps), channel


def test_a_request_writes_the_period_and_is_consumed(tmp_path: Path) -> None:
    """Posts before the period stop the read; the request file goes."""
    posts = [
        post(1, at(10, 20)),
        post(2, at(11, 5)),
        post(3, at(1, 5, 2026)),
        post(4, at(2, 5, 2026)),
    ]
    work, _ = exporter(tmp_path, posts)
    (tmp_path / history.REQUEST_FILE).write_text(
        json.dumps({'from': '2025-11-01', 'to': '2026-01-31'})
    )
    assert asyncio.run(work.serve()) is True
    body = json.loads((tmp_path / 'outbox' / 'tg-history-1.json').read_text())
    assert [p['id'] for p in body['posts']] == [TWO, THREE]
    assert body['complete'] is True
    assert not (tmp_path / history.REQUEST_FILE).exists()


def test_a_channel_that_runs_out_is_marked_incomplete(tmp_path: Path) -> None:
    """No post older than the start was seen: ``complete`` is False."""
    work, _ = exporter(tmp_path, [post(2, at(11, 5)), post(3, at(12, 5))])
    assert asyncio.run(work.export(START, END, NOW)) is True
    body = json.loads((tmp_path / 'outbox' / 'tg-history-1.json').read_text())
    assert body['complete'] is False
    assert len(body['posts']) == TWO


def test_paging_goes_back_by_id(tmp_path: Path) -> None:
    """Each page starts below the lowest id of the previous one."""
    many = [post(i, at(12, 1)) for i in range(1, 251)]
    many.append(post(0 + 1000, at(1, 1)))
    work, channel = exporter(tmp_path, [*many, post(999, at(10, 1))])
    asyncio.run(work.export(START, END, NOW))
    olders = [c.older_than for c in channel.calls]
    assert olders[0] == 0
    assert olders == sorted(olders, reverse=True)
    assert all(c.before == END for c in channel.calls)


def test_an_unreadable_channel_writes_nothing(tmp_path: Path) -> None:
    """An empty first read is a failure, never an empty period."""
    work, _ = exporter(tmp_path, [])
    assert asyncio.run(work.export(START, END, NOW)) is False
    assert not list((tmp_path / 'outbox').iterdir())


def test_a_bad_request_is_dropped(tmp_path: Path) -> None:
    """Otherwise it would be read again every minute."""
    work, _ = exporter(tmp_path, [post(1, at(11, 5))])
    (tmp_path / history.REQUEST_FILE).write_text('{"from": "no"}')
    assert asyncio.run(work.serve()) is False
    assert not (tmp_path / history.REQUEST_FILE).exists()


def test_no_request_does_nothing(tmp_path: Path) -> None:
    """The common minute: no file, no read."""
    work, channel = exporter(tmp_path, [post(1, at(11, 5))])
    assert asyncio.run(work.serve()) is False
    assert channel.calls == []


def test_a_shorter_rerun_removes_the_old_extra_parts(tmp_path: Path) -> None:
    """A stale part would be relayed beside the new ones."""
    work, _ = exporter(tmp_path, [post(2, at(11, 5))])
    stale = tmp_path / 'outbox' / 'tg-history-2.json'
    stale.write_text('{}')
    asyncio.run(work.export(START, END, NOW))
    assert not stale.exists()
