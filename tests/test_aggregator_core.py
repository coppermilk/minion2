# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Safety-net tests for the aggregator core and its pure helpers.

``main`` imports Telethon at module load, absent from the test extras, so a
handful of Telethon names are stubbed before importing. The Userbot flow
tests build the instance with ``object.__new__`` and wire only the few
attributes the method under test touches -- no live client.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from minions.userbot.core import config
from minions.userbot.core import matching
from minions.userbot.core import poststate
from minions.userbot.core import render
from minions.userbot.core import review
from minions.userbot.core.humanize import Variety
from minions.userbot.core.models import Config
from minions.userbot.core.models import Group
from minions.userbot.core.models import Item
from minions.userbot.core.models import Posted
from minions.userbot.core.state import DB_NAME
from minions.userbot.core.state import Database
from minions.userbot.glue import aggregator
from minions.userbot.glue.commands import CommandRouter
from minions.userbot.glue.profiles import ServiceModes

if TYPE_CHECKING:
    from pathlib import Path

CONSTS = config.load_constants(config.CONSTANTS_PATH)


def _config(**over: object) -> Config:
    """Return a valid Config with the real defaults, overridable per test."""
    base: dict[str, object] = {
        'source': -1,
        'targets': (-2,),
        'test_target': 0,
        'platforms': ('tiktok', 'youtube', 'pinterest', 'instagram'),
        'threshold': 0.9,
        'timeout': 10800.0,
        'backfill': 100,
        'max_duration': 180,
        'repost_guard': 604800.0,
        'repost_guard_count': 5,
    }
    base.update(over)
    return Config(**base)  # type: ignore[arg-type]


# --------------------------------------------------------------- validation


def test_validate_config_accepts_defaults() -> None:
    """A sane config passes validation (no exception)."""
    config._validate_config(_config())


@pytest.mark.parametrize(
    'over',
    [
        {'platforms': ()},
        {'threshold': 0.0},
        {'threshold': 1.5},
        {'timeout': -1.0},
        {'repost_guard_count': -1},
    ],
)
def test_validate_config_rejects_bad(over: dict[str, object]) -> None:
    """Each nonsensical knob fails fast with SystemExit."""
    with pytest.raises(SystemExit):
        config._validate_config(_config(**over))


# ---------------------------------------------------------------- matching


def test_parse_item_reads_fields() -> None:
    """A complete JSON object parses into an Item; platform lowercased."""
    text = (
        '{"action":"newVideo","platform":"YouTube",'
        '"caption":"Hi #x","link":"https://y/1","duration":"0:30"}'
    )
    msg_id = 7
    data = matching.extract_fields(text, CONSTS.fields.values())
    item = matching.parse_item(data, msg_id, CONSTS.fields)
    assert item is not None
    assert item.key == 'youtube'
    assert item.url == 'https://y/1'
    assert item.msg_id == msg_id


def test_parse_item_incomplete_is_none() -> None:
    """Missing platform/caption yields None (ignored, not a crash)."""
    data = matching.extract_fields('{"link":"https://y/1"}', ('link',))
    assert matching.parse_item(data, 1, CONSTS.fields) is None


def test_parse_item_reads_username_and_ignores_unknown_fields() -> None:
    """An optional username rides in; an unknown extra field never crashes."""
    text = (
        '{"action":"newVideo","platform":"TikTok","caption":"Hi",'
        '"link":"https://t/1","username":"@alice","brandNewField":"ok"}'
    )
    data = matching.extract_fields(text, CONSTS.fields.values())
    item = matching.parse_item(data, 3, CONSTS.fields)
    assert item is not None
    assert item.username == '@alice'


def test_parse_item_without_username_is_empty() -> None:
    """No username in the JSON -> '' (the global, single-sender bucket)."""
    data = matching.extract_fields(
        '{"platform":"TikTok","caption":"Hi","link":"u"}',
        CONSTS.fields.values(),
    )
    item = matching.parse_item(data, 1, CONSTS.fields)
    assert item is not None
    assert item.username == ''


@pytest.mark.parametrize(
    ('text', 'seconds'),
    [('0:30', 30), ('1:02:03', 3723), ('45', 45), ('', -1), ('nope', -1)],
)
def test_duration_seconds(text: str, seconds: int) -> None:
    """H:M:S / M:S / S parse; unknown or garbage is -1."""
    assert matching.duration_seconds(text) == seconds


def test_needs_human_flags_questions_and_links() -> None:
    """A question or a link wants a real reply, plain wording does not."""
    assert matching.needs_human('is this ok?', ())
    assert matching.needs_human('see https://x', ())
    assert not matching.needs_human('nice one', ())


def test_similar_merges_a_longer_caption_of_the_same_video() -> None:
    """A short caption that is a prefix of a longer one is the same video.

    This is the "combining did not work" bug: one platform's caption carried a
    second sentence, so the plain ratio fell under the threshold and the video
    split into two half-collected groups. (ASCII stand-in for a real caption,
    per the repo-wide ASCII source gate.)
    """
    short = matching.norm('you can choose not to believe in yourself')
    long = matching.norm(
        'you can choose not to believe in yourself, neville will be proud'
    )
    assert matching.similar(short, long) == 1.0  # prefix -> same video
    assert matching.similar(long, short) == 1.0  # order-independent


def test_similar_does_not_merge_a_short_generic_prefix() -> None:
    """A prefix under the min length is too generic to force a match."""
    assert matching.similar('no', 'no way that cannot be true') < 0.9  # noqa: PLR2004


def test_similar_keeps_ratio_for_unrelated_titles() -> None:
    """Unrelated captions stay well below the match threshold."""
    assert (
        matching.similar(
            matching.norm('you can choose not to believe in yourself'),
            matching.norm('a completely different video about cats'),
        )
        < 0.9  # noqa: PLR2004
    )


