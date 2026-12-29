# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""subs bot: every finished video without subtitles gets them (task 850).

    python -m minions.bots.subs.main

A daemon over one watched folder (``SUBS_WATCH``, ``<DRIVE>/_outbox`` by
default). Each pass it lists the folder and, for every video with no
subtitles next to it (``rules``), the oldest first and one at a time:
Whisper hears the speech, the site's cutting rules (``cues``) cut it, and
``<video>.ru.srt`` plus the transcript JSON land next to the video. The
text also goes to the outbox (``outbox``: ``subs-ready.json``), from where
nas-update relays it to the site.

Before real work the NAS is measured once (``bench``) and the result --
with the chosen model and the reason -- is ``subs-bench.json``. A watched
folder that is not there is reported too, with the names of the folders
around it; the bot keeps polling, the folder may appear.

Not a belt: like the batch bots it works on a whole folder and drives the
adapters directly (BLUEPRINT 9). The loop of ``SubsBot.loop`` is this
daemon's drain; every pass inside it is bounded.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import logging
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import Protocol

from minion_core.adapters import video
from minion_core.adapters.whisper import SpeechSpec
from minion_core.adapters.whisper import Whisper
from minion_core.kernel import atomic_write
from minion_core.kernel import bot_logger
from minion_core.settings import absolute
from minion_core.settings import load
from minions.bots.subs import bench
from minions.bots.subs import cues as cutting
from minions.bots.subs import outbox
from minions.bots.subs import rules
from minions.bots.subs import state as memory

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator
    from collections.abc import Mapping
    from collections.abc import Sequence

BOT = 'subs'

_LOG = logging.getLogger(BOT)

WATCH_DIR = '_outbox'
"""The watched folder under ``DRIVE`` when ``SUBS_WATCH`` is not set: the name
it has on the NAS (the bot's first report named the folders it saw)."""
OUTBOX_HOME = 'aggregator'
"""The bot whose state dir holds the outbox (the userbot's service dir)."""
OUTBOX_DIR = 'outbox'
"""The one directory nas-update relays to the site, shared with the
userbot (``minions/userbot/glue/tgedit.py``)."""
POLL_SEC = 300.0
POLL_MIN_SEC = 10.0
"""The shortest pause between passes: a typo must not make a tight loop."""
DIAG_SEC = 24 * 3600.0
"""How often the machine's facts are read anew."""
SCAN_MAX = 50000
"""Files one listing of the watched folder reads at most (bounded scan)."""
DIRS_MAX = 1000
"""Folder names of the data root one diagnosis reads at most."""
PROBE_TIMEOUT_SEC = 60
ERROR_CHARS = 120
NICE = 19
"""The lowest priority: the NAS has other work."""


@dataclass(frozen=True)
class SubsSettings:
    """The bot's own tunables, read once from the environment."""

    watch: Path
    model: str
    poll_sec: float
    outbox: Path
    settle_sec: float
    root: Path  # the data root: its folders are named when watch is absent
    state: Path  # the bot's state file [STATE]


class Speech(Protocol):
    """What the bot needs of the speech adapter (a test passes a double)."""

    def transcribe(self, path: Path, model: str) -> dict[str, Any]:
        """Return the transcript JSON of the file's speech."""

    def release(self) -> None:
        """Drop the loaded model."""


@dataclass(frozen=True)
class SubsDeps:
    """Everything the bot may reach besides the folders (tests swap it)."""

    speech: Speech
    duration: Callable[[Path], float | None]  # a video's length, or None
    host: Callable[[], bench.Host]
    clock: Callable[[], float] = time.time
    timer: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep


def outbox_dir(env: Mapping[str, str], drive: Path) -> Path:
    """Return the outbox the userbot writes to, by the userbot's own rule.

    ``minions/userbot/core/config.py`` (``live_base``): ``LOCAL_STATE_DIR``,
    else ``AGGREGATOR_STATE_DIR``, else ``<DRIVE>/bots/aggregator``; the
    live profile's outbox is ``outbox/`` in it. ``SUBS_OUTBOX`` overrides.
    """
    if env.get('SUBS_OUTBOX'):
        return absolute('SUBS_OUTBOX', env['SUBS_OUTBOX'])
    for name in ('LOCAL_STATE_DIR', 'AGGREGATOR_STATE_DIR'):
        if env.get(name):
            return absolute(name, env[name]) / OUTBOX_DIR
    return drive / 'bots' / OUTBOX_HOME / OUTBOX_DIR


def load_subs(env: Mapping[str, str]) -> SubsSettings:
    """Build the bot's settings; a relative path is refused (REQ-CFG-001)."""
    cfg = load(env)
    watch = env.get('SUBS_WATCH') or str(cfg.drive / WATCH_DIR)
    return SubsSettings(
        watch=absolute('SUBS_WATCH', watch),
        model=(env.get('SUBS_MODEL') or bench.AUTO).strip(),
        poll_sec=max(
            POLL_MIN_SEC, float(env.get('SUBS_POLL_SEC') or POLL_SEC)
        ),
        outbox=outbox_dir(env, cfg.drive),
        settle_sec=float(env.get('SUBS_SETTLE_SEC') or rules.SETTLE_SEC),
        root=cfg.drive,
        state=cfg.state / memory.STATE_FILE,
    )


def _stat(root: Path, path: Path) -> rules.Entry | None:
    """Return one file's listing entry; None when it is gone or no file."""
    try:
        found = path.stat()
    except OSError:
        return None
    rel = path.relative_to(root).as_posix()
    return rules.Entry(rel, found.st_size, found.st_mtime)


def _walk(root: Path) -> Iterator[Path]:
    """Yield the files under ``root``; hidden folders are not entered."""
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(
            d for d in dirs if not d.startswith(rules.HIDDEN_PREFIXES)
        )
        for name in sorted(files):
            yield Path(folder) / name


def scan(root: Path) -> list[rules.Entry] | None:
    """List the watched folder; None when it is not there."""
    if not root.is_dir():
        return None
    paths = itertools.islice(_walk(root), SCAN_MAX)
    return [e for p in paths if p.is_file() and (e := _stat(root, p))]


def top_dirs(root: Path) -> list[str]:
    """Return the names of the folders directly under ``root`` (no files)."""
    try:
        found = sorted(p.name for p in root.iterdir() if p.is_dir())
    except OSError:
        return []
    return found[:DIRS_MAX]


def read_json(path: Path) -> object:
    """Read a JSON file; a missing or broken one is None."""
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def _dump(body: object, indent: int | None = None) -> bytes:
    """Return ``body`` as UTF-8 JSON."""
    return json.dumps(body, ensure_ascii=False, indent=indent).encode('utf-8')


def _reason(exc: BaseException) -> str:
    """Return an error as one short line."""
    text = f'{type(exc).__name__}: {exc}'
    return outbox.line(text, ERROR_CHARS) or type(exc).__name__


def _text(raw: object) -> str:
    """Read a JSON string; anything else is empty."""
    return raw if isinstance(raw, str) else ''


