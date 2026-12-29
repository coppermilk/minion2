# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""One frozen Settings, built once in main() (BLUEPRINT 7).

No module-level environment reads; precedence is the mapping you
pass. ``load`` coerces one line per field and raises on any relative
path override (REQ-CFG-001) -- a raise, not an assert, so it survives
``python -O``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from pathlib import PurePosixPath
from pathlib import PureWindowsPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

CHAT = 'chat'
"""fetch sink axis: send the downloaded file back to the chat."""

QUEUE = 'queue'
"""fetch sink axis: park the downloaded file in the fan queue."""

UNKNOWN = 'Unknown'
"""The fandom folder sparse fandoms demote into (BLUEPRINT 9)."""


class BadConfigError(ValueError):
    """Invalid override; the loud start-refusal of REQ-CFG-001."""


_DEFAULTS: dict[str, str] = {
    'DOWNLOAD_TIMEOUT_SEC': '900',
    'QUOTA_BYTES': str(32 * 1024**3),
    'MAX_EMBEDDING_SCAN': '5000',
    'SEEN_PATHS_MAX': '4096',
    'DEMOTE_MIN_COUNT': '3',
    # Minimum image-to-image CLIP cosine for the fallback to accept a
    # fandom; below it the image is too unlike the library and stays in
    # Unknown rather than being forced into the nearest fandom. Tunable:
    # raise it if unrelated photos get mislabelled, lower it if real
    # fandom images pile up in Unknown.
    'SORT_TAU': '0.75',
    # mp4 by default: H.264+AAC muxes into mp4 with no re-encode and plays
    # inline everywhere -- Telegram, iOS, browsers. (mkv accepts VP9/AV1+Opus
    # at slightly higher quality but Telegram shows it as a file, no inline
    # preview.) Override both for max quality: YTDLP_CONTAINER=mkv +
    # YTDLP_FORMAT=bestvideo*+bestaudio/best.
    'YTDLP_FORMAT': (
        'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best'
    ),
    'YTDLP_CONTAINER': 'mp4',
    'YTDLP_PLAYER_CLIENTS': 'default',
    'SOURCE_DIRS': '',
    'SORT_WATCH': '',
    'FETCH_SINK': CHAT,
    'WEEK_TAG': 'bananaland:week',
    'POLL_SEC': '2.0',
    'PRINT_SPOOLER': 'lp',
    'PRINT_TIMEOUT_SEC': '120',
    'CENSOR_BLUR_WATCH': '',
    'CENSOR_BLACK_WATCH': '',
    'RESTORE_WATCH': '',
    'FRAMES_WATCH': '',
    'CATCH_DIR': '',
    'MODEL_BACKEND': 'gemini',
    'OLLAMA_URL': 'http://ollama:11434',
    'OLLAMA_MODEL': 'qwen2.5vl:7b',
}


@dataclass(frozen=True)
class Settings:
    """Every tunable of the system; passed down as one value."""

    drive: Path
    download_timeout_sec: int
    quota_bytes: int
    max_embedding_scan: int
    seen_paths_max: int
    demote_min_count: int
    sort_tau: float
    ytdlp_format: str
    ytdlp_container: str
    ytdlp_player_clients: tuple[str, ...]
    source_dirs: tuple[Path, ...]
    sort_watch: bool
    fetch_sink: str
    week_tag: str
    poll_sec: float
    print_spooler: tuple[str, ...]
    print_timeout_sec: int
    censor_blur_watch: Path | None
    censor_black_watch: Path | None
    restore_watch: Path | None
    frames_watch: Path | None
    catch_dir: Path | None
    model_backend: str
    ollama_url: str
    ollama_model: str

    # Derived, never overridable separately (BLUEPRINT 1.2).
    @property
    def inbox(self) -> Path:
        """Ingest drop folder [MEDIA]."""
        return self.drive / '_inbox'

    @property
    def pictures(self) -> Path:
        """Sorted library root [MEDIA]."""
        return self.drive / 'pictures'

    @property
    def state(self) -> Path:
        """Durable per-bot state [STATE]; never deleted."""
        return self.drive / 'bots' / '_data' / 'state'

    @property
    def regen(self) -> Path:
        """Model weights + embeddings [CACHE]; disposable."""
        return self.drive / 'bots' / '_data' / 'regen'

    @property
    def print_queue(self) -> Path:
        """Print queue [MEDIA]."""
        return self.drive / 'print'

    @property
    def print_done(self) -> Path:
        """Print archive [MEDIA]."""
        return self.drive / 'print' / '_done'

    @property
    def scripts(self) -> Path:
        """Weekly document archive [MEDIA]."""
        return self.drive / 'Scripts'

    def bot_dir(self, name: str) -> Path:
        """Return a bot's work directory [MEDIA]."""
        return self.drive / 'bots' / name

    def bot_done(self, name: str) -> Path:
        """Return a bot's archive directory [MEDIA]."""
        return self.bot_dir(name) / 'done'