# ------------------------------------------------------------------ render


def test_col_widths_tracks_longest_per_column() -> None:
    """Column widths are the longest label seen in each column."""
    rows = [[('a', 'View'), ('b', 'Open')], [('c', 'Watch')]]
    assert render._col_widths(rows) == {0: 5, 1: 4}


def test_strip_tags_drops_hashtags() -> None:
    """Trailing hashtags are removed for display."""
    assert render._strip_tags('Salsa dance #a #b') == 'Salsa dance'


def test_youtube_thumb_only_from_youtube() -> None:
    """The thumbnail is taken from the YouTube item only."""
    yt = Item('youtube', 'youtube', 't', 'u', 'thumb.jpg', '', 1)
    assert render.youtube_thumb(Group('t', {'youtube': yt})) == 'thumb.jpg'
    assert render.youtube_thumb(Group('t', {})) == ''


def test_compose_without_announce_opens_with_author_and_title() -> None:
    """No announce given: author + love, then the title; no pool phrase."""
    order = ('tiktok', 'youtube')
    group = render._sample_group(order, 'Cat meets cucumber')
    text = render.compose(group, order, CONSTS).text
    assert text.startswith(CONSTS.author)  # author leads the first line
    assert 'Cat meets cucumber' in text  # the video's title is still shown
    assert all(p not in text for p in CONSTS.announce if p)  # no announce line


def test_compose_puts_the_announce_after_the_author() -> None:
    """The drawn phrase sits between the handle and the love emoji."""
    order = ('tiktok', 'youtube')
    group = render._sample_group(order, 'Cat meets cucumber')
    phrase = CONSTS.announce[0]
    text = render.compose(group, order, CONSTS, announce=phrase).text
    first = text.split('\n', 1)[0]
    assert first.startswith(f'{CONSTS.author} {phrase} ')


def test_compose_ends_with_the_footer_under_the_link_grid() -> None:
    """A post with "View" rows closes with the footer link, last."""
    order = ('tiktok', 'youtube')
    group = render._sample_group(order, 'Cat meets cucumber')
    post = render.compose(group, order, CONSTS)
    footer = CONSTS.footer
    assert footer.url.endswith('tg-collabs?s=tg-post')
    assert post.text.endswith(footer.text + footer.label)
    assert post.text.count(footer.label) == 1
    assert any(s.ref == footer.url for s in post.spans)


def test_compose_has_no_footer_without_links() -> None:
    """A post with no network link gets no footer either."""
    order = ('tiktok',)
    item = Item('tiktok', 'tiktok', 't', '', '', '30', 1)
    group = Group('t', {'tiktok': item})
    text = render.compose(group, order, CONSTS).text
    assert CONSTS.footer.label not in text


# ------------------------------------------------------ the poster shapes

POSTED = ('title', 'at', 'links', 'msg_ids')
PENDING = ('title', 'since', 'items', 'msg_ids')


def _row(values: tuple[object, ...], columns: tuple[str, ...]) -> dict:  # type: ignore[type-arg]
    """Return one written row as the mapping a reader gets back.

    ``sqlite3.Row`` is a mapping over its columns, and so is this -- so the
    round trip is tested against what the codec writes, not against a shape
    invented here.
    """
    return dict(zip(columns, values, strict=True))


def test_posted_round_trip() -> None:
    """A Posted record survives its row unchanged."""
    post = Posted('T', 1_755_700_000.0, {'yt': 'u'}, [1, 2])
    back = poststate.posted_from_row(_row(poststate.posted_row(post), POSTED))
    assert back == post


def test_pending_round_trip_keeps_items_and_time() -> None:
    """A pending Group survives its row (items, ids, created_at)."""
    item = Item('tiktok', 'tiktok', 'T', 'u', '', '30', 9)
    group = Group('T', {'tiktok': item}, {9}, created_at=1_700_000_000.0)
    back = poststate.pending_from_row(
        _row(poststate.pending_row(group), PENDING)
    )
    assert back.title == 'T'
    assert back.msg_ids == {9}
    assert back.items['tiktok'].url == 'u'
    assert back.created_at == group.created_at
    assert back.username == ''  # an old row (no username) reads as unknown


def test_pending_round_trip_keeps_username() -> None:
    """A pending group's submitter survives the row round-trip."""
    item = Item('tiktok', 'tiktok', 'T', 'u', '', '30', 9, 'alice')
    group = Group('T', {'tiktok': item}, {9}, created_at=1_700_000_000.0)
    group.username = 'alice'
    back = poststate.pending_from_row(
        _row(poststate.pending_row(group), PENDING)
    )
    assert back.username == 'alice'
    assert back.items['tiktok'].username == 'alice'


# ------------------------------------------------------- Userbot core flow


def _bare_core() -> aggregator.LinkAggregator:
    """Return a poster with just the core-flow collaborators wired.

    A plain constructor call: the poster no longer needs a Telethon client
    to exist. Only the two side effects the flow would run -- persisting and
    arming a timeout -- are stubbed out.
    """
    agg = aggregator.LinkAggregator(
        aggregator.AggregatorDeps(
            account=None,
            config=_config(),
            consts=CONSTS,
            store=None,
            targets=tuple,
            on_posted=None,
            field_keys=tuple(CONSTS.fields.values()),
            variety=None,
        )
    )
    agg._save = lambda: None
    agg._arm = lambda _group: None
    return agg


def test_recently_posted_blocks_same_title() -> None:
    """A title matching a posted record is a re-post; a new one is not."""
    agg = _bare_core()
    agg.posted = [Posted('Salsa dance', time.time(), {}, [])]
    assert agg._recently_posted('Salsa dance #x')
    assert not agg._recently_posted('Totally different clip')


