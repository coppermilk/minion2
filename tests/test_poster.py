# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The poster: the site's approved posts, each out once, as written.

``core/siteposts`` reads the feed and the post's markup; ``glue/aggregator``
publishes. The site composes and approves (daetotyoma.com task 421), so
what is pinned here is the other half: nothing is composed, nothing goes
out twice, and a feed that cannot be read publishes nothing.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from dataclasses import field
from types import SimpleNamespace
from typing import TYPE_CHECKING
from typing import Any

import pytest

from minion_core import richtext
from minion_core.adapters import feed as feeds
from minion_core.adapters import userchat
from minions.userbot.core import siteposts
from minions.userbot.core.siteposts import PosterParams
from minions.userbot.core.state import DB_NAME
from minions.userbot.core.state import Database
from minions.userbot.glue import aggregator
from tests.conftest import install_telethon_stub
from tests.test_userchat import _gate

if TYPE_CHECKING:
    import io
    from pathlib import Path

TARGET = -1002
NOW = 1_800_000_000.0
HOUR = 3600.0
SENT_ID = 55
APPROVED = '2027-01-15T07:00:00Z'  # one hour before NOW
SHORT = 'https://tiktok.daetotyoma.com/kot'
MARKUP = (
    '@author hello <tg-emoji emoji-id="11">*</tg-emoji>\n\n'
    f'Cat &amp; &lt;vacuum&gt; <a href="{SHORT}">View</a>'
)
TEXT = '@author hello *\n\nCat & <vacuum> View'


def _item(key: str = 'n23x885', **over: object) -> dict[str, object]:
    return {
        'id': key,
        'title': 'Cat & vacuum',
        'text': MARKUP,
        'links': {'tiktok': SHORT},
        'cover': 'https://i.ytimg.com/vi/abc/hqdefault.jpg',
        'approved_at': APPROVED,
        **over,
    }


def _feed(*items: object, version: int = 2) -> str:
    return json.dumps({'version': version, 'posts': list(items)})


@dataclass
class _Account:
    """An account that records what it was asked to send."""

    photo_ok: bool = True
    text_ok: bool = True
    poll_ok: bool = True
    sent: list[tuple[str, int, str, userchat.Text]] = field(
        default_factory=list
    )
    polls: list[tuple[int, str, tuple[str, ...]]] = field(default_factory=list)

    async def send_poll(
        self, chat: int, question: str, options: tuple[str, ...]
    ) -> int:
        self.polls.append((chat, question, tuple(options)))
        return 700 + len(self.polls) if self.poll_ok else 0

    async def send_photo(
        self, chat: int, photo: str, text: userchat.Text
    ) -> int:
        self.sent.append(('photo', chat, photo, text))
        return 900 + len(self.sent) if self.photo_ok else 0

    draft_ok: bool = True

    async def send_copy(
        self, chat: int, draft: tuple[str, int], text: userchat.Text
    ) -> int:
        self.sent.append(('draft', chat, f'{draft[0]}/{draft[1]}', text))
        return 900 + len(self.sent) if self.draft_ok else 0

    # What each post asked of its draft: True = the named frame alone.
    singles: list[bool] = field(default_factory=list)
    # The further frames each post named for its album.
    mores: list[tuple[int, ...]] = field(default_factory=list)

    async def send_draft(  # noqa: PLR0913 -- as the account's own
        self,
        chat: int,
        draft: tuple[str, int],
        text: userchat.Text,
        *,
        single: bool = False,
        more: tuple[int, ...] = (),
    ) -> int:
        self.singles.append(single)
        self.mores.append(tuple(more))
        return await self.send_copy(chat, draft, text)

    async def send(self, chat: int, text: userchat.Text) -> int:
        self.sent.append(('text', chat, '', text))
        return 900 + len(self.sent) if self.text_ok else 0

    # The discussion group of the channel: None = no copy of the post there.
    thread: tuple[int, int] | None = (-1003, 77)
    thread_calls: int = 0

    async def discussion_thread(
        self, channel: int, post_id: int
    ) -> tuple[int, int] | None:
        self.thread_calls += 1
        return self.thread


@dataclass
class _Rig:
    """A poster over a real store, a scripted feed and a recording account."""

    tmp_path: Path
    body: str = ''
    down: bool = False
    account: _Account = field(default_factory=_Account)
    handed: list[tuple[int, int]] = field(default_factory=list)

    def poster(self) -> aggregator.SitePoster:
        """Build a poster the way a start does: fresh object, same disk."""

        async def feed() -> str:
            if self.down:
                msg = 'feed: down'
                raise feeds.FeedUnreachableError(msg)
            return self.body

        async def on_posted(target: int, post_id: int) -> None:
            self.handed.append((target, post_id))

        store = Database(self.tmp_path / DB_NAME).store('aggregator')
        made = aggregator.SitePoster(
            aggregator.PosterDeps(
                account=self.account,  # type: ignore[arg-type]
                store=store,
                targets=lambda: (TARGET,),
                on_posted=on_posted,
                feed=feed,
                params=PosterParams(feed_url='https://site/feed'),
            )
        )
        made.restore()
        return made


# ------------------------------------------------------ the feed, read


def test_the_feed_reads_oldest_approval_first() -> None:
    """Two posts approved in one sitting go out in the order of the yes."""
    late = _item('late111', approved_at='2027-01-15T07:30:00Z')
    posts = siteposts.parse_feed(_feed(late, _item('early11')))
    assert [p.key for p in posts] == ['early11', 'late111']
    assert posts[0].cover.startswith('https://i.ytimg.com/')
    assert posts[0].links == {'tiktok': SHORT}


@pytest.mark.parametrize(
    'raw',
    [
        _feed(_item(), version=1),  # the feed of the older scheme
        json.dumps([_item()]),
        'not json',
    ],
)
def test_another_document_is_not_the_feed(raw: str) -> None:
    """A wrong version or shape is refused whole, never half-read."""
    with pytest.raises(ValueError, match=r'feed|Expecting'):
        siteposts.parse_feed(raw)


def test_a_broken_item_does_not_hold_back_the_rest() -> None:
    """No key, a key that is not one, no text: skipped, the others stay."""
    feed = _feed(
        _item(id='../x'), _item(text=''), {'title': 'x'}, 'junk', _item()
    )
    assert [p.key for p in siteposts.parse_feed(feed)] == ['n23x885']


