# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The pictures of @draft_tg for the site, a few at a time (site task 729)."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from dataclasses import dataclass
from dataclasses import field
from types import SimpleNamespace
from typing import TYPE_CHECKING
from typing import Any

from PIL import Image

from minion_core.adapters import feed as feeds
from minion_core.adapters import files
from minion_core.adapters import userchat
from minion_core.adapters.userchat import Gate
from minion_core.adapters.userchat import Pace
from minions.userbot.core import draftfiles
from minions.userbot.core import tgdrafts
from minions.userbot.glue.draftfiles import DraftFiles
from minions.userbot.glue.draftfiles import FileDeps
from minions.userbot.glue.drafts import DraftDeps
from minions.userbot.glue.drafts import DraftReader

if TYPE_CHECKING:
    from pathlib import Path

NOW = 1_764_230_400.0  # 2025-11-27T08:00:00Z
TICK = 120.0
SIDE = 1280
PHOTO = 20
FILE = 21
VIDEO = 22
VOICE = 23


def _msg(mid: int, kind: str = 'photo', **over: object) -> userchat.Msg:
    fields: dict[str, object] = {
        'id': mid,
        'media': True,
        'kind': kind,
        **over,
    }
    return userchat.Msg(**fields)  # type: ignore[arg-type]


def _picture(width: int = 64, height: int = 48, fmt: str = 'PNG') -> bytes:
    """Return a real image of the given size, as Telegram would hand it."""
    out = io.BytesIO()
    Image.new('RGB', (width, height), (200, 30, 40)).save(out, fmt)
    return out.getvalue()


def _feed(*ids: int, batch: int = 0) -> str:
    """Return the site's feed as it confirms the files of ``ids``.

    ``batch`` is how many files the site says one body may carry; 0 is a
    site that does not say (older than the batch).
    """
    feed: dict[str, object] = {
        'version': 2,
        'draft_files': list(ids),
        'posts': [],
    }
    if batch:
        feed['draft_files_batch'] = batch
    return json.dumps(feed)


@dataclass
class _World:
    """A fake Telegram, site feed and state dir around one sender."""

    root: Path
    media: dict[int, bytes | None] = field(default_factory=dict)
    feed: str | None = None  # None: the site cannot be read
    asked: list[tuple[int, bool]] = field(default_factory=list)

    async def media_bytes(
        self, chat: str, msg_id: int, *, preview: bool = False
    ) -> bytes | None:
        assert chat == 'draft_tg'
        self.asked.append((msg_id, preview))
        return self.media.get(msg_id)

    async def read_feed(self) -> str:
        if self.feed is None:
            msg = 'https://site.example/post-approvals.json: Timeout'
            raise feeds.FeedUnreachableError(msg)
        return self.feed

    def sender(self, messages: list[userchat.Msg]) -> DraftFiles:
        """Return a sender as a fresh start of the bot would build it."""
        deps = FileDeps(
            account=SimpleNamespace(media_bytes=self.media_bytes),  # type: ignore[arg-type]
            feed=self.read_feed,
            outbox=self.root / 'outbox',
            ledger=self.root / draftfiles.LEDGER_FILE,
        )
        got = DraftFiles(deps)
        got.see(messages)
        return got

    def outbox(self) -> dict[str, object]:
        path = self.root / 'outbox' / draftfiles.OUTBOX_FILE
        return json.loads(path.read_text())  # type: ignore[no-any-return]

    def ledger(self) -> dict[str, object]:
        path = self.root / draftfiles.LEDGER_FILE
        return json.loads(path.read_text())  # type: ignore[no-any-return]


def test_source_says_which_messages_have_a_picture() -> None:
    """A photo and an image file in full, a video by its frame; no voice."""
    assert draftfiles.source(_msg(PHOTO)) == draftfiles.FULL
    image = _msg(FILE, 'document', mime='image/png', size=5_000_000)
    assert draftfiles.source(image) == draftfiles.FULL
    assert draftfiles.source(_msg(VIDEO, 'video')) == draftfiles.PREVIEW
    assert draftfiles.source(_msg(VIDEO, 'round')) == draftfiles.PREVIEW
    assert draftfiles.source(_msg(VOICE, 'voice', mime='audio/ogg')) == ''
    assert draftfiles.source(_msg(24, 'document', mime='text/plain')) == ''
    assert draftfiles.source(_msg(25, 'sticker')) == ''
    assert draftfiles.source(userchat.Msg(id=26, text='words')) == ''