def test_group_for_skips_recent_repost() -> None:
    """_group_for returns None for a title already posted in-window."""
    agg = _bare_core()
    agg.posted = [Posted('Salsa dance', time.time(), {}, [])]
    item = Item('tiktok', 'tiktok', 'Salsa dance #x', 'u', '', '', 5)
    assert agg._group_for(item) is None


def test_group_for_starts_new_group() -> None:
    """A fresh title starts (and returns) a new in-flight group."""
    agg = _bare_core()
    item = Item('tiktok', 'tiktok', 'Brand new clip', 'u', '', '', 5)
    group = agg._group_for(item)
    assert group is not None
    assert group in agg.groups


def test_group_for_scopes_by_username() -> None:
    """Two senders' similar titles make two groups; same sender joins one."""
    agg = _bare_core()
    alice = Item('tiktok', 'tiktok', 'Same clip', 'u', '', '', 1, 'alice')
    bob = Item('youtube', 'youtube', 'Same clip', 'u', '', '', 2, 'bob')
    ga = agg._group_for(alice)
    gb = agg._group_for(bob)
    assert ga is not None
    assert gb is not None
    assert ga is not gb  # different submitters never collapse into one post
    assert ga.username == 'alice'
    assert gb.username == 'bob'
    alice2 = Item('youtube', 'youtube', 'Same clip', 'u', '', '', 3, 'alice')
    assert agg._group_for(alice2) is ga  # same submitter joins the group


def test_short_or_reject_drops_long_video() -> None:
    """A video at/over max_duration is rejected and remembered."""
    agg = _bare_core()
    item = Item('tiktok', 'tiktok', 'Long one', 'u', '', '5:00', 5)
    assert agg._short_or_reject(item, 5) is None
    assert matching.norm('Long one') in agg.rejected


# ------------------------------------------------------ per-service modes


def _modes(tmp_path: Path, settings: dict[str, object]) -> ServiceModes:
    """Build a ServiceModes over a stub bot carrying only its settings."""
    bot = SimpleNamespace(settings=settings)
    return ServiceModes(bot, tmp_path)


def test_default_mode_follows_json_enabled(tmp_path: Path) -> None:
    """The poster defaults live; a feature only if its JSON says enabled."""
    modes = _modes(
        tmp_path,
        {
            'engines': {
                'reactions': {'enabled': True},
                'stories': {'enabled': False},
            }
        },
    )
    assert modes.mode_of('aggregator') == 'live'
    assert modes.mode_of('reactions') == 'live'
    assert modes.mode_of('stories') == 'off'


def test_stored_modes_are_read_and_junk_falls_to_the_default(
    tmp_path: Path,
) -> None:
    """The stored services block is read; a junk value falls to the default."""
    (tmp_path / 'aggregator_mode.json').write_text(
        json.dumps(
            {
                'services': {
                    'aggregator': 'test',
                    'reactions': 'off',
                    'stories': 'live',
                    'users': 'bogus',
                    'greeter': 'off',
                }
            }
        )
    )
    modes = _modes(tmp_path, {'engines': {'reactions': {'enabled': True}}})
    assert modes.mode_of('aggregator') == 'test'
    assert modes.mode_of('reactions') == 'off'
    assert modes.mode_of('users') == 'off'  # 'bogus' -> the users default


def test_modes_fall_back_when_the_file_is_absent(tmp_path: Path) -> None:
    """No modes file (a fresh install) -> every service on its own default."""
    modes = _modes(
        tmp_path,
        {
            'engines': {
                'reactions': {'enabled': True},
                'users': {'enabled': False},
            }
        },
    )
    assert modes.mode_of('aggregator') == 'live'  # the poster is always live
    assert modes.mode_of('reactions') == 'live'  # JSON-enabled -> live
    assert modes.mode_of('users') == 'off'  # JSON-disabled -> off


def test_enabled_is_mode_not_off(tmp_path: Path) -> None:
    """A service counts as enabled unless its mode is 'off'."""
    modes = _modes(tmp_path, {})
    modes.by_service = {
        'reactions': 'test',
        'stories': 'off',
        'greeter': 'live',
    }
    assert modes.enabled('reactions') is True
    assert modes.enabled('greeter') is True
    assert modes.enabled('stories') is False


def test_service_dir_follows_each_services_mode(tmp_path: Path) -> None:
    """A test service lands in base/test; a live one in base."""
    modes = _modes(tmp_path, {})
    modes.by_service = {'aggregator': 'live', 'reactions': 'test'}
    assert modes.service_dir('aggregator') == tmp_path
    assert modes.service_dir('reactions') == tmp_path / 'test'


def _router_with_label(label: str) -> CommandRouter:
    """Return a router whose reaction engine carries a persona label."""
    bot = SimpleNamespace(
        reactions=SimpleNamespace(params=SimpleNamespace(label=label))
    )
    return CommandRouter(bot)


def test_reaction_alias_maps_persona_label_to_canonical() -> None:
    """A label answers /<label>now and /<label>_<action>; none = neutral."""
    router = _router_with_label('cat')
    assert router._reaction_alias('/catnow') == '/reactnow'
    assert router._reaction_alias('/cat_on') == '/reactions_on'
    assert router._reaction_alias('/cat_test') == '/reactions_test'
    assert router._reaction_alias('/status') == '/status'
    # no label configured -> friendly names are not recognised, text is as-is
    assert _router_with_label('')._reaction_alias('/catnow') == '/catnow'


# --- the emergency drain, and the timeout that used to kill itself ---------


