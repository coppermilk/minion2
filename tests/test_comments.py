# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Channel comment counts for the site's inbox (task 213, part B)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC
from datetime import datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING

from minion_core.adapters import userchat
from minions.userbot.core import comments
from minions.userbot.glue.comments import POSTS
from minions.userbot.glue.comments import CommentCounter
from minions.userbot.glue.comments import CounterDeps

if TYPE_CHECKING:
    from pathlib import Path

NOW = 1_764_230_400.0  # 2025-11-27T08:00:00Z
CHANNEL = -100123
FOUR = 4
GROUP = -100456
THREAD_ROOT = 6185
ROOT = 5000  # a post's thread root is its id plus this


def test_a_channel_post_reads_its_comment_count() -> None:
    """``replies.comments`` marks the discussion count of a channel post."""
    assert (
        userchat._comments(SimpleNamespace(comments=True, replies=FOUR))
        == FOUR
    )
    unset = SimpleNamespace(comments=True, replies=None)
    assert userchat._comments(unset) == 0


def test_a_post_without_a_discussion_has_no_count() -> None:
    """No replies, or a group's reply thread: None, never a fake zero."""
    assert userchat._comments(None) is None
    thread = SimpleNamespace(comments=False, replies=7)
    assert userchat._comments(thread) is None


def test_counts_keep_posts_that_take_comments_newest_first() -> None:
    """Zero is a count; a post with comments off is left out."""
    posts = [
        userchat.Msg(id=1170, comments=3),
        userchat.Msg(id=1175, comments=0),
        userchat.Msg(id=1174, comments=None),
    ]
    assert list(comments.counts(posts).items()) == [('1175', 0), ('1170', 3)]


def test_body_says_when_the_channel_takes_no_comments() -> None:
    """No post takes comments: discussion False, so the site can say why."""
    got = comments.body({}, NOW)
    assert got == {
        'v': 1,
        'generated_at': '2025-11-27T08:00:00Z',
        'discussion': False,
        'posts': {},
    }
    assert comments.body({'1': 2}, NOW)['discussion'] is True


def _counter(  # noqa: PLR0913
    tmp_path: Path,
    rows: list[userchat.Msg],
    threads: dict[int, list[userchat.Msg]] | None = None,
    *,
    album: frozenset[int] = frozenset(),
) -> tuple[CommentCounter, list[userchat.Slice]]:
    asked: list[userchat.Slice] = []

    async def history(chat: int, piece: userchat.Slice) -> list[userchat.Msg]:
        if chat == GROUP:
            return (threads or {}).get(piece.under, [])
        assert chat == CHANNEL
        asked.append(piece)
        return rows

    async def thread(channel: int, post: int) -> list[tuple[int, int]]:
        assert channel == CHANNEL
        if post in album:
            # An album: the first copy holds no thread, the second does.
            return [(GROUP, post + ROOT - 1), (GROUP, post + ROOT)]
        return [(GROUP, post + ROOT)] if post in threads_of else []

    threads = threads or {}
    threads_of = {under - ROOT for under in threads}
    deps = CounterDeps(
        account=SimpleNamespace(history=history, discussion_roots=thread),  # type: ignore[arg-type]
        channel=lambda: CHANNEL,
        outbox=tmp_path / 'outbox',
    )
    return CommentCounter(deps), asked


def test_count_writes_the_outbox_file_from_one_read(tmp_path: Path) -> None:
    """One history read of the last POSTS posts becomes tg-comments.json."""
    counter, asked = _counter(tmp_path, [userchat.Msg(id=1175, comments=2)])
    assert asyncio.run(counter.count(NOW)) is True
    assert asked == [userchat.Slice(limit=POSTS)]
    path = tmp_path / 'outbox' / comments.OUTBOX_FILE
    assert json.loads(path.read_text())['posts'] == {'1175': 2}


def test_an_empty_read_keeps_the_last_file(tmp_path: Path) -> None:
    """A failed read must not tell the site the channel lost its comments."""
    good, _ = _counter(tmp_path, [userchat.Msg(id=1175, comments=2)])
    asyncio.run(good.count(NOW))
    empty, _ = _counter(tmp_path, [])
    assert asyncio.run(empty.count(NOW + 60)) is False
    path = tmp_path / 'outbox' / comments.OUTBOX_FILE
    assert json.loads(path.read_text())['posts'] == {'1175': 2}


def _comment(mid: int, text: str, reply_to: int = 0) -> userchat.Msg:
    return userchat.Msg(
        id=mid,
        chat_id=GROUP,
        text=text,
        sender_id=777,  # an author: must never reach the file
        reply_to=reply_to or THREAD_ROOT,
        root=THREAD_ROOT,
        date=datetime(2025, 11, 27, 7, 0, tzinfo=UTC),
    )


def test_entry_drops_the_author_and_marks_first_level_comments() -> None:
    """Only post, id, time, text, reply_to; a reply to the root is None."""
    top = comments.entry(1185, 6185, _comment(9, ' opened\n fine ', 6185))
    assert top == {
        'post': 1185,
        'id': 9,
        'at': '2025-11-27T07:00:00Z',
        'text': 'opened fine',
        'reply_to': None,
    }
    nested = comments.entry(1185, 6185, _comment(10, 'slow', 9))
    assert nested is not None
    assert nested['reply_to'] == FOUR + 5
    assert comments.entry(1185, 6185, _comment(11, '   ')) is None


