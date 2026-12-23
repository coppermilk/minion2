# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Process runtime helpers: state dir, logging, watchdog, small utilities.

Extracted from ``main``: where the on-disk log and the watchdog heartbeat
live, the log-handler set, the hang-detecting watchdog thread, and two tiny
helpers (a countdown formatter and a task canceller). Depends on stdlib only.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

from minions.userbot.core import config

if TYPE_CHECKING:
    import asyncio

log = logging.getLogger('userbot')

_SECS_PER_MIN = 60
_MINS_PER_HOUR = 60
_HOURS_PER_DAY = 24
# How often the watchdog thread checks the heartbeat's age.
_WATCHDOG_POLL_SEC = 30.0


def _state_base() -> Path | None:
    """Return the base state dir, created; None when there is none to use.

    Process-level (not per-profile): the watchdog heartbeat lives here. WHERE
    it is, is ``config.live_base`` -- the LIVE dir (LOCAL_STATE_DIR when set,
    else the shared base), so this churny file (the heartbeat's mtime moves
    every tick) never touches a synced Google Drive; it is process-local and
    worthless to back up. What is local to this module is the tolerance: a
    directory that will not create reads as "no base here", so the watchdog
    simply does not stamp rather than crashing.
    """
    base = config.live_base()
    if base is None:
        return None
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return base


def _health_file() -> Path | None:
    """Return the watchdog heartbeat file (mtime = last alive time)."""
    base = _state_base()
    return base / 'health' if base is not None else None


def touch_health() -> None:
    """Stamp the heartbeat file with 'now' -- called only when proven alive."""
    path = _health_file()
    if path is None:
        return
    try:
        path.write_text(str(time.time()), encoding='ascii')
    except OSError:
        log.warning('watchdog: could not write the heartbeat file')


def _proc_value(path: str, key: str | None = None) -> str | None:
    """Return a proc/cgroup value: first line, or the field named ``key``."""
    try:
        with Path(path).open(encoding='ascii') as handle:
            lines = handle.read().splitlines()
    except OSError:
        return None
    if key is None:
        return lines[0].strip() if lines else None
    for line in lines:
        name, _, value = line.partition(':' if key.endswith(':') else ' ')
        if name + (':' if key.endswith(':') else '') == key:
            return value.strip()
    return None


def memory_report() -> str:
    """Describe this process's memory against the container limit, for logs.

    Exit 137 is SIGKILL: the kernel OOM killer and a hard stop look the same
    from outside. Logging RSS next to the cgroup limit, peak and OOM-kill
    count at each start stage lets the next deploy leave the proof in the
    container log (version_history) without ``docker inspect``.
    """
    rss = _proc_value('/proc/self/status', 'VmRSS:')
    limit = _proc_value('/sys/fs/cgroup/memory.max')
    peak = _proc_value('/sys/fs/cgroup/memory.peak')
    oom = _proc_value('/sys/fs/cgroup/memory.events', 'oom_kill')
    return f'rss={rss} cgroup_limit={limit} cgroup_peak={peak} oom_kill={oom}'


def watchdog(timeout: float) -> None:
    """Daemon thread: exit the process if the heartbeat goes stale (a hang).

    ``status_loop`` refreshes the heartbeat only after a successful Telegram
    probe, so a stale file means the event loop stalled OR Telethon wedged --
    cases no Docker ``restart:`` policy can catch, because the process never
    exits on its own. Being a plain OS thread it keeps running even when the
    asyncio loop is frozen, so it can ``os._exit(1)`` and let ``restart:
    always`` recreate the container. State is committed per operation, so an
    abrupt exit loses nothing. ``timeout <= 0`` disables it.
    """
    path = _health_file()
    if path is None or timeout <= 0:
        return
    while True:
        time.sleep(_WATCHDOG_POLL_SEC)
        try:
            age = time.time() - path.stat().st_mtime
        except OSError:
            continue  # not written yet -> do not kill on a cold start
        if age > timeout:
            log.error(
                'watchdog: no heartbeat for %.0fs (> %.0fs); exiting to force '
                'a restart',
                age,
                timeout,
            )
            log.error('watchdog: memory at exit: %s', memory_report())
            os._exit(1)  # deliberate hard exit so restart: always recreates us


def configure_logging() -> None:
    """Install the console (stdout) log handler for the aggregator.

    Called once from ``main()`` -- NOT at import time -- so importing the
    package (e.g. in tests) never reconfigures the root logger. ``force=True``
    reconfigures even if an imported library already installed a root handler
    (which would make a plain basicConfig a no-op and silently drop our INFO
    level). stdout is what Synology Container Manager's Log tab reads; there is
    no on-disk copy.
    """
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)-8s %(name)s: %(message)s',
        handlers=[logging.StreamHandler(sys.stdout)],
        force=True,
    )


def fmt_span(seconds: float) -> tuple[int, str]:
    """Return a duration as ONE unit: (42, 's'), (17, 'h'), (3, 'd').

    The coarsest unit that fits, and only that one. The second unit used to
    ride along -- "1d 50s", "8m 12s" -- and it never changed a decision: a
    reader deciding whether to look at somebody does not care that it was a
    day and fifty seconds rather than a day and forty-three minutes. What it
    did do was make the same span read three different ways across one
    report, which is what "one look" was supposed to fix.

    The unit comes back as an ASCII KEY rather than a letter, because the
    letter a reader sees is the operator's word and lives in the constants
    JSON with every other one. Arithmetic here, vocabulary there, and this
    module stays free of both a language and a config.

    Truncating, not rounding: 59 minutes is 59 minutes and not an hour, so a
    countdown never claims to be shorter than it is.
    """
    total = max(0, int(seconds))
    if total < _SECS_PER_MIN:
        return total, 's'
    mins = total // _SECS_PER_MIN
    if mins < _MINS_PER_HOUR:
        return mins, 'm'
    hours = mins // _MINS_PER_HOUR
    if hours < _HOURS_PER_DAY:
        return hours, 'h'
    return hours // _HOURS_PER_DAY, 'd'


def cancel(task: asyncio.Task[object] | None) -> None:
    """Cancel a background task if it exists (a no-op when None)."""
    if task is not None:
        task.cancel()
