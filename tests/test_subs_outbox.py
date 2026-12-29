# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""subs bot: the two outbox bodies and the site's limits (task 850).

The limits and formats are the site's (daetotyoma.com
``shared/nas-subs.mjs``): a field out of format refuses the whole file.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from minions.bots.subs import bench
from minions.bots.subs import cues as cutting
from minions.bots.subs import outbox
from minions.bots.subs import rules
from minions.bots.subs.rules import Entry
from minions.bots.subs.state import Failure

FIXTURE = json.loads(
    (Path(__file__).parent / 'fixtures' / 'subs_whisper.json').read_text(
        encoding='utf-8'
    )
)
CASES = sorted(FIXTURE['cases'])
NOW = 1_797_789_605.0  # 2026-12-20T18:00:05Z
MADE = NOW - 5.0
WORD = re.compile(r'^[A-Za-z0-9._:-]{1,40}$')
KEY = re.compile(r'^[0-9a-f]{40}$')
VIDEO = Entry('2026/clip one.mp4', 1234, NOW - 86_400.0)
LONG = 'x' * 500
ASTRAL = '\U0001f600'
HOST = bench.Host('Intel(R) Celeron(R) J4125', 4, 7800, 5200)
CHOICE = bench.Choice(bench.SMALL, 'large-v3-memory')
RUNS = [
    bench.Run(bench.SMALL, 'b.mp4', 61.2, 140.0, 2.29),
    bench.Run(
        bench.LARGE,
        'b.mp4',
        61.2,
        error='skipped: memory (1200 MB free, 4500 MB needed)',
    ),
]


def _cue(n: int, text: str = 'word') -> cutting.Cue:
    return {'start': float(n), 'end': n + 0.5, 'text': text}


def _done(cues: list[cutting.Cue], **over: object) -> outbox.Done:
    fields: dict[str, object] = {
        'cues': cues,
        'flags': [],
        'model': bench.LARGE,
        'at': MADE,
        'duration_s': 61.234,
        **over,
    }
    return outbox.Done(**fields)  # type: ignore[arg-type]


def _item(n: int, cues: int = 1, text: str = 'word') -> dict[str, Any]:
    video = Entry(f'v{n}.mp4', 10, NOW - n)
    done = _done([_cue(i, text) for i in range(cues)])
    return outbox.item(video, done, rules.key(video))


def test_item_carries_the_contract_fields() -> None:
    """One video's entry, field by field."""
    done = _done([_cue(0, 'one two'), _cue(1, 'three')])
    got = outbox.item(VIDEO, done, rules.key(VIDEO))
    assert got == {
        'key': rules.key(VIDEO),
        'path': '2026/clip one.mp4',
        'title': 'clip one',
        'date': '2026-12-19',
        'duration_s': 61.2,
        'model': 'large-v3',
        'language': 'ru',
        'quality': 'ok',
        'flags': [],
        'words': 3,
        'cues': [[0.0, 0.5, 'one two'], [1.0, 1.5, 'three']],
        'at': '2026-12-20T18:00:00Z',
    }
    assert KEY.match(got['key'])


@pytest.mark.parametrize('name', CASES)
def test_quality_and_flags_follow_the_cutting(name: str) -> None:
    """Each fixture case: the site's quality; flags the inbox accepts."""
    case = FIXTURE['cases'][name]
    found, flags = cutting.cues_from_whisper(case['transcript'])
    got = outbox.item(VIDEO, _done(found, flags=flags), rules.key(VIDEO))
    assert got['quality'] == case['quality']
    assert got['words'] == case['words']
    assert len(got['cues']) == case['cues']
    assert all(WORD.match(flag) for flag in got['flags'])
    want = {
        f.split(':')[0]
        for f in case['flags']
        if not f.startswith('sensitive:')
    }
    assert {f.split(':')[0] for f in got['flags']} == want
    for start, end, text in got['cues']:
        assert 0 <= start <= end
        assert text
        assert '\n' not in text


def test_dropped_flag_is_split_into_one_flag_per_kind() -> None:
    """A comma is not a character of the site's flag."""
    got = outbox.site_flags(['sparse', 'dropped:credit,no-speech'])
    assert got == ['sparse', 'dropped:credit', 'dropped:no-speech']


def test_no_speech_is_an_empty_text_not_an_error() -> None:
    """No cues: quality ``empty`` with the flag, zero words."""
    got = outbox.item(VIDEO, _done([], duration_s=None), rules.key(VIDEO))
    assert (got['quality'], got['flags'], got['words'], got['cues']) == (
        'empty',
        ['empty'],
        0,
        [],
    )
    assert got['duration_s'] is None