def test_an_image_file_too_large_to_fetch_has_no_picture() -> None:
    """The source is downloaded whole to be shrunk, so it has a ceiling."""
    huge = draftfiles.SOURCE_MAX_BYTES + 1
    big = _msg(FILE, 'document', mime='image/tiff', size=huge)
    assert draftfiles.source(big) == ''


def test_name_is_the_senders_stem_as_jpg() -> None:
    """The file keeps its name; a photo is named by kind and message id."""
    scan = _msg(FILE, 'document', mime='image/png', file_name='scan 1.PNG')
    assert draftfiles.name(scan) == 'scan 1.jpg'
    assert draftfiles.name(_msg(PHOTO)) == 'photo-20.jpg'
    assert draftfiles.name(_msg(VIDEO, 'video')) == 'video-22.jpg'
    nested = _msg(FILE, 'document', file_name='..\\up/../x.png')
    assert draftfiles.name(nested) == 'x.jpg'
    long = _msg(FILE, 'document', file_name='n' * 300 + '.png')
    assert len(draftfiles.name(long)) == draftfiles.NAME_CHARS + len('.jpg')


def test_body_is_the_sites_inbox_format() -> None:
    """One file per message: {v, msg_id, mime, name, content_base64}."""
    got = draftfiles.body(_msg(PHOTO), b'\xff\xd8jpeg')
    assert got == {
        'v': 1,
        'msg_id': PHOTO,
        'mime': 'image/jpeg',
        'name': 'photo-20.jpg',
        'content_base64': base64.b64encode(b'\xff\xd8jpeg').decode(),
    }


def test_receipt_tells_unknown_from_none() -> None:
    """Only a feed with the key says what the site has."""
    assert draftfiles.receipt(_feed(PHOTO, VIDEO)) == {PHOTO, VIDEO}
    assert draftfiles.receipt(_feed()) == frozenset()
    assert draftfiles.receipt('{"version": 2, "posts": []}') is None
    assert draftfiles.receipt('<html>502</html>') is None
    assert draftfiles.receipt('[20]') is None
    assert draftfiles.receipt('{"draft_files": "20"}') is None
    odd = '{"draft_files": [20, "21", -3, true, 2.5]}'
    assert draftfiles.receipt(odd) == {PHOTO}


def test_ledger_survives_a_round_trip_and_a_broken_file() -> None:
    """What is dumped loads back; junk loads as an empty ledger."""
    ledger = draftfiles.Ledger(
        current={PHOTO},
        since=NOW,
        done={3, 5},
        skipped={7: draftfiles.NOT_AN_IMAGE},
        offered={9: NOW - 5},
    )
    again = draftfiles.Ledger.load(json.loads(json.dumps(ledger.dump())))
    assert again == ledger
    assert draftfiles.Ledger.load(None) == draftfiles.Ledger()
    assert draftfiles.Ledger.load([1, 2]) == draftfiles.Ledger()
    junk = {'current': 'x', 'done': 'all', 'skipped': {'a': 1, '4': 2}}
    assert draftfiles.Ledger.load(junk) == draftfiles.Ledger()


def test_ledger_remembers_only_the_newest_confirmed_ids() -> None:
    """The list of confirmed ids does not grow without end."""
    ledger = draftfiles.Ledger()
    ledger.confirm(frozenset(range(1, draftfiles.DONE_KEPT + 11)))
    assert len(ledger.done) == draftfiles.DONE_KEPT
    assert min(ledger.done) == 11  # noqa: PLR2004 -- the ten oldest left