def _length(raw: object) -> float | None:
    """Read a length in seconds; anything else is None."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw) if raw > 0 else None


class SubsBot:
    """The watch daemon: measure once, then give each video its subtitles."""

    def __init__(self, cfg: SubsSettings, deps: SubsDeps) -> None:
        """Bind the settings and the reachable world; read the state file."""
        self.cfg = cfg
        self.deps = deps
        self.state = memory.State.load(read_json(cfg.state))
        self.host: bench.Host | None = None
        self._diag_at: float | None = None
        self._loaded = ''  # the model the adapter holds
        self._sampled = True  # whether there was a video to measure on
        self._blocked = ''  # why work waits though a model is chosen
        self._foreign: set[rules.Entry] = set()  # transcripts not the bot's

    def start(self) -> None:
        """Settle what a killed run left behind (the stale marker)."""
        killed = memory.recover(self.state)
        if killed:
            _LOG.warning('killed run=%s -- not repeated on its own', killed)
            self._save()

    def loop(self) -> None:
        """Pass after pass, forever; a failed pass is logged and retried."""
        while True:
            try:
                self.sweep()
            except Exception:  # noqa: BLE001 -- the daemon's guard: log
                _LOG.exception('pass failed; will retry')
            self.deps.sleep(self.cfg.poll_sec)

    def sweep(self) -> int:
        """Run one pass; return how many videos got their subtitles."""
        self._diagnose(self.deps.clock())
        entries = self._listing()
        if entries is None:
            _LOG.warning('watch folder missing path=%s', self.cfg.watch)
            self._report(None)
            return 0
        live = frozenset(rules.key(v) for v in rules.videos(entries))
        memory.forget(self.state, live)
        self._bench(entries)
        done = self._work(entries)
        self._report(scan(self.cfg.watch))
        return done

    # ---------------------------------------------------------- listing
    def _listing(self) -> list[rules.Entry] | None:
        """List the folder, giving a lone video's transcript back to it."""
        entries = scan(self.cfg.watch)
        if entries is None:
            return None
        moved = [self._untangle(t, entries) for t in rules.tangled(entries)]
        return scan(self.cfg.watch) if any(moved) else entries

    def _untangle(
        self, shared: rules.Entry, entries: Sequence[rules.Entry]
    ) -> bool:
        """Rename a folder transcript the bot wrote for a then-lone video.

        More videos came into the folder since; under the folder's name
        the transcript would pass for the subtitles of them all. A
        transcript somebody else made (no ``video`` field) is left alone.
        """
        if shared in self._foreign:
            return False
        raw = read_json(self.cfg.watch / shared.rel)
        owner = _text(raw.get('video')) if isinstance(raw, dict) else ''
        target = rules.own_transcript_rel(shared, owner, entries)
        if target is None or (self.cfg.watch / target).exists():
            self._foreign.add(shared)
            return False
        (self.cfg.watch / shared.rel).replace(self.cfg.watch / target)
        _LOG.info('transcript renamed %s -> %s', shared.rel, target)
        return True

    # ---------------------------------------------------------- reports
    def _diagnose(self, now: float) -> None:
        """Read the machine's facts at start and then once a day."""
        if self._diag_at is None or now - self._diag_at >= DIAG_SEC:
            self.host = self.deps.host()
            self._diag_at = now

    def _choice(self, *, found: bool) -> bench.Choice:
        """Return the model to work with and the reason, as reported."""
        choice = bench.choose(
            self.cfg.model, self.state.runs, video=self._sampled
        )
        if choice.model is None and not found:
            return bench.Choice(None, bench.NO_FOLDER)
        if choice.model and self._blocked:
            return bench.Choice(choice.model, self._blocked)
        return choice

    def _watch(self, entries: Sequence[rules.Entry] | None) -> outbox.Watch:
        """Return what the listing says about the watched folder."""
        if entries is None:
            return outbox.Watch(
                str(self.cfg.watch), found=False, dirs=top_dirs(self.cfg.root)
            )
        return outbox.Watch(
            str(self.cfg.watch),
            found=True,
            videos=len(rules.videos(entries)),
            missing=len(rules.missing(entries)),
        )

    def _bench_body(
        self, entries: Sequence[rules.Entry] | None
    ) -> dict[str, Any]:
        """Build ``subs-bench`` from what the bot knows now."""
        report = outbox.Report(
            watch=self._watch(entries),
            choice=self._choice(found=entries is not None),
            host=self.host,
            runs=list(self.state.runs.values()),
            failed=list(self.state.failed.values()),
        )
        return outbox.bench_body(report, self.deps.clock())

    def _report(self, entries: Sequence[rules.Entry] | None) -> None:
        """Rewrite ``subs-bench.json`` when its meaning changed.

        nas-update resends a file whose meaning changed, so the free
        memory -- which moves all the time -- is read anew only together
        with a real change, or at the daily diagnosis.
        """
        path = self.cfg.outbox / outbox.BENCH_FILE
        if outbox.same(read_json(path), self._bench_body(entries)):
            return
        self.host = self.deps.host()
        body = self._bench_body(entries)
        atomic_write(path, _dump(body, indent=1))
        _LOG.info(
            'bench written chosen=%s reason=%s',
            body['chosen'],
            body['reason'],
        )

    def _publish(self) -> None:
        """Rewrite ``subs-ready.json`` when its meaning changed."""
        path = self.cfg.outbox / outbox.READY_FILE
        body = outbox.ready_body(self.state.ready, self.deps.clock())
        if outbox.same(read_json(path), body):
            return
        atomic_write(path, _dump(body, indent=1))
        _LOG.info('ready written items=%d', len(body['items']))

    def _save(self) -> None:
        """Persist the state file atomically."""
        atomic_write(self.cfg.state, _dump(self.state.dump()))

    # ------------------------------------------------------------ model
    def _no_room(self, model: str) -> str | None:
        """Return why the model must not be loaded now; None when it may.

        A model the adapter already holds is in memory; another one is
        dropped first, then the available memory is read.
        """
        if self._loaded == model:
            return None
        self.deps.speech.release()
        self._loaded = ''
        return bench.memory_error(model, self.deps.host().ram_free_mb)

    def _hear(self, path: Path, running: memory.Running) -> dict[str, Any]:
        """Transcribe one file; the marker is written before the model runs."""
        self.state.running = running
        self._save()
        self._loaded = ''
        got = self.deps.speech.transcribe(path, running.model)
        self._loaded = running.model
        return got

    # ------------------------------------------------------------ bench
    def _bench(self, entries: Sequence[rules.Entry]) -> None:
        """Measure the models not measured yet, the light one first."""
        todo = bench.pending(self.state.runs)
        if not todo:
            return
        sample = self._sample(entries)
        self._sampled = sample is not None
        if sample is None:
            _LOG.info('bench waits: no video to measure on')
            return
        for model in todo:
            self._measure(model, sample)
            self._report(entries)

    def _sample(self, entries: Sequence[rules.Entry]) -> bench.Sample | None:
        """Pick the shortest real video among the smallest files."""
        now = self.deps.clock()
        settled = [
            v
            for v in rules.videos(entries)
            if v.size > 0 and now - v.mtime >= self.cfg.settle_sec
        ]
        settled.sort(key=lambda v: (v.size, v.rel))
        return bench.shortest(
            [
                (v.rel, self.deps.duration(self.cfg.watch / v.rel))
                for v in settled[: bench.PROBE_MAX]
            ]
        )

    def _measure(self, model: str, sample: bench.Sample) -> None:
        """Measure one model on the sample and keep the run."""
        old = self.state.runs.get(model)
        run = bench.again(old, self._timed(model, sample))
        self.state.runs[model] = run
        self.state.running = None
        self._save()
        _LOG.info(
            'bench model=%s seconds=%s ratio=%s error=%s',
            model,
            run.seconds,
            run.ratio,
            run.error,
        )

    def _timed(self, model: str, sample: bench.Sample) -> bench.Run:
        """Run one model on the sample and time it; never raises."""
        error = self._no_room(model)
        if error:
            return bench.unmeasured(model, sample, error)
        began = self.deps.timer()
        try:
            got = self._hear(
                self.cfg.watch / sample.rel, memory.Running(model, sample.rel)
            )
        except Exception as exc:  # noqa: BLE001 -- recorded as the run
            _LOG.exception('bench failed model=%s', model)
            return bench.unmeasured(model, sample, _reason(exc))
        spent = self.deps.timer() - began
        length = sample.duration_s or _length(got.get('duration'))
        return bench.measured(model, bench.Sample(sample.rel, length), spent)

    # ------------------------------------------------------------- work
    def _work(self, entries: Sequence[rules.Entry]) -> int:
        """Give subtitles to the waiting videos, the oldest first."""
        model = bench.choose(
            self.cfg.model, self.state.runs, video=self._sampled
        ).model
        self._blocked = ''
        if model is None:
            return 0
        spec = rules.WorkSpec(
            now=self.deps.clock(),
            settle_sec=self.cfg.settle_sec,
            given_up=memory.given_up(self.state),
        )
        done = 0
        for item in rules.worklist(entries, spec):
            if self._no_room(model):
                self._blocked = bench.LOW_MEMORY
                _LOG.warning('work waits: low memory for model=%s', model)
                break
            done += self._one(item, entries, model)
        return done

    def _one(
        self, item: rules.Entry, entries: Sequence[rules.Entry], model: str
    ) -> int:
        """Transcribe one video; return 1 when its subtitles were written."""
        path = self.cfg.watch / item.rel
        if _stat(self.cfg.watch, path) != item:
            _LOG.info('skipped reason=changed src=%s', item.rel)
            return 0
        if (self.cfg.watch / rules.srt_rel(item)).exists():
            return 0
        running = memory.Running(model, item.rel, rules.key(item))
        try:
            got = {**self._hear(path, running), 'model': model}
            row = self._deliver(item, entries, got)
        except Exception as exc:  # noqa: BLE001 -- counted, retried later
            kept = memory.fail(self.state, running, _reason(exc))
            _LOG.exception('failed tries=%d src=%s', kept.tries, item.rel)
            done = 0
        else:
            memory.remember(self.state, row)
            _LOG.info(
                'delivered src=%s model=%s quality=%s cues=%d',
                item.rel,
                model,
                row['quality'],
                len(row['cues']),
            )
            done = 1
        self.state.running = None
        self._save()
        self._publish()
        self._report(scan(self.cfg.watch))
        return done

    def _deliver(
        self,
        item: rules.Entry,
        entries: Sequence[rules.Entry],
        got: dict[str, Any],
    ) -> dict[str, Any]:
        """Write the transcript and the subtitles; return the site's entry.

        Nothing that exists is overwritten (REQ-DATA-001); both files are
        written atomically (REQ-DATA-002).
        """
        found, flags = cutting.cues_from_whisper(got)
        target = self.cfg.watch / rules.transcript_rel(item, entries)
        if not target.exists():
            atomic_write(target, _dump({**got, 'video': item.name}))
        srt = self.cfg.watch / rules.srt_rel(item)
        atomic_write(srt, cutting.srt_text(found).encode('utf-8'))
        done = outbox.Done(
            cues=found,
            flags=flags,
            model=_text(got.get('model')),
            at=self.deps.clock(),
            duration_s=_length(got.get('duration')),
            language=_text(got.get('language')) or 'ru',
        )
        return outbox.item(item, done, rules.key(item))


