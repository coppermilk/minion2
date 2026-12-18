# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""/probe_schedule: Telegram scheduled-message limits (site task 738)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime

from minion_core.adapters import userchat
from minions.userbot.core import schedprobe
from minions.userbot.glue.schedprobe import ProbeDeps
from minions.userbot.glue.schedprobe import ScheduleProbe

LIMIT = 400  # the fake Telegram refuses a date beyond this many days
DAY = 86400.0
OLD = 7  # a message that was queued before the probe


def _find(limit: int | None) -> schedprobe.Horizon | None:
    async def accepts(days: int) -> bool | None:
        return limit is None or days <= limit

    return asyncio.run(schedprobe.find_horizon(accepts))


def test_the_horizon_is_found_to_the_day() -> None:
    """A limit between two steps is narrowed to adjacent days."""
    assert _find(LIMIT) == schedprobe.Horizon(LIMIT, LIMIT + 1)


def test_a_limit_below_the_first_step_is_found_too() -> None:
    """Searching under 180 days starts from nothing known to work."""
    assert _find(30) == schedprobe.Horizon(30, 31)


def test_the_last_step_accepted_is_reported_as_a_floor() -> None:
    """No refusal up to 730 days: 'at least', never an invented limit."""
    found = _find(None)
    assert found == schedprobe.Horizon(730, None)
    assert 'at least 730' in schedprobe.horizon_line(found)


def test_an_unanswered_probe_stops_the_search() -> None:
    """None from a probe (flood, error) means no number, not a guess."""

    async def accepts(_days: int) -> bool | None:
        return None

    assert asyncio.run(schedprobe.find_horizon(accepts)) is None
    assert 'not measured' in schedprobe.horizon_line(None)


def test_only_scheduling_entries_of_the_config_are_hints() -> None:
    """The client configuration is large; the report keeps what concerns us."""
    config = {'b': 1, 'schedule_limit': 100, 'Scheduled_x': 2}
    assert schedprobe.limit_hints(config) == {
        'Scheduled_x': 2,
        'schedule_limit': 100,
    }


@dataclass
class _Account:
    """Saved Messages as Telegram keeps it, enough for the probe."""

    queue: list[int] = field(default_factory=lambda: [OLD])
    config: dict[str, object] | None = field(default_factory=dict)
    refuse: str | None = None
    now: float = 0.0
    next_id: int = 100

    async def scheduled_ids(self) -> list[int] | None:
        return list(self.queue)

    async def place_scheduled(
        self, _text: str, when: datetime
    ) -> userchat.Placed:
        if self.refuse:
            return userchat.Placed(self.refuse)
        days = round((when - datetime.now(UTC)).total_seconds() / DAY)
        if days >= LIMIT:
            return userchat.Placed(userchat.TOO_LATE)
        self.next_id += 1
        self.queue.append(self.next_id)
        return userchat.Placed(userchat.SCHEDULED, self.next_id)

    async def delete_scheduled(self, ids: list[int]) -> bool:
        self.queue = [i for i in self.queue if i not in ids]
        return True

    async def app_config(self) -> dict[str, object] | None:
        return self.config


def _run(account: _Account) -> str:
    said: list[str] = []

    async def say(text: str) -> None:
        said.append(text)

    probe = ScheduleProbe(ProbeDeps(account=account, say=say))  # type: ignore[arg-type]
    assert asyncio.run(probe.command('/probe_schedule'))
    return said[0]


def test_the_probe_leaves_the_queue_as_it_found_it() -> None:
    """Every probe is deleted; the message queued before stays."""
    account = _Account()
    out = _run(account)
    assert account.queue == [OLD]
    assert 'queue before: 1' in out
    assert 'queue after cleanup: 1' in out


def test_the_report_names_the_horizon_and_the_config_hint() -> None:
    """The operator reads the days ahead and what the client config says."""
    out = _run(_Account(config={'scheduled_limit': 100}))
    assert 'goes, ' in out
    assert 'limit hint: scheduled_limit = 100' in out


def test_a_full_queue_stops_without_a_number() -> None:
    """SCHEDULE_TOO_MUCH is no horizon: the probe says so and sends no more."""
    out = _run(_Account(refuse=userchat.TOO_MUCH))
    assert 'not measured' in out


def test_other_chats_commands_are_not_this_ones() -> None:
    """Only the exact word runs it."""
    account = _Account()
    probe = ScheduleProbe(ProbeDeps(account=account, say=_never))  # type: ignore[arg-type]
    assert not asyncio.run(probe.command('/status'))


async def _never(_text: str) -> None:
    said = 'nothing may be said'
    raise AssertionError(said)