def test_ledger_reads_the_one_picture_of_an_older_file() -> None:
    """A ledger written before the batch held one id, not a list."""
    old = {'v': 1, 'current': PHOTO, 'since': NOW, 'done': [3]}
    got = draftfiles.Ledger.load(old)
    assert (got.current, got.since, got.done) == ({PHOTO}, NOW, {3})
    assert draftfiles.Ledger.load({'current': 0}).current == set()
    assert draftfiles.Ledger.load({'current': [FILE, PHOTO]}).dump()[
        'current'
    ] == [PHOTO, FILE]


def test_settle_keeps_the_outbox_until_the_whole_batch_is_confirmed() -> None:
    """A batch frees the outbox only when the site has every picture."""
    ledger = draftfiles.Ledger(current={PHOTO, FILE, VIDEO}, since=NOW)
    draftfiles.settle(ledger, frozenset({FILE}), NOW + TICK)
    assert (ledger.current, ledger.done) == ({PHOTO, VIDEO}, {FILE})
    draftfiles.settle(ledger, frozenset({PHOTO, VIDEO}), NOW + 2 * TICK)
    assert (ledger.current, ledger.offered) == (set(), {})


def test_settle_rests_only_the_pictures_the_site_did_not_confirm() -> None:
    """After HOLD_SEC the unconfirmed part of a batch steps aside."""
    ledger = draftfiles.Ledger(current={PHOTO, FILE}, since=NOW)
    late = NOW + draftfiles.HOLD_SEC
    draftfiles.settle(ledger, frozenset({PHOTO}), late)
    assert (ledger.current, ledger.done) == (set(), {PHOTO})
    assert ledger.offered == {FILE: late}


def test_batch_size_is_one_unless_the_site_says_more() -> None:
    """Unknown is one file per body; the site's number is capped."""
    assert draftfiles.batch_size(_feed()) == 1
    assert draftfiles.batch_size('<html>502</html>') == 1
    assert draftfiles.batch_size('[4]') == 1
    assert draftfiles.batch_size('{"draft_files_batch": "4"}') == 1
    assert draftfiles.batch_size('{"draft_files_batch": true}') == 1
    assert draftfiles.batch_size('{"draft_files_batch": 0}') == 1
    assert draftfiles.batch_size(_feed(batch=4)) == 4  # noqa: PLR2004
    assert draftfiles.batch_size(_feed(batch=99)) == draftfiles.BATCH_MAX


def test_js_length_counts_as_the_site_counts() -> None:
    """Compact JSON, a letter outside the basic plane as two characters."""
    assert draftfiles.js_length({'a': 1, 'b': [1, 2]}) == len(
        '{"a":1,"b":[1,2]}'
    )
    assert draftfiles.js_length('\U0001f600') == 4  # noqa: PLR2004


def test_settle_frees_the_outbox_only_on_the_sites_word() -> None:
    """Confirmed: free at once. Unknown: nothing moves, however late."""
    ledger = draftfiles.Ledger(current={PHOTO}, since=NOW)
    draftfiles.settle(ledger, None, NOW + 10 * draftfiles.HOLD_SEC)
    assert (ledger.current, ledger.done) == ({PHOTO}, set())
    draftfiles.settle(ledger, frozenset(), NOW + TICK)
    assert ledger.current == {PHOTO}
    draftfiles.settle(ledger, frozenset({PHOTO}), NOW + 2 * TICK)
    assert (ledger.current, ledger.done) == (set(), {PHOTO})
    assert ledger.offered == {}


def test_settle_lets_the_others_pass_a_picture_the_site_keeps_refusing() -> (
    None
):
    """After HOLD_SEC without a receipt the picture rests, not vanishes."""
    ledger = draftfiles.Ledger(current={PHOTO}, since=NOW)
    late = NOW + draftfiles.HOLD_SEC
    draftfiles.settle(ledger, frozenset(), late)
    assert (ledger.current, ledger.offered) == (set(), {PHOTO: late})
    rows = [_msg(PHOTO), _msg(FILE, 'document', mime='image/png')]
    nxt = draftfiles.next_up(rows, ledger, late)
    assert nxt is not None
    assert nxt.id == FILE
    ledger.done.add(FILE)
    assert draftfiles.next_up(rows, ledger, late + TICK) is None
    back = draftfiles.next_up(rows, ledger, late + draftfiles.REST_SEC)
    assert back is not None
    assert back.id == PHOTO