class _Sender:
    """The one call the post path makes, and a record of what went out.

    Both methods yield to the loop before answering, because a real send is
    network I/O and that is the whole difference here: a coroutine that never
    suspends never receives a pending cancellation, so a stub without the
    yield would let a self-cancelling flush "deliver" and hide the bug these
    tests exist for.
    """

    def __init__(self) -> None:
        self.sent: list[int] = []

    async def send(self, target: int, text: object) -> int:
        """Deliver the post; the id is what the caller records."""
        del text
        await asyncio.sleep(0)
        self.sent.append(target)
        return 900 + len(self.sent)

    async def send_photo(self, target: int, thumb: str, text: object) -> int:
        """No thumbnail in these fixtures -- fall through to send()."""
        del target, thumb, text
        await asyncio.sleep(0)
        return 0


def _wired(tmp_path: Path, sender: _Sender | None = None) -> object:
    """Return a poster with a REAL store and REAL timers.

    The core-flow fixture stubs both out, which is exactly what the queue
    behaviour is about: whether a dropped group leaves the table, and
    whether its armed timer still fires.
    """
    return aggregator.LinkAggregator(
        aggregator.AggregatorDeps(
            account=sender or _Sender(),
            config=_config(timeout=0.01),
            consts=CONSTS,
            store=Database(tmp_path / DB_NAME).store('aggregator'),
            targets=lambda: (-1002,),
            on_posted=_noop_posted,
            field_keys=tuple(CONSTS.fields.values()),
            variety=Variety(),
        )
    )


async def _noop_posted(target: int, post_id: int) -> None:
    """Post hand-off these tests never look at."""


def _waiting(agg: object, title: str) -> Group:
    """Put one video in the queue, armed exactly as the flow arms it.

    With one platform in hand and another still missing, which is what a
    group in the queue always is -- a complete one would have flushed.
    """
    item = Item('tiktok', 'tiktok', title, 'u', '', '30', 9)
    group = Group(
        title=title,
        items={'tiktok': item},
        msg_ids={9},
        created_at=time.time(),
    )
    agg.groups.append(group)
    agg._arm(group)
    agg._save()
    return group


def test_dropping_the_queue_empties_it_on_disk_too(tmp_path: Path) -> None:
    """A queue that came back after a restart would not be an emergency stop.

    The command reports the titles rather than a count: what is about to be
    lost is not something a number lets you check against what you meant.
    """

    async def go() -> list[str]:
        agg = _wired(tmp_path)
        _waiting(agg, 'one')
        _waiting(agg, 'two')
        dropped = agg.drop_pending()

        assert not agg.groups
        assert not list(agg.deps.store.rows_of('pending'))
        return dropped

    assert asyncio.run(go()) == ['one', 'two']


def test_a_dropped_video_never_posts(tmp_path: Path) -> None:
    """The point of the command: the timers go with the list.

    Forgetting the queue while its armed timeouts still ran would give a
    readout that says nothing is pending and a channel that publishes
    anyway -- worse than having no command at all.
    """

    async def go() -> _Sender:
        sender = _Sender()
        agg = _wired(tmp_path, sender)
        group = _waiting(agg, 'one')
        agg.drop_pending()
        await asyncio.sleep(0.05)  # well past the 10ms timeout
        assert group.task.cancelled()
        return sender

    assert not asyncio.run(go()).sent


def test_dropping_an_empty_queue_says_so(tmp_path: Path) -> None:
    """Nothing to drop is an answer, not a silence."""

    async def go() -> list[str]:
        return _wired(tmp_path).drop_pending()

    assert asyncio.run(go()) == []


def test_dropping_does_not_blacklist_the_video(tmp_path: Path) -> None:
    """It clears the QUEUE. Not taking it again is the operator's step.

    The dedup set is rebuilt from what was POSTED, so a dropped video was
    never in it -- which is why the reply says to delete the source message
    as well.
    """

    async def go() -> set[int]:
        agg = _wired(tmp_path)
        _waiting(agg, 'one')
        agg.drop_pending()
        return agg.processed_ids

    assert asyncio.run(go()) == set()


def test_a_group_that_times_out_actually_posts(tmp_path: Path) -> None:
    """It used to cancel itself on the way to the send, and post nothing.

    _flush cancelled group.task, and on the timeout path that task IS the
    caller: the CancelledError landed on the send. The post never went out,
    the re-queue branch was never reached, and _save() never ran -- so the
    row stayed in `pending`, a restart re-armed it, and the video died the
    same death every timeout, forever.
    """

    async def go() -> tuple[_Sender, object]:
        sender = _Sender()
        agg = _wired(tmp_path, sender)
        _waiting(agg, 'one')
        await asyncio.sleep(0.05)  # let the timeout fire
        return sender, agg

    sender, agg = asyncio.run(go())

    assert sender.sent == [-1002]
    assert not agg.groups
    assert not list(agg.deps.store.rows_of('pending'))
    assert [p.title for p in agg.posted] == ['one']


def test_a_complete_group_still_cancels_its_timeout(tmp_path: Path) -> None:
    """From on_message the task is somebody else's, and killing it is right."""

    async def go() -> object:
        agg = _wired(tmp_path, _Sender())
        group = _waiting(agg, 'one')
        await agg._flush(group)  # the "all platforms arrived" path
        return group

    assert asyncio.run(go()).task.cancelled()


# --- the approver's yes on the board before a post goes out (approval) ----

SOURCE = -1  # _config()'s source chat: where the per-platform JSON arrives
CHANNEL = -1002
YES = '\u0434\u0430'  # the approver's word, Cyrillic (the file stays ASCII)
NO = '\u043d\u0435\u0442'
APPROVER = 'audience-head'
HEAD = (APPROVER, False)  # (role, human): the approver role's own reply
BOT = ('userbot', False)
REVIEW = review.ReviewParams(
    url='https://site.example/mcp',
    thread=1309,
    approver=APPROVER,
    poster=BOT[0],
    tags='review',
    poll_sec=300,
    token='t',
)


