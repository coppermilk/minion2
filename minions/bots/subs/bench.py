# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The measurement of the NAS: how fast it transcribes, which model to use.

Before real work the bot transcribes the shortest video with ``small`` and
then with ``large-v3`` and notes the seconds spent per second of video.
A model is never loaded into too little memory, and a model that was
killed mid-run (out of memory, a restart) is never tried again on its own.
The choice and its reason go to the site, so nothing is decided silently.

Pure, no I/O: ``main.py`` reads ``/proc``, runs the model and keeps time.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping
    from collections.abc import Sequence

SMALL = 'small'
LARGE = 'large-v3'
MODELS = (SMALL, LARGE)
"""The models measured, in this order: the light one first."""
AUTO = 'auto'
"""``SUBS_MODEL`` value that leaves the choice to the measurement."""
NEED_MB = {SMALL: 1500, LARGE: 4500}
"""Available memory a model needs before it is loaded."""
MAX_RATIO = 60.0
"""Seconds per second of video ``large-v3`` may cost: a minute an hour."""
KILLED = 'killed'
"""A run the process did not survive."""
SKIPPED_MEMORY = 'skipped: memory'
"""A run not started: too little memory to load the model."""
RUN_TRIES = 3
"""How many times a run that raised is measured before it is left."""
PROBE_MAX = 12
"""How many of the smallest videos are probed for the shortest one."""

FORCED = 'forced'
PENDING = 'bench-pending'
NO_VIDEO = 'no-video'
NO_FOLDER = 'no-folder'
LOW_MEMORY = 'low-memory'
"""Reason codes of the choice (short ASCII, the site keeps them as is)."""

_KB_IN_MB = 1024


@dataclass(frozen=True)
class Host:
    """What the machine is, as ``/proc`` tells it."""

    cpu: str
    cores: int
    ram_mb: int
    ram_free_mb: int


@dataclass(frozen=True)
class Sample:
    """The video the models are measured on."""

    rel: str
    duration_s: float | None = None


@dataclass(frozen=True)
class Run:
    """One model's measurement; ``error`` set when there is no number."""

    model: str
    file: str | None = None
    duration_s: float | None = None
    seconds: float | None = None
    ratio: float | None = None
    error: str | None = None
    tries: int = 1


@dataclass(frozen=True)
class Choice:
    """The model the bot works with (None -- it waits) and why."""

    model: str | None
    reason: str


def cpu_model(cpuinfo: str) -> str:
    """Return the processor's name from ``/proc/cpuinfo`` ('' if absent)."""
    for row in cpuinfo.splitlines():
        name, _, value = row.partition(':')
        if name.strip().lower() == 'model name' and value.strip():
            return ' '.join(value.split())
    return ''


def mem_mb(meminfo: str, field: str) -> int:
    """Return one ``/proc/meminfo`` field in megabytes (0 if absent)."""
    for row in meminfo.splitlines():
        name, _, value = row.partition(':')
        digits = value.strip().split(' ')[0]
        if name.strip() == field and digits.isdigit():
            return int(digits) // _KB_IN_MB
    return 0


def host(cpuinfo: str, meminfo: str, cores: int) -> Host:
    """Build the machine's facts from the two ``/proc`` texts."""
    return Host(
        cpu=cpu_model(cpuinfo),
        cores=max(1, cores),
        ram_mb=mem_mb(meminfo, 'MemTotal'),
        ram_free_mb=mem_mb(meminfo, 'MemAvailable'),
    )


def threads(cores: int) -> int:
    """Return how many threads the model gets: half the cores, one at least."""
    return max(1, cores // 2)


def need_mb(model: str) -> int:
    """Return the memory a model needs; an unknown one counts as the big."""
    return NEED_MB.get(model, NEED_MB[LARGE])


def memory_error(model: str, free_mb: int) -> str | None:
    """Return why the model must not be loaded now, or None when it fits."""
    need = need_mb(model)
    if free_mb >= need:
        return None
    return f'{SKIPPED_MEMORY} ({free_mb} MB free, {need} MB needed)'


def shortest(probed: Sequence[tuple[str, float | None]]) -> Sample | None:
    """Pick the video to measure on from ``(path, duration)`` pairs.

    The shortest one ffprobe could read; when it read none, the first
    pair -- the caller lists the smallest file first.
    """
    real = [(rel, sec) for rel, sec in probed if sec is not None and sec > 0]
    if real:
        rel, sec = min(real, key=lambda pair: (pair[1], pair[0]))
        return Sample(rel, sec)
    return Sample(probed[0][0]) if probed else None


def measured(model: str, sample: Sample, seconds: float) -> Run:
    """Return the run of a model that finished in ``seconds``."""
    length = sample.duration_s
    return Run(
        model=model,
        file=sample.rel,
        duration_s=None if length is None else round(length, 1),
        seconds=round(seconds, 1),
        ratio=round(seconds / length, 2) if length else None,
    )


def unmeasured(model: str, sample: Sample | None, error: str) -> Run:
    """Return the run of a model that gave no number, with the reason."""
    return Run(
        model=model,
        file=sample.rel if sample else None,
        duration_s=sample.duration_s if sample else None,
        error=error,
    )


def again(old: Run | None, new: Run) -> Run:
    """Return ``new`` counting the tries the model already had."""
    tries = old.tries + 1 if old is not None and old.error else 1
    return replace(new, tries=tries)


def _final(run: Run) -> bool:
    """Tell whether the run is never measured again on its own."""
    error = run.error
    if not error or error == KILLED or error.startswith(SKIPPED_MEMORY):
        return True
    return run.tries >= RUN_TRIES


def pending(runs: Mapping[str, Run]) -> list[str]:
    """Return the models still to measure, the light one first."""
    return [m for m in MODELS if m not in runs or not _final(runs[m])]


def _cause(run: Run) -> str:
    """Name why a run does not let its model be chosen."""
    error = run.error or ''
    if error.startswith(SKIPPED_MEMORY):
        return 'memory'
    if error:
        return KILLED if error == KILLED else 'error'
    return 'slow' if run.ratio is not None else 'unmeasured'


def _good(run: Run, max_ratio: float | None = None) -> bool:
    """Tell whether the model ran, and no slower than ``max_ratio``."""
    if run.error:
        return False
    return max_ratio is None or (
        run.ratio is not None and run.ratio <= max_ratio
    )


def choose(
    forced: str, runs: Mapping[str, Run], *, video: bool = True
) -> Choice:
    """Return the model to work with and the reason.

    An explicit ``SUBS_MODEL`` wins. Otherwise ``large-v3`` when it ran no
    slower than ``MAX_RATIO``, else ``small`` when it ran, else none: the
    bot reports and waits. ``video`` -- whether there was a video to
    measure on.
    """
    if forced and forced != AUTO:
        return Choice(forced, FORCED)
    if pending(runs):
        return Choice(None, PENDING if video else NO_VIDEO)
    large, small = runs[LARGE], runs[SMALL]
    if _good(large, MAX_RATIO):
        return Choice(LARGE, f'{LARGE}-ok')
    if _good(small):
        return Choice(SMALL, f'{LARGE}-{_cause(large)}')
    return Choice(None, f'{SMALL}-{_cause(small)}')