def test_next_up_is_the_oldest_unsent_picture() -> None:
    """Confirmed, skipped and picture-less messages are passed over."""
    rows = [
        _msg(30),
        _msg(VOICE, 'voice'),
        _msg(VIDEO, 'video'),
        _msg(FILE, 'document', mime='image/png'),
        _msg(PHOTO),
    ]
    ledger = draftfiles.Ledger(done={PHOTO}, skipped={FILE: 'too_big'})
    nxt = draftfiles.next_up(rows, ledger, NOW)
    assert nxt is not None
    assert nxt.id == VIDEO
    assert draftfiles.next_up([], ledger, NOW) is None


def test_forget_drops_marks_of_messages_out_of_the_window() -> None:
    """An empty read forgets nothing: unreadable is not empty."""
    ledger = draftfiles.Ledger(skipped={3: 'too_big'}, offered={4: NOW})
    draftfiles.forget(ledger, [])
    assert (ledger.skipped, ledger.offered) == ({3: 'too_big'}, {4: NOW})
    draftfiles.forget(ledger, [_msg(4), _msg(5)])
    assert (ledger.skipped, ledger.offered) == ({}, {4: NOW})


def test_shrink_jpeg_fits_the_side_and_the_byte_target() -> None:
    """A large picture leaves as a JPEG at most 1280 px a side."""
    noise = Image.effect_noise((3000, 2000), 90).convert('RGB')
    out = io.BytesIO()
    noise.save(out, 'PNG')
    got = files.shrink_jpeg(out.getvalue(), SIDE, draftfiles.TARGET_BYTES)
    assert got is not None
    assert got[:2] == b'\xff\xd8'
    assert len(got) <= draftfiles.TARGET_BYTES
    with Image.open(io.BytesIO(got)) as img:
        assert img.size == (SIDE, 853)
        assert img.format == 'JPEG'


def test_shrink_jpeg_never_enlarges_and_drops_exif() -> None:
    """A small picture keeps its size; no camera or place data leaves."""
    src = Image.new('RGB', (64, 48), 'red')
    exif = Image.Exif()
    exif[0x010F] = 'CameraMaker'
    out = io.BytesIO()
    src.save(out, 'JPEG', exif=exif)
    assert b'CameraMaker' in out.getvalue()
    got = files.shrink_jpeg(out.getvalue(), SIDE, draftfiles.TARGET_BYTES)
    assert got is not None
    assert b'CameraMaker' not in got
    with Image.open(io.BytesIO(got)) as img:
        assert img.size == (64, 48)
        assert not img.getexif()


def test_shrink_jpeg_lays_transparency_on_white() -> None:
    """A transparent PNG does not turn black as a JPEG."""
    out = io.BytesIO()
    Image.new('RGBA', (8, 8), (0, 0, 0, 0)).save(out, 'PNG')
    got = files.shrink_jpeg(out.getvalue(), SIDE, draftfiles.TARGET_BYTES)
    assert got is not None
    with Image.open(io.BytesIO(got)) as img:
        assert min(img.getpixel((4, 4))) > 250  # type: ignore[arg-type]  # noqa: PLR2004


def test_shrink_jpeg_refuses_what_is_not_an_image() -> None:
    """Untrusted bytes: garbage and a cut-off file are None, not a crash."""
    assert files.shrink_jpeg(b'', SIDE, 1) is None
    assert files.shrink_jpeg(b'OggS\x00voice', SIDE, 1) is None
    assert files.shrink_jpeg(_picture()[:40], SIDE, 1) is None


def test_shrink_jpeg_returns_its_smallest_try_above_the_target() -> None:
    """The caller decides what to do with a picture that stays too big."""
    got = files.shrink_jpeg(_picture(), SIDE, 1)
    assert got is not None
    assert len(got) > 1


