# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""subs bot end to end: a folder, a fake Whisper, the outbox (task 850).

No model and no vendor package: the speech adapter is a double that
answers with the reference transcripts of ``fixtures/subs_whisper.json``.
"""

from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import Any

import pytest

from minion_core.settings import BadConfigError
from minions.bots.subs import bench
from minions.bots.subs import cues as cutting
from minions.bots.subs import main as subs
from minions.bots.subs import outbox
from minions.bots.subs import rules
from minions.bots.subs import state as memory
from minions.userbot.core import config as userbot_config
from minions.userbot.glue import tgedit

FIXTURE = json.loads(
    (Path(__file__).parent / 'fixtures' / 'subs_whisper.json').read_text(
        encoding='utf-8'
    )
)['cases']
NOW = 1_797_789_605.0  # 2026-12-20T18:00:05Z
AGE = 5000.0
DAY = 24 * 3600.0
KEY = re.compile(r'^[0-9a-f]{40}$')
SMALL = bench.SMALL
LARGE = bench.LARGE
BOM = b'\xef\xbb\xbf'


class Stop(BaseException):
    """Ends the daemon's loop in a test (not an ``Exception``)."""


@dataclass
class FakeSpeech:
    """A Whisper double: canned transcripts by file name, calls recorded."""

    by_name: dict[str, str] = field(default_factory=dict)  # name -> case
    broken: set[str] = field(default_factory=set)
    calls: list[tuple[str, str]] = field(default_factory=list)
    released: int = 0

    def transcribe(self, path: Path, model: str) -> dict[str, Any]:
        """Answer with the file's fixture transcript, or fail to decode."""
        self.calls.append((path.name, model))
        if path.name in self.broken:
            msg = 'cannot decode\nthe file'
            raise RuntimeError(msg)
        case = self.by_name.get(path.name, 'plain')
        got: dict[str, Any] = copy.deepcopy(FIXTURE[case]['transcript'])
        return got

    def release(self) -> None:
        """Count the drops of the loaded model."""
        self.released += 1


@dataclass
class World:
    """The clock and the machine a test controls."""

    now: float = NOW
    free_mb: int = 6000
    ticks: float = 0.0
    durations: dict[str, float] = field(default_factory=dict)
    hosts: int = 0

    def clock(self) -> float:
        """Return the wall time."""
        return self.now

    def timer(self) -> float:
        """Return a monotonic time that moves 30 s per reading."""
        self.ticks += 30.0
        return self.ticks

    def host(self) -> bench.Host:
        """Return the machine's facts with the current free memory."""
        self.hosts += 1
        return bench.Host('Test CPU', 4, 7800, self.free_mb)

    def duration(self, path: Path) -> float | None:
        """Return a video's length as ffprobe would."""
        return self.durations.get(path.name)


@dataclass
class Rig:
    """One bot over a temp tree, with its doubles."""

    bot: subs.SubsBot
    speech: FakeSpeech
    world: World
    watch: Path
    out: Path

    def video(self, rel: str, size: int = 10, age: float = AGE) -> Path:
        """Put a fake video into the watched folder, modified ``age`` ago."""
        path = self.watch / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'v' * size)
        when = self.world.now - age
        os.utime(path, (when, when))
        return path

    def body(self, name: str) -> dict[str, Any]:
        """Read one outbox file."""
        got: dict[str, Any] = json.loads(
            (self.out / name).read_text(encoding='utf-8')
        )
        return got

    def work_calls(self) -> list[tuple[str, str]]:
        """Return the speech calls after the two measurement runs."""
        return self.speech.calls[len(bench.MODELS) :]


def _rig(tmp_path: Path, **env: str) -> Rig:
    speech, world = FakeSpeech(), World()
    cfg = subs.load_subs({'DRIVE': str(tmp_path), **env})
    deps = subs.SubsDeps(
        speech=speech,
        duration=world.duration,
        host=world.host,
        clock=world.clock,
        timer=world.timer,
        sleep=lambda _sec: None,
    )
    cfg.watch.mkdir(parents=True, exist_ok=True)
    return Rig(subs.SubsBot(cfg, deps), speech, world, cfg.watch, cfg.outbox)


def _srt(case: str) -> bytes:
    text: str = FIXTURE[case]['srt']
    return text.encode('utf-8')


