# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Posts planned ahead wait in Telegram's own scheduled messages.

Site task 784. The pure decisions (``core/nativesched``) and the glue that
acts on them (``glue/nativesched``) over a fake account: no Telegram here.
What is pinned: the site stays the truth (edit, withdraw), a post that is
out is never touched, what the owner changed by hand is reported and not
written over, our own edit is never taken for the owner's (the queue is
the judge of an edit, and a register that fell behind catches up), and
nothing at all happens while the switch is off.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any

from minion_core.adapters import userchat
from minions.userbot.core import config
from minions.userbot.core import nativesched
from minions.userbot.core import siteposts
from minions.userbot.core.shortlinks import short_url
from minions.userbot.core.siteposts import PosterParams
from minions.userbot.core.state import DB_NAME
from minions.userbot.core.state import Database
from minions.userbot.glue import aggregator
from minions.userbot.glue import nativesched as glue
from minions.userbot.glue.linkbook import LinkBook

TARGET = -1002
NOW = 1_800_000_000.0
DAY = 86400.0
COVER = 'https://i.ytimg.com/vi/abc/hqdefault.jpg'


def _iso(epoch: float) -> str:
    return (
        datetime.fromtimestamp(epoch, UTC).isoformat().replace('+00:00', 'Z')
    )


def _item(
    key: str = 'own-1', at: float = NOW + 2 * DAY, **over: object
) -> dict[str, object]:
    return {
        'id': key,
        'title': 't',
        'text': 'hello',
        'links': {},
        'cover': COVER,
        'approved_at': _iso(NOW - 3600),
        'publish_at': _iso(at),
        **over,
    }


def _feed(posts: list[object], scheduled: list[object]) -> str:
    return json.dumps({'version': 2, 'posts': posts, 'scheduled': scheduled})


@dataclass
class _Account:
    """Telegram's queue of one channel, as far as the glue can see it."""

    queue: list[userchat.Queued] = field(default_factory=list)
    next_id: int = 500
    refuse_place: bool = False
    # What ``edit_scheduled`` answers, and whether the edit reaches the queue.
    edit_answer: bool = True
    edit_lands: bool = True
    # The queue cannot be read once an edit was sent.
    dark_after_edit: bool = False
    calls: list[str] = field(default_factory=list)

    async def send_photo(
        self, chat: int, photo: str, text: userchat.Text
    ) -> int:
        sent = await self.send(chat, text)
        self.queue = [
            replace(q, media='MessageMediaPhoto:7') if q.msg_id == sent else q
            for q in self.queue
        ]
        return sent

    async def send(self, chat: int, text: userchat.Text) -> int:
        self.calls.append('place')
        if self.refuse_place or text.schedule is None:
            return 0
        self.next_id += 1
        self.queue.append(
            userchat.Queued(self.next_id, text.schedule.timestamp(), text.body)
        )
        return self.next_id

    async def queued(self, chat: int) -> list[userchat.Queued] | None:
        if self.dark_after_edit and 'edit' in self.calls:
            return None
        return list(self.queue)

    async def edit_scheduled(
        self, chat: int, msg_id: int, text: userchat.Text
    ) -> bool:
        assert text.schedule is not None
        when = text.schedule
        self.calls.append('edit')
        if self.edit_lands:
            self.queue = [
                replace(q, at=when.timestamp(), text=text.body)
                if q.msg_id == msg_id
                else q
                for q in self.queue
            ]
        return self.edit_answer

    async def delete_scheduled(
        self, ids: list[int], chat: int | str = 'me'
    ) -> bool:
        self.calls.append('delete')
        self.queue = [q for q in self.queue if q.msg_id not in ids]
        return True


