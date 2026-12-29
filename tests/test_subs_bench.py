# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""subs bot: the measurement of the NAS and the choice of model (task 850)."""

from __future__ import annotations

import pytest

from minions.bots.subs import bench
from minions.bots.subs import state as memory
from minions.bots.subs.bench import LARGE
from minions.bots.subs.bench import SMALL
from minions.bots.subs.bench import Run
from minions.bots.subs.bench import Sample

CPUINFO = (
    'processor\t: 0\n'
    'model name\t: Intel(R) Celeron(R) J4125 CPU @  2.00GHz\n'
    'processor\t: 1\n'
    'model name\t: Intel(R) Celeron(R) J4125 CPU @  2.00GHz\n'
)
MEMINFO = (
    'MemTotal:        7987200 kB\n'
    'MemFree:          204800 kB\n'
    'MemAvailable:    5324800 kB\n'
)
CORES = 4
RAM_MB = 7800
FREE_MB = 5200
SAMPLE = Sample('clip.mp4', 61.2)
OK_SMALL = Run(SMALL, 'clip.mp4', 61.2, 140.0, 2.29)
OK_LARGE = Run(LARGE, 'clip.mp4', 61.2, 900.0, 14.71)
RAISED = 'RuntimeError: decode'
MEMORY = f'{bench.SKIPPED_MEMORY} (1200 MB free, 4500 MB needed)'


def _runs(*runs: Run) -> dict[str, Run]:
    return {r.model: r for r in runs}


def test_host_facts_come_from_proc_texts() -> None:
    """Processor name, core count and both memory figures in megabytes."""
    got = bench.host(CPUINFO, MEMINFO, CORES)
    assert got == bench.Host(
        'Intel(R) Celeron(R) J4125 CPU @ 2.00GHz', CORES, RAM_MB, FREE_MB
    )


def test_unreadable_proc_gives_empty_facts() -> None:
    """No text: no name and no memory -- and so no model is loaded."""
    got = bench.host('', '', 0)
    assert got == bench.Host('', 1, 0, 0)
    assert bench.memory_error(SMALL, got.ram_free_mb)


@pytest.mark.parametrize(('cores', 'want'), [(1, 1), (2, 1), (4, 2), (9, 4)])
def test_model_gets_half_the_cores(cores: int, want: int) -> None:
    """Half the cores, one at least."""
    assert bench.threads(cores) == want


@pytest.mark.parametrize(
    ('model', 'free', 'fits'),
    [
        (SMALL, 1500, True),
        (SMALL, 1499, False),
        (LARGE, 4500, True),
        (LARGE, 4499, False),
        ('medium', 4499, False),
        ('medium', 4500, True),
    ],
)
def test_memory_gate(model: str, free: int, fits: bool) -> None:  # noqa: FBT001
    """A model loads only into enough memory; an unknown one needs the most.

    (FBT001: ``fits`` is a column of the table, not a mode switch.)
    """
    error = bench.memory_error(model, free)
    assert (error is None) is fits
    if error:
        assert error.startswith(bench.SKIPPED_MEMORY)
        assert str(free) in error
        assert str(bench.need_mb(model)) in error


def test_shortest_real_video_is_the_sample() -> None:
    """The shortest probed one; unreadable and zero-length do not count."""
    probed = [('a.mp4', None), ('b.mp4', 30.0), ('c.mp4', 12.5), ('d.mp4', 0)]
    assert bench.shortest(probed) == Sample('c.mp4', 12.5)


def test_no_probed_video_falls_back_to_the_smallest_file() -> None:
    """Nothing probed: the first pair (the caller lists by size)."""
    assert bench.shortest([('a.mp4', None), ('b.mp4', None)]) == Sample(
        'a.mp4'
    )
    assert bench.shortest([]) is None


def test_measured_run_has_the_ratio_to_two_decimals() -> None:
    """Seconds spent per second of video."""
    assert bench.measured(SMALL, SAMPLE, 140.04) == OK_SMALL
    blind = bench.measured(SMALL, Sample('clip.mp4'), 140.0)
    assert blind.ratio is None
    assert blind.error is None


def test_nothing_measured_leaves_both_models_pending() -> None:
    """The light model is measured first."""
    assert bench.pending({}) == [SMALL, LARGE]
    assert bench.pending(_runs(OK_SMALL)) == [LARGE]
    assert bench.pending(_runs(OK_SMALL, OK_LARGE)) == []


@pytest.mark.parametrize('error', [bench.KILLED, MEMORY])
def test_killed_and_memory_runs_are_never_repeated(error: str) -> None:
    """Neither is tried again on its own."""
    runs = _runs(OK_SMALL, Run(LARGE, error=error))
    assert bench.pending(runs) == []


def test_a_run_that_raised_is_repeated_a_few_times_only() -> None:
    """A failed download may pass later; after ``RUN_TRIES`` it is left."""
    run: Run | None = None
    for tries in range(1, bench.RUN_TRIES + 1):
        run = bench.again(run, bench.unmeasured(LARGE, SAMPLE, RAISED))
        assert run.tries == tries
        left = bench.pending(_runs(OK_SMALL, run))
        assert left == ([LARGE] if tries < bench.RUN_TRIES else [])


def test_an_explicit_model_wins() -> None:
    """``SUBS_MODEL`` other than auto is used whatever was measured."""
    assert bench.choose('medium', {}) == bench.Choice('medium', bench.FORCED)
    forced = bench.choose(SMALL, _runs(OK_SMALL, OK_LARGE))
    assert forced == bench.Choice(SMALL, bench.FORCED)