def _snapshot(*roots: Path) -> dict[str, tuple[bytes, int]]:
    return {
        str(p): (p.read_bytes(), p.stat().st_mtime_ns)
        for root in roots
        for p in sorted(root.rglob('*'))
        if p.is_file()
    }


# ------------------------------------------------------------- settings
def test_settings_defaults(tmp_path: Path) -> None:
    """The watched folder, the model, the poll and the outbox by default."""
    cfg = subs.load_subs({'DRIVE': str(tmp_path)})
    assert cfg.watch == tmp_path / '_outbox'
    assert cfg.model == bench.AUTO
    assert cfg.poll_sec == subs.POLL_SEC
    assert cfg.settle_sec == rules.SETTLE_SEC
    assert cfg.outbox == tmp_path / 'bots' / 'aggregator' / 'outbox'
    assert cfg.state == tmp_path / 'bots' / '_data' / 'state' / 'subs.json'
    assert subs.load_subs({'DRIVE': '/data'}).watch.as_posix() == (
        '/data/_outbox'
    )


def test_settings_from_the_environment(tmp_path: Path) -> None:
    """Every knob has its variable."""
    cfg = subs.load_subs(
        {
            'DRIVE': str(tmp_path),
            'SUBS_WATCH': '/data/Ready',
            'SUBS_MODEL': ' small ',
            'SUBS_POLL_SEC': '60',
            'SUBS_OUTBOX': '/state-local/outbox',
            'SUBS_SETTLE_SEC': '5',
        }
    )
    assert cfg.watch.as_posix() == '/data/Ready'
    assert cfg.model == SMALL
    assert (cfg.poll_sec, cfg.settle_sec) == (60.0, 5.0)
    assert cfg.outbox.as_posix() == '/state-local/outbox'
    hasty = subs.load_subs({'DRIVE': str(tmp_path), 'SUBS_POLL_SEC': '0'})
    assert hasty.poll_sec == subs.POLL_MIN_SEC


@pytest.mark.parametrize('name', ['SUBS_WATCH', 'SUBS_OUTBOX'])
def test_relative_path_is_refused(tmp_path: Path, name: str) -> None:
    """REQ-CFG-001 holds for the bot's own paths."""
    with pytest.raises(BadConfigError):
        subs.load_subs({'DRIVE': str(tmp_path), name: 'relative/dir'})


@pytest.mark.parametrize(
    'extra',
    [
        {},
        {'AGGREGATOR_STATE_DIR': '/data/bots/aggregator'},
        {
            'AGGREGATOR_STATE_DIR': '/data/bots/aggregator',
            'LOCAL_STATE_DIR': '/state-local',
        },
    ],
)
def test_default_outbox_is_where_the_userbot_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: dict[str, str]
) -> None:
    """The same rule as the userbot's live state dir, plus ``outbox``."""
    env = {'DRIVE': str(tmp_path), **extra}
    for name in ('DRIVE', 'AGGREGATOR_STATE_DIR', 'LOCAL_STATE_DIR'):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    base = userbot_config.live_base()
    assert base is not None
    assert subs.load_subs(env).outbox == base / tgedit.OUTBOX_DIR