@dataclass
class _Rig:
    tmp_path: Path
    enabled: bool = True
    body: str = ''
    account: _Account = field(default_factory=_Account)
    book: LinkBook = field(
        default_factory=lambda: LinkBook(Path('unused'), 'daetotyoma.com')
    )

    def poster(self) -> aggregator.SitePoster:
        async def feed() -> str:
            return self.body

        async def on_posted(target: int, post_id: int) -> None:
            return None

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
        made.native = glue.NativeSchedule(
            glue.NativeDeps(
                account=self.account,  # type: ignore[arg-type]
                store=store,
                targets=lambda: (TARGET,),
                send=made.send_post,
                state_file=self.tmp_path / glue.STATE_FILE,
                enabled=self.enabled,
                outbox=self.tmp_path,
                canonical=self.book.canonical,
            )
        )
        return made

    def tick(self, body: str, now: float = NOW) -> None:
        self.body = body
        asyncio.run(self.poster().poll(now))

    def report(self) -> dict[str, Any]:
        body: dict[str, Any] = json.loads(
            (self.tmp_path / glue.OUTBOX_FILE).read_text()
        )
        return body


# ---------------------------------------------------------- the glue


def test_a_planned_post_is_queued_with_its_hour(tmp_path: Path) -> None:
    """A planned post is queued with its hour."""
    rig = _Rig(tmp_path)
    rig.tick(_feed([], [_item()]))
    (queued,) = rig.account.queue
    assert queued.at == NOW + 2 * DAY
    assert queued.text == 'hello'
    assert [i['key'] for i in rig.report()['items']] == ['own-1']


def test_a_second_poll_changes_nothing(tmp_path: Path) -> None:
    """A second poll changes nothing."""
    rig = _Rig(tmp_path)
    rig.tick(_feed([], [_item()]))
    rig.tick(_feed([], [_item()]), NOW + 600)
    assert rig.account.calls == ['place']


def test_the_switch_off_touches_nothing(tmp_path: Path) -> None:
    """The switch off touches nothing."""
    rig = _Rig(tmp_path, enabled=False)
    rig.tick(_feed([], [_item()]))
    assert rig.account.calls == []
    assert not (tmp_path / glue.OUTBOX_FILE).exists()


def _settings(**aggregator_block: object) -> dict[str, object]:
    return {'engines': {'aggregator': aggregator_block}}


def test_the_switch_is_off_unless_the_setting_is_exactly_true() -> None:
    """A missing, null or string setting never turns native queueing on."""
    for block in ({}, {'native_schedule': None}, {'native_schedule': 'true'}):
        params = config.load_poster_params(_settings(**block))
        assert params.native_schedule is False
    on = config.load_poster_params(_settings(native_schedule=True))
    assert on.native_schedule is True


def test_the_shipped_constants_turn_the_switch_on() -> None:
    """The owner turned native queueing on (site task 784, 23.12.2026)."""
    shipped = config.read_json(config.CONSTANTS_PATH)
    assert config.load_poster_params(shipped).native_schedule is True


def test_an_edited_text_and_hour_edit_the_queued_message(
    tmp_path: Path,
) -> None:
    """An edited text and hour edit the queued message."""
    rig = _Rig(tmp_path)
    rig.tick(_feed([], [_item()]))
    later = NOW + 3 * DAY
    rig.tick(_feed([], [_item(text='new', publish_at=_iso(later))]), NOW + 600)
    (queued,) = rig.account.queue
    assert (queued.text, queued.at) == ('new', later)
    assert rig.account.calls == ['place', 'edit']


def _edited_on_the_site(rig: _Rig) -> float:
    """Queue a post, then let the site change its text and hour; the hour."""
    rig.tick(_feed([], [_item()]))
    later = NOW + 3 * DAY
    rig.tick(_feed([], [_item(text='new', at=later)]), NOW + 600)
    return later


def test_an_edit_with_no_answer_is_read_off_the_queue(tmp_path: Path) -> None:
    """The adapter could not say; the queue shows the edit took."""
    rig = _Rig(tmp_path, account=_Account(edit_answer=False))
    later = _edited_on_the_site(rig)
    (item,) = rig.report()['items']
    assert (item['head'], item['queue_head']) == ('new', 'new')
    rig.tick(_feed([], [_item(text='new', at=later)]), NOW + 1200)
    assert rig.account.calls == ['place', 'edit']  # not sent again
    assert rig.report()['drift'] == []  # and not taken for the owner's hand


