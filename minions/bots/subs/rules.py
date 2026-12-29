# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
r"""Which videos of the watched folder still need subtitles, and in what order.

A video has subtitles when its folder holds a same-stem ``.srt``,
``.vtt``, ``.ru.srt``, ``.ru.vtt`` or ``.transcript.json``, or the file the
site's sync reads (``TRANSCRIPT_NAME``). Everything else is work, oldest
first; a file still being copied (modified a moment ago) waits.

Pure, no I/O: ``main.py`` lists the folder and hands the listing over.
The Cyrillic file name is written as ``\\u`` escapes (BLUEPRINT 4).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

VIDEO_EXTS = ('.mp4', '.mov', '.mkv')
"""What counts as a video (compared without case)."""
SIDECAR_EXTS = ('.srt', '.vtt', '.ru.srt', '.ru.vtt', '.transcript.json')
"""A same-stem file with one of these means the video has subtitles."""
TRANSCRIPT_NAME = (
    '\u0442\u0440\u0430\u043d\u0441\u043a\u0440\u0438\u043f\u0446\u0438\u044f'
    '.json'
)
"""The transcript the site's subtitle sync reads (one per folder)."""
SRT_EXT = '.ru.srt'
"""The subtitles the bot writes next to the video."""
OWN_TRANSCRIPT_EXT = '.transcript.json'
"""The transcript's name in a folder of several videos."""
HIDDEN_PREFIXES = ('.', '~', '@', '#')
"""Names never looked at: hidden and temporary files, and the NAS's own
folders (``@eaDir``, ``#recycle``)."""
SETTLE_SEC = 120
"""A file modified within this many seconds is still being copied."""


@dataclass(frozen=True)
class Entry:
    """One file of the watched folder, as the listing saw it."""

    rel: str  # path relative to the watched folder, forward slashes
    size: int
    mtime: float

    @property
    def name(self) -> str:
        """The file name."""
        return PurePosixPath(self.rel).name

    @property
    def stem(self) -> str:
        """The file name without its last extension."""
        return PurePosixPath(self.rel).stem

    @property
    def folder(self) -> str:
        """The folder the file lies in (``.`` for the watched one)."""
        return str(PurePosixPath(self.rel).parent)


@dataclass(frozen=True)
class WorkSpec:
    """When the list is made and what is left out of it."""

    now: float
    settle_sec: float = SETTLE_SEC
    given_up: frozenset[str] = frozenset()  # keys that failed for good


def hidden(rel: str) -> bool:
    """Tell whether the path or a folder above it is hidden or temporary."""
    return any(
        part.startswith(HIDDEN_PREFIXES) for part in PurePosixPath(rel).parts
    )


def is_video(entry: Entry) -> bool:
    """Tell whether the file is a video the bot looks at."""
    return entry.name.lower().endswith(VIDEO_EXTS) and not hidden(entry.rel)


def videos(entries: Sequence[Entry]) -> list[Entry]:
    """Return the videos of the listing."""
    return [e for e in entries if is_video(e)]


def _names(entries: Sequence[Entry]) -> dict[str, set[str]]:
    """Return the lowercase file names of every folder."""
    found: dict[str, set[str]] = {}
    for entry in entries:
        found.setdefault(entry.folder, set()).add(entry.name.lower())
    return found


def _covered(video: Entry, names: set[str]) -> bool:
    """Tell whether the folder's files hold subtitles of the video."""
    if TRANSCRIPT_NAME in names:
        return True
    stem = video.stem.lower()
    return any(stem + ext in names for ext in SIDECAR_EXTS)


def has_subtitles(video: Entry, entries: Sequence[Entry]) -> bool:
    """Tell whether the video already has subtitles next to it."""
    return _covered(video, _names(entries).get(video.folder, set()))


def missing(entries: Sequence[Entry]) -> list[Entry]:
    """Return the videos without subtitles, in the listing's order."""
    names = _names(entries)
    return [
        v
        for v in videos(entries)
        if not _covered(v, names.get(v.folder, set()))
    ]


def key(entry: Entry) -> str:
    """Return the video's id: sha1 of its path, size and whole-second mtime.

    A file that is replaced (another size or time) is another video.
    """
    raw = f'{entry.rel}|{entry.size}|{int(entry.mtime)}'
    return hashlib.sha1(raw.encode('utf-8'), usedforsecurity=False).hexdigest()


def worklist(entries: Sequence[Entry], spec: WorkSpec) -> list[Entry]:
    """Return the videos to transcribe now, the oldest first.

    Left out: a file modified in the last ``settle_sec`` seconds (still
    being copied) and a video that failed for good.
    """
    ready = [
        v
        for v in missing(entries)
        if spec.now - v.mtime >= spec.settle_sec
        and key(v) not in spec.given_up
    ]
    return sorted(ready, key=lambda v: (v.mtime, v.rel))


def transcript_rel(video: Entry, entries: Sequence[Entry]) -> str:
    """Return where the video's transcript goes, relative to the folder.

    A video alone in its folder gets the name the site's sync reads; in a
    folder of several videos each gets ``<stem>.transcript.json`` so that
    two videos never overwrite each other's transcript.
    """
    mates = [v for v in videos(entries) if v.folder == video.folder]
    name = (
        TRANSCRIPT_NAME if len(mates) == 1 else video.stem + OWN_TRANSCRIPT_EXT
    )
    return str(PurePosixPath(video.rel).with_name(name))


def tangled(entries: Sequence[Entry]) -> list[Entry]:
    """Return the folder transcripts that lie beside more than one video.

    Such a transcript passes for the subtitles of every video of its
    folder. When the bot wrote it for a video that was alone then, it is
    renamed to that video's own name (``own_transcript_rel``).
    """
    crowd: dict[str, int] = {}
    for video in videos(entries):
        crowd[video.folder] = crowd.get(video.folder, 0) + 1
    return [
        e
        for e in entries
        if e.name.lower() == TRANSCRIPT_NAME and crowd.get(e.folder, 0) > 1
    ]


def own_transcript_rel(
    shared: Entry, owner: str, entries: Sequence[Entry]
) -> str | None:
    """Return the own name of a folder transcript made for video ``owner``.

    None when the folder holds no video of that name: the transcript is
    somebody else's and stays as it is.
    """
    mates = [v for v in videos(entries) if v.folder == shared.folder]
    for video in mates:
        if owner and video.name == owner:
            name = video.stem + OWN_TRANSCRIPT_EXT
            return str(PurePosixPath(shared.rel).with_name(name))
    return None


def srt_rel(video: Entry) -> str:
    """Return where the video's subtitles go, relative to the folder."""
    return str(PurePosixPath(video.rel).with_name(video.stem + SRT_EXT))