# ------------------------------------------------------------- full run
def test_full_run_gives_each_video_its_subtitles(tmp_path: Path) -> None:
    """Two videos, a fake Whisper: files, outbox, and a quiet second pass."""
    rig = _rig(tmp_path)
    older = rig.video('a.mp4', size=20, age=AGE + 60)
    newer = rig.video('b.MOV', size=30)
    rig.speech.by_name = {'a.mp4': 'plain', 'b.MOV': 'long'}
    rig.world.durations = {'a.mp4': 15.0, 'b.MOV': 300.0}
    rig.bot.start()

    assert rig.bot.sweep() == len([older, newer])

    assert rig.speech.calls[: len(bench.MODELS)] == [
        ('a.mp4', SMALL),
        ('a.mp4', LARGE),
    ]
    assert rig.work_calls() == [('a.mp4', LARGE), ('b.MOV', LARGE)]
    assert (rig.watch / 'a.ru.srt').read_bytes() == _srt('plain')
    assert (rig.watch / 'b.ru.srt').read_bytes() == _srt('long')
    for name, case in (('a', 'plain'), ('b', 'long')):
        kept = json.loads(
            (rig.watch / f'{name}.transcript.json').read_text('utf-8')
        )
        assert kept['segments'] == FIXTURE[case]['transcript']['segments']
        assert kept['model'] == LARGE
        found, _flags = cutting.cues_from_whisper(kept)
        assert cutting.srt_text(found) == FIXTURE[case]['srt']
    assert not (rig.watch / rules.TRANSCRIPT_NAME).exists()
    assert sorted(p.name for p in rig.watch.iterdir()) == [
        'a.mp4',
        'a.ru.srt',
        'a.transcript.json',
        'b.MOV',
        'b.ru.srt',
        'b.transcript.json',
    ]

    ready = rig.body(outbox.READY_FILE)
    assert ready['v'] == 1
    assert outbox.units(ready) <= outbox.READY_CHARS
    assert [i['path'] for i in ready['items']] == ['b.MOV', 'a.mp4']
    assert [i['title'] for i in ready['items']] == ['b', 'a']
    assert all(KEY.match(i['key']) for i in ready['items'])
    assert [len(i['cues']) for i in ready['items']] == [
        FIXTURE['long']['cues'],
        FIXTURE['plain']['cues'],
    ]
    assert {i['model'] for i in ready['items']} == {LARGE}
    report = rig.body(outbox.BENCH_FILE)
    assert report['v'] == 1
    assert outbox.units(report) <= outbox.BENCH_CHARS
    assert (report['found'], report['videos']) == (True, 2)
    assert (report['missing'], report['done']) == (0, 2)
    assert (report['chosen'], report['reason']) == (LARGE, 'large-v3-ok')
    assert [(r['model'], r['file'], r['ratio']) for r in report['runs']] == [
        (SMALL, 'a.mp4', 2.0),
        (LARGE, 'a.mp4', 2.0),
    ]
    assert 'dirs' not in report

    before = _snapshot(rig.watch, rig.out)
    calls = list(rig.speech.calls)
    rig.world.now += subs.POLL_SEC
    assert rig.bot.sweep() == 0
    assert rig.speech.calls == calls
    assert _snapshot(rig.watch, rig.out) == before


def test_a_restarted_bot_does_nothing_again(tmp_path: Path) -> None:
    """What is done is known from the files, the measurement from the state."""
    rig = _rig(tmp_path)
    rig.video('a.mp4')
    rig.bot.sweep()
    before = _snapshot(rig.watch)
    again = _rig(tmp_path)
    again.bot.start()
    assert again.bot.sweep() == 0
    assert again.speech.calls == []
    assert _snapshot(again.watch) == before


def test_video_without_speech_is_done_too(tmp_path: Path) -> None:
    """No cues: an empty subtitle file, quality ``empty``, no second try."""
    rig = _rig(tmp_path)
    rig.video('silent.mp4')
    rig.speech.by_name = {'silent.mp4': 'empty'}
    assert rig.bot.sweep() == 1
    assert (rig.watch / 'silent.ru.srt').read_bytes() == BOM
    (row,) = rig.body(outbox.READY_FILE)['items']
    assert (row['quality'], row['flags'], row['cues']) == (
        'empty',
        ['empty'],
        [],
    )
    assert rig.bot.sweep() == 0


def test_lone_video_gets_the_transcript_the_site_reads(tmp_path: Path) -> None:
    """Alone in its folder: the folder transcript; later mates split it."""
    rig = _rig(tmp_path)
    rig.video('solo/c.mp4')
    assert rig.bot.sweep() == 1
    shared = rig.watch / 'solo' / rules.TRANSCRIPT_NAME
    assert json.loads(shared.read_text('utf-8'))['video'] == 'c.mp4'
    assert (rig.watch / 'solo' / 'c.ru.srt').exists()

    rig.video('solo/d.mp4')
    assert rig.bot.sweep() == 1
    assert not shared.exists()
    assert sorted(p.name for p in (rig.watch / 'solo').iterdir()) == [
        'c.mp4',
        'c.ru.srt',
        'c.transcript.json',
        'd.mp4',
        'd.ru.srt',
        'd.transcript.json',
    ]


