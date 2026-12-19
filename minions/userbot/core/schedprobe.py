# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Find how far ahead Telegram takes a scheduled message (daetotyoma.com 738).

Pure search and wording; the Telethon side is ``glue/schedprobe``. The
documentation names no number for either limit, so the account is asked:
the horizon by a bounded search over the date, the queue length by reading
the queue and Telegram's client configuration.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable
    from collections.abc import Mapping

STEPS = (180, 365, 730)
"""Days ahead tried in order: the site's old limit, a year, two years."""


@dataclass(frozen=True)
class Horizon:
    """The farthest day known to work, and the nearest known to fail."""

    accepted: int
    refused: int | None  # None: even the last step was accepted


async def _bisect(
    accepts: Callable[[int], Awaitable[bool | None]], low: int, high: int
) -> Horizon | None:
    """Narrow ``low`` (accepted) .. ``high`` (refused) to adjacent days."""
    while high - low > 1:
        middle = (low + high) // 2
        answer = await accepts(middle)
        if answer is None:
            return None
        low, high = (middle, high) if answer else (low, middle)
    return Horizon(low, high)


async def find_horizon(
    accepts: Callable[[int], Awaitable[bool | None]],
) -> Horizon | None:
    """Search the horizon in days; None when a probe could not be answered.

    ``accepts(days)`` is True when Telegram took a message that far ahead,
    False when it said too far, None when it could not be told.
    """
    accepted = 0
    for days in STEPS:
        answer = await accepts(days)
        if answer is None:
            return None
        if not answer:
            return await _bisect(accepts, accepted, days)
        accepted = days
    return Horizon(accepted, None)


MAX_FILL = 110
"""Most probes one run may stack; the site's guess for the limit is ~100."""

SAFE_DAYS = 300
"""How far ahead the fill is queued: inside the measured horizon (367)."""


@dataclass(frozen=True)
class QueueLimit:
    """How many messages the queue held when the fill stopped."""

    total: int  # the queue as it stood, others' messages included
    exact: bool  # True: Telegram refused at ``total``; False: stopped early


async def find_queue_limit(
    place: Callable[[int], Awaitable[str]], queued: int
) -> QueueLimit:
    """Stack probes until Telegram says the queue is full, or give up.

    ``place(n)`` schedules probe ``n`` and answers ``userchat``'s outcome
    word: 'scheduled', 'too_much' (queue full) or anything else (flood,
    error). The limit is exact only on 'too_much'; any other stop, or
    reaching ``MAX_FILL``, is a floor ('at least').
    """
    for made in range(MAX_FILL):
        answer = await place(made)
        if answer == 'too_much':
            return QueueLimit(queued + made, exact=True)
        if answer != 'scheduled':
            return QueueLimit(queued + made, exact=False)
    return QueueLimit(queued + MAX_FILL, exact=False)


def limit_hints(config: Mapping[str, object]) -> dict[str, object]:
    """Pick the entries of Telegram's client configuration about scheduling."""
    return {k: v for k, v in sorted(config.items()) if 'schedul' in k.lower()}


def horizon_line(found: Horizon | None) -> str:
    """Word the horizon for the operator."""
    if found is None:
        return 'horizon: not measured (a probe failed, see the log)'
    if found.refused is None:
        return f'horizon: at least {found.accepted} days (the last step went)'
    return (
        f'horizon: {found.accepted} days ahead goes, '
        f'{found.refused} is too far'
    )


def queue_limit_line(found: QueueLimit | None) -> str:
    """Word the queue limit for the operator."""
    if found is None:
        return 'queue limit: not measured'
    if found.exact:
        return f'queue limit: {found.total} messages, the next is refused'
    return f'queue limit: at least {found.total} (stopped before a refusal)'


def report(lines: list[str], queue: int | None) -> str:
    """Join the lines and state what the queue looked like at the end."""
    left = 'unreadable' if queue is None else str(queue)
    head = 'schedule probe (Saved Messages only)'
    return '\n'.join([head, *lines, f'queue after cleanup: {left}'])


@dataclass(frozen=True)
class Measured:
    """What one run saw, before it is worded for the site or the operator."""

    found: Horizon | None
    queue_len: int
    limit_config: Mapping[str, object] | None  # None: configuration unreadable
    removed: int  # probes this run scheduled and deleted again
    queue_after: int | None
    queue_limit: QueueLimit | None = None  # None: not measured


def record(measured: Measured) -> dict[str, object]:
    """Build outbox/schedule-probe.json for the site (v:1).

    ``horizon_days`` is the farthest day known to work (None: not measured).
    ``queue_limit`` is the queue length at the stop, others' messages
    included; ``queue_limit_exact`` tells a refusal from "at least".
    """
    found, config = measured.found, measured.limit_config
    limit = measured.queue_limit
    return {
        'v': 1,
        'horizon_days': None if found is None else found.accepted,
        'queue_len': measured.queue_len,
        'limit_config': None if config is None else dict(config),
        'removed': measured.removed,
        'queue_after': measured.queue_after,
        'queue_limit': None if limit is None else limit.total,
        'queue_limit_exact': None if limit is None else limit.exact,
        'at': datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ'),
    }