def test_step_offers_the_oldest_picture_in_the_sites_format(
    tmp_path: Path,
) -> None:
    """The outbox gets one file: the oldest unsent picture, as a JPEG."""
    world = _World(tmp_path, {PHOTO: _picture(), FILE: _picture()}, _feed())
    rows = [_msg(FILE, 'document', mime='image/png'), _msg(PHOTO)]
    assert asyncio.run(world.sender(rows).step(NOW)) == [PHOTO]
    body = world.outbox()
    assert set(body) == {'v', 'msg_id', 'mime', 'name', 'content_base64'}
    assert (body['v'], body['msg_id'], body['mime']) == (
        1,
        PHOTO,
        'image/jpeg',
    )
    assert body['name'] == 'photo-20.jpg'
    raw = base64.b64decode(str(body['content_base64']), validate=True)
    with Image.open(io.BytesIO(raw)) as img:
        assert (img.format, img.size) == ('JPEG', (64, 48))
    assert world.asked == [(PHOTO, False)]
    assert world.ledger()['current'] == [PHOTO]


def test_step_sends_several_pictures_one_at_a_time(tmp_path: Path) -> None:
    """The next picture waits for the site's receipt of the one before."""
    media = {PHOTO: _picture(), FILE: _picture(), VIDEO: _picture()}
    world = _World(tmp_path, media, _feed())
    rows = [
        _msg(VIDEO, 'video'),
        _msg(FILE, 'document', mime='image/png', file_name='plan.png'),
        _msg(PHOTO),
    ]
    sender = world.sender(rows)
    assert asyncio.run(sender.step(NOW)) == [PHOTO]
    # No receipt yet: the first picture keeps the outbox.
    assert asyncio.run(sender.step(NOW + TICK)) == []
    assert world.outbox()['msg_id'] == PHOTO
    world.feed = _feed(PHOTO)
    assert asyncio.run(sender.step(NOW + 2 * TICK)) == [FILE]
    assert world.outbox()['name'] == 'plan.jpg'
    world.feed = _feed(PHOTO, FILE)
    assert asyncio.run(sender.step(NOW + 3 * TICK)) == [VIDEO]
    world.feed = _feed(PHOTO, FILE, VIDEO)
    assert asyncio.run(sender.step(NOW + 4 * TICK)) == []
    assert world.asked == [(PHOTO, False), (FILE, False), (VIDEO, True)]
    assert world.ledger()['done'] == [PHOTO, FILE, VIDEO]
    assert world.ledger()['current'] == []


def test_step_sends_several_pictures_in_one_body_when_the_site_takes_them(
    tmp_path: Path,
) -> None:
    """A site that takes batches gets every waiting picture in one body."""
    media = {PHOTO: _picture(), FILE: _picture(), VIDEO: _picture()}
    world = _World(tmp_path, media, _feed(batch=8))
    rows = [
        _msg(VIDEO, 'video'),
        _msg(FILE, 'document', mime='image/png', file_name='plan.png'),
        _msg(PHOTO),
    ]
    sender = world.sender(rows)
    assert asyncio.run(sender.step(NOW)) == [PHOTO, FILE, VIDEO]
    body = world.outbox()
    assert set(body) == {'v', 'files'}
    sent: Any = body['files']
    assert [one['msg_id'] for one in sent] == [PHOTO, FILE, VIDEO]
    assert [one['name'] for one in sent] == [
        'photo-20.jpg',
        'plan.jpg',
        'video-22.jpg',
    ]
    for one in sent:
        assert set(one) == {'msg_id', 'mime', 'name', 'content_base64'}
        raw = base64.b64decode(str(one['content_base64']), validate=True)
        with Image.open(io.BytesIO(raw)) as img:
            assert img.format == 'JPEG'
    assert world.ledger()['current'] == [PHOTO, FILE, VIDEO]
    # No receipt yet: the batch keeps the outbox and nothing is read again.
    assert asyncio.run(sender.step(NOW + TICK)) == []
    world.feed = _feed(PHOTO, FILE, VIDEO, batch=8)
    assert asyncio.run(sender.step(NOW + 2 * TICK)) == []
    assert world.asked == [(PHOTO, False), (FILE, False), (VIDEO, True)]
    assert world.ledger()['done'] == [PHOTO, FILE, VIDEO]
    assert world.ledger()['current'] == []


