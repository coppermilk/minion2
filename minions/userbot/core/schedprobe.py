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


def record(measured: Measured) -> dict[str, object]:
    """Build outbox/schedule-probe.json for the site (v:1).

    ``horizon_days`` is the farthest day known to work (None: not measured).
    """
    found, config = measured.found, measured.limit_config
    return {
        'v': 1,
        'horizon_days': None if found is None else found.accepted,
        'queue_len': measured.queue_len,
        'limit_config': None if config is None else dict(config),
        'removed': measured.removed,
        'queue_after': measured.queue_after,
        'at': datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ'),
    }