def test_foreign_folder_transcript_is_left_alone(tmp_path: Path) -> None:
    """A transcript somebody else made covers its folder and is not moved."""
    rig = _rig(tmp_path)
    rig.video('proj/final.mp4')
    rig.video('proj/transition.mp4')
    foreign = rig.watch / 'proj' / rules.TRANSCRIPT_NAME
    foreign.write_text('{"segments": []}', encoding='utf-8')
    rig.video('other.mp4')
    assert rig.bot.sweep() == 1
    assert rig.bot.sweep() == 0
    assert foreign.read_text(encoding='utf-8') == '{"segments": []}'
    assert [n for n, _ in rig.work_calls()] == ['other.mp4']
    assert sorted(p.name for p in foreign.parent.iterdir()) == [
        'final.mp4',
        'transition.mp4',
        rules.TRANSCRIPT_NAME,
    ]


def test_existing_subtitles_are_never_overwritten(tmp_path: Path) -> None:
    """Subtitles that appear while the pass runs stay as they are."""
    rig = _rig(tmp_path)
    rig.video('a.mp4', age=AGE + 60)
    rig.video('b.mp4')
    mine = rig.watch / 'b.ru.srt'
    heard = rig.speech.transcribe

    def transcribe(path: Path, model: str) -> dict[str, Any]:
        mine.write_text('by hand', encoding='utf-8')
        return heard(path, model)

    rig.speech.transcribe = transcribe  # type: ignore[method-assign]
    assert rig.bot.sweep() == 1
    assert mine.read_text(encoding='utf-8') == 'by hand'
    assert not (rig.watch / 'b.transcript.json').exists()


def test_file_still_being_copied_waits(tmp_path: Path) -> None:
    """A fresh file is neither measured on nor transcribed until it settles."""
    rig = _rig(tmp_path)
    rig.video('fresh.mp4', age=10.0)
    assert rig.bot.sweep() == 0
    assert rig.speech.calls == []
    report = rig.body(outbox.BENCH_FILE)
    assert (report['chosen'], report['reason']) == (None, bench.NO_VIDEO)
    assert (report['videos'], report['missing']) == (1, 1)
    rig.world.now += rules.SETTLE_SEC
    assert rig.bot.sweep() == 1
    assert (rig.watch / 'fresh.ru.srt').exists()


def test_file_changed_since_the_listing_is_skipped(tmp_path: Path) -> None:
    """A video that grew after it was listed is left for the next pass."""
    rig = _rig(tmp_path, SUBS_MODEL=SMALL)
    path = rig.video('a.mp4')
    listed = subs.scan(rig.watch)
    assert listed is not None
    path.write_bytes(b'v' * 99)
    assert rig.bot._one(listed[0], listed, SMALL) == 0
    assert not (rig.watch / 'a.ru.srt').exists()


# ---------------------------------------------------------- diagnostics
def test_missing_folder_is_reported_not_silent(tmp_path: Path) -> None:
    """No watched folder: the names around it go out; then it appears."""
    rig = _rig(tmp_path)
    rig.watch.rmdir()
    for name in ('Outbox video', '_inbox', 'my outbox'):
        (tmp_path / name).mkdir()
    (tmp_path / 'outbox.txt').write_text('a file', encoding='utf-8')

    assert rig.bot.sweep() == 0
    report = rig.body(outbox.BENCH_FILE)
    assert report['found'] is False
    assert report['watch'] == str(rig.watch)
    assert report['dirs'] == ['Outbox video', '_inbox', 'my outbox']
    assert report['alike'] == ['Outbox video', 'my outbox']
    assert (report['chosen'], report['reason']) == (None, bench.NO_FOLDER)
    assert report['videos'] is None
    assert report['cpu'] == 'Test CPU'
    assert not (rig.out / outbox.READY_FILE).exists()

    rig.video('a.mp4')
    assert rig.bot.sweep() == 1
    report = rig.body(outbox.BENCH_FILE)
    assert report['found'] is True
    assert 'dirs' not in report
    assert 'alike' not in report