class _Chat(_Sender):
    """A sender that also remembers WHERE each message went and its text."""

    def __init__(self) -> None:
        super().__init__()
        self.log: list[tuple[int, str, int]] = []

    async def send(self, target: int, text: object) -> int:
        """Record (chat, body, reply_to); the id is the running count."""
        await asyncio.sleep(0)
        body = getattr(text, 'body', '')
        self.log.append((target, body, getattr(text, 'reply_to', 0)))
        if target != SOURCE:
            self.sent.append(target)
        return 900 + len(self.log)

    def to(self, chat: int) -> list[str]:
        """Bodies sent to one chat, in order."""
        return [body for target, body, _ in self.log if target == chat]


class _Board:
    """The team board as the poster sees it: notes, refs, replies.

    Shaped like the site's server (workers/go/src/board.mjs): a reply to a
    reply lands under the thread's root, so threads are one level deep.
    """

    def __init__(self) -> None:
        self.notes: dict[int, dict[str, object]] = {}
        self.refs: dict[str, int] = {}
        self.replies: dict[int, list[dict[str, object]]] = {}
        self.down = False
        self.next_id = 2000
        self.reads = 0

    def _new(self, parent: int | None, text: str, by: tuple[str, bool]) -> int:
        """Add a note (a reply goes to its thread's root); return its id."""
        role, human = by
        if parent is not None:
            above = self.notes.get(parent, {}).get('parent_id')
            parent = above if isinstance(above, int) else parent
        self.next_id += 1
        note = {
            'id': self.next_id,
            'parent_id': parent,
            'text': text,
            'role': role,
            'human': human,
            'created_at': f'2026-12-01T12:{self.next_id % 60:02d}:00Z',
        }
        self.notes[self.next_id] = note
        if parent is not None:
            self.replies.setdefault(parent, []).append(note)
        return self.next_id

    async def post_draft(self, text: str, ref: str) -> int:
        """Post a draft note; a known ref gives the same note back."""
        await asyncio.sleep(0)
        if self.down:
            return 0
        if ref not in self.refs:
            self.refs[ref] = self._new(None, text, BOT)
        return self.refs[ref]

    async def reply(self, note_id: int, text: str) -> None:
        """Add the poster's line to a draft's thread."""
        await asyncio.sleep(0)
        if not self.down:
            self._new(note_id, text, BOT)

    async def thread(self, note_id: int) -> dict[str, object] | None:
        """Return the note and its replies; {} when there is none."""
        await asyncio.sleep(0)
        self.reads += 1
        if self.down:
            return None
        if note_id not in self.notes:
            return {}
        return {
            'note': self.notes[note_id],
            'replies': list(self.replies.get(note_id, [])),
        }

    def answer(
        self, note_id: int, text: str, by: tuple[str, bool] = HEAD
    ) -> None:
        """Reply in a draft's thread as ``by`` (role, human)."""
        self._new(note_id, text, by)

    def said(self, note_id: int) -> list[str]:
        """Return what the poster replied in a draft's thread."""
        return [
            str(r['text'])
            for r in self.replies.get(note_id, [])
            if r['role'] == 'userbot'
        ]


def _approving(
    tmp_path: Path, chat: _Chat, board: _Board | None = None
) -> aggregator.LinkAggregator:
    """Return a poster with approval on, a real store and a fake board."""
    return aggregator.LinkAggregator(
        aggregator.AggregatorDeps(
            account=chat,  # type: ignore[arg-type]
            config=_config(timeout=0.01, approval=True),
            consts=CONSTS,
            store=Database(tmp_path / DB_NAME).store('aggregator'),
            targets=lambda: (CHANNEL,),
            on_posted=_noop_posted,
            field_keys=tuple(CONSTS.fields.values()),
            variety=Variety(),
            reviewer=board if board is not None else _Board(),
            board=REVIEW,
        )
    )


def _video(platform: str, msg_id: int, title: str = 'Sketch') -> object:
    """Return the source chat's JSON about one platform of one video."""
    names = CONSTS.fields
    body = {
        names['action']: CONSTS.action_value,
        names['platform']: platform,
        names['caption']: title,
        names['link']: f'https://{platform}.example/{msg_id}',
        names['duration']: '30',
    }
    return SimpleNamespace(
        id=msg_id, chat_id=SOURCE, text=json.dumps(body), reply_to=0
    )


async def _all_in(agg: aggregator.LinkAggregator) -> None:
    """Deliver every configured platform of one video."""
    for n, platform in enumerate(agg.deps.config.platforms, start=1):
        await agg.on_message(_video(platform, n))  # type: ignore[arg-type]


async def _poll(agg: aggregator.LinkAggregator) -> None:
    """One poll of the board, due now whatever the last one was."""
    agg.next_poll = 0.0
    await agg.poll(time.time())


def _board(agg: aggregator.LinkAggregator) -> _Board:
    """Return the fake board a test poster was built with."""
    board = agg.deps.reviewer
    assert isinstance(board, _Board)
    return board


def test_approval_words_ship_in_the_constants() -> None:
    """Without a yes word nothing could ever publish."""
    assert YES in CONSTS.approval.yes
    assert NO in CONSTS.approval.no
    assert '{text}' in CONSTS.approval.board


def test_review_ships_configured_for_the_board() -> None:
    """The constants name the thread, the approver and the MCP endpoint."""
    params = config.load_review_params(config.read_json(config.CONSTANTS_PATH))
    assert params.url.endswith('/mcp')
    assert params.thread > 0
    assert params.approver == APPROVER
    assert f'\u0434\u043b\u044f-{APPROVER}' in params.tags.split(',')