def test_a_cover_or_link_that_is_not_https_is_dropped() -> None:
    """The post still goes out; only the address that is not one is left."""
    item = _item(cover='file:///etc/passwd', links={'tiktok': 'http://x'})
    (post,) = siteposts.parse_feed(_feed(item))
    assert (post.cover, post.links) == ('', {})


# ---------------------------------------------------- the text, read


def test_the_text_becomes_the_message_exactly() -> None:
    """Tags turn into formatting, entities into characters, nothing else."""
    message = siteposts.message_of(MARKUP)
    assert message.text == TEXT
    at = TEXT.index('View')
    assert list(message.spans) == [
        richtext.Span(richtext.EMOJI, TEXT.index('*'), 1, '11'),
        richtext.Span(richtext.LINK, at, 4, SHORT),
        richtext.Span(richtext.UNDERLINE, at, 4),
    ]


def test_a_link_address_is_unescaped() -> None:
    """``&amp;`` in an address is the ampersand the site escaped."""
    message = siteposts.message_of('<a href="https://x/?a=1&amp;b=2">go</a>')
    assert message.spans[0].ref == 'https://x/?a=1&b=2'


def test_italic_and_bold_words_become_spans_beside_emoji_and_link() -> None:
    """``<i>`` and ``<b>`` give italic and bold runs; no tag in the text."""
    message = siteposts.message_of(
        '<i>soft</i> and <b>loud</b> <tg-emoji emoji-id="11">*</tg-emoji>'
        ' <a href="https://x/y">go</a> a&amp;b'
    )
    assert message.text == 'soft and loud * go a&b'
    assert list(message.spans) == [
        richtext.Span(richtext.ITALIC, 0, 4),
        richtext.Span(richtext.BOLD, 9, 4),
        richtext.Span(richtext.EMOJI, 14, 1, '11'),
        richtext.Span(richtext.LINK, 16, 2, 'https://x/y'),
        richtext.Span(richtext.UNDERLINE, 16, 2),
    ]


def test_a_blockquote_becomes_one_span_beside_the_other_tags() -> None:
    """``<blockquote>`` gives a quote run; no tag in the text."""
    message = siteposts.message_of(
        'so, <b>loud</b>?\n<blockquote>what now &amp; why</blockquote>'
    )
    assert message.text == 'so, loud?\nwhat now & why'
    assert list(message.spans) == [
        richtext.Span(richtext.BOLD, 4, 4),
        richtext.Span(richtext.BLOCKQUOTE, 10, 14),
    ]


def test_text_without_style_tags_is_read_as_before() -> None:
    """A post with no ``<i>`` or ``<b>`` carries no style span."""
    message = siteposts.message_of('plain words')
    assert message.text == 'plain words'
    assert message.spans == ()


@pytest.mark.parametrize(
    'markup',
    [
        '<u>under</u>',
        '<b><i>both</i></b>',
        '<blockquote>a</blockquote> <blockquote>b</blockquote>',
        '<blockquote><i>a</i></blockquote>',
        '<i><blockquote>a</blockquote></i>',
        '<blockquote></blockquote>',
        '<blockquote>open',
        '<b></b>',
        '<b>open',
        'a < b',
        '<tg-emoji emoji-id="x">*</tg-emoji>',
    ],
)
def test_an_unknown_tag_is_refused(markup: str) -> None:
    """Better no post than one with a tag showing in the channel."""
    with pytest.raises(ValueError, match='unknown markup'):
        siteposts.message_of(markup)


# ------------------------------------------------------- the poster


def test_an_approved_post_goes_out_once_as_written(tmp_path: Path) -> None:
    """The site's text and cover, one send, one record, one hand-off."""
    rig = _Rig(tmp_path, _feed(_item()))
    poster = rig.poster()
    asyncio.run(poster.poll(NOW))
    asyncio.run(poster.poll(NOW + HOUR))  # the same feed again
    ((kind, chat, photo, text),) = rig.account.sent
    assert (kind, chat) == ('photo', TARGET)
    assert photo == 'https://i.ytimg.com/vi/abc/hqdefault.jpg'
    assert text.body == TEXT
    assert len(rig.handed) == 1
    assert [(p.title, p.links) for p in poster.posted] == [
        ('Cat & vacuum', {'tiktok': SHORT})
    ]


def test_a_restart_does_not_publish_it_again(tmp_path: Path) -> None:
    """What went out is remembered on disk, not in the object."""
    rig = _Rig(tmp_path, _feed(_item()))
    asyncio.run(rig.poster().poll(NOW))
    again = rig.poster()
    asyncio.run(again.poll(NOW + HOUR))
    assert len(rig.account.sent) == 1
    assert [p.title for p in again.posted] == ['Cat & vacuum']


def test_the_feed_is_not_read_before_it_is_due(tmp_path: Path) -> None:
    """One read per ``poll_sec``, however often the loop ticks."""
    rig = _Rig(tmp_path, _feed())
    poster = rig.poster()
    asyncio.run(poster.poll(NOW))
    rig.body = _feed(_item())
    asyncio.run(poster.poll(NOW + 60))
    assert rig.account.sent == []
    asyncio.run(poster.poll(NOW + 300))
    assert len(rig.account.sent) == 1


def test_a_feed_that_cannot_be_read_publishes_nothing(tmp_path: Path) -> None:
    """Down or not the feed: wait, and publish on the tick it comes back."""
    rig = _Rig(tmp_path, 'not json')
    poster = rig.poster()
    asyncio.run(poster.poll(NOW))
    rig.down = True
    asyncio.run(poster.poll(NOW + HOUR))
    assert rig.account.sent == []
    rig.down, rig.body = False, _feed(_item())
    asyncio.run(poster.poll(NOW + 2 * HOUR))
    assert len(rig.account.sent) == 1