def test_an_edit_that_did_not_land_is_sent_again(tmp_path: Path) -> None:
    """A "yes" from the adapter is not enough while the queue says no."""
    rig = _Rig(tmp_path, account=_Account(edit_lands=False))
    later = _edited_on_the_site(rig)
    (item,) = rig.report()['items']
    assert (item['head'], item['queue_head']) == ('hello', 'hello')
    assert item['behind'] is True  # the site wants other words: not there yet
    rig.account.edit_lands = True
    rig.tick(_feed([], [_item(text='new', at=later)]), NOW + 1200)
    assert rig.account.calls == ['place', 'edit', 'edit']
    assert rig.account.queue[0].text == 'new'
    assert rig.report()['drift'] == []
    assert 'behind' not in rig.report()['items'][0]


def test_an_edit_below_the_first_line_shows_as_behind(tmp_path: Path) -> None:
    """The head cannot show an edit further down; ``behind`` does."""
    start = 'the same first words of a long post, sixty characters and more. '
    rig = _Rig(tmp_path, account=_Account(edit_lands=False))
    rig.tick(_feed([], [_item(text=start + 'old link')]))
    rig.tick(_feed([], [_item(text=start + 'new link')]), NOW + 600)
    (item,) = rig.report()['items']
    assert item['head'] == item['queue_head'] == start[:60]
    assert item['behind'] is True


def test_a_long_queue_is_cut_to_the_sites_limit(tmp_path: Path) -> None:
    """A report over the limit is never sent, so the farthest posts go."""
    rig = _Rig(tmp_path)
    words = 'w' * 80
    many = [
        _item(f'own-{i}', NOW + (2 + i) * DAY, text=f'{words} {i}')
        for i in range(90)
    ]
    rig.tick(_feed([], many))
    report = rig.report()
    assert glue._js_length(report) <= glue.BODY_LIMIT
    keys = [i['key'] for i in report['items']]
    assert 0 < len(keys) < len(many)
    assert keys == [f'own-{i}' for i in range(len(keys))]  # the nearest stay
    assert len(rig.account.queue) == len(many)  # the queue itself is whole


def test_an_unreadable_queue_leaves_the_edit_to_the_adapters_answer(
    tmp_path: Path,
) -> None:
    """With no queue to judge by, the adapter's answer is all there is."""
    rig = _Rig(tmp_path, account=_Account(dark_after_edit=True))
    later = _edited_on_the_site(rig)
    rig.account.dark_after_edit = False
    rig.tick(_feed([], [_item(text='new', at=later)]), NOW + 1200)
    assert rig.account.calls == ['place', 'edit']
    assert rig.report()['drift'] == []


def test_a_register_that_fell_behind_adopts_the_queue(tmp_path: Path) -> None:
    """The queue already says the site's text and hour: that is ours.

    The state an unanswered edit left behind (site task 844 froze such
    posts): the register still holds the old text, the queue holds the
    new one. No request is sent and nothing is reported.
    """
    rig = _Rig(tmp_path)
    rig.tick(_feed([], [_item()]))
    later = NOW + 3 * DAY
    rig.account.queue = [
        replace(q, text='new', at=later) for q in rig.account.queue
    ]
    rig.tick(_feed([], [_item(text='new', at=later)]), NOW + 600)
    assert rig.account.calls == ['place']
    assert rig.report()['drift'] == []
    (item,) = rig.report()['items']
    assert (item['head'], item['queue_head']) == ('new', 'new')
    assert item['at'] == datetime.fromtimestamp(later, UTC).isoformat()


def test_the_owners_words_are_still_his_when_the_site_wants_others(
    tmp_path: Path,
) -> None:
    """A queue that differs from both the register and the site is drift."""
    rig = _Rig(tmp_path)
    _drifted(rig, text='my words')
    rig.tick(_feed([], [_item()]), NOW + 600)  # the site still says hello
    assert rig.account.calls == ['place']
    (drift,) = rig.report()['drift']
    assert (drift['kind'], drift['label']) == ('caption', 'edited_in_telegram')
    assert 'withdrawn' not in drift
    (item,) = rig.report()['items']
    assert (item['head'], item['queue_head']) == ('hello', 'my words')