def test_a_finished_video_goes_to_the_board_not_the_channel(
    tmp_path: Path,
) -> None:
    """The draft note is the post itself; neither chat hears a word."""

    async def go() -> tuple[_Chat, aggregator.LinkAggregator]:
        chat = _Chat()
        agg = _approving(tmp_path, chat)
        await _all_in(agg)
        return chat, agg

    chat, agg = asyncio.run(go())

    assert chat.log == []
    assert not agg.posted
    [draft] = agg.drafts.values()
    note = _board(agg).notes[draft.draft_id]
    assert note['parent_id'] is None  # a root note: its replies are its own
    assert f'#{REVIEW.thread}' in str(note['text'])
    assert draft.text in str(note['text'])


def test_yes_publishes_exactly_the_draft_once(tmp_path: Path) -> None:
    """What goes out is what was shown; the next poll posts nothing more."""

    async def go() -> tuple[_Chat, aggregator.LinkAggregator, int, str]:
        chat = _Chat()
        agg = _approving(tmp_path, chat)
        await _all_in(agg)
        [draft] = agg.drafts.values()
        _board(agg).answer(draft.draft_id, f' {YES.title()}! ')
        await _poll(agg)
        await _poll(agg)
        return chat, agg, draft.draft_id, draft.text

    chat, agg, note_id, shown = asyncio.run(go())

    assert chat.sent == [CHANNEL]
    assert chat.to(CHANNEL) == [shown]
    assert [p.title for p in agg.posted] == ['Sketch']
    assert not agg.drafts
    [said] = _board(agg).said(note_id)
    assert 'Sketch' in said


def test_no_drops_the_video_for_good(tmp_path: Path) -> None:
    """No post, and the same video arriving again is not drafted again."""

    async def go() -> tuple[_Chat, aggregator.LinkAggregator]:
        chat = _Chat()
        agg = _approving(tmp_path, chat)
        await _all_in(agg)
        [draft] = agg.drafts.values()
        _board(agg).answer(draft.draft_id, f'{NO}: not now')
        await _poll(agg)
        await agg.on_message(_video('tiktok', 77))  # type: ignore[arg-type]
        await asyncio.sleep(0.05)
        return chat, agg

    chat, agg = asyncio.run(go())

    assert chat.sent == []
    assert not agg.drafts
    assert not agg.groups


@pytest.mark.parametrize(
    ('by', 'text'),
    [
        (('smm', False), YES),  # another role
        ((APPROVER, True), YES),  # a person, not the role's signature
        (HEAD, f'maybe {YES}'),  # yes is not the first word
    ],
)
def test_only_the_approver_roles_first_word_counts(
    tmp_path: Path, by: tuple[str, bool], text: str
) -> None:
    """A yes from anyone else, or a yes inside a sentence, is talk."""

    async def go() -> tuple[_Chat, aggregator.LinkAggregator]:
        chat = _Chat()
        agg = _approving(tmp_path, chat)
        await _all_in(agg)
        [draft] = agg.drafts.values()
        _board(agg).answer(draft.draft_id, text, by)
        await _poll(agg)
        return chat, agg

    chat, agg = asyncio.run(go())

    assert chat.sent == []
    assert len(agg.drafts) == 1


def test_a_yes_under_another_draft_does_not_publish_this_one(
    tmp_path: Path,
) -> None:
    """Each draft reads only its own thread."""

    async def go() -> tuple[_Chat, aggregator.LinkAggregator]:
        chat = _Chat()
        agg = _approving(tmp_path, chat)
        await agg.on_message(_video('tiktok', 1, 'First sketch'))  # type: ignore[arg-type]
        await agg.on_message(_video('tiktok', 2, 'Other thing'))  # type: ignore[arg-type]
        await asyncio.sleep(0.05)
        _, second = agg.drafts.values()
        _board(agg).answer(second.draft_id, YES)
        await _poll(agg)
        return chat, agg

    chat, agg = asyncio.run(go())

    assert [p.title for p in agg.posted] == ['Other thing']
    [left] = agg.drafts.values()
    assert left.group.title == 'First sketch'
    assert chat.sent == [CHANNEL]


def test_a_note_that_is_not_the_posters_is_redrafted_not_published(
    tmp_path: Path,
) -> None:
    """A yes under a note the poster did not sign publishes nothing."""

    async def go() -> tuple[_Chat, aggregator.LinkAggregator, int]:
        chat = _Chat()
        agg = _approving(tmp_path, chat)
        await _all_in(agg)
        [draft] = agg.drafts.values()
        board = _board(agg)
        board.notes[draft.draft_id]['role'] = 'smm'
        board.answer(draft.draft_id, YES)
        await _poll(agg)
        return chat, agg, draft.draft_id

    chat, agg, old_id = asyncio.run(go())

    assert chat.sent == []
    [new] = agg.drafts.values()
    assert new.draft_id != old_id


def test_a_note_the_server_normalised_still_publishes(tmp_path: Path) -> None:
    """The server trims and folds blank lines; the note is still the draft."""

    async def go() -> tuple[_Chat, aggregator.LinkAggregator]:
        chat = _Chat()
        agg = _approving(tmp_path, chat)
        await _all_in(agg)
        [draft] = agg.drafts.values()
        board = _board(agg)
        note = board.notes[draft.draft_id]
        note['text'] = str(note['text']).replace('\n\n', '\n').strip()
        board.answer(draft.draft_id, YES)
        await _poll(agg)
        return chat, agg

    chat, agg = asyncio.run(go())

    assert chat.sent == [CHANNEL]
    assert not agg.drafts


def test_a_video_is_redrafted_at_most_once_a_run(tmp_path: Path) -> None:
    """Notes never recognised as ours: one new note, then the poster waits."""

    async def go() -> tuple[aggregator.LinkAggregator, int]:
        agg = _approving(tmp_path, _Chat())
        await _all_in(agg)
        board = _board(agg)
        for _ in range(3):
            for note in board.notes.values():
                note['role'] = 'smm'  # a wrong review.poster, say
            await _poll(agg)
        return agg, len(board.notes)

    agg, notes = asyncio.run(go())

    first_and_redraft = 2
    assert notes == first_and_redraft
    assert len(agg.drafts) == 1


