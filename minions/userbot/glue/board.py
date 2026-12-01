# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The poster's way to the team board: post a draft, read its thread.

The Telethon-free half of the review: three calls of the site's MCP
tools (``board_post``, ``board``), each off the event loop in a thread,
since ``requests`` blocks. Every failure is logged here and answered with
an empty result, so the poster waits for its next tick; nothing about the
token reaches a log line.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Any

from minion_core.adapters import siteboard

if TYPE_CHECKING:
    from minions.userbot.core.review import ReviewParams

log = logging.getLogger('userbot')


@dataclass(frozen=True)
class SiteBoard:
    """The board, as seen through the poster's own role token."""

    params: ReviewParams

    @property
    def _endpoint(self) -> siteboard.Endpoint:
        """The site's MCP address with the poster's role token."""
        return siteboard.Endpoint(self.params.url, self.params.token)

    async def post_draft(self, text: str, ref: str) -> int:
        """Post a draft as a ROOT note (its own thread); its id, 0 if not.

        Not a reply under ``params.thread``: the board flattens replies to
        one level, so the approver's answer to a draft posted as a reply
        would land under the review thread, not under the draft. The text
        names the review thread instead (``texts.approval.board``).
        """
        note = await self._call(
            'board_post',
            {
                'kind': 'question',
                'tags': self.params.tags,
                'ref': ref,
                'text': text,
            },
        )
        raw = (note or {}).get('note')
        found = raw.get('id') if isinstance(raw, dict) else None
        return found if isinstance(found, int) else 0

    async def reply(self, note_id: int, text: str) -> None:
        """Answer in a draft's thread (what came of it); best effort."""
        if text:
            await self._call(
                'board_post', {'kind': 'note', 'parent': note_id, 'text': text}
            )

    async def thread(self, note_id: int) -> dict[str, Any] | None:
        """Return the draft's thread (note and replies), None if unread.

        A thread the board does not have (a draft id from the old chat
        flow) reads as an empty dict, so the caller drafts anew.
        """
        try:
            return await asyncio.to_thread(
                siteboard.call, self._endpoint, 'board', {'id': note_id}
            )
        except siteboard.BoardRefusedError as exc:
            log.info('board: %s', exc)
            return {}
        except siteboard.BoardUnreachableError as exc:
            log.warning('board: %s', exc)
            return None

    async def _call(
        self, tool: str, arguments: dict[str, object]
    ) -> dict[str, Any] | None:
        """Call one tool off the loop; None (logged) when it did not work."""
        try:
            return await asyncio.to_thread(
                siteboard.call, self._endpoint, tool, arguments
            )
        except siteboard.BoardUnreachableError as exc:
            log.warning('board: %s', exc)
            return None