def test_a_message_gone_from_the_queue_has_an_empty_queue_head(
    tmp_path: Path,
) -> None:
    """The report says what Telegram holds, not what we remember."""
    rig = _Rig(tmp_path)
    rig.tick(_feed([], [_item()]))
    rig.account.queue = []
    rig.tick(_feed([], [_item()]), NOW + 600)
    (item,) = rig.report()['items']
    assert (item['head'], item['queue_head']) == ('hello', '')


def test_a_withdrawn_post_leaves_the_queue_and_may_return(
    tmp_path: Path,
) -> None:
    """A withdrawn post leaves the queue and may return."""
    rig = _Rig(tmp_path)
    rig.tick(_feed([], [_item()]))
    rig.tick(_feed([], []), NOW + 600)  # post_revoke on the site
    assert rig.account.queue == []
    rig.tick(_feed([], [_item()]), NOW + 1200)  # approved again
    assert len(rig.account.queue) == 1


def test_a_changed_picture_is_a_new_message(tmp_path: Path) -> None:
    """A changed picture is a new message."""
    rig = _Rig(tmp_path)
    rig.tick(_feed([], [_item()]))
    rig.tick(_feed([], [_item(cover='https://i.ytimg.com/x.jpg')]), NOW + 600)
    assert rig.account.calls == ['place', 'delete', 'place']
    assert len(rig.account.queue) == 1


@dataclass
class _DraftAccount(_Account):
    """A queue that also takes a post made of a @draft_tg message."""

    drafts: list[tuple[int, bool]] = field(default_factory=list)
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
        self.mores.append(tuple(more))
        self.drafts.append((draft[1], single))
        return await self.send(chat, text)


FRAME = {'chat': 'draft_tg', 'msg_id': 60}


def test_an_album_turned_into_one_frame_is_a_new_message(
    tmp_path: Path,
) -> None:
    """A queued album cannot be edited into a photo: removed, placed again."""
    rig = _Rig(tmp_path, account=_DraftAccount())
    rig.tick(_feed([], [_item(draft=FRAME)]))
    one = {**FRAME, 'single': True}
    rig.tick(_feed([], [_item(draft=one)]), NOW + 600)
    assert rig.account.calls == ['place', 'delete', 'place']
    assert rig.account.drafts == [(60, False), (60, True)]  # type: ignore[attr-defined]
    rig.tick(_feed([], [_item(draft=one)]), NOW + 1200)
    assert rig.account.calls == ['place', 'delete', 'place']
    rig.tick(_feed([], [_item(draft=FRAME)]), NOW + 1800)
    assert rig.account.calls == ['place', 'delete', 'place', 'delete', 'place']
    assert len(rig.account.queue) == 1


def test_the_single_frame_is_part_of_what_a_queued_message_cannot_change() -> (
    None
):
    """The mark changes the digest; without it the digest is the old one."""
    album = _post(draft=FRAME)
    frame = _post(draft={**FRAME, 'single': True})
    assert (album.draft_single, frame.draft_single) == (False, True)
    assert nativesched.media_digest(album) != nativesched.media_digest(frame)
    # A post queued before the flag keeps its digest: no mass replacement.
    before = hashlib.sha1(
        f'60|{COVER}'.encode(), usedforsecurity=False
    ).hexdigest()[:12]
    assert nativesched.media_digest(album) == before


def test_another_set_of_frames_is_a_new_message(tmp_path: Path) -> None:
    """A queued photo cannot grow into an album: removed, placed again."""
    rig = _Rig(tmp_path, account=_DraftAccount())
    one = {**FRAME, 'single': True}
    two = {**one, 'more': [61]}
    rig.tick(_feed([], [_item(draft=one)]))
    rig.tick(_feed([], [_item(draft=two)]), NOW + 600)
    assert rig.account.calls == ['place', 'delete', 'place']
    assert rig.account.mores == [(), (61,)]  # type: ignore[attr-defined]
    rig.tick(_feed([], [_item(draft=two)]), NOW + 1200)
    assert rig.account.calls == ['place', 'delete', 'place']
    other = {**one, 'more': [62]}
    assert nativesched.media_digest(_post(draft=two)) != (
        nativesched.media_digest(_post(draft=other))
    )
    # A single frame without further ones keeps the digest it had.
    before = hashlib.sha1(
        f'60|{COVER}|single'.encode(), usedforsecurity=False
    ).hexdigest()[:12]
    assert nativesched.media_digest(_post(draft=one)) == before