def test_an_answer_to_the_draft_reaches_its_own_thread(tmp_path: Path) -> None:
    """Contract: the approver replies to the draft as the board stores it.

    The draft is a root note, so the server keeps the reply under it
    (parent_id = the draft), and the poster finds it there.
    """

    async def go() -> tuple[_Chat, _Board, int]:
        chat = _Chat()
        agg = _approving(tmp_path, chat)
        await _all_in(agg)
        [draft] = agg.drafts.values()
        board = _board(agg)
        board.answer(draft.draft_id, YES)
        await _poll(agg)
        return chat, board, draft.draft_id

    chat, board, note_id = asyncio.run(go())

    [yes, *_] = board.replies[note_id]
    assert yes['parent_id'] == note_id
    assert chat.sent == [CHANNEL]


def test_a_board_that_does_not_answer_ends_the_poll(tmp_path: Path) -> None:
    """One unanswered read per tick, not one per waiting draft."""

    async def go() -> _Board:
        agg = _approving(tmp_path, _Chat())
        await agg.on_message(_video('tiktok', 1, 'First sketch'))  # type: ignore[arg-type]
        await agg.on_message(_video('tiktok', 2, 'Other thing'))  # type: ignore[arg-type]
        await asyncio.sleep(0.05)
        assert len(agg.drafts) > 1
        board = _board(agg)
        board.down = True
        board.reads = 0
        await _poll(agg)
        return board

    assert asyncio.run(go()).reads == 1


def test_a_network_before_the_yes_redrafts_the_post(tmp_path: Path) -> None:
    """A late network makes a new, whole draft; the old one is retired."""

    async def go() -> tuple[_Chat, aggregator.LinkAggregator, int]:
        chat = _Chat()
        agg = _approving(tmp_path, chat)
        await agg.on_message(_video('tiktok', 1))  # type: ignore[arg-type]
        await asyncio.sleep(0.05)  # the timeout drafts what arrived
        [old] = agg.drafts.values()
        await agg.on_message(_video('youtube', 2))  # type: ignore[arg-type]
        await asyncio.sleep(0.05)
        _board(agg).answer(old.draft_id, YES)
        await _poll(agg)
        return chat, agg, old.draft_id

    chat, agg, old_id = asyncio.run(go())

    [new] = agg.drafts.values()
    assert new.draft_id != old_id
    assert set(new.group.items) == {'tiktok', 'youtube'}
    assert chat.sent == []  # the stale yes published nothing
    assert _board(agg).said(old_id) == [CONSTS.approval.stale]


def test_a_draft_survives_a_restart(tmp_path: Path) -> None:
    """After a restart the yes still works, and backfill does not redraft."""
    board = _Board()

    async def first() -> int:
        agg = _approving(tmp_path, _Chat(), board)
        await _all_in(agg)
        [draft] = agg.drafts.values()
        return draft.draft_id

    async def second(draft_id: int) -> tuple[_Chat, aggregator.LinkAggregator]:
        chat = _Chat()
        agg = _approving(tmp_path, chat, board)
        agg.restore()
        await _all_in(agg)  # the backfill re-reading the same messages
        assert list(agg.drafts) == [draft_id]
        board.answer(draft_id, YES)
        await _poll(agg)
        return chat, agg

    draft_id = asyncio.run(first())
    chat, agg = asyncio.run(second(draft_id))

    assert chat.sent == [CHANNEL]
    assert not agg.drafts
    assert not list(agg.deps.store.rows_of('drafts'))


def test_no_board_keeps_the_video_waiting(tmp_path: Path) -> None:
    """Board down (or no token): no draft, no post; the group waits."""

    async def go() -> tuple[_Chat, aggregator.LinkAggregator]:
        chat = _Chat()
        board = _Board()
        board.down = True
        agg = _approving(tmp_path, chat, board)
        await _all_in(agg)
        await _poll(agg)
        return chat, agg

    chat, agg = asyncio.run(go())

    assert chat.log == []
    assert not agg.drafts
    assert [g.title for g in agg.groups] == ['Sketch']
    for group in agg.groups:
        group.task.cancel()  # type: ignore[union-attr]


def test_without_approval_the_post_goes_straight_out(tmp_path: Path) -> None:
    """Approval off keeps the old behaviour: no draft, the channel at once."""

    async def go() -> tuple[_Chat, aggregator.LinkAggregator]:
        chat = _Chat()
        agg = _approving(tmp_path, chat)
        agg.deps = dataclasses.replace(
            agg.deps, config=_config(timeout=0.01, approval=False)
        )
        await _all_in(agg)
        return chat, agg

    chat, agg = asyncio.run(go())

    assert chat.sent == [CHANNEL]
    assert chat.to(SOURCE) == []
    assert not _board(agg).notes


@pytest.mark.parametrize('backup', ['nas', 'drive'])
def test_a_yes_leaves_no_draft_behind_if_the_send_is_killed(
    tmp_path: Path, backup: str
) -> None:
    """A kill mid-send leaves no draft the old yes publishes again.

    The draft is off disk before the send, so the watchdog's ``os._exit``
    between the send and the save cannot post the video twice -- also with
    a Drive backup, whose connection holds commits until the next tick.
    """
    board = _Board()

    class _Killed(_Chat):
        async def send(self, target: int, text: object) -> int:
            if target == CHANNEL:
                raise SystemExit  # os._exit: nothing after this runs
            return await super().send(target, text)

    async def first() -> int:
        chat = _Killed()
        agg = _approving(tmp_path, chat, board)
        store = agg.deps.store
        store.conn.set_coalesce(on=backup == 'drive')
        await _all_in(agg)
        store.flush()  # the periodic tick: the draft is on disk
        [draft] = agg.drafts.values()
        board.answer(draft.draft_id, YES)
        with pytest.raises(SystemExit):
            await _poll(agg)
        store.conn.close()  # the kill: whatever is still held back is lost
        return draft.draft_id

    async def second() -> tuple[_Chat, aggregator.LinkAggregator]:
        chat = _Chat()
        agg = _approving(tmp_path, chat, board)
        agg.restore()
        await _poll(agg)
        return chat, agg

    asyncio.run(first())
    chat, agg = asyncio.run(second())

    assert not agg.drafts
    assert chat.sent == []