def test_entry_cuts_long_text_to_the_sites_limit() -> None:
    """The site cuts at 500 too; cut here so the body stays small."""
    got = comments.entry(1, 0, _comment(2, 'a' * 900))
    assert got is not None
    assert len(str(got['text'])) == comments.TEXT_CHARS


def test_text_body_keeps_newest_first_and_stays_under_the_relay_limit() -> (
    None
):
    """Past nas-update's limit a file is never sent: drop the oldest."""
    per_post: dict[int, list[dict[str, object]]] = {
        post: [
            {
                'post': post,
                'id': n,
                'at': None,
                'text': '\u044f' * comments.TEXT_CHARS,
                'reply_to': None,
            }
            for n in range(1, 21)
        ]
        for post in (1, 2, 3)
    }
    got = comments.text_body(per_post, NOW)
    assert comments._js_length(got) <= comments.BODY_LIMIT
    kept = got['comments']
    assert isinstance(kept, list)
    assert 0 < len(kept) < 60  # noqa: PLR2004
    assert kept[0]['post'] == 3  # noqa: PLR2004


def test_count_writes_the_comment_texts_without_authors(
    tmp_path: Path,
) -> None:
    """Each post with comments is read from its thread; no author id."""
    thread = [
        _comment(8, 'newer', 7),
        _comment(7, 'first'),
    ]
    counter, _ = _counter(
        tmp_path,
        [userchat.Msg(id=1185, comments=2), userchat.Msg(id=1170, comments=0)],
        {1185 + ROOT: thread},
    )
    assert asyncio.run(counter.count(NOW)) is True
    path = tmp_path / 'outbox' / comments.TEXTS_FILE
    body = json.loads(path.read_text())
    assert [(c['id'], c['text'], c['reply_to']) for c in body['comments']] == [
        (7, 'first', None),
        (8, 'newer', 7),
    ]
    assert '777' not in path.read_text()


def test_an_unreadable_thread_keeps_its_last_texts(tmp_path: Path) -> None:
    """A thread that cannot be read must not look like deleted comments."""
    thread = [_comment(7, 'first')]
    good, _ = _counter(
        tmp_path, [userchat.Msg(id=1185, comments=1)], {1185 + ROOT: thread}
    )
    asyncio.run(good.count(NOW))
    path = tmp_path / 'outbox' / comments.TEXTS_FILE
    before = path.read_text()
    broken, _ = _counter(tmp_path, [userchat.Msg(id=1185, comments=1)], {})
    asyncio.run(broken.count(NOW + 60))
    assert path.read_text() == before


def test_one_unreadable_thread_does_not_stop_the_other_posts(
    tmp_path: Path,
) -> None:
    """1196 reads empty; 1185 is written and 1170 keeps its texts."""
    old = [_comment(5, 'old')]
    first, _ = _counter(
        tmp_path, [userchat.Msg(id=1170, comments=1)], {1170 + ROOT: old}
    )
    asyncio.run(first.count(NOW))
    posts = [
        userchat.Msg(id=1196, comments=14),
        userchat.Msg(id=1185, comments=1),
        userchat.Msg(id=1170, comments=1),
    ]
    counter, _ = _counter(
        tmp_path, posts, {1185 + ROOT: [_comment(7, 'fresh')]}
    )
    asyncio.run(counter.count(NOW + 60))
    path = tmp_path / 'outbox' / comments.TEXTS_FILE
    got = json.loads(path.read_text())['comments']
    assert [(c['post'], c['text']) for c in got] == [
        (1185, 'fresh'),
        (1170, 'old'),
    ]


def test_an_album_post_reads_the_root_that_holds_the_thread(
    tmp_path: Path,
) -> None:
    """Three pictures, several roots: the first with a thread wins."""
    thread = [_comment(8, 'newer', 7), _comment(7, 'first')]
    counter, _ = _counter(
        tmp_path,
        [userchat.Msg(id=1196, comments=2)],
        {1196 + ROOT: thread},
        album=frozenset({1196}),
    )
    asyncio.run(counter.count(NOW))
    path = tmp_path / 'outbox' / comments.TEXTS_FILE
    got = json.loads(path.read_text())['comments']
    assert [c['text'] for c in got] == ['first', 'newer']


def test_texts_are_not_rewritten_when_only_the_time_changed(
    tmp_path: Path,
) -> None:
    """The relay sends on changed content; keep the file byte-identical."""
    thread = [_comment(7, 'first')]
    counter, _ = _counter(
        tmp_path, [userchat.Msg(id=1185, comments=1)], {1185 + ROOT: thread}
    )
    asyncio.run(counter.count(NOW))
    path = tmp_path / 'outbox' / comments.TEXTS_FILE
    before = path.read_text()
    asyncio.run(counter.count(NOW + 1800))
    assert path.read_text() == before