def test_auto_waits_for_the_measurement() -> None:
    """Not measured yet: no model; without a video the reason says so."""
    assert bench.choose(bench.AUTO, {}) == bench.Choice(None, bench.PENDING)
    assert bench.choose('', _runs(OK_SMALL)) == bench.Choice(
        None, bench.PENDING
    )
    assert bench.choose(bench.AUTO, {}, video=False) == bench.Choice(
        None, bench.NO_VIDEO
    )


def test_auto_takes_large_when_it_is_fast_enough() -> None:
    """A ratio up to ``MAX_RATIO`` (a minute of video an hour) is fine."""
    edge = Run(LARGE, 'clip.mp4', 61.2, 3672.0, bench.MAX_RATIO)
    for large in (OK_LARGE, edge):
        got = bench.choose(bench.AUTO, _runs(OK_SMALL, large))
        assert got == bench.Choice(LARGE, 'large-v3-ok')


@pytest.mark.parametrize(
    ('large', 'reason'),
    [
        (Run(LARGE, 'clip.mp4', 61.2, 3700.0, 60.46), 'large-v3-slow'),
        (Run(LARGE, 'clip.mp4', None, 3700.0, None), 'large-v3-unmeasured'),
        (Run(LARGE, error=MEMORY), 'large-v3-memory'),
        (Run(LARGE, error=bench.KILLED), 'large-v3-killed'),
        (Run(LARGE, error=RAISED, tries=bench.RUN_TRIES), 'large-v3-error'),
    ],
)
def test_auto_falls_back_to_small_with_the_reason(
    large: Run, reason: str
) -> None:
    """Large too slow, skipped, killed or broken: small, and why."""
    got = bench.choose(bench.AUTO, _runs(OK_SMALL, large))
    assert got == bench.Choice(SMALL, reason)


@pytest.mark.parametrize(
    ('small', 'reason'),
    [
        (Run(SMALL, error=MEMORY), 'small-memory'),
        (Run(SMALL, error=bench.KILLED), 'small-killed'),
        (Run(SMALL, error=RAISED, tries=bench.RUN_TRIES), 'small-error'),
    ],
)
def test_auto_chooses_nothing_when_small_did_not_run(
    small: Run, reason: str
) -> None:
    """No usable model: the bot reports the reason and waits."""
    got = bench.choose(bench.AUTO, _runs(small, Run(LARGE, error=MEMORY)))
    assert got == bench.Choice(None, reason)


def test_stale_bench_marker_means_the_run_was_killed() -> None:
    """A marker found at start: that model is recorded killed, for good."""
    kept = memory.State(
        runs=_runs(OK_SMALL), running=memory.Running(LARGE, 'clip.mp4')
    )
    assert memory.recover(kept) == 'bench large-v3'
    assert kept.running is None
    assert kept.runs[LARGE] == Run(LARGE, 'clip.mp4', error=bench.KILLED)
    assert bench.pending(kept.runs) == []
    assert bench.choose(bench.AUTO, kept.runs) == bench.Choice(
        SMALL, 'large-v3-killed'
    )
    assert memory.recover(kept) == ''


def test_stale_video_marker_counts_as_a_failed_try() -> None:
    """A video that takes the process down every time is left after three."""
    kept = memory.State()
    for tries in range(1, memory.FAIL_TRIES + 1):
        assert memory.given_up(kept) == frozenset()
        kept.running = memory.Running(SMALL, 'bad.mp4', 'k1')
        assert memory.recover(kept).startswith('video bad.mp4')
        assert kept.failed['k1'] == memory.Failure(
            'bad.mp4', bench.KILLED, tries
        )
    assert memory.given_up(kept) == frozenset({'k1'})


def test_state_survives_the_file_and_garbage_starts_empty() -> None:
    """What is dumped loads back equal; anything else is an empty state."""
    kept = memory.State(
        runs=_runs(OK_SMALL, Run(LARGE, error=MEMORY)),
        running=memory.Running(SMALL, 'a.mp4', 'k2'),
        failed={'k1': memory.Failure('bad.mp4', RAISED, 2)},
        ready=[{'key': 'k3', 'cues': []}],
    )
    assert memory.State.load(kept.dump()) == kept
    assert kept.dump()['v'] == memory.STATE_VERSION
    for junk in (None, [], 'x', {'runs': 'x', 'failed': [], 'ready': [1]}):
        assert memory.State.load(junk) == memory.State()


def test_ready_keeps_the_newest_first_and_one_text_per_video() -> None:
    """A text made again replaces the old one; the list is capped."""
    kept = memory.State(failed={'k0': memory.Failure('a.mp4', RAISED)})
    for n in range(memory.READY_ITEMS + 2):
        memory.remember(kept, {'key': f'k{n}', 'n': n})
    memory.remember(kept, {'key': 'k5', 'n': 'again'})
    assert len(kept.ready) == memory.READY_ITEMS
    assert kept.ready[0] == {'key': 'k5', 'n': 'again'}
    assert [r['key'] for r in kept.ready].count('k5') == 1
    assert 'k0' not in kept.failed


def test_failures_of_vanished_videos_are_forgotten() -> None:
    """A video that left the folder leaves the failed list too."""
    kept = memory.State(
        failed={
            'k1': memory.Failure('a.mp4', RAISED),
            'k2': memory.Failure('b.mp4', RAISED),
        }
    )
    memory.forget(kept, frozenset({'k2'}))
    assert list(kept.failed) == ['k2']
