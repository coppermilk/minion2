# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""What the bot remembers between passes and restarts: one JSON file.

The measurement's runs (so it is made once), the run that is going on
(written BEFORE a model is started and cleared after it: a marker found
at start means that run was killed), the videos that failed and how many
times, and the last texts for the site.

Which video is done is NOT kept here: the subtitles next to the video say
so. Pure, no I/O: ``main.py`` reads and writes the file.
"""

from __future__ import annotations

from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import field
from typing import Any

from minions.bots.subs.bench import KILLED
from minions.bots.subs.bench import Run
from minions.bots.subs.bench import Sample
from minions.bots.subs.bench import again
from minions.bots.subs.bench import unmeasured

STATE_FILE = 'subs.json'
STATE_VERSION = 1
FAIL_TRIES = 3
"""How many times a video is tried before it is left alone."""
READY_ITEMS = 30
"""How many of the last texts are kept for the site."""


@dataclass(frozen=True)
class Running:
    """The run that is going on: a measurement, or one video's text."""

    model: str
    rel: str
    key: str = ''  # '' -- a measurement, else the video's key


@dataclass(frozen=True)
class Failure:
    """A video that could not be transcribed, and how often it was tried."""

    path: str
    error: str
    tries: int = 1


@dataclass
class State:
    """Everything the state file holds."""

    runs: dict[str, Run] = field(default_factory=dict)
    running: Running | None = None
    failed: dict[str, Failure] = field(default_factory=dict)
    ready: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def load(cls, raw: object) -> State:
        """Read the file's JSON; anything unreadable starts empty.

        An empty state only costs the measurement again: the videos that
        are done carry their subtitles.
        """
        if not isinstance(raw, dict):
            return cls()
        runs = [r for r in map(_run, _values(raw.get('runs'))) if r]
        return cls(
            runs={r.model: r for r in runs},
            running=_running(raw.get('running')),
            failed={
                k: f
                for k, v in _pairs(raw.get('failed'))
                if (f := _failure(v))
            },
            ready=[r for r in _values(raw.get('ready')) if _is_item(r)],
        )

    def dump(self) -> dict[str, object]:
        """Return the state as the JSON the file holds."""
        return {
            'v': STATE_VERSION,
            'runs': [asdict(r) for r in self.runs.values()],
            'running': asdict(self.running) if self.running else None,
            'failed': {k: asdict(f) for k, f in self.failed.items()},
            'ready': self.ready,
        }


def _values(raw: object) -> list[Any]:
    """Read a JSON list; anything else is empty."""
    return raw if isinstance(raw, list) else []


def _pairs(raw: object) -> list[tuple[str, Any]]:
    """Read a JSON object's pairs; anything else is empty."""
    return list(raw.items()) if isinstance(raw, dict) else []


def _is_item(raw: object) -> bool:
    """Tell whether a kept text has the key it is told apart by."""
    return isinstance(raw, dict) and isinstance(raw.get('key'), str)


def _number(raw: object) -> float | None:
    """Read a JSON number; anything else is None."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw)


def _text(raw: object) -> str | None:
    """Read a JSON string; anything else is None."""
    return raw if isinstance(raw, str) else None


def _tries(raw: object) -> int:
    """Read a count of tries; anything else is one."""
    return max(1, int(_number(raw) or 1))


def _run(raw: object) -> Run | None:
    """Read one measurement run; None when it names no model."""
    if not isinstance(raw, dict) or not _text(raw.get('model')):
        return None
    return Run(
        model=raw['model'],
        file=_text(raw.get('file')),
        duration_s=_number(raw.get('duration_s')),
        seconds=_number(raw.get('seconds')),
        ratio=_number(raw.get('ratio')),
        error=_text(raw.get('error')),
        tries=_tries(raw.get('tries')),
    )


def _running(raw: object) -> Running | None:
    """Read the marker of a run that was going on; None when there is none."""
    if not isinstance(raw, dict) or not _text(raw.get('model')):
        return None
    return Running(
        model=raw['model'],
        rel=_text(raw.get('rel')) or '',
        key=_text(raw.get('key')) or '',
    )


def _failure(raw: object) -> Failure | None:
    """Read one failed video; None when it has no path."""
    if not isinstance(raw, dict) or not _text(raw.get('path')):
        return None
    return Failure(
        path=raw['path'],
        error=_text(raw.get('error')) or 'error',
        tries=_tries(raw.get('tries')),
    )


def fail(state: State, video: Running, error: str) -> Failure:
    """Count one more failed try of the video and return what is kept."""
    old = state.failed.pop(video.key, None)
    kept = Failure(video.rel, error, (old.tries if old else 0) + 1)
    state.failed[video.key] = kept
    return kept


def recover(state: State) -> str:
    """Settle the marker a killed run left; return what it was ('' if none).

    A killed measurement is recorded as ``killed`` and never repeated on
    its own. A killed video counts as one failed try, so a video that
    takes the process down every time is left after ``FAIL_TRIES``.
    """
    marker = state.running
    if marker is None:
        return ''
    state.running = None
    if marker.key:
        fail(state, marker, KILLED)
        return f'video {marker.rel} ({marker.model})'
    old = state.runs.get(marker.model)
    sample = Sample(marker.rel) if marker.rel else None
    state.runs[marker.model] = again(
        old, unmeasured(marker.model, sample, KILLED)
    )
    return f'bench {marker.model}'


def given_up(state: State) -> frozenset[str]:
    """Return the keys of the videos that failed for good."""
    return frozenset(
        k for k, f in state.failed.items() if f.tries >= FAIL_TRIES
    )


def forget(state: State, live: frozenset[str]) -> None:
    """Drop the failures of videos the folder no longer holds."""
    state.failed = {k: f for k, f in state.failed.items() if k in live}


def remember(state: State, item: dict[str, Any]) -> None:
    """Put a new text first; the same video's older text is replaced."""
    rest = [r for r in state.ready if r.get('key') != item['key']]
    state.ready = [item, *rest][:READY_ITEMS]
    state.failed.pop(str(item['key']), None)