def test_a_send_that_did_not_land_is_tried_again(tmp_path: Path) -> None:
    """Nothing delivered takes the mark back; nothing is recorded."""
    rig = _Rig(
        tmp_path,
        _feed(_item()),
        account=_Account(photo_ok=False, text_ok=False),
    )
    poster = rig.poster()
    asyncio.run(poster.poll(NOW))
    assert (poster.posted, rig.handed) == ([], [])
    rig.account.photo_ok = True
    asyncio.run(poster.poll(NOW + HOUR))
    assert len(poster.posted) == 1
    assert len(rig.handed) == 1


def test_a_cover_that_fails_falls_back_to_text(tmp_path: Path) -> None:
    """The post matters more than its picture."""
    rig = _Rig(tmp_path, _feed(_item()), account=_Account(photo_ok=False))
    asyncio.run(rig.poster().poll(NOW))
    assert [kind for kind, *_ in rig.account.sent] == ['photo', 'text']
    assert len(rig.handed) == 1


def test_a_post_without_a_cover_goes_out_as_text(tmp_path: Path) -> None:
    """No cover in the feed: no photo is attempted."""
    rig = _Rig(tmp_path, _feed(_item(cover=None)))
    asyncio.run(rig.poster().poll(NOW))
    assert [kind for kind, *_ in rig.account.sent] == ['text']


def test_an_old_approval_is_never_published(tmp_path: Path) -> None:
    """A bot that lost its memory must not replay the feed's history."""
    old = _item('old1111', approved_at='2027-01-01T00:00:00Z')
    undated = _item('nodate1', approved_at=None)
    rig = _Rig(tmp_path, _feed(old, undated, _item()))
    poster = rig.poster()
    asyncio.run(poster.poll(NOW))
    asyncio.run(poster.poll(NOW + HOUR))
    assert len(rig.account.sent) == 1
    assert [p.title for p in poster.posted] == ['Cat & vacuum']


def test_a_text_it_cannot_read_is_not_published(tmp_path: Path) -> None:
    """An unknown tag: no post, and no retry of a text that cannot change."""
    rig = _Rig(tmp_path, _feed(_item(text='<u>new</u> video')))
    poster = rig.poster()
    asyncio.run(poster.poll(NOW))
    asyncio.run(poster.poll(NOW + HOUR))
    assert (rig.account.sent, poster.posted) == ([], [])


# ------------------------------------------------ the planned hour (task 642)

PLANNED = '2027-01-15T09:00:00Z'  # one hour after NOW


def test_a_planned_post_waits_for_its_hour(tmp_path: Path) -> None:
    """Before publish_at: nothing sent, no mark; at the hour: one send."""
    rig = _Rig(tmp_path, _feed(_item(publish_at=PLANNED)))
    poster = rig.poster()
    asyncio.run(poster.poll(NOW))
    assert rig.account.sent == []
    asyncio.run(poster.poll(NOW + HOUR))  # exactly the hour
    asyncio.run(poster.poll(NOW + 2 * HOUR))  # the same feed again
    assert len(rig.account.sent) == 1


def test_a_post_without_publish_at_goes_out_at_once(tmp_path: Path) -> None:
    """No field, or a null one: as before."""
    rig = _Rig(tmp_path, _feed(_item(), _item('nul1111', publish_at=None)))
    asyncio.run(rig.poster().poll(NOW))
    assert [kind for kind, *_ in rig.account.sent] == ['photo', 'photo']


@pytest.mark.parametrize(
    'bad', ['soon', '2027-01-15', '2027-01-15T09:00:00', 42, '']
)
def test_an_unreadable_publish_at_is_held_not_a_crash(
    tmp_path: Path, bad: object, caplog: pytest.LogCaptureFixture
) -> None:
    """A date that is no date with a zone: not posted, logged, others go."""
    rig = _Rig(tmp_path, _feed(_item('bad1111', publish_at=bad), _item()))
    poster = rig.poster()
    asyncio.run(poster.poll(NOW))
    assert [p.key for p in siteposts.parse_feed(rig.body)] == [
        'bad1111',
        'n23x885',
    ]
    assert len(rig.account.sent) == 1  # only the post without the field
    assert 'unreadable publish_at' in caplog.text


def test_a_planned_post_is_not_too_old_by_its_approval(
    tmp_path: Path,
) -> None:
    """Approved weeks ago, planned for now: it goes out."""
    item = _item(approved_at='2027-01-01T00:00:00Z', publish_at=PLANNED)
    rig = _Rig(tmp_path, _feed(item))
    asyncio.run(rig.poster().poll(NOW + HOUR))
    assert len(rig.account.sent) == 1


def test_a_planned_post_missed_for_days_is_not_replayed(
    tmp_path: Path,
) -> None:
    """The age limit counts from the planned hour."""
    rig = _Rig(tmp_path, _feed(_item(publish_at=PLANNED)))
    asyncio.run(rig.poster().poll(NOW + HOUR + 4 * 86400))
    assert rig.account.sent == []


def test_a_planned_poll_waits_too(tmp_path: Path) -> None:
    """The hour holds a poll as it holds a post."""
    poll = {
        'id': 'poll111',
        'kind': 'poll',
        'question': 'Q?',
        'options': ['a', 'b'],
        'approved_at': APPROVED,
        'publish_at': PLANNED,
    }
    rig = _Rig(tmp_path, _feed(poll))
    poster = rig.poster()
    asyncio.run(poster.poll(NOW))
    assert rig.account.polls == []
    asyncio.run(poster.poll(NOW + HOUR))
    assert len(rig.account.polls) == 1


def test_no_feed_address_means_the_poster_is_off(tmp_path: Path) -> None:
    """An empty ``feed_url`` reads nothing and sends nothing."""
    rig = _Rig(tmp_path, _feed(_item()))
    poster = rig.poster()
    poster.deps = aggregator.PosterDeps(
        account=poster.deps.account,
        store=poster.deps.store,
        targets=poster.deps.targets,
        on_posted=poster.deps.on_posted,
        feed=poster.deps.feed,
        params=PosterParams(),
    )
    asyncio.run(poster.poll(NOW))
    assert rig.account.sent == []


def test_the_shipped_constants_point_at_the_site() -> None:
    """The poster is on out of the box, and owns no post wording."""
    from minions.userbot.core import config

    settings = config.read_json(config.CONSTANTS_PATH)
    params = config.load_poster_params(settings)
    assert params.feed_url == 'https://daetotyoma.com/post-approvals.json'
    assert params.max_age_sec == 3 * 24 * HOUR
    post = settings['post']
    assert isinstance(post, dict)
    assert sorted(post) == ['column_separator', 'rows', 'short_link_domain']