def test_a_photo_without_words_is_queued_and_never_behind(
    tmp_path: Path,
) -> None:
    """An empty caption stands in the queue as what the site wants."""
    rig = _Rig(tmp_path, account=_DraftAccount())
    body = _feed([], [_item(text='', cover=None, draft=FRAME)])
    rig.tick(body)
    rig.tick(body, NOW + 600)
    assert rig.account.calls == ['place']
    (item,) = rig.report()['items']
    assert (item['head'], item['queue_head']) == ('', '')
    assert 'behind' not in item
    assert rig.report()['drift'] == []


def test_words_taken_off_a_queued_photo_are_an_edit(tmp_path: Path) -> None:
    """The site drops the caption: the queued message is edited in place."""
    rig = _Rig(tmp_path, account=_DraftAccount())
    rig.tick(_feed([], [_item(cover=None, draft=FRAME)]))
    rig.tick(_feed([], [_item(text='', cover=None, draft=FRAME)]), NOW + 600)
    assert rig.account.calls == ['place', 'edit']
    (queued,) = rig.account.queue
    assert queued.text == ''


def test_a_post_that_is_due_is_left_alone(tmp_path: Path) -> None:
    """Its hour came: the site lists it as due, and nothing is deleted."""
    rig = _Rig(tmp_path)
    rig.tick(_feed([], [_item()]))
    hour = NOW + 2 * DAY
    rig.tick(_feed([_item(at=hour)], []), hour + 5)
    assert rig.account.calls == ['place']
    assert rig.account.queue != []  # Telegram's own send is not ours to undo


def test_a_queued_post_is_not_published_again_when_due(tmp_path: Path) -> None:
    """A queued post is not published again when due."""
    rig = _Rig(tmp_path)
    rig.tick(_feed([], [_item()]))
    hour = NOW + 2 * DAY
    rig.account.queue = []  # Telegram sent it
    rig.tick(_feed([_item(at=hour)], []), hour + 5)
    assert rig.account.calls == ['place']  # the mark held the poster back


def test_what_the_owner_deleted_is_reported_not_requeued(
    tmp_path: Path,
) -> None:
    """What the owner deleted is reported not requeued."""
    rig = _Rig(tmp_path)
    rig.tick(_feed([], [_item()]))
    rig.account.queue = []
    rig.tick(_feed([], [_item()]), NOW + 600)
    assert rig.account.calls == ['place']
    assert rig.report()['drift'] == [
        {
            'key': 'own-1',
            'kind': 'missing',
            'detail': '',
            'label': 'edited_in_telegram',
        }
    ]


def test_an_hour_the_owner_moved_is_not_written_over(tmp_path: Path) -> None:
    """An hour the owner moved is not written over."""
    rig = _Rig(tmp_path)
    rig.tick(_feed([], [_item()]))
    q = rig.account.queue[0]
    rig.account.queue = [replace(q, at=q.at + 3600)]
    rig.tick(_feed([], [_item(text='site edit')]), NOW + 600)
    assert 'edit' not in rig.account.calls
    assert rig.report()['drift'][0]['kind'] == 'time'


def test_a_refusal_is_not_retried_until_something_changes(
    tmp_path: Path,
) -> None:
    """A refusal is not retried until something changes."""
    rig = _Rig(tmp_path)
    rig.account.refuse_place = True
    poster = rig.poster()
    for step in range(3):
        rig.body = _feed([], [_item()])
        asyncio.run(poster.poll(NOW + step * 600))
        if not step:
            first = list(rig.account.calls)
    assert rig.account.calls == first  # the later polls tried nothing
    # no mark was left: the site's own clock still publishes it
    assert not poster.deps.store.marked('sitepost:own-1:')