def test_outbox_is_not_rewritten_for_the_time_alone(tmp_path: Path) -> None:
    """Free memory moves all the time: it is not news between two polls."""
    rig = _rig(tmp_path)
    rig.video('a.mp4')
    rig.bot.sweep()
    before = _snapshot(rig.out)
    first = rig.body(outbox.BENCH_FILE)

    rig.world.free_mb -= 700
    rig.world.now += subs.POLL_SEC
    rig.bot.sweep()
    assert _snapshot(rig.out) == before

    rig.world.now += DAY
    rig.bot.sweep()
    daily = rig.body(outbox.BENCH_FILE)
    assert daily['ram_free_mb'] == rig.world.free_mb
    assert daily['generated_at'] != first['generated_at']
    assert {**daily, 'ram_free_mb': 0, 'generated_at': ''} == {
        **first,
        'ram_free_mb': 0,
        'generated_at': '',
    }
    ready = rig.out / outbox.READY_FILE
    assert _snapshot(rig.out)[str(ready)] == before[str(ready)]


def test_free_memory_is_read_anew_with_a_real_change(tmp_path: Path) -> None:
    """A new video is news; the memory figure rides along with it."""
    rig = _rig(tmp_path)
    rig.video('a.mp4')
    rig.bot.sweep()
    rig.world.free_mb -= 700
    rig.world.now += subs.POLL_SEC
    rig.video('b.mp4')
    assert rig.bot.sweep() == 1
    report = rig.body(outbox.BENCH_FILE)
    assert report['ram_free_mb'] == rig.world.free_mb
    assert report['done'] == len(['a.mp4', 'b.mp4'])


# ---------------------------------------------------------------- bench
def test_bench_measures_on_the_shortest_video(tmp_path: Path) -> None:
    """The shortest by ffprobe, not the smallest by size."""
    rig = _rig(tmp_path)
    rig.video('big-short.mp4', size=900)
    rig.video('small-long.mp4', size=10)
    rig.world.durations = {'big-short.mp4': 12.0, 'small-long.mp4': 600.0}
    rig.bot.sweep()
    assert rig.speech.calls[: len(bench.MODELS)] == [
        ('big-short.mp4', SMALL),
        ('big-short.mp4', LARGE),
    ]
    (small, large) = rig.body(outbox.BENCH_FILE)['runs']
    assert (small['duration_s'], small['seconds'], small['ratio']) == (
        12.0,
        30.0,
        2.5,
    )
    assert large['error'] is None


def test_bench_without_ffprobe_uses_the_transcript_length(
    tmp_path: Path,
) -> None:
    """No probe: the smallest file, timed against what Whisper heard."""
    rig = _rig(tmp_path)
    rig.video('b.mp4', size=50)
    rig.video('a.mp4', size=40)
    rig.bot.sweep()
    (small, _large) = rig.body(outbox.BENCH_FILE)['runs']
    length = FIXTURE['plain']['transcript']['duration']
    assert small['file'] == 'a.mp4'
    assert small['duration_s'] == round(length, 1)
    assert small['ratio'] == round(30.0 / length, 2)


def test_model_is_not_loaded_into_too_little_memory(tmp_path: Path) -> None:
    """Large is skipped with the numbers; small is chosen, and says why."""
    rig = _rig(tmp_path)
    rig.world.free_mb = 2000
    rig.video('a.mp4')
    assert rig.bot.sweep() == 1
    assert rig.speech.calls == [('a.mp4', SMALL), ('a.mp4', SMALL)]
    report = rig.body(outbox.BENCH_FILE)
    (_small, large) = report['runs']
    assert large == {
        'model': LARGE,
        'file': 'a.mp4',
        'duration_s': None,
        'seconds': None,
        'ratio': None,
        'error': 'skipped: memory (2000 MB free, 4500 MB needed)',
    }
    assert (report['chosen'], report['reason']) == (SMALL, 'large-v3-memory')
    (row,) = rig.body(outbox.READY_FILE)['items']
    assert row['model'] == SMALL

    rig.world.free_mb = 6000
    rig.world.now += subs.POLL_SEC
    rig.video('b.mp4')
    rig.bot.sweep()
    assert (LARGE not in [m for _, m in rig.speech.calls]) is True


def test_no_model_fits_so_the_bot_reports_and_waits(tmp_path: Path) -> None:
    """Too little memory for both: nothing is loaded, the reason goes out."""
    rig = _rig(tmp_path)
    rig.world.free_mb = 900
    rig.video('a.mp4')
    assert rig.bot.sweep() == 0
    assert rig.speech.calls == []
    report = rig.body(outbox.BENCH_FILE)
    assert (report['chosen'], report['reason']) == (None, 'small-memory')
    assert report['missing'] == 1


