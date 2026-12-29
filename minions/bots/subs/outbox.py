# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The two files the bot puts into the outbox for the site.

``subs-ready.json`` -- the text of the last transcribed videos;
``subs-bench.json`` -- what the NAS is, how fast it transcribes, which
model was chosen and why, and the state of the watched folder. nas-update
relays every ``<kind>.json`` of the outbox when its meaning changes
(``generated_at`` is not part of the meaning), and the site's inbox checks
each field (daetotyoma.com ``shared/nas-subs.mjs``, task 850): a field out
of format refuses the whole file, so everything is cut to the site's
limits here.

Pure, no I/O: ``main.py`` writes the files.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING
from typing import Any

if TYPE_CHECKING:
    from collections.abc import Sequence

    from minions.bots.subs.bench import Choice
    from minions.bots.subs.bench import Host
    from minions.bots.subs.bench import Run
    from minions.bots.subs.cues import Cue
    from minions.bots.subs.rules import Entry
    from minions.bots.subs.state import Failure

READY_FILE = 'subs-ready.json'
BENCH_FILE = 'subs-bench.json'
BODY_VERSION = 1
STAMP = 'generated_at'
"""The time of a file; nas-update leaves it out of the file's meaning."""

READY_CHARS = 60000
"""The size of ``subs-ready`` (the site and nas-update allow 64000)."""
READY_ITEMS = 30
CUES_MAX = 400
CUE_CHARS = 200
PATH_CHARS = 300
TITLE_CHARS = 200
BENCH_CHARS = 15000
"""The size of ``subs-bench`` (the site's default body limit is 16000)."""
DIRS_MAX = 50
NAME_CHARS = 120
FAILED_MAX = 10
RUNS_MAX = 8
WORD_CHARS = 40
ALIKE = 'outbox'
"""A folder with this in its name may be the watched one, misnamed."""

EMPTY = 'empty'
SPARSE = 'sparse'
CUT = 'cut'
DROPPED = 'dropped:'

_CONTROL = re.compile(r'[\x00-\x1f\x7f]+')
_NOT_WORD = re.compile(r'[^A-Za-z0-9._:-]+')
_CUT_STEP = 10


@dataclass(frozen=True)
class Done:
    """One video's finished text, as the cutting returned it."""

    cues: Sequence[Cue]
    flags: Sequence[str]
    model: str
    at: float  # when it was transcribed
    duration_s: float | None = None
    language: str = 'ru'


@dataclass(frozen=True)
class Watch:
    """What a look at the watched folder found."""

    path: str
    found: bool
    dirs: Sequence[str] = ()  # the data root's folders, when not found
    videos: int | None = None
    missing: int | None = None


@dataclass(frozen=True)
class Report:
    """Everything ``subs-bench`` tells."""

    watch: Watch
    choice: Choice
    host: Host | None = None
    runs: Sequence[Run] = ()
    failed: Sequence[Failure] = ()