def test_long_text_is_cut_with_the_flag() -> None:
    """Over ``CUES_MAX`` cues: the first ones, the ``cut`` flag, all words."""
    cues = [_cue(n) for n in range(outbox.CUES_MAX + 5)]
    got = outbox.item(VIDEO, _done(cues), rules.key(VIDEO))
    assert len(got['cues']) == outbox.CUES_MAX
    assert got['flags'] == ['cut']
    assert got['words'] == outbox.CUES_MAX + 5
    exact = outbox.item(
        VIDEO, _done(cues[: outbox.CUES_MAX]), rules.key(VIDEO)
    )
    assert exact['flags'] == []


def test_fields_are_cut_to_the_site_limits() -> None:
    """A cue, a title, a path and a model never exceed their format."""
    video = Entry(f'{LONG}/{LONG}\n.mp4', 1, NOW)
    done = _done([_cue(0, f'a\tb\n{LONG}')], model='models/large v3')
    got = outbox.item(video, done, rules.key(video))
    assert len(got['cues'][0][2]) == outbox.CUE_CHARS
    assert got['cues'][0][2].startswith('a b x')
    assert len(got['title']) == outbox.TITLE_CHARS
    assert len(got['path']) == outbox.PATH_CHARS
    assert '\n' not in got['title'] + got['path']
    assert got['model'] == 'models-large-v3'


def test_length_is_counted_as_javascript_counts_it() -> None:
    """A character outside the BMP is two units; a cut never splits it."""
    assert outbox.units({'a': ASTRAL}) == len('{"a":"__"}')
    assert outbox.clip(ASTRAL * 3, 5) == ASTRAL * 2
    assert outbox.line(f'  a\x00b{ASTRAL}  ', 3) == 'a b'


def test_ready_body_is_newest_first_under_the_generated_stamp() -> None:
    """The file's time is ``generated_at``; items keep their own ``at``."""
    items = [_item(n) for n in range(3)]
    got = outbox.ready_body(items, NOW)
    assert list(got) == ['v', 'generated_at', 'items']
    assert got['v'] == 1
    assert got['generated_at'] == '2026-12-20T18:00:05Z'
    assert got['items'] == items
    assert 'at' not in got
    assert all(row['at'] for row in got['items'])


def test_ready_body_keeps_thirty_items_at_most() -> None:
    """The newest ``READY_ITEMS`` stay."""
    items = [_item(n) for n in range(outbox.READY_ITEMS + 4)]
    got = outbox.ready_body(items, NOW)
    assert got['items'] == items[: outbox.READY_ITEMS]


def test_ready_body_drops_the_oldest_until_it_fits() -> None:
    """Over ``READY_CHARS`` the oldest texts go; the newest stay whole."""
    items = [
        _item(n, cues=outbox.CUES_MAX, text='w' * 40)
        for n in range(outbox.READY_ITEMS)
    ]
    assert outbox.units({'items': items}) > outbox.READY_CHARS
    got = outbox.ready_body(items, NOW)
    kept = len(got['items'])
    assert 1 < kept < outbox.READY_ITEMS
    assert got['items'] == items[:kept]
    assert outbox.units(got) <= outbox.READY_CHARS
    bigger = {**got, 'items': items[: kept + 1]}
    assert outbox.units(bigger) > outbox.READY_CHARS


def test_one_text_too_long_by_itself_loses_its_last_cues() -> None:
    """A single huge text still goes out: shortened, with the ``cut`` flag."""
    huge = _item(0, cues=outbox.CUES_MAX, text='w' * outbox.CUE_CHARS)
    assert outbox.units(huge) > outbox.READY_CHARS
    got = outbox.ready_body([huge, _item(1)], NOW)
    assert len(got['items']) == 1
    row = got['items'][0]
    assert 0 < len(row['cues']) < outbox.CUES_MAX
    assert row['cues'] == huge['cues'][: len(row['cues'])]
    assert row['flags'] == ['cut']
    assert outbox.units(got) <= outbox.READY_CHARS