def test_stale_marker_means_killed_and_is_never_retried(
    tmp_path: Path,
) -> None:
    """A run the process died in: recorded, and that model stays off."""
    rig = _rig(tmp_path)
    rig.video('a.mp4')
    kept = memory.State(
        runs={SMALL: bench.Run(SMALL, 'a.mp4', 9.0, 30.0, 3.33)},
        running=memory.Running(LARGE, 'a.mp4'),
    )
    state_file = rig.bot.cfg.state
    state_file.parent.mkdir(parents=True)
    state_file.write_text(json.dumps(kept.dump()), encoding='utf-8')

    again = _rig(tmp_path)
    again.bot.start()
    assert json.loads(state_file.read_text('utf-8'))['running'] is None
    assert again.bot.sweep() == 1
    assert again.speech.calls == [('a.mp4', SMALL)]
    report = again.body(outbox.BENCH_FILE)
    assert report['runs'][1]['error'] == bench.KILLED
    assert (report['chosen'], report['reason']) == (SMALL, 'large-v3-killed')
    third = _rig(tmp_path)
    third.video('b.mp4')
    third.bot.start()
    third.bot.sweep()
    assert third.speech.calls == [('b.mp4', SMALL)]


def test_marker_is_on_disk_while_the_model_runs(tmp_path: Path) -> None:
    """The marker is written BEFORE a run and cleared after it."""
    rig = _rig(tmp_path)
    rig.video('a.mp4')
    state_file = rig.bot.cfg.state
    seen: list[dict[str, Any] | None] = []
    heard = rig.speech.transcribe

    def transcribe(path: Path, model: str) -> dict[str, Any]:
        seen.append(json.loads(state_file.read_text('utf-8'))['running'])
        return heard(path, model)

    rig.speech.transcribe = transcribe  # type: ignore[method-assign]
    rig.bot.sweep()
    key = rules.key(rules.Entry('a.mp4', 10, rig.world.now - AGE))
    assert seen == [
        {'model': SMALL, 'rel': 'a.mp4', 'key': ''},
        {'model': LARGE, 'rel': 'a.mp4', 'key': ''},
        {'model': LARGE, 'rel': 'a.mp4', 'key': key},
    ]
    assert json.loads(state_file.read_text('utf-8'))['running'] is None


def test_explicit_model_wins_and_says_forced(tmp_path: Path) -> None:
    """``SUBS_MODEL`` is used for the work whatever the measurement says."""
    rig = _rig(tmp_path, SUBS_MODEL='medium')
    rig.video('a.mp4')
    assert rig.bot.sweep() == 1
    assert rig.work_calls() == [('a.mp4', 'medium')]
    report = rig.body(outbox.BENCH_FILE)
    assert (report['chosen'], report['reason']) == ('medium', bench.FORCED)
    assert [r['model'] for r in report['runs']] == [SMALL, LARGE]


def test_forced_model_still_waits_for_memory(tmp_path: Path) -> None:
    """Even a forced model is not loaded into too little memory."""
    rig = _rig(tmp_path, SUBS_MODEL=SMALL)
    rig.world.free_mb = 900
    rig.video('a.mp4')
    assert rig.bot.sweep() == 0
    assert rig.speech.calls == []
    report = rig.body(outbox.BENCH_FILE)
    assert (report['chosen'], report['reason']) == (SMALL, bench.LOW_MEMORY)

    before = _snapshot(rig.out)
    rig.world.free_mb = 950
    rig.world.now += subs.POLL_SEC
    assert rig.bot.sweep() == 0
    assert _snapshot(rig.out) == before

    rig.world.free_mb = 1600
    rig.world.now += subs.POLL_SEC
    assert rig.bot.sweep() == 1
    assert rig.body(outbox.BENCH_FILE)['reason'] == bench.FORCED