def iso(ts: float) -> str:
    """Return a unix time as an ISO-8601 UTC string (second precision)."""
    return datetime.fromtimestamp(ts, tz=UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def units(value: object) -> int:
    """Length of ``value`` as compact JSON in UTF-16 units.

    That is ``JSON.stringify(value).length`` in JavaScript -- how the site
    and nas-update measure a body against its limit.
    """
    text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    return len(text.encode('utf-16-le')) // 2


def clip(text: str, limit: int) -> str:
    """Cut ``text`` to ``limit`` UTF-16 units (a split pair is dropped)."""
    raw = text.encode('utf-16-le', 'surrogatepass')[: limit * 2]
    return raw.decode('utf-16-le', 'ignore')


def line(text: str, limit: int) -> str:
    """Return ``text`` as one line of at most ``limit`` characters."""
    return clip(_CONTROL.sub(' ', text).strip(), limit).strip()


def word(text: str) -> str:
    """Return ``text`` as a short code of letters, digits and ``._:-``."""
    return _NOT_WORD.sub('-', text.strip())[:WORD_CHARS]


def site_flags(flags: Sequence[str]) -> list[str]:
    """Return the cutting's flags in the form the site's inbox accepts.

    ``dropped:credit,no-speech`` becomes one flag per kind: a comma is not
    a character of the site's flag.
    """
    out: list[str] = []
    for flag in flags:
        if flag.startswith(DROPPED):
            kinds = flag[len(DROPPED) :].split(',')
            out += [word(DROPPED + kind) for kind in kinds if kind]
        else:
            out.append(word(flag))
    return [f for f in out if f]


def quality(cues: Sequence[Cue], flags: Sequence[str]) -> str:
    """Grade a text as the site does: no cues, a thin text, or fine."""
    if not cues:
        return EMPTY
    return 'review' if SPARSE in flags else 'ok'


def _rows(cues: Sequence[Cue]) -> list[list[Any]]:
    """Return the cues as ``[start, end, text]``, the text on one line."""
    rows = [
        [round(c['start'], 3), round(c['end'], 3), line(c['text'], CUE_CHARS)]
        for c in cues
    ]
    return [row for row in rows if row[2]]


def item(video: Entry, done: Done, key: str) -> dict[str, Any]:
    """Build one video's entry of ``subs-ready``."""
    flags = site_flags(done.flags)
    if not done.cues:
        flags.append(EMPTY)
    if len(done.cues) > CUES_MAX:
        flags.append(CUT)
    return {
        'key': key,
        'path': clip(_CONTROL.sub(' ', video.rel), PATH_CHARS),
        'title': line(video.stem, TITLE_CHARS) or '-',
        'date': iso(video.mtime)[:10],
        'duration_s': _seconds(done.duration_s),
        'model': word(done.model),
        'language': word(done.language),
        'quality': quality(done.cues, done.flags),
        'flags': flags,
        'words': sum(len(c['text'].split()) for c in done.cues),
        'cues': _rows(done.cues[:CUES_MAX]),
        'at': iso(done.at),
    }


def _seconds(value: float | None) -> float | None:
    """Round a length in seconds; nothing measured stays None."""
    return round(value, 1) if value else None


def _shorten(entry: dict[str, Any]) -> dict[str, Any]:
    """Return the entry with its last cues cut off and the ``cut`` flag."""
    cues = entry['cues']
    keep = len(cues) - max(1, len(cues) // _CUT_STEP)
    flags = entry['flags'] if CUT in entry['flags'] else [*entry['flags'], CUT]
    return {**entry, 'cues': cues[:keep], 'flags': flags}


def ready_body(items: Sequence[dict[str, Any]], now: float) -> dict[str, Any]:
    """Build ``subs-ready``: the last texts, the newest first.

    While the body is over ``READY_CHARS`` the oldest text is left out; a
    single text that is too long by itself loses its last cues.
    """
    rows = list(items[:READY_ITEMS])
    out: dict[str, Any] = {
        'v': BODY_VERSION,
        STAMP: iso(now),
        'items': rows,
    }
    while units(out) > READY_CHARS and len(rows) > 1:
        rows.pop()
    while units(out) > READY_CHARS and rows and rows[0]['cues']:
        rows[0] = _shorten(rows[0])
    return out


def _run_row(run: Run) -> dict[str, Any]:
    """Return one measurement run as the site stores it."""
    return {
        'model': word(run.model),
        'file': line(run.file or '', PATH_CHARS) or None,
        'duration_s': run.duration_s,
        'seconds': run.seconds,
        'ratio': run.ratio,
        'error': line(run.error or '', NAME_CHARS) or None,
    }


def _failed_rows(failed: Sequence[Failure]) -> list[dict[str, str]]:
    """Return the last failed videos, the newest first."""
    rows = [
        {
            'path': line(f.path, PATH_CHARS) or '-',
            'error': line(f.error, NAME_CHARS) or 'error',
        }
        for f in reversed(failed)
    ]
    return rows[:FAILED_MAX]


def _folder(watch: Watch) -> dict[str, Any]:
    """Return what the look at the folder found.

    A folder that is not there comes with the names around it, so the
    right one is found from the site: ``dirs`` -- the data root's folders,
    ``alike`` -- those of them that look like the watched one.
    """
    out: dict[str, Any] = {
        'watch': line(watch.path, PATH_CHARS),
        'found': watch.found,
    }
    if not watch.found:
        names = [n for d in watch.dirs if (n := line(d, NAME_CHARS))]
        out['dirs'] = names[:DIRS_MAX]
        out['alike'] = [n for n in names if ALIKE in n.lower()][:DIRS_MAX]
    done = None
    if watch.videos is not None and watch.missing is not None:
        done = watch.videos - watch.missing
    out.update(videos=watch.videos, missing=watch.missing, done=done)
    return out


def _machine(host: Host | None) -> dict[str, Any]:
    """Return the machine's facts; not measured stays None."""
    if host is None:
        return {
            'cpu': None,
            'cores': None,
            'ram_mb': None,
            'ram_free_mb': None,
        }
    return {
        'cpu': line(host.cpu, NAME_CHARS) or None,
        'cores': host.cores,
        'ram_mb': host.ram_mb,
        'ram_free_mb': host.ram_free_mb,
    }


def bench_body(report: Report, now: float) -> dict[str, Any]:
    """Build ``subs-bench``; over ``BENCH_CHARS`` the long lists shrink."""
    out: dict[str, Any] = {'v': BODY_VERSION, STAMP: iso(now)}
    out.update(_folder(report.watch))
    out['failed'] = _failed_rows(report.failed)
    out.update(_machine(report.host))
    out['runs'] = [_run_row(r) for r in report.runs][:RUNS_MAX]
    chosen = report.choice.model
    out['chosen'] = word(chosen) if chosen else None
    out['reason'] = word(report.choice.reason) or None
    for name in ('dirs', 'alike', 'failed'):
        while units(out) > BENCH_CHARS and out.get(name):
            out[name].pop()
    return out


def same(old: object, body: dict[str, Any]) -> bool:
    """Tell whether a file's JSON differs from ``body`` by time only."""
    if not isinstance(old, dict):
        return False
    return {**old, STAMP: ''} == {**body, STAMP: ''}