# --- the one-off import of PR #110's drafts.json ----------------------------


def _legacy_record(draft: object) -> dict[str, object]:
    """Return a draft as PR #110 wrote it into drafts.json (spans an array)."""
    row = dict(
        zip(poststate.DRAFT_COLUMNS, poststate.draft_row(draft), strict=True)  # type: ignore[arg-type]
    )
    row['spans'] = json.loads(str(row['spans']))
    return row


def _legacy_draft(tmp_path: Path) -> object:
    """Make one real draft (with spans) in a scratch profile; return it."""

    async def go() -> object:
        board = _Board()
        board.next_id = 900  # a chat message id of #110, not a board note
        agg = _approving(tmp_path / 'scratch', _Chat(), board)
        await _all_in(agg)
        [draft] = agg.drafts.values()
        return draft

    (tmp_path / 'scratch').mkdir()
    return asyncio.run(go())


def _importing(tmp_path: Path, chat: _Chat) -> aggregator.LinkAggregator:
    """Return an approving poster that knows where drafts.json lies."""
    agg = _approving(tmp_path, chat)
    agg.deps = dataclasses.replace(
        agg.deps, legacy_drafts=tmp_path / aggregator.LEGACY_DRAFTS_FILE
    )
    return agg


def test_old_drafts_json_moves_into_the_table_once(tmp_path: Path) -> None:
    """The draft lands in the table, the file is set aside, a yes posts it."""
    draft = _legacy_draft(tmp_path)
    legacy = tmp_path / aggregator.LEGACY_DRAFTS_FILE
    legacy.write_text(json.dumps([_legacy_record(draft)]), encoding='utf-8')

    async def go() -> tuple[_Chat, aggregator.LinkAggregator]:
        chat = _Chat()
        agg = _importing(tmp_path, chat)
        agg.restore()
        [row] = agg.deps.store.rows_of('drafts')
        got = poststate.draft_from_row(row)
        assert (got.text, got.spans, got.thumb) == (
            draft.text,  # type: ignore[attr-defined]
            draft.spans,  # type: ignore[attr-defined]
            draft.thumb,  # type: ignore[attr-defined]
        )  # the post kept exactly as shown, emoji spans included
        assert got.group.msg_ids == draft.group.msg_ids  # type: ignore[attr-defined]
        await _all_in(agg)  # backfill re-reading the same messages
        assert list(agg.drafts) == [draft.draft_id]  # type: ignore[attr-defined]
        await _poll(agg)  # a chat-era id is no note: drafted on the board
        [moved] = agg.drafts
        assert moved != draft.draft_id  # type: ignore[attr-defined]
        _board(agg).answer(moved, YES)
        await _poll(agg)
        return chat, agg

    chat, _ = asyncio.run(go())

    assert not legacy.exists()
    assert (tmp_path / 'drafts.json.imported').exists()
    assert chat.sent == [CHANNEL]
    assert chat.to(CHANNEL) == [draft.text]  # type: ignore[attr-defined]


def test_a_second_import_of_the_same_file_doubles_nothing(
    tmp_path: Path,
) -> None:
    """A kill after the save but before the rename: the file is read again."""
    draft = _legacy_draft(tmp_path)
    legacy = tmp_path / aggregator.LEGACY_DRAFTS_FILE
    body = json.dumps([_legacy_record(draft)])
    legacy.write_text(body, encoding='utf-8')
    _importing(tmp_path, _Chat()).restore()
    legacy.write_text(body, encoding='utf-8')  # as if never renamed

    agg = _importing(tmp_path, _Chat())
    agg.restore()

    assert list(agg.drafts) == [draft.draft_id]  # type: ignore[attr-defined]
    assert len(agg.deps.store.rows_of('drafts')) == 1
    assert not legacy.exists()


def test_a_draft_already_posted_is_not_imported(tmp_path: Path) -> None:
    """Posted before the switch (#110 saved posted, then died): skip it."""
    draft = _legacy_draft(tmp_path)
    legacy = tmp_path / aggregator.LEGACY_DRAFTS_FILE
    legacy.write_text(json.dumps([_legacy_record(draft)]), encoding='utf-8')
    agg = _importing(tmp_path, _Chat())
    agg.posted = [
        Posted('Sketch', time.time(), {}, sorted(draft.group.msg_ids))  # type: ignore[attr-defined]
    ]
    agg._save()

    agg = _importing(tmp_path, _Chat())
    agg.restore()

    assert not agg.drafts
    assert not legacy.exists()


@pytest.mark.parametrize('body', ['[]', None])
def test_no_or_empty_drafts_json_changes_nothing(
    tmp_path: Path, body: str | None
) -> None:
    """Nothing to carry: no rows, and the file (if any) stays where it is."""
    legacy = tmp_path / aggregator.LEGACY_DRAFTS_FILE
    if body is not None:
        legacy.write_text(body, encoding='utf-8')

    agg = _importing(tmp_path, _Chat())
    agg.restore()

    assert not agg.drafts
    assert not list(agg.deps.store.rows_of('drafts'))
    assert legacy.exists() is (body is not None)