# ------------------------------------------------------- the polls


def _poll(key: str = 'poll-ab12cd34', **over: object) -> dict[str, object]:
    return {
        'id': key,
        'kind': 'poll',
        'question': 'Cat or vacuum?',
        'options': ['Cat', 'Vacuum'],
        'approved_at': APPROVED,
        **over,
    }


def test_a_poll_is_read_without_a_text() -> None:
    """kind=poll carries its question and options, no text, no cover."""
    (post,) = siteposts.parse_feed(_feed(_poll()))
    assert post.poll == siteposts.SitePoll('Cat or vacuum?', ('Cat', 'Vacuum'))
    assert (post.markup, post.cover) == ('', '')


@pytest.mark.parametrize(
    'bad',
    [
        {'question': ''},
        {'question': 'q' * 256},
        {'options': ['only one']},
        {'options': [str(i) for i in range(11)]},
        {'options': ['ok', '']},
        {'options': ['ok', 'x' * 101]},
        {'options': ['ok', 7]},
        {'options': 'Cat,Vacuum'},
        {'id': '../x'},
    ],
)
def test_an_unsound_poll_is_skipped_not_trimmed(
    bad: dict[str, object],
) -> None:
    """Out of Telegram's limits: not published; the next item still is."""
    feed = _feed({**_poll(), **bad}, _item())
    assert [p.key for p in siteposts.parse_feed(feed)] == ['n23x885']


def test_the_limits_themselves_are_allowed() -> None:
    """255 / 100 characters and 2 / 10 options are the inclusive edges."""
    edge = _poll(question='q' * 255, options=['o' * 100] * 10)
    (post,) = siteposts.parse_feed(_feed(edge))
    assert post.poll is not None
    assert len(post.poll.options) == siteposts.OPTIONS_MAX


def test_an_approved_poll_goes_out_once(tmp_path: Path) -> None:
    """One send_poll, no text or photo, one record, one hand-off."""
    rig = _Rig(tmp_path, _feed(_poll()))
    poster = rig.poster()
    asyncio.run(poster.poll(NOW))
    asyncio.run(poster.poll(NOW + HOUR))
    assert rig.account.polls == [(TARGET, 'Cat or vacuum?', ('Cat', 'Vacuum'))]
    assert rig.account.sent == []
    assert rig.handed == [(TARGET, 701)]
    assert [p.title for p in poster.posted] == ['Cat or vacuum?']


def test_a_poll_is_marked_before_it_is_sent(tmp_path: Path) -> None:
    """A kill mid-send must not publish the poll again: mark first."""
    rig = _Rig(tmp_path, _feed(_poll()))
    seen: list[bool] = []
    poster = rig.poster()
    send = rig.account.send_poll

    async def spy(chat: int, question: str, options: tuple[str, ...]) -> int:
        seen.append(poster.deps.store.marked('sitepost:poll-ab12cd34:'))
        return await send(chat, question, options)

    rig.account.send_poll = spy  # type: ignore[method-assign]
    asyncio.run(poster.poll(NOW))
    assert seen == [True]


def test_a_poll_that_did_not_land_is_tried_again(tmp_path: Path) -> None:
    """Nothing delivered takes the mark back, as for a post."""
    rig = _Rig(tmp_path, _feed(_poll()), account=_Account(poll_ok=False))
    poster = rig.poster()
    asyncio.run(poster.poll(NOW))
    assert (poster.posted, rig.handed) == ([], [])
    rig.account.poll_ok = True
    asyncio.run(poster.poll(NOW + HOUR))
    assert len(poster.posted) == 1


def test_an_old_poll_is_never_published(tmp_path: Path) -> None:
    """The three-day rule holds for polls: no replay after a lost memory."""
    old = _poll(approved_at='2027-01-10T00:00:00Z')
    rig = _Rig(tmp_path, _feed(old))
    asyncio.run(rig.poster().poll(NOW))
    assert rig.account.polls == []


def test_send_poll_builds_an_anonymous_single_answer_poll() -> None:
    """Poll fields: anonymous, one answer, no quiz; option ids are bytes.

    The vendor is stubbed (tests/conftest.py); the field names were also
    run against the real Telethon 1.46.0 of uv.lock when this was written.
    """
    install_telethon_stub()

    class Client:
        got: Any = None

        async def send_message(self, chat: int, **kw: object) -> object:
            self.got = kw['file']
            return SimpleNamespace(id=SENT_ID)

    client = Client()
    account = userchat.Account(client, _gate())
    sent = asyncio.run(account.send_poll(TARGET, 'Q?', ('a', 'b')))
    poll = client.got.args[0]
    assert sent == SENT_ID
    assert (poll.public_voters, poll.multiple_choice, poll.quiz) == (
        False,
        False,
        False,
    )
    assert poll.question.args == ('Q?', [])
    assert [(a.args[0].args[0], a.option) for a in poll.answers] == [
        ('a', b'\x00'),
        ('b', b'\x01'),
    ]


# ------------------------------------------------- a post from @draft_tg

DRAFT = {'chat': 'draft_tg', 'msg_id': 77}


def test_the_feed_names_the_draft_message() -> None:
    """Only a draft of the drafts channel with a real id counts."""
    (post,) = siteposts.parse_feed(_feed(_item(draft=DRAFT)))
    assert post.draft_msg == DRAFT['msg_id']
    for bad in (
        {'chat': 'other', 'msg_id': 77},
        {'chat': 'draft_tg', 'msg_id': 0},
        {'chat': 'draft_tg', 'msg_id': True},
        {'chat': 'draft_tg', 'msg_id': '77'},
        'draft_tg',
    ):
        (post,) = siteposts.parse_feed(_feed(_item(draft=bad)))
        assert post.draft_msg == 0


