# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Bootstrap: env, the constants JSON, path resolution, and the Config.

Extracted from ``main`` so the deploy-time wiring (chats from the env,
behaviour from ``aggregator_constants.json``, where the session/state live)
sits apart from the runtime aggregator. Depends only on the models and the
stdlib -- no Telethon -- so it imports cleanly in tests and helper scripts.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from minions.userbot.core import codec
from minions.userbot.core.models import DEFAULT_FIELDS
from minions.userbot.core.models import Approval
from minions.userbot.core.models import Config
from minions.userbot.core.models import Consts
from minions.userbot.core.models import Emoji
from minions.userbot.core.models import Footer
from minions.userbot.core.review import ReviewParams

log = logging.getLogger('userbot')

# The aggregator package root (minions/userbot), anchored on this file's
# location (core/config.py) so it holds no matter where a submodule lives.
# Data (the constants JSON, the session file) and the repo root are derived
# from it, not from each caller's ``__file__``.
PACKAGE_DIR = Path(__file__).resolve().parent.parent

DEFAULT_SOURCE_CHAT_ID = -1004402620527
DEFAULT_TARGET_CHAT_ID = -1002431466060
# Priority order: it decides the link order in the post and which platform's
# caption/thumbnail leads. tiktok=1, youtube=2, pinterest=3, instagram=4.
DEFAULT_PLATFORMS = 'tiktok,youtube,pinterest,instagram'
# Only Shorts: a video whose known duration reaches this is dropped.
MAX_SHORT_SEC = 180
# The editable constants at the package root. State is one database per
# profile directory (``core/state.DB_NAME``), not a file named here.
CONSTANTS_FILE = 'aggregator_constants.json'
CONSTANTS_PATH = PACKAGE_DIR / CONSTANTS_FILE
# Which profile is active (live/test). Lives in the base state dir, OUTSIDE the
# per-profile state, so we know which profile to load at startup.
MODE_FILE = 'aggregator_mode.json'
# The project keeps ONE .env at the repo root (compose's env_file and the
# Windows launcher both point there): two levels above the package
# (minions/userbot -> minions -> repo). In Docker the vars are already in
# os.environ (compose env_file), so a missing file here is harmless; env wins.
PROJECT_ENV = PACKAGE_DIR.parent.parent / '.env'
# Last-resort file-session base path: 'telethon.session' at the package root.
# It is git-ignored, so a session file kept in the repo checkout survives a
# repo re-sync (deploy/nas-update.sh's `git reset --hard`), exactly like .env.
# Telethon appends '.session', so the file on disk is 'telethon.session'.
DEFAULT_SESSION_PATH = PACKAGE_DIR / 'telethon'


def read_json(path: Path) -> dict[str, object]:
    """Parse the constants JSON; on a bad/missing file, log and use defaults.

    A typo in aggregator_constants.json (e.g. a trailing comma) must not take
    the bot down: log a clear error naming the file and the parse problem, then
    fall back to built-in defaults so the aggregator still starts (posts are
    bland until it is fixed).
    """
    # A clean one-liner (the exc text is in the message) beats a traceback for
    # a config typo, so this logs at error level without the stack; both bad
    # cases (parse failure, not-an-object) share the one error+defaults path,
    # logged AFTER the except so no exception context is attached.
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        reason = f'{path.name} is invalid ({exc})'
    else:
        if isinstance(data, dict):
            return data
        reason = f'{path.name} must be a JSON object'
    log.error('%s; using defaults -- fix it and restart.', reason)
    return {}


def _footer(value: object) -> Footer:
    """Read ``post.footer`` ({text, label, url}); an empty one = off."""
    raw = codec.table(value)
    return Footer(
        text=codec.text(raw.get('text')),
        label=codec.text(raw.get('label')),
        url=codec.text(raw.get('url')),
    )


def _approval(value: object) -> Approval:
    """Read ``texts.approval``; the answer words are compared lowercased."""
    raw = codec.table(value)

    def words(key: str) -> tuple[str, ...]:
        return tuple(
            str(w).strip().lower() for w in codec.rows(raw.get(key)) if w
        )

    return Approval(
        yes=words('yes'),
        no=words('no'),
        board=codec.text(raw.get('board')),
        posted=codec.text(raw.get('posted')),
        declined=codec.text(raw.get('declined')),
        stale=codec.text(raw.get('stale')),
        failed=codec.text(raw.get('failed')),
    )


def _str_list(value: object, default: str) -> list[str]:
    """Return a list of label strings from a JSON list (or a single string)."""
    if isinstance(value, str):
        return [value]
    return [str(v) for v in codec.rows(value)] or [default]