def test_a_post_with_a_comment_stays_with_the_site(tmp_path: Path) -> None:
    """A post with a comment stays with the site."""
    rig = _Rig(tmp_path)
    rig.tick(_feed([], [_item(comment='first!')]))
    assert rig.account.calls == []


# ---------------------------------------------------- the decisions


def _post(**over: object) -> siteposts.SitePost:
    item = {**_item(), **over}
    (post,) = siteposts.parse_feed(_feed([item], []))
    return post


def test_a_post_too_near_or_too_far_is_not_queued() -> None:
    """A post too near or too far is not queued."""
    near = _post(publish_at=_iso(NOW + 60))
    far = _post(key='own-2', publish_at=_iso(NOW + 400 * DAY))
    got = nativesched.plan(
        nativesched.Inputs([near, far], [], {}, {}, {}, NOW)
    )
    assert got.place == []


def test_a_poll_is_never_queued() -> None:
    """A poll is never queued."""
    poll = {
        'id': 'poll-1',
        'kind': 'poll',
        'question': 'q?',
        'options': ['a', 'b'],
        'approved_at': _iso(NOW),
        'publish_at': _iso(NOW + DAY),
    }
    (post,) = siteposts.parse_feed(_feed([poll], []))
    assert not post.nativable


def test_a_feed_without_the_scheduled_key_has_none() -> None:
    """A feed without the scheduled key has none."""
    assert (
        siteposts.parse_scheduled(json.dumps({'version': 2, 'posts': []}))
        == []
    )


def _drifted(rig: _Rig, **change: object) -> None:
    """Queue a post, then let the owner change its queued message by hand."""
    rig.tick(_feed([], [_item()]))
    rig.account.queue = [replace(q, **change) for q in rig.account.queue]  # type: ignore[arg-type]


def _untouched_after_site_edit(rig: _Rig, kind: str) -> None:
    rig.tick(_feed([], [_item(text='site edit', at=NOW + 3 * DAY)]), NOW + 600)
    assert rig.account.calls == ['place']  # no edit, delete or new place
    assert [d['kind'] for d in rig.report()['drift']] == [kind]
    assert rig.report()['drift'][0]['label'] == 'edited_in_telegram'


def test_a_photo_the_owner_swapped_is_kept(tmp_path: Path) -> None:
    """A photo the owner swapped is kept over a later site edit."""
    rig = _Rig(tmp_path)
    _drifted(rig, media='MessageMediaPhoto:8')
    _untouched_after_site_edit(rig, 'media')


def test_a_caption_the_owner_changed_is_kept(tmp_path: Path) -> None:
    """A caption the owner changed on a photo post is kept."""
    rig = _Rig(tmp_path)
    _drifted(rig, text='my words')
    _untouched_after_site_edit(rig, 'caption')


def test_an_album_the_owner_regrouped_is_kept(tmp_path: Path) -> None:
    """An album that gained a frame by hand is kept."""
    rig = _Rig(tmp_path)
    rig.tick(_feed([], [_item()]))
    first = rig.account.queue[0]
    rig.account.queue = [
        replace(first, grouped_id=9),
        userchat.Queued(900, first.at, '', 9),
    ]
    rig.tick(_feed([], [_item()]), NOW + 100)
    _untouched_after_site_edit(rig, 'album')


def test_a_post_the_owner_edited_is_not_deleted_when_withdrawn(
    tmp_path: Path,
) -> None:
    """A withdrawn post with the owner's edit stays in the queue."""
    rig = _Rig(tmp_path)
    _drifted(rig, text='my words')
    rig.tick(_feed([], []), NOW + 600)
    assert rig.account.calls == ['place']
    assert len(rig.account.queue) == 1
    (drift,) = rig.report()['drift']
    assert drift['label'] == 'edited_in_telegram'
    # the site learns its withdrawn post is still queued: a double ahead
    assert drift['withdrawn'] is True