def test_the_feed_says_when_the_draft_is_one_frame() -> None:
    """Only ``single: true`` on a real draft means "this frame alone"."""
    (post,) = siteposts.parse_feed(
        _feed(_item(draft={**DRAFT, 'single': True}))
    )
    assert (post.draft_msg, post.draft_single) == (DRAFT['msg_id'], True)
    for other in (
        DRAFT,
        {**DRAFT, 'single': False},
        {**DRAFT, 'single': 1},
        {**DRAFT, 'single': 'true'},
        {'chat': 'other', 'msg_id': 77, 'single': True},
        {'chat': 'draft_tg', 'msg_id': 0, 'single': True},
    ):
        (post,) = siteposts.parse_feed(_feed(_item(draft=other)))
        assert post.draft_single is False


def test_the_feed_names_further_frames_only_for_a_single_frame() -> None:
    """``more`` lists the other frames of the post's album, each once."""
    named = {**DRAFT, 'single': True, 'more': [78, DRAFT['msg_id'], 78, 81]}
    (post,) = siteposts.parse_feed(_feed(_item(draft=named)))
    assert post.draft_more == (78, 81)
    for other in (
        {**DRAFT, 'more': [78]},  # a whole album brings its own frames
        {**DRAFT, 'single': True, 'more': '78'},
        {**DRAFT, 'single': True, 'more': [0, -3, '78', True, None]},
        {**DRAFT, 'single': True},
    ):
        (post,) = siteposts.parse_feed(_feed(_item(draft=other)))
        assert post.draft_more == ()


def test_a_post_with_a_draft_goes_out_with_its_media(tmp_path: Path) -> None:
    """The draft's own photo, the site's text; the cover is not used."""
    rig = _Rig(tmp_path, _feed(_item(draft=DRAFT)))
    asyncio.run(rig.poster().poll(NOW))
    ((kind, chat, source, text),) = rig.account.sent
    assert (kind, chat, source) == ('draft', TARGET, 'draft_tg/77')
    assert text.body == TEXT
    assert len(rig.handed) == 1


def _wordless() -> dict[str, object]:
    """Return a photo of the drafts channel approved with no text."""
    draft = {'chat': 'draft_tg', 'msg_id': 21}
    return _item(key='own-1', text='', links={}, cover=None, draft=draft)


def test_only_a_post_with_a_draft_may_have_no_words() -> None:
    """An empty text is a post when a draft's photo comes with it."""
    draft = {'chat': 'draft_tg', 'msg_id': 21}
    (post,) = siteposts.parse_feed(
        _feed(
            _item(key='photo', text='', cover=None, draft=draft),
            _item(key='cover', text=''),
            _item(key='other', text='', draft={'chat': 'x', 'msg_id': 21}),
            _item(key='none', text=None, draft=draft),
        )
    )
    assert (post.key, post.markup, post.draft_msg) == ('photo', '', 21)
    assert siteposts.message_of(post.markup).text == ''


def test_a_post_without_words_goes_out_as_its_photo(tmp_path: Path) -> None:
    """The draft's photo is sent with an empty caption, once."""
    rig = _Rig(tmp_path, _feed(_wordless()))
    poster = rig.poster()
    asyncio.run(poster.poll(NOW))
    asyncio.run(poster.poll(NOW + HOUR))
    ((kind, _, source, text),) = rig.account.sent
    assert (kind, source, text.body) == ('draft', 'draft_tg/21', '')


def test_a_lost_photo_without_words_is_tried_again(tmp_path: Path) -> None:
    """No photo and no words: no empty message, and the next poll retries."""
    rig = _Rig(tmp_path, _feed(_wordless()), account=_Account(draft_ok=False))
    poster = rig.poster()
    asyncio.run(poster.poll(NOW))
    assert [kind for kind, *_ in rig.account.sent] == ['draft']
    rig.account.draft_ok = True
    asyncio.run(poster.poll(NOW + HOUR))
    assert [kind for kind, *_ in rig.account.sent] == ['draft', 'draft']
    assert len(poster.posted) == 1


def test_a_draft_that_cannot_be_sent_falls_back_to_the_cover(
    tmp_path: Path,
) -> None:
    """The approved post is not lost over a deleted draft message."""
    rig = _Rig(tmp_path, _feed(_item(draft=DRAFT)))
    rig.account.draft_ok = False
    asyncio.run(rig.poster().poll(NOW))
    assert [row[0] for row in rig.account.sent] == ['draft', 'photo']
    assert len(rig.handed) == 1


def test_send_copy_sends_the_same_media_again() -> None:
    """The media object of the draft is reused: nothing is downloaded."""
    install_telethon_stub()
    media = object()

    class Client:
        sent: Any = None

        async def get_messages(self, chat: str, **kw: object) -> object:
            assert (chat, kw) == ('draft_tg', {'ids': 77})
            return SimpleNamespace(media=media)

        async def send_file(
            self, chat: int, file: object, **kw: object
        ) -> object:
            self.sent = (chat, file, kw['caption'])
            return SimpleNamespace(id=SENT_ID)

    client = Client()
    account = userchat.Account(client, _gate())
    text = userchat.Text('hello')
    assert (
        asyncio.run(account.send_copy(TARGET, ('draft_tg', 77), text))
        == SENT_ID
    )
    assert client.sent == (TARGET, media, 'hello')


def test_send_copy_of_a_message_without_media_sends_nothing() -> None:
    """A draft that is text only, or gone, is 0 and the caller falls back."""
    install_telethon_stub()

    class Client:
        async def get_messages(self, chat: str, **kw: object) -> object:
            return SimpleNamespace(media=None)

    account = userchat.Account(Client(), _gate())
    got = asyncio.run(
        account.send_copy(TARGET, ('draft_tg', 77), userchat.Text('x'))
    )
    assert got == 0


class _Draft:
    """A fake channel history: frames by id, and the sends that landed."""

    def __init__(self, frames: dict[int, tuple[int, str | None]]) -> None:
        self.frames = {
            i: SimpleNamespace(id=i, grouped_id=group, media=media, message='')
            for i, (group, media) in frames.items()
        }
        self.sent: list[tuple[int, object, dict[str, object]]] = []
        self.reads: list[object] = []
        self.fail = False

    async def get_messages(self, chat: str, **kw: object) -> object:
        assert chat == 'draft_tg'
        ids: Any = kw['ids']
        self.reads.append(ids)
        if isinstance(ids, list):
            return [self.frames.get(i) for i in ids]
        return self.frames.get(ids)

    async def send_file(self, chat: int, file: object, **kw: object) -> object:
        if self.fail:
            msg = 'MEDIA_INVALID'
            raise ValueError(msg)
        self.sent.append((chat, file, kw))
        if isinstance(file, list):
            return [SimpleNamespace(id=SENT_ID + i) for i in range(len(file))]
        return SimpleNamespace(id=SENT_ID)