# Every premium emoji lives in ONE top-level "emoji" array in the JSON, each
# entry tagged with its "type"; the post-composition lists (love/lead/arrow/
# platform) and the reaction pool are all derived from it, and /emojis renders
# it in
# this order.


def emoji_catalog(data: dict[str, object]) -> list[Emoji]:
    """Return the unified top-level emoji array, in file order."""
    return [_emoji(codec.table(e)) for e in codec.rows(data.get('emoji'))]


def _emoji(entry: dict[str, object]) -> Emoji:
    """Read one catalog entry; every field optional, none of them fatal."""
    return Emoji(
        id=codec.text(entry.get('id')),
        fallback=codec.text(entry.get('fallback')),
        kind=codec.text(entry.get('type')),
        name=codec.text(entry.get('name')),
        base=codec.num(entry.get('base'), 1.0) or 1.0,
        tags=tuple(str(t) for t in codec.rows(entry.get('tags'))),
    )


def emoji_of(catalog: list[Emoji], kind: str) -> list[Emoji]:
    """Every emoji entry of one role from the unified catalog."""
    return [e for e in catalog if e.kind == kind]


def _engine(data: dict[str, object], name: str) -> dict[str, object]:
    """Return ``engines.<name>``, creating it (and ``engines``) if absent.

    Writable, unlike ``codec.engine``: the persona fan needs somewhere to
    put the traits it shares out.
    """
    engines = data.get('engines')
    if not isinstance(engines, dict):
        engines = {}
        data['engines'] = engines
    got = engines.get(name)
    if not isinstance(got, dict):
        got = {}
        engines[name] = got
    return got


def _fan_window(data: dict[str, object], start: object, end: object) -> None:
    """Fan the waking window into the two engines that declare one.

    Does nothing unless both edges are given. The hours OUTSIDE it are the
    persona's silence, and that is ``_quiet_hours`` below, not this function
    -- an engine can be silent at an hour without having a window of its own.
    """
    if start is None or end is None:
        return
    reactions = _engine(data, 'reactions')
    reactions.setdefault('active_start_hour', start)
    reactions.setdefault('active_end_hour', end)
    greeter = _engine(data, 'greeter')
    greeter.setdefault('wake_start_hour', start)
    greeter.setdefault('wake_end_hour', end)


def _quiet_hours(persona: dict[str, object]) -> object:
    """Return the hours the persona is hard-silent for, or None if unknowable.

    The explicit ``quiet_hours`` when it is set, else the complement of the
    waking window -- ONE rule, for every engine that has quiet hours.

    It used to be two: stories got the complement, reactions kept a hard-coded
    2-6. Those agreed only while the window happened to be 7-17, where 2-6 sits
    entirely outside it and the window gate covered for the difference. Widen
    the window to 5-23 and it stops covering: reactions falls silent at 5 and 6
    while stories is watching, and answers comments at 0 and 1 while stories
    sleeps. That is the "several schedules for one person" this module exists
    to prevent, and it was one edit away the whole time.
    """
    quiet = persona.get('quiet_hours')
    if quiet is not None:
        return quiet
    start, end = persona.get('wake_start_hour'), persona.get('wake_end_hour')
    if start is None or end is None:
        return None
    low, high = codec.num(start), codec.num(end)
    return [h for h in range(24) if not (low <= h < high)]


def _fan_key(  # noqa: PLR0913, PLR0917 -- data + the (names, key, value) fan read flat
    data: dict[str, object],
    names: tuple[str, ...],
    key: str,
    value: object,
) -> None:
    """``setdefault`` ``key``=``value`` into each named engine block.

    Skips a value that was not given (``None``); ``setdefault`` means an engine
    that still sets its own key keeps it (a deliberate per-engine exception).
    """
    if value is None:
        return
    for name in names:
        _engine(data, name).setdefault(key, value)


