# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""subs bot: which videos need subtitles, and in what order (task 850)."""

from __future__ import annotations

import pytest

from minions.bots.subs import rules
from minions.bots.subs.rules import Entry

NOW = 1_800_000_000.0
OLD = NOW - 10_000.0
KEY_CHARS = 40
TRANSCRIPT_UTF8 = 'd182d180d0b0d0bdd181d0bad180d0b8d0bfd186d0b8d18f2e6a736f6e'
"""The UTF-8 bytes of the name the site's sync reads (subtitles.mjs)."""


def _e(rel: str, mtime: float = OLD, size: int = 100) -> Entry:
    return Entry(rel, size, mtime)


def test_transcript_name_is_the_one_the_site_reads() -> None:
    """The escaped Cyrillic name spells the site's file name exactly."""
    assert rules.TRANSCRIPT_NAME.encode('utf-8').hex() == TRANSCRIPT_UTF8


@pytest.mark.parametrize(
    'name', ['a.mp4', 'a.MP4', 'a.Mov', 'a.mkv', 'two.dots.mp4']
)
def test_video_extensions_match_without_case(name: str) -> None:
    """Each of the three extensions is a video in any letter case."""
    assert rules.is_video(_e(name))


@pytest.mark.parametrize(
    'name',
    [
        'a.avi',
        'a.mp4.part',
        'a.srt',
        '.a.mp4',
        '~a.mp4',
        '.trash/a.mp4',
        '@eaDir/a.mp4',
        '#recycle/a.mp4',
    ],
)
def test_other_files_and_hidden_names_are_not_videos(name: str) -> None:
    """Another extension, a dot or tilde name, a hidden folder: not work."""
    assert not rules.is_video(_e(name))


@pytest.mark.parametrize(
    'sidecar',
    [
        'clip.srt',
        'clip.vtt',
        'clip.ru.srt',
        'clip.ru.vtt',
        'clip.transcript.json',
        'CLIP.RU.SRT',
        'Clip.Vtt',
        rules.TRANSCRIPT_NAME,
    ],
)
def test_each_kind_of_subtitles_counts(sidecar: str) -> None:
    """A same-stem sidecar, or the folder transcript, means: has subtitles."""
    listing = [_e('f/clip.mp4'), _e(f'f/{sidecar}')]
    assert rules.has_subtitles(listing[0], listing)
    assert rules.missing(listing) == []


@pytest.mark.parametrize(
    'other',
    ['f/other.srt', 'f/clip.en.srt', 'f/clip.txt', 'g/clip.srt', 'clip.srt'],
)
def test_foreign_files_do_not_count(other: str) -> None:
    """Another stem, another language, another folder: still needs work."""
    listing = [_e('f/clip.mp4'), _e(other)]
    assert not rules.has_subtitles(listing[0], listing)
    assert rules.missing(listing) == [listing[0]]


def test_subtitles_of_one_video_do_not_cover_its_neighbour() -> None:
    """In a folder of several videos each one is judged by its own stem."""
    one, two = _e('f/one.mp4'), _e('f/two.mov')
    listing = [one, two, _e('f/one.transcript.json')]
    assert rules.missing(listing) == [two]


def test_a_lone_video_gets_the_folder_transcript() -> None:
    """Alone in its folder: the name the site's sync reads."""
    video = _e('f/clip.mp4')
    listing = [video, _e('g/else.mp4'), _e('f/notes.txt')]
    assert rules.transcript_rel(video, listing) == (
        f'f/{rules.TRANSCRIPT_NAME}'
    )
    assert rules.srt_rel(video) == 'f/clip.ru.srt'


def test_videos_sharing_a_folder_get_their_own_transcripts() -> None:
    """Several videos: ``<stem>.transcript.json`` each, never one file."""
    one, two = _e('one.mp4'), _e('two.b.MKV')
    listing = [one, two]
    assert rules.transcript_rel(one, listing) == 'one.transcript.json'
    assert rules.transcript_rel(two, listing) == 'two.b.transcript.json'
    assert rules.srt_rel(two) == 'two.b.ru.srt'


def test_worklist_is_oldest_first() -> None:
    """The order is the modification time, then the path."""
    listing = [
        _e('c.mp4', OLD + 5),
        _e('b.mp4', OLD),
        _e('a.mp4', OLD),
        _e('d.mp4', OLD - 5),
    ]
    got = rules.worklist(listing, rules.WorkSpec(now=NOW))
    assert [v.rel for v in got] == ['d.mp4', 'a.mp4', 'b.mp4', 'c.mp4']


def test_worklist_skips_a_file_still_being_copied() -> None:
    """A file modified in the last ``settle_sec`` seconds waits."""
    fresh = _e('fresh.mp4', NOW - rules.SETTLE_SEC + 1)
    edge = _e('edge.mp4', NOW - rules.SETTLE_SEC)
    spec = rules.WorkSpec(now=NOW)
    assert rules.worklist([fresh, edge], spec) == [edge]
    later = rules.WorkSpec(now=NOW + rules.SETTLE_SEC)
    assert rules.worklist([fresh, edge], later) == [edge, fresh]


def test_worklist_leaves_out_done_and_given_up_videos() -> None:
    """A video with subtitles and a video that failed for good are not work."""
    done, bad, todo = _e('done.mp4'), _e('bad.mp4'), _e('todo.mp4')
    listing = [done, _e('done.ru.srt'), bad, todo]
    spec = rules.WorkSpec(now=NOW, given_up=frozenset({rules.key(bad)}))
    assert rules.worklist(listing, spec) == [todo]


def test_key_is_stable_and_follows_the_file() -> None:
    """Same path, size and second: same key; any of them changed: another."""
    base = Entry('f/clip.mp4', 100, OLD)
    assert rules.key(base) == rules.key(Entry('f/clip.mp4', 100, OLD + 0.9))
    assert len(rules.key(base)) == KEY_CHARS
    assert set(rules.key(base)) <= set('0123456789abcdef')
    others = [
        Entry('f/clip2.mp4', 100, OLD),
        Entry('f/clip.mp4', 101, OLD),
        Entry('f/clip.mp4', 100, OLD + 1),
    ]
    assert len({rules.key(e) for e in [base, *others]}) == len(others) + 1


def test_folder_transcript_beside_several_videos_is_tangled() -> None:
    """Only a folder transcript with more than one video beside it."""
    shared = _e(f'f/{rules.TRANSCRIPT_NAME}')
    alone = _e(f'g/{rules.TRANSCRIPT_NAME}')
    listing = [_e('f/a.mp4'), _e('f/b.mp4'), shared, _e('g/c.mp4'), alone]
    assert rules.tangled(listing) == [shared]


def test_tangled_transcript_goes_back_to_the_video_it_names() -> None:
    """The bot's transcript names its video; a foreign one names none."""
    shared = _e(f'f/{rules.TRANSCRIPT_NAME}')
    listing = [_e('f/a.mp4'), _e('f/b.mp4'), shared]
    assert rules.own_transcript_rel(shared, 'a.mp4', listing) == (
        'f/a.transcript.json'
    )
    assert rules.own_transcript_rel(shared, '', listing) is None
    assert rules.own_transcript_rel(shared, 'gone.mp4', listing) is None