def _send_draft(client: _Draft, msg_id: int, text: userchat.Text) -> int:
    install_telethon_stub()
    account = userchat.Account(client, _gate())
    return asyncio.run(account.send_draft(TARGET, ('draft_tg', msg_id), text))


def test_send_draft_sends_a_three_photo_album_whole() -> None:
    """Tema's three photos in one draft leave as one album, not one frame."""
    client = _Draft(
        {26: (0, 'text-only'), 27: (77, 'a'), 28: (77, 'b'), 29: (77, 'c')}
    )
    got = _send_draft(client, 27, userchat.Text('caption'))
    assert got == SENT_ID
    [(chat, file, kw)] = client.sent
    assert (chat, file, kw['caption']) == (TARGET, ['a', 'b', 'c'], 'caption')


def test_send_draft_album_from_any_frame_is_the_same_album() -> None:
    """The post may name the album's last frame: the order stays by id."""
    client = _Draft({27: (77, 'a'), 28: (77, 'b'), 29: (77, 'c')})
    _send_draft(client, 29, userchat.Text('x'))
    assert client.sent[0][1] == ['a', 'b', 'c']


def test_send_draft_sends_a_video_and_a_card_as_one_album() -> None:
    """The bingo album: a video and a photo share one send_file list."""
    client = _Draft(
        {20: (0, 'comment-pic'), 21: (14, 'video'), 22: (14, 'card')}
    )
    assert _send_draft(client, 21, userchat.Text('bingo')) == SENT_ID
    [(chat, file, _)] = client.sent
    assert (chat, file) == (TARGET, ['video', 'card'])


def test_send_draft_keeps_the_spoiler_of_one_frame_of_an_album() -> None:
    """Frame 33 plain, frame 34 under a spoiler: only 34 goes out covered."""
    plain = SimpleNamespace(photo='p33', spoiler=False)
    covered = SimpleNamespace(photo='p34', spoiler=True)
    client = _Draft({33: (55, plain), 34: (55, covered)})  # type: ignore[dict-item]
    _send_draft(client, 33, userchat.Text('pick an envelope'))
    [(_, [first, second], _)] = client.sent
    assert first is plain, 'a frame with no cover is passed through as before'
    assert second.spoiler is True
    assert type(second).__name__ == 'InputMediaPhoto'


def test_send_draft_keeps_the_spoiler_of_a_video_frame() -> None:
    """A covered video or file goes out as InputMediaDocument(spoiler=True)."""
    plain = SimpleNamespace(photo='p1', spoiler=False)
    video = SimpleNamespace(photo=None, document='d2', spoiler=True)
    client = _Draft({1: (9, plain), 2: (9, video)})  # type: ignore[dict-item]
    _send_draft(client, 1, userchat.Text('x'))
    [(_, [_, second], _)] = client.sent
    assert type(second).__name__ == 'InputMediaDocument'
    assert second.spoiler is True


def test_send_draft_leaves_other_albums_and_loose_messages_out() -> None:
    """Frames of another album, text-only and deleted ids stay behind."""
    client = _Draft(
        {27: (77, 'a'), 28: (77, 'b'), 29: (88, 'other'), 30: (0, 'solo')}
    )
    _send_draft(client, 27, userchat.Text('x'))
    assert client.sent[0][1] == ['a', 'b']


def test_send_draft_without_an_album_goes_as_before() -> None:
    """A message with no grouped_id is the one media object, as send_copy."""
    client = _Draft({27: (0, 'a'), 28: (0, 'b')})
    assert _send_draft(client, 27, userchat.Text('hello')) == SENT_ID
    [(chat, file, kw)] = client.sent
    assert (chat, file, kw['caption']) == (TARGET, 'a', 'hello')
    assert 'parse_mode' not in kw


def test_send_draft_single_sends_only_the_named_frame_of_an_album() -> None:
    """The post took one photo of three: the other two stay in the drafts."""
    client = _Draft({27: (77, 'a'), 28: (77, 'b'), 29: (77, 'c')})
    install_telethon_stub()
    account = userchat.Account(client, _gate())
    got = asyncio.run(
        account.send_draft(
            TARGET, ('draft_tg', 28), userchat.Text('one'), single=True
        )
    )
    assert got == SENT_ID
    [(chat, file, kw)] = client.sent
    assert (chat, file, kw['caption']) == (TARGET, 'b', 'one')
    # The album around the frame is not even read.
    assert client.reads == [28]


def test_send_draft_single_of_a_loose_message_is_the_same_copy() -> None:
    """The flag on a message outside any album changes nothing."""
    client = _Draft({27: (0, 'a')})
    install_telethon_stub()
    account = userchat.Account(client, _gate())
    got = asyncio.run(
        account.send_draft(
            TARGET, ('draft_tg', 27), userchat.Text('x'), single=True
        )
    )
    assert (got, client.sent[0][1]) == (SENT_ID, 'a')


def _send_frames(client: _Draft, msg_id: int, more: tuple[int, ...]) -> int:
    install_telethon_stub()
    account = userchat.Account(client, _gate())
    return asyncio.run(
        account.send_draft(
            TARGET,
            ('draft_tg', msg_id),
            userchat.Text('two'),
            single=True,
            more=more,
        )
    )


def test_send_draft_sends_the_named_frames_as_one_album() -> None:
    """Two photos of one subject out of five dropped together: one album."""
    client = _Draft(
        {
            27: (77, 'a'),
            28: (77, 'b'),
            29: (77, 'c'),
            30: (77, 'd'),
            40: (0, 'x'),
        }
    )
    assert _send_frames(client, 29, (27, 40)) == SENT_ID
    [(chat, file, kw)] = client.sent
    # The order is the post's, the draft first; frames 28 and 30 stay behind.
    assert (chat, file, kw['caption']) == (TARGET, ['c', 'a', 'x'], 'two')
    assert client.reads == [[29, 27, 40]]