def apply_persona(data: dict[str, object]) -> dict[str, object]:
    """Fill the shared persona traits into each engine's sub-config.

    One account is one person, so reactions / stories / greeter must share ONE
    waking window, quiet hours, timezone and silent-day chance -- otherwise the
    same "person" reacts only 7-17 but watches stories until 23 and DMs at 4am,
    or has a "did not show up" day for reactions but not for stories, which
    reads as
    several schedules. The top-level ``persona`` block is the single source of
    truth (``setdefault``, so an engine may still override its own key).
    Mutates and returns ``data``.

    persona keys: ``tz_offset_hours``, ``wake_start_hour``, ``wake_end_hour``,
    ``silent_day_prob`` and optional ``quiet_hours`` (the hard-silent hours;
    when absent they are the complement of the waking window).
    """
    persona = data.get('persona')
    if not isinstance(persona, dict):
        return data
    _fan_key(
        data,
        ('reactions', 'stories', 'greeter', 'comod'),
        'tz_offset_hours',
        persona.get('tz_offset_hours'),
    )
    _fan_window(
        data, persona.get('wake_start_hour'), persona.get('wake_end_hour')
    )
    # One silent-day roll (is_silent_day seeds by date), one shared threshold,
    # so reactions and stories fall silent on the SAME days -- one person
    # offline.
    _fan_key(
        data,
        ('reactions', 'stories'),
        'silent_day_prob',
        persona.get('silent_day_prob'),
    )
    _fan_key(
        data, ('reactions', 'stories'), 'quiet_hours', _quiet_hours(persona)
    )
    # One arc, for the same reason: it is the shape of ONE person's attention
    # to somebody over months. Two arcs would warm to them on stories while
    # going cold on their comments, which is not a mood swing, it is two
    # people. Fanned as a whole list -- an engine that sets its own `arc`
    # still wins, the way every other persona key works.
    _fan_key(data, ('reactions', 'stories'), 'arc', persona.get('arc'))
    _fan_key(
        data,
        ('reactions', 'stories'),
        'arc_enabled',
        persona.get('arc_enabled'),
    )
    return data


def load_constants(path: Path) -> Consts:
    """Load the post constants from JSON, ignoring unknown keys."""
    data = read_json(path)
    poster = codec.engine(data, 'aggregator')
    post = codec.section(data, 'post')
    texts = codec.section(data, 'texts')
    samples = codec.table(post.get('sample_titles'))
    catalog = emoji_catalog(data)
    return Consts(
        fields={**DEFAULT_FIELDS, **_str_map(poster.get('fields'))},
        action_value=codec.text(poster.get('action_value')),
        author=codec.text(post.get('author')),
        announce=[str(a) for a in codec.rows(post.get('announce'))] or [''],
        love=emoji_of(catalog, 'love') or [Emoji()],
        lead=emoji_of(catalog, 'lead') or [Emoji()],
        arrow_down=emoji_of(catalog, 'arrow') or [Emoji()],
        view_label=_str_list(post.get('view_label'), 'View'),
        column_separator=codec.text(post.get('column_separator'), '  |  '),
        rows=[
            [str(c) for c in codec.rows(r)]
            for r in codec.rows(post.get('rows'))
        ],
        platform_emoji={
            e.name: e for e in emoji_of(catalog, 'platform') if e.name
        },
        sample_short=codec.text(samples.get('short'), 'Sample short video'),
        sample_long=codec.text(samples.get('long'), 'Sample long video'),
        status_help=codec.text(texts.get('status_help')),
        help_text=codec.text(texts.get('help')),
        help_hint=codec.text(
            texts.get('help_hint'), 'Unknown command. Try /help'
        ),
        human_words=tuple(
            str(w).lower() for w in codec.rows(texts.get('human_words'))
        ),
        status={
            k: str(v)
            for k, v in codec.table(texts.get('status')).items()
            if not k.startswith('_')
        },
        emoji_all=catalog,
        short_link_domain=codec.text(post.get('short_link_domain')).strip(
            ' /'
        ),
        footer=_footer(post.get('footer')),
        approval=_approval(texts.get('approval')),
    )


def _str_map(value: object) -> dict[str, str]:
    """Read a JSON object as a plain string-to-string mapping."""
    return {k: str(v) for k, v in codec.table(value).items()}


def load_runtime() -> dict[str, object]:
    """Return the 'runtime' section of the constants JSON, or {}."""
    data = read_json(CONSTANTS_PATH)
    rt = data.get('runtime')
    return rt if isinstance(rt, dict) else {}


def _load_dotenv(path: Path) -> None:
    """Load simple KEY=VALUE lines from a .env file (environment wins)."""
    if not path.exists():
        return
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, _, value = line.partition('=')
        os.environ.setdefault(key.strip(), value.strip().strip('\'"'))


def load_env() -> None:
    """Load the project's root .env so a bare run finds the credentials."""
    _load_dotenv(PROJECT_ENV)