def load(env: Mapping[str, str]) -> Settings:
    """Build Settings from a mapping; coerce one line per field."""

    def get(key: str) -> str:
        return env.get(key, _DEFAULTS.get(key, ''))

    drive = get('DRIVE')
    if not drive:
        msg = 'bad_config: DRIVE is required'
        raise BadConfigError(msg)
    return Settings(
        drive=_abs('DRIVE', drive),
        download_timeout_sec=int(get('DOWNLOAD_TIMEOUT_SEC')),
        quota_bytes=int(get('QUOTA_BYTES')),
        max_embedding_scan=int(get('MAX_EMBEDDING_SCAN')),
        seen_paths_max=int(get('SEEN_PATHS_MAX')),
        demote_min_count=int(get('DEMOTE_MIN_COUNT')),
        sort_tau=float(get('SORT_TAU')),
        ytdlp_format=get('YTDLP_FORMAT'),
        ytdlp_container=get('YTDLP_CONTAINER'),
        ytdlp_player_clients=_csv(get('YTDLP_PLAYER_CLIENTS')),
        source_dirs=_dirs(get('SOURCE_DIRS')),
        sort_watch=get('SORT_WATCH') == '1',
        fetch_sink=get('FETCH_SINK'),
        week_tag=get('WEEK_TAG'),
        poll_sec=float(get('POLL_SEC')),
        print_spooler=_argv(get('PRINT_SPOOLER')),
        print_timeout_sec=int(get('PRINT_TIMEOUT_SEC')),
        censor_blur_watch=_opt_dir(
            'CENSOR_BLUR_WATCH', get('CENSOR_BLUR_WATCH')
        ),
        censor_black_watch=_opt_dir(
            'CENSOR_BLACK_WATCH', get('CENSOR_BLACK_WATCH')
        ),
        restore_watch=_opt_dir('RESTORE_WATCH', get('RESTORE_WATCH')),
        frames_watch=_opt_dir('FRAMES_WATCH', get('FRAMES_WATCH')),
        catch_dir=_opt_dir('CATCH_DIR', get('CATCH_DIR')),
        model_backend=get('MODEL_BACKEND'),
        ollama_url=get('OLLAMA_URL'),
        ollama_model=get('OLLAMA_MODEL'),
    )


def _abs(name: str, raw: str) -> Path:
    """Reject any relative path override at load (REQ-CFG-001).

    Absolute is tested against BOTH path flavors, never the host OS
    (BLUEPRINT 1.2 -- no host-OS branch): one ``.env`` is shared
    across the NAS and the Windows box, so a Windows ``CATCH_DIR``
    must read as absolute on Linux and a POSIX ``DRIVE`` as absolute
    on Windows. A path absolute on neither flavor is genuinely
    relative and is still refused loudly.
    """
    absolute = PurePosixPath(raw).is_absolute() or (
        PureWindowsPath(raw).is_absolute()
    )
    if not absolute:
        msg = f'bad_config: {name} must be absolute: {raw}'
        raise BadConfigError(msg)
    return Path(raw)


def absolute(name: str, raw: str) -> Path:
    """Return a bot's own path setting; relative is refused (REQ-CFG-001).

    For the tunables a bot reads from the mapping itself (they are not
    ``Settings`` fields): the same two-flavor rule as every path here.
    """
    return _abs(name, raw)


def _csv(raw: str) -> tuple[str, ...]:
    """Split a comma-separated value list."""
    return tuple(part.strip() for part in raw.split(',') if part.strip())


def _dirs(raw: str) -> tuple[Path, ...]:
    """Split a ';'-separated path list; every entry must be absolute."""
    parts = (part.strip() for part in raw.split(';'))
    return tuple(_abs('SOURCE_DIRS', p) for p in parts if p)


def _argv(raw: str) -> tuple[str, ...]:
    """Split a ';'-joined argv prefix (spooler axis, REQ-PRT-001)."""
    return tuple(part.strip() for part in raw.split(';') if part.strip())


def _opt_dir(name: str, raw: str) -> Path | None:
    """Return an optional watch dir; empty disables, relative still raises."""
    if not raw.strip():
        return None
    return _abs(name, raw.strip())