def test_send_draft_leaves_out_a_named_frame_that_is_gone() -> None:
    """A deleted or text-only frame is skipped; one frame left goes alone."""
    client = _Draft({27: (77, 'a'), 28: (77, 'b'), 29: (0, None)})
    assert _send_frames(client, 27, (28, 29, 99)) == SENT_ID
    assert client.sent[0][1] == ['a', 'b']
    alone = _Draft({27: (77, 'a'), 29: (0, None)})
    assert _send_frames(alone, 27, (29, 99)) == SENT_ID
    assert alone.sent[0][1] == 'a'


def test_send_draft_names_a_frame_once_and_cuts_the_album_to_ten() -> None:
    """Telegram takes ten frames at most; a repeated id is one frame."""
    client = _Draft({i: (0, f'f{i}') for i in range(1, 15)})
    assert _send_frames(client, 1, (2, 2, 1, *range(3, 15))) == SENT_ID
    assert client.sent[0][1] == [f'f{i}' for i in range(1, 11)]


def test_send_draft_without_the_flag_still_sends_the_album_whole() -> None:
    """No flag, an album frame: every frame goes out, as before."""
    client = _Draft({27: (77, 'a'), 28: (77, 'b'), 29: (77, 'c')})
    assert _send_draft(client, 28, userchat.Text('all')) == SENT_ID
    assert client.sent[0][1] == ['a', 'b', 'c']


def test_send_draft_of_an_album_cut_to_one_frame_is_a_single_send() -> None:
    """The other frames were deleted: the one left goes as a plain copy."""
    client = _Draft({27: (77, 'a')})
    assert _send_draft(client, 27, userchat.Text('x')) == SENT_ID
    assert client.sent[0][1] == 'a'


def test_send_draft_of_a_message_without_media_sends_nothing() -> None:
    """A text-only or deleted draft is 0; the caller uses the cover."""
    client = _Draft({27: (0, None)})
    assert _send_draft(client, 27, userchat.Text('x')) == 0
    assert _send_draft(client, 99, userchat.Text('x')) == 0
    assert client.sent == []


def test_send_draft_album_that_fails_is_zero() -> None:
    """A refused album is 0, so the cover/text fallback still posts."""
    client = _Draft({27: (77, 'a'), 28: (77, 'b')})
    client.fail = True
    assert _send_draft(client, 27, userchat.Text('x')) == 0


def test_send_draft_album_keeps_the_caption_entities() -> None:
    """Albums drop formatting_entities: parse_mode carries the entities."""
    client = _Draft({27: (77, 'a'), 28: (77, 'b')})
    text = userchat.Text(
        'hi *', spans=[richtext.Span(richtext.EMOJI, 3, 1, '11')]
    )
    _send_draft(client, 27, text)
    kw = client.sent[0][2]
    assert 'formatting_entities' not in kw
    body, found = kw['parse_mode']('ignored')
    assert body == 'hi *'
    assert len(found) == 1


def test_send_draft_album_html_caption_uses_the_html_mode() -> None:
    """A template that ships markup keeps its html mode in an album."""
    client = _Draft({27: (77, 'a'), 28: (77, 'b')})
    _send_draft(client, 27, userchat.Text('<b>x</b>', html=True))
    assert client.sent[0][2]['parse_mode'] == 'html'


def test_poster_sends_the_drafts_album_through_the_account(
    tmp_path: Path,
) -> None:
    """An approved post whose draft is an album asks for the draft whole."""
    rig = _Rig(tmp_path, _feed(_item(draft=DRAFT)))
    asyncio.run(rig.poster().poll(NOW))
    assert [row[0] for row in rig.account.sent] == ['draft']


def test_poster_asks_for_one_frame_when_the_post_says_so(
    tmp_path: Path,
) -> None:
    """The feed's ``single`` reaches the account; without it the album goes."""
    rig = _Rig(tmp_path, _feed(_item(draft={**DRAFT, 'single': True})))
    asyncio.run(rig.poster().poll(NOW))
    assert rig.account.singles == [True]
    (tmp_path / 'whole').mkdir()
    whole = _Rig(tmp_path / 'whole', _feed(_item(draft=DRAFT)))
    asyncio.run(whole.poster().poll(NOW))
    assert whole.account.singles == [False]


def test_poster_passes_the_further_frames_of_the_post(tmp_path: Path) -> None:
    """The feed's ``more`` reaches the account in the feed's order."""
    named = {**DRAFT, 'single': True, 'more': [81, 78]}
    rig = _Rig(tmp_path, _feed(_item(draft=named)))
    asyncio.run(rig.poster().poll(NOW))
    assert (rig.account.singles, rig.account.mores) == ([True], [(81, 78)])


# ------------------------------------------------- the first comment

COMMENT = 'clean slate <tg-emoji emoji-id="12">!</tg-emoji>'


@pytest.fixture(autouse=False)
def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(aggregator, 'COMMENT_WAIT_SEC', 0.0)


def test_the_comment_is_read_from_the_feed() -> None:
    """A text under ``comment`` rides on the post; anything else is none."""
    (with_it,) = siteposts.parse_feed(_feed(_item(comment=COMMENT)))
    assert with_it.comment == COMMENT
    (number,) = siteposts.parse_feed(_feed(_item(comment=5)))
    assert number.comment == ''


@pytest.mark.usefixtures('_no_wait')
def test_a_post_with_a_comment_gets_it_in_the_thread(tmp_path: Path) -> None:
    """After the post, the text goes in as a reply under the thread root."""
    rig = _Rig(tmp_path, _feed(_item(comment=COMMENT)))
    asyncio.run(rig.poster().poll(NOW))
    post, comment = rig.account.sent
    assert post[0] == 'photo'
    kind, chat, _, text = comment
    assert (kind, chat) == ('text', -1003)
    assert (text.body, text.reply_to, text.thread) == ('clean slate !', 77, 77)
    assert [(s.kind, s.ref) for s in text.spans] == [(richtext.EMOJI, '12')]