def test_step_puts_no_more_pictures_into_a_body_than_the_site_takes(
    tmp_path: Path,
) -> None:
    """The site's number is the most one body carries."""
    media = {PHOTO: _picture(), FILE: _picture(), VIDEO: _picture()}
    world = _World(tmp_path, media, _feed(batch=2))
    rows = [_msg(PHOTO), _msg(FILE), _msg(VIDEO)]
    sender = world.sender(rows)
    assert asyncio.run(sender.step(NOW)) == [PHOTO, FILE]
    world.feed = _feed(PHOTO, FILE, batch=2)
    assert asyncio.run(sender.step(NOW + TICK)) == [VIDEO]
    sent: Any = world.outbox()['files']
    assert [one['msg_id'] for one in sent] == [VIDEO]


def test_a_batch_stays_within_the_body_limit_of_the_kind(
    tmp_path: Path, monkeypatch: object
) -> None:
    """A picture that does not fit waits for the next body, kept in hand."""
    big = b'\xff\xd8' + b'0' * 200_000  # ~267 000 characters in base64
    monkeypatch.setattr(files, 'shrink_jpeg', lambda *_: big)  # type: ignore[attr-defined]
    media = {PHOTO: _picture(), FILE: _picture(), VIDEO: _picture()}
    world = _World(tmp_path, media, _feed(batch=8))
    rows = [_msg(PHOTO), _msg(FILE), _msg(VIDEO)]
    sender = world.sender(rows)
    assert asyncio.run(sender.step(NOW)) == [PHOTO, FILE]
    assert draftfiles.js_length(world.outbox()) <= draftfiles.BODY_LIMIT
    assert world.asked == [(PHOTO, False), (FILE, False), (VIDEO, False)]
    world.feed = _feed(PHOTO, FILE, batch=8)
    assert asyncio.run(sender.step(NOW + TICK)) == [VIDEO]
    # The third picture was shrunk in the first pass: not downloaded again.
    assert world.asked == [(PHOTO, False), (FILE, False), (VIDEO, False)]


def test_a_batch_goes_on_past_a_skipped_picture_and_stops_at_a_failed_one(
    tmp_path: Path,
) -> None:
    """No image: passed over for good. No download: the rest wait a pass."""
    media = {PHOTO: b'not an image', FILE: _picture(), 30: _picture()}
    world = _World(tmp_path, media, _feed(batch=8))
    rows = [_msg(PHOTO), _msg(FILE), _msg(VIDEO), _msg(30)]
    sender = world.sender(rows)
    assert asyncio.run(sender.step(NOW)) == [FILE]
    assert world.ledger()['skipped'] == {str(PHOTO): draftfiles.NOT_AN_IMAGE}
    assert world.ledger()['offered'] == {str(VIDEO): NOW}
    world.feed = _feed(FILE, batch=8)
    assert asyncio.run(sender.step(NOW + TICK)) == [30]


def test_a_site_that_stops_saying_batch_gets_one_picture_again(
    tmp_path: Path,
) -> None:
    """The format follows the feed of the pass, not what was sent before."""
    media = {PHOTO: _picture(), FILE: _picture()}
    world = _World(tmp_path, media, _feed())
    rows = [_msg(PHOTO), _msg(FILE)]
    sender = world.sender(rows)
    assert asyncio.run(sender.step(NOW)) == [PHOTO]
    assert 'files' not in world.outbox()
    assert world.outbox()['msg_id'] == PHOTO