def _drive_dir() -> Path | None:
    """Return the aggregator data dir <DRIVE>/bots/aggregator, or None.

    DRIVE is the project's library root -- the Google Drive folder on Windows,
    /data in the NAS container (compose forces it). Every bot keeps its files
    under <DRIVE>/bots/<name>/, so the session and state default there too: on
    Windows that is your Google Drive, on the NAS the /data mount.
    """
    drive = os.environ.get('DRIVE')
    if not drive:
        return None
    return Path(drive).expanduser() / 'bots' / 'aggregator'


def local_state_dir() -> Path | None:
    """Return the local (off-Drive) live state dir, or None if unset.

    From LOCAL_STATE_DIR. Set this on a host where <DRIVE> is a *synced*
    folder (Google Drive on
    Windows): the bot then WRITES its hot files (userbot.db, telethon.session,
    the heartbeat/log) here -- a fast local disk that nothing syncs -- and only
    a periodic snapshot goes to <DRIVE>. Point it OUTSIDE the Google Drive
    folder, or the snapshot buys nothing. Unset (e.g. the NAS, where <DRIVE> is
    the /data mount), nothing changes: live state stays on <DRIVE>.
    """
    local = os.environ.get('LOCAL_STATE_DIR')
    return Path(local).expanduser() if local else None


def live_base() -> Path | None:
    """Return where the bot writes state live.

    LOCAL_STATE_DIR when set, else the shared base (``state_base`` -- <DRIVE>
    or AGGREGATOR_STATE_DIR).
    """
    return local_state_dir() or state_base()


def backup_base() -> Path | None:
    """Where live state is MIRRORED periodically, or None for no backup.

    A separate backup exists only when the live dir was redirected off Drive
    (LOCAL_STATE_DIR set): then the shared/Drive base is the backup target.
    Unset, live already IS the shared base, so there is nothing to mirror.
    """
    return state_base() if local_state_dir() is not None else None


def resolve_session_path() -> Path:
    """Return the file-session base (override, else live base, else package).

    A trailing '.session' is stripped so an override works whether you point at
    the file or its base name. With no TELEGRAM_SESSION_FILE the session lives
    under the live base -- LOCAL_STATE_DIR when set, else
    <DRIVE>/bots/aggregator -- else next to the package.
    """
    override = os.environ.get('TELEGRAM_SESSION_FILE')
    if override:
        path = Path(override).expanduser()
        return path.with_suffix('') if path.suffix == '.session' else path
    base = local_state_dir() or _drive_dir()
    return base / 'telethon' if base is not None else DEFAULT_SESSION_PATH


def resolve_session_backup() -> Path | None:
    """Return the session's backup base, or None when there is none.

    The base is <DRIVE>/bots/aggregator/telethon, and only when the live
    session was redirected off Drive (LOCAL_STATE_DIR set) and a Drive dir
    exists; else there is nothing to mirror.
    """
    if local_state_dir() is None:
        return None
    drive = _drive_dir()
    return drive / 'telethon' if drive is not None else None


def state_base() -> Path | None:
    """Return where this deploy keeps its state, or None if unset.

    An explicit AGGREGATOR_STATE_DIR wins, else <DRIVE>/bots/aggregator
    (Windows Google Drive or the NAS /data mount, so it survives a
    `compose down/up`), else nothing and the caller falls back.

    The one rule, in one place. The process-level files -- the log and the
    watchdog heartbeat -- used to resolve it again in ``core/runtime.py``,
    and the copy had drifted: it skipped ``expanduser``, so a DRIVE written
    with a ``~`` put the log in a directory literally named ``~`` while the
    state went to the home directory. Creating the directory is left to each
    caller, because they do not agree on what to do when that fails.
    """
    override = os.environ.get('AGGREGATOR_STATE_DIR')
    if override:
        return Path(override).expanduser()
    return _drive_dir()


def resolve_state_dir(default: Path) -> Path:
    """Where state lives (``state_base``, else beside the package).

    A directory that cannot be created raises rather than silently falling
    back: state landing somewhere other than where the operator pointed is
    the kind of quiet success that loses a week of posts.

    It used to return a FILE and every caller took its ``.parent``, because
    the state directory was named after the one file that happened to sit in
    it. There is one file now and it is not this one, so the directory says
    so itself.

    Resolves against the LIVE base (``live_base``): LOCAL_STATE_DIR when set so
    the bot writes off a synced Drive, else the shared base as before.
    """
    directory = live_base()
    if directory is None:
        return default
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _source() -> int:
    """Return the monitoring (source) chat id from env, else default."""
    return int(os.environ.get('SOURCE_CHAT_ID') or DEFAULT_SOURCE_CHAT_ID)