@pytest.mark.usefixtures('_no_wait')
def test_a_post_without_a_comment_sends_none(tmp_path: Path) -> None:
    """No field: the account is not even asked for the thread."""
    rig = _Rig(tmp_path, _feed(_item()))
    asyncio.run(rig.poster().poll(NOW))
    assert len(rig.account.sent) == 1
    assert rig.account.thread_calls == 0


@pytest.mark.usefixtures('_no_wait')
def test_a_missing_thread_leaves_the_post_alone(tmp_path: Path) -> None:
    """Comments off: tried a few times, then a log line; the post stands."""
    account = _Account(thread=None)
    rig = _Rig(tmp_path, _feed(_item(comment=COMMENT)), account=account)
    poster = rig.poster()
    asyncio.run(poster.poll(NOW))
    asyncio.run(poster.poll(NOW + HOUR))
    assert [kind for kind, *_ in account.sent] == ['photo']
    assert account.thread_calls == aggregator.COMMENT_TRIES
    assert len(poster.posted) == 1


@pytest.mark.usefixtures('_no_wait')
def test_a_refused_comment_is_not_sent_again(tmp_path: Path) -> None:
    """The send fails once; the post is marked, so it is not retried."""
    account = _Account()
    rig = _Rig(tmp_path, _feed(_item(comment=COMMENT)), account=account)
    account.text_ok = False
    poster = rig.poster()
    asyncio.run(poster.poll(NOW))
    asyncio.run(poster.poll(NOW + HOUR))
    assert [kind for kind, *_ in account.sent] == ['photo', 'text']
    assert len(poster.posted) == 1


@pytest.mark.usefixtures('_no_wait')
def test_a_comment_with_unknown_markup_is_dropped(tmp_path: Path) -> None:
    """Better no comment than a tag showing; the post is unaffected."""
    rig = _Rig(tmp_path, _feed(_item(comment='<u>x</u>')))
    asyncio.run(rig.poster().poll(NOW))
    assert [kind for kind, *_ in rig.account.sent] == ['photo']
    assert rig.account.thread_calls == 0


# ------------------------------------- the picture as the first comment

PICTURE = 20  # a message of the drafts channel


def test_the_comment_picture_is_read_from_the_feed() -> None:
    """A positive integer rides on the post; anything else is none."""
    (ok,) = siteposts.parse_feed(_feed(_item(comment_draft_msg_id=PICTURE)))
    assert ok.comment_draft_msg == PICTURE
    for bad in ('20', 0, -3, True, None):
        (post,) = siteposts.parse_feed(_feed(_item(comment_draft_msg_id=bad)))
        assert post.comment_draft_msg == 0


@pytest.mark.usefixtures('_no_wait')
def test_the_picture_goes_into_the_thread_with_the_text_as_caption(
    tmp_path: Path,
) -> None:
    """The draft's media is sent as a reply under the root; text = caption."""
    rig = _Rig(
        tmp_path, _feed(_item(comment=COMMENT, comment_draft_msg_id=PICTURE))
    )
    asyncio.run(rig.poster().poll(NOW))
    post, comment = rig.account.sent
    assert post[0] == 'photo'
    kind, chat, source, text = comment
    assert (kind, chat, source) == ('draft', -1003, f'draft_tg/{PICTURE}')
    assert (text.body, text.reply_to, text.thread) == ('clean slate !', 77, 77)


@pytest.mark.usefixtures('_no_wait')
def test_a_picture_alone_has_an_empty_caption(tmp_path: Path) -> None:
    """No text comment: the picture still goes, without a caption."""
    rig = _Rig(tmp_path, _feed(_item(comment_draft_msg_id=PICTURE)))
    asyncio.run(rig.poster().poll(NOW))
    (_, picture) = rig.account.sent
    assert picture[0] == 'draft'
    assert picture[3].body == ''


@pytest.mark.usefixtures('_no_wait')
def test_a_missing_draft_picture_leaves_the_post_alone(tmp_path: Path) -> None:
    """The draft is gone: one try, a log line, the post stands once."""
    account = _Account(draft_ok=False)
    rig = _Rig(
        tmp_path, _feed(_item(comment_draft_msg_id=PICTURE)), account=account
    )
    poster = rig.poster()
    asyncio.run(poster.poll(NOW))
    asyncio.run(poster.poll(NOW + HOUR))
    assert [kind for kind, *_ in account.sent] == ['photo', 'draft']
    assert len(poster.posted) == 1


def test_a_reply_copy_of_an_image_file_goes_as_a_photo() -> None:
    """A document with an image type is downloaded and sent as bytes."""
    install_telethon_stub()
    raw = SimpleNamespace(
        media=SimpleNamespace(document=SimpleNamespace(mime_type='image/jpeg'))
    )

    class Client:
        sent: Any = None

        async def get_messages(self, chat: str, **kw: object) -> object:
            return raw

        async def download_media(self, msg: object, **kw: object) -> bytes:
            assert (msg, kw) == (raw, {'file': bytes})
            return b'jpeg-bytes'

        async def send_file(
            self, chat: int, file: io.BytesIO, **kw: object
        ) -> object:
            self.sent = (chat, file.read(), file.name, kw['reply_to'])
            return SimpleNamespace(id=SENT_ID)

    client = Client()
    account = userchat.Account(client, _gate())
    text = userchat.Text('', reply_to=77, thread=77)
    got = asyncio.run(account.send_copy(TARGET, ('draft_tg', PICTURE), text))
    assert got == SENT_ID
    assert client.sent == (TARGET, b'jpeg-bytes', 'picture.jpg', 77)


def test_a_reply_copy_of_a_photo_reuses_the_media() -> None:
    """A photo needs no download; the reply target rides along."""
    install_telethon_stub()
    media = SimpleNamespace(photo=object())

    class Client:
        sent: Any = None

        async def get_messages(self, chat: str, **kw: object) -> object:
            return SimpleNamespace(media=media)

        async def send_file(
            self, chat: int, file: object, **kw: object
        ) -> object:
            self.sent = (file, kw['reply_to'])
            return SimpleNamespace(id=SENT_ID)

    client = Client()
    account = userchat.Account(client, _gate())
    text = userchat.Text('', reply_to=77, thread=77)
    asyncio.run(account.send_copy(TARGET, ('draft_tg', PICTURE), text))
    assert client.sent == (media, 77)