def test_step_holds_while_the_site_cannot_be_read(tmp_path: Path) -> None:
    """An unreadable feed, or one without the key, moves nothing."""
    world = _World(tmp_path, {PHOTO: _picture(), FILE: _picture()}, None)
    rows = [_msg(FILE, 'document', mime='image/png'), _msg(PHOTO)]
    sender = world.sender(rows)
    assert asyncio.run(sender.step(NOW)) == [PHOTO]
    much_later = NOW + 50 * draftfiles.HOLD_SEC
    assert asyncio.run(sender.step(much_later)) == []
    world.feed = '{"version": 2, "posts": []}'  # a site before this change
    assert asyncio.run(sender.step(much_later + TICK)) == []
    assert world.outbox()['msg_id'] == PHOTO
    assert world.asked == [(PHOTO, False)]


def test_a_restart_sends_nothing_twice(tmp_path: Path) -> None:
    """The ledger file carries what was offered and confirmed."""
    world = _World(tmp_path, {PHOTO: _picture(), FILE: _picture()}, _feed())
    rows = [_msg(FILE, 'document', mime='image/png'), _msg(PHOTO)]
    assert asyncio.run(world.sender(rows).step(NOW)) == [PHOTO]
    # Restarted while the first picture waits for its receipt.
    assert asyncio.run(world.sender(rows).step(NOW + TICK)) == []
    world.feed = _feed(PHOTO)
    assert asyncio.run(world.sender(rows).step(NOW + 2 * TICK)) == [FILE]
    world.feed = _feed(PHOTO, FILE)
    assert asyncio.run(world.sender(rows).step(NOW + 3 * TICK)) == []
    # The site forgot its list (history trimmed): the ledger still knows.
    world.feed = _feed()
    assert asyncio.run(world.sender(rows).step(NOW + 4 * TICK)) == []
    assert world.asked == [(PHOTO, False), (FILE, False)]


def test_a_lost_ledger_is_refilled_by_the_sites_receipt(
    tmp_path: Path,
) -> None:
    """Without the file the site's list says what not to send again."""
    world = _World(tmp_path, {PHOTO: _picture(), FILE: _picture()})
    world.feed = _feed(PHOTO)
    (tmp_path / draftfiles.LEDGER_FILE).write_text('{broken')
    rows = [_msg(FILE, 'document', mime='image/png'), _msg(PHOTO)]
    assert asyncio.run(world.sender(rows).step(NOW)) == [FILE]
    assert world.asked == [(FILE, False)]


def test_a_failed_download_rests_and_comes_round_again(
    tmp_path: Path,
) -> None:
    """Telegram did not answer: no skip, the others go first."""
    world = _World(tmp_path, {PHOTO: None, FILE: _picture()}, _feed())
    rows = [_msg(FILE, 'document', mime='image/png'), _msg(PHOTO)]
    sender = world.sender(rows)
    assert asyncio.run(sender.step(NOW)) == []
    assert asyncio.run(sender.step(NOW + TICK)) == [FILE]
    world.feed = _feed(FILE)
    assert asyncio.run(sender.step(NOW + 2 * TICK)) == []  # 20 still rests
    world.media[PHOTO] = _picture()
    later = NOW + draftfiles.REST_SEC
    assert asyncio.run(sender.step(later)) == [PHOTO]
    assert world.ledger()['skipped'] == {}


def test_bytes_that_are_no_image_are_skipped_for_good(tmp_path: Path) -> None:
    """A file that only claims to be an image never blocks the queue."""
    world = _World(tmp_path, {FILE: b'not an image', PHOTO: _picture()})
    world.feed = _feed()
    rows = [_msg(PHOTO + 5), _msg(FILE, 'document', mime='image/png')]
    world.media[PHOTO + 5] = _picture()
    sender = world.sender(rows)
    assert asyncio.run(sender.step(NOW)) == [PHOTO + 5]
    assert world.ledger()['skipped'] == {str(FILE): draftfiles.NOT_AN_IMAGE}
    world.feed = _feed(PHOTO + 5)
    assert asyncio.run(sender.step(NOW + 10 * draftfiles.REST_SEC)) == []
    assert world.asked == [(FILE, False), (PHOTO + 5, False)]