def test_a_withdrawn_post_the_owner_deleted_is_not_left_queued(
    tmp_path: Path,
) -> None:
    """Nothing is left in the queue, so nothing is marked as left there."""
    rig = _Rig(tmp_path)
    rig.tick(_feed([], [_item()]))
    rig.account.queue = []
    rig.tick(_feed([], []), NOW + 600)
    (drift,) = rig.report()['drift']
    assert drift['kind'] == 'missing'
    assert 'withdrawn' not in drift


def test_a_styled_post_is_queued_once_and_never_drifts(tmp_path: Path) -> None:
    """Styled words queue as plain text; the next poll sees no drift."""
    rig = _Rig(tmp_path)
    feed = _feed([], [_item(text='a <i>soft</i> and <b>loud</b> word')])
    rig.tick(feed)
    assert [q.text for q in rig.account.queue] == ['a soft and loud word']
    rig.tick(feed, NOW + 600)
    assert rig.account.calls == ['place']
    assert rig.report()['drift'] == []


def test_a_quoted_post_is_queued_once_and_never_drifts(tmp_path: Path) -> None:
    """A quote queues as plain text; the next poll sees no drift."""
    rig = _Rig(tmp_path)
    feed = _feed([], [_item(text='so?\n<blockquote>what now</blockquote>')])
    rig.tick(feed)
    assert [q.text for q in rig.account.queue] == ['so?\nwhat now']
    rig.tick(feed, NOW + 600)
    assert rig.account.calls == ['place']
    assert rig.report()['drift'] == []


RAW = 'watch https://youtu.be/9eZ2CS-4Q84?si=abc now'
SHORT = f'watch {short_url(RAW.split()[1], "daetotyoma.com")} now'


def _queue_says(rig: _Rig, text: str) -> None:
    """Queue the raw post, then let its queued message read ``text``."""
    rig.tick(_feed([], [_item(text=RAW)]))
    rig.account.queue = [replace(q, text=text) for q in rig.account.queue]


def test_links_shortened_in_the_queue_are_not_the_owners_hand(
    tmp_path: Path,
) -> None:
    """The link keeper's edit is neither drift nor put back."""
    rig = _Rig(tmp_path)
    _queue_says(rig, SHORT)
    rig.tick(_feed([], [_item(text=RAW)]))
    assert rig.account.calls == ['place']
    assert rig.account.queue[0].text == SHORT
    assert rig.report()['drift'] == []
    assert 'behind' not in rig.report()['items'][0]


def test_a_site_edit_still_reaches_a_message_with_shortened_links(
    tmp_path: Path,
) -> None:
    """The queue stays ours after the keeper: the site may change it."""
    rig = _Rig(tmp_path)
    _queue_says(rig, SHORT)
    rig.tick(_feed([], [_item(text=f'{RAW} or never')]))
    assert rig.account.calls == ['place', 'edit']
    assert rig.report()['drift'] == []


def test_the_owners_words_next_to_a_shortened_link_are_still_his(
    tmp_path: Path,
) -> None:
    """Shortened links do not hide a real rewording."""
    rig = _Rig(tmp_path)
    _queue_says(rig, SHORT.replace('now', 'later'))
    rig.tick(_feed([], [_item(text=RAW)]))
    assert [d['kind'] for d in rig.report()['drift']] == ['caption']
    assert rig.account.calls == ['place']


def test_a_share_link_shortened_in_the_queue_is_not_drift(
    tmp_path: Path,
) -> None:
    """Once its video is known, a share link reads as its short address."""
    rig = _Rig(tmp_path)
    raw = 'watch vt.tiktok.com/ZSabc/ now'
    video = 'https://www.tiktok.com/@x/video/7709914477419924758'
    rig.tick(_feed([], [_item(text=raw)]))
    rig.book.videos['vt.tiktok.com/ZSabc'] = video
    short = f'watch {short_url(video, "daetotyoma.com")} now'
    rig.account.queue = [replace(q, text=short) for q in rig.account.queue]
    rig.tick(_feed([], [_item(text=raw)]))
    assert rig.account.calls == ['place']
    assert rig.report()['drift'] == []