def test_bench_body_of_a_found_folder() -> None:
    """The measurement as the site stores it; no folder names."""
    watch = outbox.Watch('/data/_Outbox', found=True, videos=12, missing=3)
    report = outbox.Report(
        watch=watch,
        choice=CHOICE,
        host=HOST,
        runs=RUNS,
        failed=[Failure('a/b.mp4', 'RuntimeError: decode', 3)],
    )
    assert outbox.bench_body(report, NOW) == {
        'v': 1,
        'generated_at': '2026-12-20T18:00:05Z',
        'watch': '/data/_Outbox',
        'found': True,
        'videos': 12,
        'missing': 3,
        'done': 9,
        'failed': [{'path': 'a/b.mp4', 'error': 'RuntimeError: decode'}],
        'cpu': 'Intel(R) Celeron(R) J4125',
        'cores': 4,
        'ram_mb': 7800,
        'ram_free_mb': 5200,
        'runs': [
            {
                'model': 'small',
                'file': 'b.mp4',
                'duration_s': 61.2,
                'seconds': 140.0,
                'ratio': 2.29,
                'error': None,
            },
            {
                'model': 'large-v3',
                'file': 'b.mp4',
                'duration_s': 61.2,
                'seconds': None,
                'ratio': None,
                'error': 'skipped: memory (1200 MB free, 4500 MB needed)',
            },
        ],
        'chosen': 'small',
        'reason': 'large-v3-memory',
    }


def test_bench_body_of_a_missing_folder_names_the_folders_around() -> None:
    """Not found: the root's folder names and those that look alike."""
    dirs = ['bots', 'Outbox video', '_inbox', 'my OUTBOX']
    watch = outbox.Watch('/data/_Outbox', found=False, dirs=dirs)
    choice = bench.Choice(None, bench.NO_FOLDER)
    got = outbox.bench_body(outbox.Report(watch, choice), NOW)
    assert got['found'] is False
    assert got['dirs'] == dirs
    assert got['alike'] == ['Outbox video', 'my OUTBOX']
    assert (got['videos'], got['missing'], got['done']) == (None, None, None)
    assert (got['cpu'], got['cores'], got['ram_free_mb']) == (None, None, None)
    assert (got['chosen'], got['reason']) == (None, 'no-folder')
    assert got['runs'] == []


def test_bench_body_lists_are_capped() -> None:
    """Fifty folder names, ten failed videos (the newest), short lines."""
    dirs = [f'dir{n:03d}' for n in range(outbox.DIRS_MAX + 20)]
    dirs.append('late outbox')
    failed = [Failure(f'v{n}.mp4', f'boom\n{LONG}') for n in range(15)]
    report = outbox.Report(
        outbox.Watch('/data/_Outbox', found=False, dirs=dirs),
        bench.Choice(None, 'a reason; with junk'),
        failed=failed,
        runs=[bench.Run(bench.SMALL, LONG, error=f'boom\n{LONG}')],
    )
    got = outbox.bench_body(report, NOW)
    assert got['dirs'] == dirs[: outbox.DIRS_MAX]
    assert got['alike'] == ['late outbox']
    assert len(got['failed']) == outbox.FAILED_MAX
    assert got['failed'][0]['path'] == 'v14.mp4'
    for row in [*got['failed'], *got['runs']]:
        assert len(row['error']) == outbox.NAME_CHARS
        assert '\n' not in row['error']
    assert len(got['runs'][0]['file']) == outbox.PATH_CHARS
    assert got['reason'] == 'a-reason-with-junk'
    assert WORD.match(got['reason'])


def test_bench_body_shrinks_its_lists_to_fit() -> None:
    """Over ``BENCH_CHARS`` the folder names go first; the rest stays."""
    names = [f'{n:03d} outbox ' + 'd' * 105 for n in range(200)]
    failed = [Failure('p' * 400 + str(n), 'e' * 200) for n in range(20)]
    report = outbox.Report(
        outbox.Watch('/data/_Outbox', found=False, dirs=names),
        CHOICE,
        host=HOST,
        runs=RUNS,
        failed=failed,
    )
    got = outbox.bench_body(report, NOW)
    assert outbox.units(got) <= outbox.BENCH_CHARS
    assert len(got['dirs']) < outbox.DIRS_MAX
    assert (
        got['dirs']
        == [n[: outbox.NAME_CHARS] for n in names][: len(got['dirs'])]
    )
    assert len(got['runs']) == len(RUNS)
    assert got['chosen'] == 'small'


def test_same_ignores_the_stamp_only() -> None:
    """A body that differs by ``generated_at`` alone is the same file."""
    body = outbox.ready_body([_item(0)], NOW)
    later = outbox.ready_body([_item(0)], NOW + 600)
    assert body != later
    assert outbox.same(json.loads(json.dumps(body)), later)
    assert not outbox.same(body, outbox.ready_body([_item(1)], NOW))
    assert not outbox.same(None, body)