# ------------------------------------------------------------- failures
def test_failing_video_is_tried_three_times_then_left(tmp_path: Path) -> None:
    """One try per pass, never in a tight loop; the others still get done."""
    rig = _rig(tmp_path)
    rig.video('good.mp4', size=10, age=AGE + 60)
    rig.video('bad.mp4', size=500)
    rig.speech.broken = {'bad.mp4'}
    assert rig.bot.sweep() == 1
    for tries in range(1, memory.FAIL_TRIES + 3):
        bad = [c for c in rig.work_calls() if c[0] == 'bad.mp4']
        assert len(bad) == min(tries, memory.FAIL_TRIES)
        rig.world.now += subs.POLL_SEC
        assert rig.bot.sweep() == 0
    report = rig.body(outbox.BENCH_FILE)
    assert report['failed'] == [
        {'path': 'bad.mp4', 'error': 'RuntimeError: cannot decode the file'}
    ]
    assert (report['missing'], report['done']) == (1, 1)
    assert not (rig.watch / 'bad.ru.srt').exists()
    assert not (rig.watch / 'bad.transcript.json').exists()
    assert [i['path'] for i in rig.body(outbox.READY_FILE)['items']] == [
        'good.mp4'
    ]
    kept = json.loads(rig.bot.cfg.state.read_text('utf-8'))
    assert [f['tries'] for f in kept['failed'].values()] == [memory.FAIL_TRIES]


def test_replaced_file_gets_a_fresh_start(tmp_path: Path) -> None:
    """A video that failed for good is tried again once it is another file."""
    rig = _rig(tmp_path, SUBS_MODEL=SMALL)
    rig.video('good.mp4', size=10)
    rig.video('bad.mp4', size=500)
    rig.speech.broken = {'bad.mp4'}
    for _ in range(memory.FAIL_TRIES + 1):
        rig.bot.sweep()
        rig.world.now += subs.POLL_SEC
    rig.speech.broken = set()
    assert rig.bot.sweep() == 0
    rig.video('bad.mp4', size=501)
    assert rig.bot.sweep() == 1
    assert rig.body(outbox.BENCH_FILE)['failed'] == []


def test_video_that_kills_the_process_counts_as_a_try(tmp_path: Path) -> None:
    """A stale video marker at start is one failed try of that video."""
    rig = _rig(tmp_path, SUBS_MODEL=SMALL)
    rig.video('a.mp4')
    (entry,) = subs.scan(rig.watch) or []
    rig.bot.state.running = memory.Running(SMALL, 'a.mp4', rules.key(entry))
    rig.bot._save()

    again = _rig(tmp_path, SUBS_MODEL=SMALL)
    again.bot.start()
    assert again.bot.state.failed[rules.key(entry)] == memory.Failure(
        'a.mp4', bench.KILLED, 1
    )


def test_bench_run_that_raised_is_recorded_and_retried(tmp_path: Path) -> None:
    """A model that could not start (no network) is measured again later."""
    rig = _rig(tmp_path)
    rig.video('a.mp4')
    rig.speech.broken = {'a.mp4'}
    assert rig.bot.sweep() == 0
    report = rig.body(outbox.BENCH_FILE)
    assert [r['error'] for r in report['runs']] == [
        'RuntimeError: cannot decode the file',
        'RuntimeError: cannot decode the file',
    ]
    assert (report['chosen'], report['reason']) == (None, bench.PENDING)
    rig.speech.broken = set()
    rig.world.now += subs.POLL_SEC
    assert rig.bot.sweep() == 1
    assert rig.body(outbox.BENCH_FILE)['chosen'] == LARGE


def test_loop_survives_a_failed_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass that raises is logged; the daemon sleeps and goes on."""
    rig = _rig(tmp_path)
    naps: list[float] = []

    def sweep() -> int:
        msg = 'disk gone'
        raise OSError(msg)

    def sleep(sec: float) -> None:
        naps.append(sec)
        if len(naps) == len(bench.MODELS):
            raise Stop

    monkeypatch.setattr(rig.bot, 'sweep', sweep)
    monkeypatch.setattr(
        rig.bot,
        'deps',
        subs.SubsDeps(
            speech=rig.speech,
            duration=rig.world.duration,
            host=rig.world.host,
            sleep=sleep,
        ),
    )
    with pytest.raises(Stop):
        rig.bot.loop()
    assert naps == [subs.POLL_SEC, subs.POLL_SEC]


def test_host_facts_and_probe_degrade_without_the_tools(
    tmp_path: Path,
) -> None:
    """No ffprobe result for a non-video; ``/proc`` or not, facts come back."""
    assert subs.probe_duration(tmp_path / 'absent.mp4') is None
    assert subs.read_host().cores >= 1
    assert subs.top_dirs(tmp_path / 'absent') == []
    assert subs.scan(tmp_path / 'absent') is None