def test_a_picture_that_stays_too_big_is_not_written(
    tmp_path: Path, monkeypatch: object
) -> None:
    """Past MAX_BYTES the body would not fit the kind's limit."""
    huge = b'\xff\xd8' + b'0' * draftfiles.MAX_BYTES
    monkeypatch.setattr(files, 'shrink_jpeg', lambda *_: huge)  # type: ignore[attr-defined]
    world = _World(tmp_path, {PHOTO: _picture()}, _feed())
    assert asyncio.run(world.sender([_msg(PHOTO)]).step(NOW)) == []
    assert world.ledger()['skipped'] == {str(PHOTO): draftfiles.TOO_BIG}
    assert not (tmp_path / 'outbox' / draftfiles.OUTBOX_FILE).exists()


def test_the_body_fits_the_limit_of_the_kind() -> None:
    """The largest picture sent, in base64, stays under 600 000 chars."""
    body = draftfiles.body(_msg(PHOTO), b'0' * draftfiles.MAX_BYTES)
    size = len(json.dumps(body, ensure_ascii=False))
    assert size < 600_000  # noqa: PLR2004 -- the site's and the relay's limit


def test_nothing_is_written_before_the_channel_was_read(
    tmp_path: Path,
) -> None:
    """A fresh start has no messages yet: no download, no files."""
    world = _World(tmp_path, {PHOTO: _picture()}, _feed())
    assert asyncio.run(world.sender([]).step(NOW)) == []
    assert world.asked == []
    assert not (tmp_path / draftfiles.LEDGER_FILE).exists()


def test_the_draft_reader_shows_every_read_to_the_sender(
    tmp_path: Path,
) -> None:
    """One history read serves both files; an empty read shows nothing."""
    rows = [_msg(PHOTO, text='look')]
    seen: list[list[userchat.Msg]] = []

    async def history(_: str, piece: userchat.Slice) -> list[userchat.Msg]:
        assert piece.limit == tgdrafts.MESSAGES
        return rows

    deps = DraftDeps(
        account=SimpleNamespace(history=history),  # type: ignore[arg-type]
        outbox=tmp_path / 'outbox',
        on_read=lambda got: seen.append(list(got)),
    )
    reader = DraftReader(deps)
    asyncio.run(reader.read(NOW))
    assert seen == [rows]
    rows.clear()
    asyncio.run(reader.read(NOW + 600))
    assert len(seen) == 1


async def _answer(value: object) -> object:
    return value


def _account(**calls: object) -> userchat.Account:
    return userchat.Account(SimpleNamespace(**calls), Gate({}, Pace()))


def test_media_bytes_downloads_the_attachment_into_memory() -> None:
    """The file itself, or the largest thumbnail when a frame is asked."""
    raw = SimpleNamespace(id=PHOTO, media=object())
    calls: list[dict[str, object]] = []

    def get_messages(chat: str, ids: int) -> object:
        assert (chat, ids) == ('draft_tg', PHOTO)
        return _answer(raw)

    def download_media(message: object, **kwargs: object) -> object:
        assert message is raw
        calls.append(kwargs)
        return _answer(b'bytes')

    account = _account(
        get_messages=get_messages, download_media=download_media
    )
    assert asyncio.run(account.media_bytes('draft_tg', PHOTO)) == b'bytes'
    got = asyncio.run(account.media_bytes('draft_tg', PHOTO, preview=True))
    assert got == b'bytes'
    assert calls == [{'file': bytes}, {'file': bytes, 'thumb': -1}]


def test_media_bytes_is_none_when_there_is_nothing_to_download() -> None:
    """A deleted message, one without media, a failed download: None."""

    def download_media(*_: object, **__: object) -> object:
        return _answer(None)

    for raw in (None, SimpleNamespace(id=PHOTO, media=None)):
        account = _account(
            get_messages=lambda *_, raw=raw, **__: _answer(raw),
            download_media=download_media,
        )
        assert asyncio.run(account.media_bytes('draft_tg', PHOTO)) is None
    account = _account(
        get_messages=lambda *_, **__: _answer(
            SimpleNamespace(id=PHOTO, media=object())
        ),
        download_media=download_media,
    )
    assert asyncio.run(account.media_bytes('draft_tg', PHOTO)) is None