def _targets() -> tuple[int, ...]:
    """Return the target chat ids from env (comma-separated), else default.

    Set TARGET_CHAT_ID (or TARGET_CHAT_IDS) to a comma-separated list to post
    the same message to several chats. Chats live in the env only, never in the
    JSON.
    """
    raw = (
        os.environ.get('TARGET_CHAT_IDS')
        or os.environ.get('TARGET_CHAT_ID')
        or str(DEFAULT_TARGET_CHAT_ID)
    )
    return tuple(int(p.strip()) for p in raw.split(',') if p.strip())


def _test_target() -> int:
    """Return the test channel id from TEST_CHAT_ID (0 = test off)."""
    return int(os.environ.get('TEST_CHAT_ID') or 0)


def load_config() -> Config:
    """Chats from the env; behaviour from the constants JSON, validated.

    A bad constants file (a non-numeric knob, an out-of-range threshold, no
    platforms) fails fast here with a message naming the problem, instead of
    a confusing crash later or a bot that silently never completes a group.
    """
    data = read_json(CONSTANTS_PATH)
    poster = codec.engine(data, 'aggregator')
    csv = str(poster.get('platforms') or DEFAULT_PLATFORMS)
    platforms = tuple(p.strip().lower() for p in csv.split(',') if p.strip())
    try:
        config = Config(
            source=_source(),
            targets=_targets(),
            test_target=_test_target(),
            platforms=platforms,
            threshold=codec.num(poster.get('title_match')) or 0.9,
            # Three hours by default: platforms can arrive far apart. The wait
            # is a local timer (asyncio.sleep), so it costs Telegram nothing.
            timeout=codec.num(poster.get('timeout_sec')) or 10800,
            # Recent source messages to scan at startup for unprocessed ones.
            backfill=codec.whole(poster.get('backfill')) or 100,
            # A video at/above this many seconds is dropped (not a Short).
            max_duration=codec.whole(poster.get('max_duration_sec'))
            or MAX_SHORT_SEC,
            # A week by default: a title posted in the last week is not posted
            # again (matches a typical chat auto-delete window). 0 disables.
            repost_guard=codec.num(poster.get('repost_guard_sec'), 604800),
            # Also block a title matching any of the last N posted videos, no
            # matter how long ago -- a clock-independent floor so a
            # re-delivered video cannot slip back in until N distinct videos
            # have gone out. Survives the worst case: the first copy posts on
            # the timeout, then the same title's later platforms (or an
            # auto-delete re-emit) are skipped, not re-posted. 5 by default;
            # 0 disables this window and leaves only the time guard.
            repost_guard_count=codec.whole(
                poster.get('repost_guard_count'), 5
            ),
            # A post goes out only after the owner's yes to its draft.
            approval=poster.get('approval') is True,
        )
    except (TypeError, ValueError) as exc:
        msg = f'{CONSTANTS_FILE}: a numeric knob is not a number ({exc})'
        raise SystemExit(msg) from exc
    _validate_config(config)
    return config


def _validate_config(config: Config) -> None:
    """Fail fast on a nonsensical constants file (range/emptiness checks)."""
    problems: list[str] = []
    if not config.platforms:
        problems.append('platforms is empty')
    if not 0.0 < config.threshold <= 1.0:
        problems.append(
            f'title_match must be in (0, 1], got {config.threshold}'
        )
    non_negative = (
        ('timeout_sec', config.timeout),
        ('max_duration_sec', float(config.max_duration)),
        ('backfill', float(config.backfill)),
        ('repost_guard_sec', config.repost_guard),
        ('repost_guard_count', float(config.repost_guard_count)),
    )
    problems += [
        f'{name} must be >= 0, got {value}'
        for name, value in non_negative
        if value < 0
    ]
    if problems:
        msg = f'{CONSTANTS_FILE}: ' + '; '.join(problems)
        raise SystemExit(msg)


def load_review_params(settings: dict[str, object]) -> ReviewParams:
    """Read ``engines.aggregator.review``; the token comes from the env.

    ``SITE_BOARD_TOKEN`` is the poster's own role token on the site: the
    board signs what it writes with that role. Missing, drafts wait.
    """
    raw = codec.table(codec.engine(settings, 'aggregator').get('review'))
    return ReviewParams(
        url=codec.text(raw.get('url')),
        thread=codec.whole(raw.get('thread')),
        approver=codec.text(raw.get('approver')),
        poster=codec.text(raw.get('poster')),
        tags=codec.text(raw.get('tags')),
        poll_sec=codec.num(raw.get('poll_sec'), 300.0),
        token=os.environ.get('SITE_BOARD_TOKEN', '').strip(),
    )