def read_host() -> bench.Host:
    """Read the machine's facts from ``/proc``; unreadable stays empty.

    With no memory figure nothing is loaded: zero megabytes fit no model.
    """
    texts = []
    for name in ('/proc/cpuinfo', '/proc/meminfo'):
        try:
            texts.append(Path(name).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            texts.append('')
    return bench.host(texts[0], texts[1], os.cpu_count() or 1)


def probe_duration(path: Path) -> float | None:
    """Return a video's length via ffprobe; None when it cannot be read."""
    try:
        return video.probe(path, PROBE_TIMEOUT_SEC)
    except (video.ProbeError, subprocess.TimeoutExpired, OSError):
        return None


def real_deps() -> SubsDeps:
    """Wire the live adapters (tests inject doubles instead)."""
    cores = os.cpu_count() or 1
    return SubsDeps(
        speech=Whisper(SpeechSpec(threads=bench.threads(cores))),
        duration=probe_duration,
        host=read_host,
    )


def main(env: Mapping[str, str] | None = None) -> int:
    """Build the settings once and run the daemon."""
    mapping = os.environ if env is None else env
    cfg = load_subs(mapping)
    log = bot_logger(BOT)
    log.info(
        'started watch=%s model=%s outbox=%s',
        cfg.watch,
        cfg.model,
        cfg.outbox,
    )
    with contextlib.suppress(OSError, AttributeError):
        os.nice(NICE)  # best effort: the NAS has other work
    bot = SubsBot(cfg, real_deps())
    bot.start()
    bot.loop()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
